"""The Zoe OS door for LOOKUPS (``ZOE_OS_LOOKUPS=kernel``; default off; docs/knowledge/zoe-os-lookups-messages-door.md).

A lookup (the weather, a web search, a page fetch) is read-only for the household but SENDS DATA OFF THE BOX. There is
nothing to permit, so the kernel is never asked first and a lookup is never delayed. Two calls, at two places:

* ``check(kind)`` at each ENTRY point, before anything can leave: it records nothing. Its one job is the refusal below.
* ``sent(kind)`` right AFTER each outbound request, at the line that sent it (the provider answered, or the page loaded): the
  kernel is TOLD then (``os_shadow.record_door``): who, and the class. A lookup that never went out (an empty query, a
  cache hit, a provider that is off or not installed, a URL refused as private) is never recorded. A request that failed
  before an answer came back (DNS, a refused connection, a timeout) is not recorded either: what is recorded is a lookup
  that reached its provider. Never the query, the place, the URL or the result.

WHO is looking is the request's or the turn's (``kernel_door.acting``, noted by every authenticated entry point). Nobody
noted = automatic (the wall panel's weather card, a night job's fetch): not recorded. One record per class per request,
however many fetches a search fans out into. A sender on an executor thread is run through ``carry`` (``run_in_executor``
does not copy the context, so the thread would not know who is asking).

ONE refusal, made by ``check`` with no kernel call: a caller zoe-data KNOWS is not on the kernel's roster (the roster as last
read into memory) is refused, because the lookup would leave the box in their name. A roster not read yet refuses nobody.
A caller the roster as read does not name first has the roster REWRITTEN from the accounts (``os_shadow.roster_after_miss``,
built on ``_roster_wanted``, the helper every asked-first area uses, with its rate limits) and is judged on the roster AFTER
that, in the same call: a member whose account was made after the roster was last read is allowed their first lookup. The
wait is bounded (a share of the ask budget; the kernel RECORD stays "told afterwards, never delayed" because only an id off
the roster waits, and a stranger costs at most one rewrite per window). ``acheck`` is the entry point on the event loop;
``check`` serves worker threads and hands the rewrite to the service's loop.

There is no child rule for the web in zoe-data today (no safe-search, no per-child block), so there is none here.
"""
from __future__ import annotations

import contextvars
import functools

import kernel_door
import os_shadow

AREA = "lookups"
WEATHER, WEB_SEARCH, WEB_FETCH = "weather", "web_search", "web_fetch"
KINDS = (WEATHER, WEB_SEARCH, WEB_FETCH)
#: (the acting tuple of this request, the classes already recorded for it)
_DONE: contextvars.ContextVar = contextvars.ContextVar("zoe_lookup_door_done", default=None)


class LookupRefused(kernel_door.Refused):
    """Nothing was sent: the caller is not someone the kernel knows."""

    area = AREA
    lines = {"unknown_person": "I don't know who is asking, so I haven't looked that up."}
    fallback = "I can't look that up for you."


def check(kind: str) -> None:
    """At an entry point that cannot await (a worker thread), before anything can leave the box. Records nothing. Raises
    ``LookupRefused`` only for a caller the roster does not name. Such a caller has the roster rewritten from the accounts and is
    judged on the roster AFTER that: from a worker thread the rewrite is handed to the service's loop and waited for, bounded
    (``os_shadow.roster_after_miss_threadsafe``); on the loop's own thread (nothing to wait with) it is begun and this lookup is
    refused. A member the roster names, the panel and an automatic lookup never wait. ``acheck`` is the entry point for the loop."""
    if not os_shadow.area_on(AREA):
        return
    who = kernel_door.acting()
    if who is None:
        return
    if not kernel_door.is_panel(who[0]):
        known = os_shadow._roster_seen()
        if known is not None and who[0] not in known:
            known = os_shadow.roster_after_miss_threadsafe(who[0], AREA)   # perhaps a NEW member: rewritten from the accounts
            if known is not None and who[0] not in known:
                _refuse(kind)
    _done(who)          # this request's set, made HERE so a sender on a carried thread adds to the same one


async def acheck(kind: str) -> None:
    """``check`` for an entry point on the event loop. A caller the roster as seen does not name has the roster rewritten from
    the accounts (``os_shadow.roster_after_miss``) and is judged on the roster AFTER that, in this same call, so a member whose
    account was made after the roster was read is not refused their first lookup. The wait is bounded (``ROSTER_WAIT_SHARE`` of
    the area's ask budget) and happens only for an id that is off the roster as seen and whose miss is not already rate-limited
    (``ROSTER_MISS_S`` per id, ``ROSTER_SYNC_MIN_S`` overall): a member the roster names, the panel, an automatic lookup and the
    flag off never wait, and a stranger who keeps asking is refused at once after the first."""
    if not os_shadow.area_on(AREA):
        return
    who = kernel_door.acting()
    if who is None:
        return
    if not kernel_door.is_panel(who[0]):
        known = os_shadow._roster_seen()
        if known is not None and who[0] not in known:
            known = await os_shadow.roster_after_miss(who[0], AREA)
            if known is not None and who[0] not in known:
                _refuse(kind)
    _done(who)


def _refuse(kind: str) -> None:
    os_shadow.door_unchecked(f"lookup.{kind}", "unknown_person", AREA)
    raise LookupRefused("unknown_person")


def sent(kind: str) -> None:
    """Right AFTER an outbound request of this class was answered. Never waits, never raises, never refuses (the refusal is
    ``check``'s, before it left): tells the kernel once per class per request."""
    if not os_shadow.area_on(AREA):
        return
    who = kernel_door.acting()
    if who is None:
        return
    done = _done(who)
    if kind in done[1]:
        return
    done[1].add(kind)
    actor, stamps_at = who
    panel = kernel_door.is_panel(actor)
    os_shadow.record_door(AREA, f"lookup.{kind}", "" if panel else actor, panel=panel, household=True,
                          stamps_at=stamps_at if stamps_at is not None else os_shadow.stamp_snapshot())


def begin() -> None:
    """On the request's OWN task, before a lookup is handed to a worker thread (``asyncio.to_thread``, ``run_in_executor``): make
    this request's set of recorded classes HERE. A thread runs in a COPY of the context, so a set first made on the thread
    never reaches the request; a later lookup of the same class in the same request (a page read for its price on the thread,
    then the research screenshot) was then recorded twice. Door off, or nobody acting: nothing."""
    if not os_shadow.area_on(AREA):
        return
    who = kernel_door.acting()
    if who is not None:
        _done(who)


def carry(fn):
    """``fn`` for ``run_in_executor``, carrying who is asking onto the thread. Door off: ``fn`` itself (the same call as before)."""
    if not os_shadow.area_on(AREA):
        return fn
    begin()          # the request's set is made before the context is copied, so the thread adds to the request's own
    return functools.partial(contextvars.copy_context().run, fn)


def _done(who) -> tuple:
    done = _DONE.get()
    if done is None or done[0] is not who:
        done = (who, set())
        _DONE.set(done)
    return done
