"""The Zoe OS door for MEMORY (``ZOE_OS_MEMORY=kernel``; default off; docs/knowledge/zoe-os-memory-door.md).

The memory rows have one writer, ``memory_service.MemoryService``, and every mutating call says who is acting
(``memory_actor``). The door sits INSIDE those methods: with the flag on and a MEMBER acting,

  * remember / correct / approve  ASK the kernel first ("may this person change this row?"). A "no" is final: nothing is
    written and ``MemoryRefused`` is raised. A kernel that is down, old or slow is ``not_checked``: the change proceeds.
  * forget (an erase, a rejected or archived row, a whole-member erase)  is MADE FIRST and the kernel is TOLD AFTERWARDS. It is
    never asked, never delayed, and nothing here stands in front of an erase. The existing fail-closed forget step
    (``os_shadow.forget_for_erase`` / ``forget_user`` / the parked plan) is a different thing and is untouched. The told
    forget names NO row (the row id is a hash of what was forgotten), and it is told ONCE per request for the same actor and
    owner (a "forget that" rejects a row and its twin, then erases them: one forget, one record).

AUTOMATIC writers are neither asked nor told. With the flag off nothing here runs past one flag read.

ON THE WIRE, and in the one log line: the area, the verb (a closed code), the acting member's id, the row's id, its owner's
id, household or private, and the erase stamps. NEVER memory text, a name, an excerpt, a tag or a reason string.
"""
from __future__ import annotations

import collections
import contextvars
import functools
import re
from typing import Any, Optional

import kernel_door
import memory_actor
import os_shadow

AREA = "memory"
REMEMBER, CORRECT, APPROVE, FORGET = "memory.remember", "memory.correct", "memory.approve", "memory.forget"
_ID = re.compile(r"[A-Za-z0-9._:@_-]{1,80}\Z")          # what the kernel accepts as an id; anything else is not sent
#: per call of a mutating method: what was asked (to report) and what is to be told once the call has ended well
_CALL: contextvars.ContextVar = contextvars.ContextVar("zoe_memory_door_call", default=None)
#: id(the request's erase-stamp snapshot) -> (that snapshot, the (actor, owner, panel) already told a forget in that request).
#: The snapshot is held so its id is not reused while it is remembered; bounded, oldest first out.
_TOLD: "collections.OrderedDict" = collections.OrderedDict()
TOLD_MAX = 256


class MemoryRefused(kernel_door.Refused):
    """The kernel refused this change to a memory. FINAL: nothing was written."""

    area = AREA
    lines = {
        "not_owner": "That memory isn't yours to change, so I've left it as it is.",
        "adults_only": "That one needs a grown-up, so I've left it as it is.",
        "unknown_person": "I don't know who is asking, so I haven't changed what I remember.",
    }
    fallback = "I'm not allowed to change that memory."


def on(acting: Any) -> bool:
    """Is this call a member's, with the door on? (An automatic writer: never. Flag off: one flag read.)"""
    return isinstance(acting, memory_actor.Member) and os_shadow.area_on(AREA)


def contacts_too(acting: Any) -> bool:
    """This door is on for ``acting`` AND the contacts door (``ZOE_OS_PEOPLE``) is on too: the only case in which memory
    review reaches into the contacts area (its stamps, and the ask before an ``edge:`` dispute is applied). With either
    flag off nothing of the contacts area is imported or called."""
    return on(acting) and os_shadow.area_on("people")


class _NoStamps:
    """The stamper with the contacts door (or this one) off: no snapshot is taken and nothing is imported."""

    @staticmethod
    def stamps_now() -> None:
        return None


class _Kept:
    """The stamper for an approval with both doors on: the member's OWN snapshot, the one taken as the entry point began
    (``memory_actor.member``). The contacts ask of an approval carries the same stamps as its memory ask, never a later copy: a
    forget of the approver confirmed between the entry point and here must not be outrun by a newer stamp."""

    def __init__(self, stamps: Any):
        self._stamps = stamps

    def stamps_now(self) -> Any:
        return self._stamps


def contacts_stamper(acting: Any, decision: str = "approve") -> Any:
    """What gives the contacts door's erase stamps for a memory review by ``acting``. Both doors on (``contacts_too``) AND the
    decision an ``approve`` (the only one that can write a contact: an ``edge:`` dispute): the member's own snapshot from the
    entry point (``acting.stamps``; a fresh one only if the member carries none). Otherwise a stand-in whose ``stamps_now()``
    is None. A reject / archive is a forget: nothing of the contacts area is imported or called ahead of it, and nothing of it
    is imported here for an approval either. So the caller's snapshot is one plain assignment before its first await, whichever
    way the flags are."""
    if decision != "approve" or not contacts_too(acting):
        return _NoStamps
    kept = getattr(acting, "stamps", None)
    return _Kept(kept if kept is not None else kernel_door.held_or_now())


def _ids(acting: memory_actor.Member, row: Any, owner: Any, household: bool) -> tuple:
    actor = acting.user_id
    panel = not actor or kernel_door.is_panel(actor)        # nobody identified: an unverified panel, a guest
    whose = str(owner or "")
    return ("" if panel else actor), {
        "panel": panel, "target": row if isinstance(row, str) and _ID.match(row) else None,
        "owner": None if (not whose or kernel_door.is_panel(whose)) else whose, "household": bool(household),
        "stamps_at": acting.stamps if acting.stamps is not None else kernel_door.held_or_now()}


async def ask(acting: Any, verb: str, *, owner: Any, household: bool, row: Any = None) -> Optional[kernel_door.Decision]:
    """Before a member's remember / correct / approve is written. None: not asked. Raises ``MemoryRefused`` on a kernel "no"."""
    if not on(acting):
        return None
    person, ids = _ids(acting, row, owner, household)
    decision, reason, ask_no, stamps = await os_shadow.ask_door(AREA, verb, person, **ids)
    if decision == "refuse":
        raise MemoryRefused(reason)
    asked = kernel_door.Decision(decision, reason, ask_no, stamps=stamps, area=AREA)
    call = _CALL.get()
    if call is not None:
        call.append(asked)
    return asked


def tell_after(acting: Any, *, owner: Any, household: bool = False, row: Any = None) -> None:
    """A member's forget is about to be made: once the call has ended well the kernel is TOLD (never asked, never waited for)."""
    if not on(acting):
        return
    call = _CALL.get()
    if call is not None:
        call.append((FORGET, *_ids(acting, None, owner, household)))      # never the row: its id is a hash of what is forgotten


def _first_told(person: str, ids: dict) -> bool:
    """Is this the request's first told forget by ``person`` of ``ids["owner"]``'s memory? (No request snapshot: always.)"""
    snap = ids.get("stamps_at")
    if not isinstance(snap, dict):
        return True
    held = _TOLD.get(id(snap))
    if held is None or held[0] is not snap:
        held = _TOLD[id(snap)] = (snap, set())
        while len(_TOLD) > TOLD_MAX:
            _TOLD.popitem(last=False)
    key = (person, ids.get("owner"), ids.get("panel"))
    if key in held[1]:
        return False
    held[1].add(key)
    return True


def _close(call: list, ok: bool) -> None:
    for item in call:
        if isinstance(item, kernel_door.Decision):
            kernel_door.wrote(item, "done" if ok else "failed")
        elif ok:
            verb, person, ids = item
            if _first_told(person, ids):
                os_shadow.record_door(AREA, verb, person, **ids)


def _made(out: Any) -> bool:
    """Did the call make its change? The doored methods answer: a row (``ingest`` / ``review``) or None; a bool
    (``supersede_by``, ``flag_challenged``); a COUNT of rows changed (``delete_user``: rows removed; ``set_curated_standing``:
    rows restamped); a forget's count (``erase_rows``: ``{"rows_removed": n}``). None / False / a count of 0: no - a whole-member
    erase that removed no row, an empty request, or ids none of which are the member's, is a forget that did not happen and is
    not told (a ``0`` is an int, and ``0 is False`` is not true: it is read as the count it is)."""
    if out is None or out is False:
        return False
    if isinstance(out, bool):
        return out
    if isinstance(out, int):
        return out > 0
    if isinstance(out, dict) and "rows_removed" in out:
        try:
            return int(out.get("rows_removed") or 0) > 0
        except (TypeError, ValueError):
            return False
    return True


def reporting(method):
    """Around a mutating ``MemoryService`` method: what its body asked is reported ``done`` or ``failed`` when it returns
    (None / False / a count of 0 / an exception / a forget that removed no row = not made), and what it said it would tell is told only if it ended well. With the door off
    or an automatic caller the method runs exactly as it is."""
    @functools.wraps(method)
    async def run(self, *args, **kw):
        if not on(kw.get("acting")):
            return await method(self, *args, **kw)
        call: list = []
        token = _CALL.set(call)
        try:
            try:
                out = await method(self, *args, **kw)
            except BaseException:
                _close(call, False)
                raise
            _close(call, _made(out))
            return out
        finally:
            _CALL.reset(token)

    return run
