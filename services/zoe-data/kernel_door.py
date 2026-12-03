"""The service half of a Zoe OS door, shared by every area (lists: ``list_service``; reminders: ``reminder_service``).

The design (docs/architecture/zoe-os-cutover-plan.md, "Changed 2026-11-18"): an area's ONE door asks the kernel "may this person
do this?" before its write, the kernel answers and records ids only, the door writes in its own store, then reports how the write
ended. A kernel "no" is final (``Refused``); a kernel that is down or slow is ``not_checked`` and the change proceeds.

What is here is what every area's door does the same way: what an ask returns (``Decision``), the refusal a caller turns into
its own words (``Refused``; ONE app-level handler makes it a 403), and WHEN a report goes out: at once for a write that stands
on its own, or once the caller's own transaction has ended (``reports_after``: ``done`` after its commit, ``failed`` if it rolled
back). The wire half (queue, thread, budget, stamps, log line) is ``os_shadow``'s door section. An area's own door keeps only
what differs: its verbs, how it reads who a thing belongs to, and its refusal sentences.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import logging
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Optional

import os_shadow
import panel_principal


class Refused(Exception):
    """The kernel refused this change. FINAL: nothing was written. ``reason`` is a closed code (``os_shadow.DOOR_REFUSALS``);
    ``line()`` is the plain sentence every caller shares (no names, no text of the thing). An area subclasses this."""

    area = ""
    lines: dict = {}
    fallback = "I'm not allowed to change that."

    def __init__(self, reason: str = "other") -> None:
        super().__init__(reason)
        self.reason = reason

    def line(self) -> str:
        return self.lines.get(self.reason, self.fallback)


async def refused_response(_request, exc: Refused):
    """The ONE app-level handler (``main.py``, registered for ``Refused`` so it covers every area's subclass): a change the kernel
    refused is a 403 with the area's plain sentence; nothing was written."""
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=403, content={"detail": exc.line()})


@dataclass
class Decision:
    """What the kernel said about one change: ``allow`` | ``refuse`` | ``not_checked`` (the change proceeds) | ``off``."""
    decision: str
    reason: str = ""
    ask: Optional[int] = None
    reported: bool = False
    stamps: Optional[dict] = None       # what the ask carried (``os_shadow.erase_stamp`` per member named); its report carries the same
    area: str = "lists"


OFF = Decision("off")
#: allowed asks whose write sits inside a caller's transaction: reported once that transaction has committed (or failed)
_HELD: contextvars.ContextVar = contextvars.ContextVar("zoe_kernel_door_held", default=None)


def is_panel(user_id: Optional[str]) -> bool:
    """Nobody identified: the shared panel acting for the house (a guest id, or the household's own owner / viewer id)."""
    return panel_principal.is_guest_id(user_id) or user_id in (panel_principal.HOUSEHOLD_OWNER_ID, panel_principal.HOUSEHOLD_VIEWER)


#: who is acting on THIS request or turn, for the two action areas (music, home control): ``(member id, erase stamps)``. Every
#: authenticated entry point notes it; a command sent with nobody noted is automatic (an alarm's music, a routine).
_ACTOR: contextvars.ContextVar = contextvars.ContextVar("zoe_kernel_door_actor", default=None)


def note_actor(user_id: Optional[str]) -> None:
    """An entry point has identified its caller: a member id, or a guest / panel id (nobody identified: the shared panel).
    Taken with the erase stamps of this moment, before anything about the action is read. Never raises; doors off: flag reads."""
    try:
        _ACTOR.set((str(user_id or "guest"), stamps_now("music", "home", "lookups")))
        if os_shadow.area_on("lookups"):
            os_shadow._note_loop()      # the loop a lookup on a worker thread hands its roster rewrite to (no-op off the loop)
    except Exception:  # noqa: BLE001 - identifying the caller for a door must never break the request
        pass


@contextmanager
def actor_scope():
    """Around ONE call that notes who it is for: on the way out the actor is put back exactly as it was on the way in, so
    nothing noted inside outlives the call. A loop that serves call after call in ONE task (the stdio tool server) must use
    this: without it the first caller noted stays the actor of every later call."""
    was = _ACTOR.get()
    try:
        yield
    finally:
        _ACTOR.set(was)


def rebind_actor(user_id: Optional[str]) -> None:
    """The turn has since learned WHO it is for (a voice turn enters as the shared panel, and the server then identifies the
    speaker): the action doors ask as that member from here on, so a child's level applies to a child at the panel. The erase
    stamps stay the ones taken when the turn began (``note_actor``): identifying the speaker is not a new moment. With no
    actor noted yet this is ``note_actor``. Never raises."""
    try:
        cur = _ACTOR.get()
        _ACTOR.set((str(user_id or "guest"), cur[1] if cur else stamps_now("music", "home", "lookups")))
    except Exception:  # noqa: BLE001 - identifying the caller for a door must never break the request
        pass


def acting() -> Optional[tuple]:
    """``(member id, stamps)`` of whoever this request or turn is acting for, or None (nobody: automatic work)."""
    return _ACTOR.get()


# ---- the request scope: ONE erase-stamp snapshot per request, taken as the request BEGINS ----------------------------------------
# Every ask and report of a request carries the stamps of the moment the request began, before anything was awaited (an auth
# check, a barrier, a lookup): a member whose forget is confirmed while the request is on its way to a door keeps the stamp from
# before it. ``request_scope`` takes that snapshot ONCE and holds it here; ``stamps_now`` (so ``memory_actor.member``,
# ``note_actor``, every area's own ``stamps_now``) gives it back. An ``acting`` / ``stamps_at`` handed in explicitly always wins:
# a caller only asks ``stamps_now`` when it was handed none. Opened by ``middleware.request_scope`` for every HTTP request, per
# inbound message on a socket that acts on what it is sent, and by each non-request unit of work (a job run, a tool call, a
# turn). With every door off nothing is taken and nothing is set. A task spawned inside a request copies the context and so
# inherits the snapshot (right for the request's own post-turn work); one that outlives the request opens its own (``fresh``).
_SCOPE: contextvars.ContextVar = contextvars.ContextVar("zoe_kernel_door_scope", default=None)
#: None in production: a snapshot taken with a door on and no scope open falls back to a fresh one, counted in ``UNSCOPED`` and
#: logged once per function as ``ZOE_OS_SCOPE missing=<fn>``. The test suite sets a check here (``tests/conftest.py``); when it
#: answers True the unscoped snapshot RAISES ``UnscopedSnapshot`` instead.
STRICT_SCOPE = None
UNSCOPED: Counter = Counter()
_log = logging.getLogger(__name__)


class UnscopedSnapshot(RuntimeError):
    """A snapshot was taken with a door on and no request scope open (raised only under ``STRICT_SCOPE``)."""


@contextmanager
def request_scope():
    """Open the request's scope: with any door on, take the erase-stamp snapshot ONCE (``os_shadow.stamp_snapshot``, a small
    copy from memory) and hold it for everything this request does. Nested use keeps the outer scope's snapshot. With every
    door off: a flag read per area, nothing copied, nothing set."""
    if _SCOPE.get() is not None or not os_shadow.doors_on():
        yield
        return
    token = _SCOPE.set(os_shadow.stamp_snapshot())
    try:
        yield
    finally:
        _SCOPE.reset(token)


@contextmanager
def fresh_scope():
    """A unit of work that does NOT belong to the request it was spawned from (a deferred job, a turn of a long-lived loop): drop
    any snapshot inherited from that request and open this unit's own scope."""
    token = _SCOPE.set(None)
    try:
        with request_scope():
            yield
    finally:
        _SCOPE.reset(token)


@contextmanager
def _cleared():
    token = _SCOPE.set(None)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def _wrap(fn, opener):
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            with opener():
                return await fn(*args, **kwargs)
    else:
        @functools.wraps(fn)
        def run(*args, **kwargs):
            with opener():
                return fn(*args, **kwargs)
    return run


def scoped(fn):
    """Decorator: each call is a unit of work that opens a request scope (joins the caller's when one is open)."""
    return _wrap(fn, request_scope)


def fresh(fn):
    """Decorator: each call is its OWN unit of work (``fresh_scope``): a job run, a turn of a long-lived loop, a deferred task."""
    return _wrap(fn, fresh_scope)


def job(fn):
    """A scheduled job run as its OWN unit of work, from its first statement (``fresh``). Idempotent: a callable already wrapped by
    it comes back as it is."""
    if getattr(fn, "_zoe_job_scoped", False):
        return fn
    run = fresh(fn)
    run._zoe_job_scoped = True
    return run


def detached(fn):
    """Decorator for a LONG-LIVED loop spawned from a request: it drops the inherited snapshot and opens none (it lives for hours;
    each unit of work it starts opens its own, ``fresh``)."""
    return _wrap(fn, _cleared)


def _unscoped(where: str) -> dict:
    UNSCOPED[where] += 1
    if STRICT_SCOPE is not None and STRICT_SCOPE():
        raise UnscopedSnapshot(f"ZOE_OS_SCOPE missing={where}: a snapshot taken outside any request scope")
    if UNSCOPED[where] == 1:
        _log.warning("ZOE_OS_SCOPE missing=%s", where)
    return os_shadow.stamp_snapshot()


def held_or_now() -> dict:
    """For a door's own fallback when its caller handed no stamps (a door is on): the request scope's snapshot, else a fresh one
    (counted as unscoped)."""
    held = _SCOPE.get()
    if held is not None:
        return held
    import sys

    return _unscoped(sys._getframe(1).f_code.co_name)


def stamps_now(*areas: str) -> Optional[dict]:
    """The request's erase stamps (the request scope's snapshot, taken when the request began), or None when none of ``areas``
    has its door on (a flag read per area named, nothing copied). Callers read None as "door off". Each area's own
    ``stamps_now`` names its area; a caller whose one snapshot serves two doors names both (the snapshot is the same for every
    area). With no area named it answers for every area.

    Outside any scope (a door on): a fresh snapshot, counted and logged ``ZOE_OS_SCOPE missing=<fn>``; under ``STRICT_SCOPE``
    (the test suite) it raises ``UnscopedSnapshot``."""
    on = any(os_shadow.area_on(area) for area in areas) if areas else os_shadow.doors_on()
    if not on:
        return None
    held = _SCOPE.get()
    if held is not None:
        return held
    import sys

    caller = sys._getframe(1)
    if caller.f_code.co_name == "stamps_now" or caller.f_code.co_name in ("member", "note_actor", "rebind_actor"):
        caller = caller.f_back or caller
    return _unscoped(caller.f_code.co_name)


async def gate(area: str, verb: str, *, actor: Optional[str], target: str, owner: object, household: bool,
               stamps_at: Optional[dict], refused: type) -> Optional[Decision]:
    """The ask at an area's door, for a door whose caller says who is acting and whose the thing is. None with the area's flag
    off (``stamps_at`` is None when every door is off; else ONE more flag read). Raises ``refused(reason)`` (the area's own
    ``Refused``) on a kernel refusal; a kernel that is down or slow is ``not_checked`` and the change proceeds. A caller with
    nobody identified asks as the shared panel; an owner that is not a person (the household's own marker) is not named."""
    if stamps_at is None or not os_shadow.area_on(area):
        return None
    if not actor:
        os_shadow.door_unchecked(verb, "no_actor", area)
        return None
    panel = is_panel(actor)
    whose = str(owner or "")
    decision, reason, ask, stamps = await os_shadow.ask_door(
        area, verb, "" if panel else str(actor), panel=panel, target=str(target),
        owner=None if (not whose or is_panel(whose)) else whose, household=household, stamps_at=stamps_at)
    if decision == "refuse":
        raise refused(reason)
    return Decision(decision, reason, ask, stamps=stamps, area=area)


def report(decision: Optional[Decision], outcome: str) -> None:
    """Close an allowed ask with ``done`` | ``failed`` (once). A no-op for anything that was not an allowed ask."""
    if decision is not None and decision.decision == "allow" and not decision.reported:
        decision.reported = True
        os_shadow.report_door(decision.area, decision.ask, outcome, decision.stamps)


def wrote(decision: Optional[Decision], outcome: str = "done") -> None:
    """A door's write returned. Inside a held transaction the report waits for the commit; otherwise it goes now (a statement on
    its own has committed)."""
    if decision is None:
        return
    held = _HELD.get()
    if outcome == "done" and held is not None:
        held.append(decision)
    else:
        report(decision, outcome)


async def write(decision: Optional[Decision], pending):
    """Run one door's write and tell the kernel how it ended."""
    try:
        result = await pending
    except BaseException:
        wrote(decision, "failed")
        raise
    wrote(decision)
    return result


@asynccontextmanager
async def reported(decision: Optional[Decision]):
    """Around a door's own writes: the kernel hears ``done`` once they have returned (inside a caller's held transaction: once
    THAT has committed, ``reports_after``), or ``failed`` if any of them raised."""
    try:
        yield
    except BaseException:
        wrote(decision, "failed")
        raise
    wrote(decision)


@asynccontextmanager
async def reports_after():
    """Around a transaction that holds door writes (of any area): their reports go out when the block exits (``done``), or
    ``failed`` if it raised (rolled back). Nested use joins the outer block. With every door off: a flag read per area."""
    if _HELD.get() is not None or not os_shadow.doors_on():
        yield
        return
    held: list = []
    token = _HELD.set(held)
    try:
        yield
    except BaseException:
        _HELD.reset(token)
        for decision in held:
            report(decision, "failed")
        raise
    _HELD.reset(token)
    for decision in held:
        report(decision, "done")
