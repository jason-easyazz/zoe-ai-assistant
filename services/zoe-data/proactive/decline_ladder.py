"""The escalating decline ladder - ``ZOE_DECLINE_LADDER`` = off | on, default OFF (read per call).

Before this, a "not now" only multiplied that one item's re-score by 0.5 (``outcome_edges.outcome_factor``) and, with
``ZOE_DELIVERY_LEDGER=on``, held its whole CLASS for a week (``lines.class_hold``). Nothing remembered that the SAME matter had
been turned down before, so it came back on the same terms every time its candidate row was re-made. This is that memory
(the "pulse" decline cooldown other assistants keep: 1 day, then 7, then 30).

THE KEY is ``(member, candidate class, subject)`` = ``(user_id, kind, source_ref)``: the selector's opaque item id (``open_loops:12``,
``events:<id>``, ``memory:<id>``), never text. A cosmetic change to the source (the loop reworded, the event retitled, its time
moved) keeps the id, so the matter stays declined; only a NEW matter (a new id) starts clean.

THE LADDER is DERIVED from the outcome edges Zoe already writes (``proactive_outcome_edges``, migration 0069) - no new table, no
new column, no migration:
  * a DECLINE is a ``dismissed`` edge (a "not now" tap, ``lines.record_tap`` -> ``outcome_edges.on_tap``), at its ``outcome_at``.
    One tap that covered both the raise and the pull of the item is ONE decline (counted by distinct time, like
    ``lines.class_hold``).
  * an ACCEPT resets the count: a "that was welcome" tap, the open loop resolved after the raise (``loop_resolved``), the
    member's next turn taking the item up (``ledger_sweep`` acted, for a question - an event's ledger "accept" only means Zoe
    voiced it, so it is not the person accepting), or an explicit "tell me about that again" (``reset``: a ``reset`` edge).
  * SILENCE IS NEVER FEEDBACK: an unanswered delivery (``ignored`` / ``unknown`` / undecided) neither declines nor accepts, and a
    pull's own ``acted`` (``pull_ask``: born acted when delivered) does not count as an accept either - nobody said anything.
    With the flag on, the first-presence re-score also stops penalising ``ignored`` (``outcome_edges._prior``).
  * the n-th decline since the last accept holds the key for ``RUNGS[min(n, 3) - 1]`` from that decline: 1 day, 7 days, 30 days.

WHILE A KEY IS HELD the selector never raises it (``selector._prepare``, held line reason ``declined``) and it is not in the pending
queue (``pull.pending_items``: the orb count and a general "what's up?" - like a mute, a general ask is not asking for the
declined matter). An unreadable ladder is UNKNOWN, never all-clear: the raise is held for that turn, and the pending read fails
(the pull then hands the turn on).

"Not useful" is not a separate signal anywhere in the code (the taps are welcome / neutral / not_now), so it is not invented here;
"that was fine" (neutral) decides nothing. Requires ``ZOE_OUTCOME_EDGES=on`` (the edges are the evidence); with it off this is a
no-op. Off: every entry point returns before any DB access. Forget: the evidence is the member's edges, which
``outcome_edges.erase_user`` deletes, so the ladder goes with them. Logs carry counts only.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from typed_env import env_str

logger = logging.getLogger(__name__)

ENV = "ZOE_DECLINE_LADDER"
RUNGS = (timedelta(days=1), timedelta(days=7), timedelta(days=30))
LOOKBACK = timedelta(days=120)     # a decline older than this (and its rung) has long run out
RESET = "reset"                    # the touch point of an explicit "tell me about that again"
RESET_SOURCE = "ask_again"
_ACCEPT_SOURCES = frozenset({"tap", "loop_resolved", RESET_SOURCE})


def mode() -> str:
    """``on`` | ``off`` (default). A typo is off. Read per call."""
    return "on" if env_str("ZOE_DECLINE_LADDER", "").lower() in {"1", "true", "yes", "on"} else "off"


def enabled() -> bool:
    """On AND the outcome edges (its evidence) are on."""
    if mode() != "on":
        return False
    from proactive import outcome_edges

    return outcome_edges.enabled()


def rung(declines: int) -> timedelta | None:
    """How long the n-th decline since the last accept holds the key (None for none)."""
    if declines <= 0:
        return None
    return RUNGS[min(declines, len(RUNGS)) - 1]


def _is_accept(kind: str, outcome: str, source: str) -> bool:
    if outcome != "acted":
        return False
    if source in _ACCEPT_SOURCES:
        return True
    return source == "ledger_sweep" and kind != "event"


def holds(rows: list[tuple], now: datetime) -> dict[tuple[str, str], datetime]:
    """Pure: ``{(kind, source_ref): held until}`` for the keys still held at ``now``. ``rows`` are
    ``(kind, item_id, outcome, outcome_source, outcome_at)`` edges; anything that is neither a decline nor an accept is ignored."""
    from proactive.outcome_edges import _utc

    events: dict[tuple[str, str], dict[datetime, str]] = {}
    for kind, ref, outcome, source, at in rows:
        when = _utc(at)
        if when is None:
            continue
        key = (str(kind or ""), str(ref))
        if outcome == "dismissed":
            ev = "decline"
        elif _is_accept(key[0], str(outcome or ""), str(source or "")):
            ev = "accept"
        else:
            continue          # silence, unknown, a pull's own "acted": not feedback
        slot = events.setdefault(key, {})
        if slot.get(when) != "accept":   # one moment is one event; an accept at the same moment wins (the tap was replaced)
            slot[when] = ev
    out: dict[tuple[str, str], datetime] = {}
    for key, evs in events.items():
        n, last = 0, None
        for when in sorted(evs):
            if evs[when] == "accept":
                n, last = 0, None
            else:
                n, last = n + 1, when
        span = rung(n)
        if span is not None and last is not None and last + span > now:
            out[key] = last + span
    return out


async def held_keys(db, uid: str, now: datetime) -> dict[tuple[str, str], datetime]:
    """The member's held keys. ``{}`` when off (no DB access). RAISES when the edges cannot be read - the caller decides what an
    unknown means (never all-clear)."""
    if not enabled() or not uid:
        return {}
    from proactive.outcome_edges import _iso

    async with db.execute(
        "SELECT kind, item_id, outcome, outcome_source, outcome_at FROM proactive_outcome_edges WHERE user_id = ? "
        "AND touch_point IN ('raise', 'pull', ?) AND outcome IN ('dismissed', 'acted') AND outcome_at >= ?",
        (uid, RESET, _iso(now - LOOKBACK))) as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    out = holds(rows, now)
    if out:
        logger.debug("DECLINE_LADDER user=%s held=%d", uid, len(out))
    return out


async def reset(db, *, user_id: str, kind: str, source_ref: str, now: datetime | None = None) -> bool:
    """The member explicitly asked for this matter again ("tell me about that again"): the ladder for the key starts over. No
    phrase handler calls this yet (none exists in the code); it is the seam. True when written. Never raises."""
    if not enabled() or not user_id or not source_ref:
        return False
    import uuid

    from proactive.outcome_edges import _day, _iso

    now = now or datetime.now(timezone.utc)
    try:
        await db.execute(
            """INSERT INTO proactive_outcome_edges (id, user_id, item_id, kind, local_day, touch_point,
                   outcome, outcome_at, outcome_source, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'acted', ?, ?, ?)
               ON CONFLICT (user_id, item_id, local_day, touch_point) DO UPDATE SET outcome_at = excluded.outcome_at""",
            (uuid.uuid4().hex, user_id, source_ref, kind or "", _day(now), RESET, _iso(now), RESET_SOURCE, _iso(now)))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("decline-ladder: reset failed user=%s: %r", user_id, exc)
        return False
