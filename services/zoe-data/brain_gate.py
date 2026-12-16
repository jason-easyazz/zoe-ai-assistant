"""Voice first on the brain's ONE model slot: a two-class gate in front of it (``ZOE_BRAIN_GATE``, default OFF).

Why. The 4B brain has one llama-server slot. ``brain_slot_guard`` already keeps the post-turn memory passes that go through
``run_background`` away from a hot conversation, but every OTHER zoe-data caller posts straight to the slot: the nightly
digest passes when they run by day, the proactive composer, the portrait, the card composer. Each one can sit in the slot
while a person is waiting, and each one displaces the warmed prefix the next voice turn needs
(``docs/knowledge/cold-wake-2026-11-02.md``: 10 of 12 cold ~5 s wakes followed helper prompts, "plus unguarded callers").

What it is. Every generation request zoe-data sends to the brain already passes ONE choke point, the ``httpx`` wrapper
``brain_scheduler`` installs. With the flag on, that wrapper hands the request to :func:`send_through`, which sorts it by its
caller label (:data:`CALLERS`) into one of two classes:

  FOREGROUND  a person's voice or chat turn. NEVER waits in this gate (the slot itself is the queue), and is counted for as
              long as it runs. A Flue turn is counted from ``brain_slot_guard.turn_started()`` to ``turn_finished()``, which
              bracket the whole streamed turn, tool rounds included; a core-lane turn by :func:`foreground`.
  BACKGROUND  everything else. One at a time, in arrival order, and it does not START while
                * another background call holds the gate, or
                * a foreground turn is in flight or waiting, or a wake word was heard under ``WAKE_GRACE_S`` ago (the
                  ``/api/voice/wake`` handler calls :func:`note_wake`: a person is about to speak), or
                * the conversation is still hot (``brain_slot_guard``'s quiet window; only for callers the guard does not
                  already hold back, and only for ``max_defer_s``).
              A ``skip`` caller (the card composer: its chat stream is waiting on it) is refused instead of queued
              (:class:`BrainGateBusy`, an ``httpx.HTTPError``, which every caller already treats as "no result").

Rules that follow from that:
  * a waiting foreground request is always served before a waiting background one, because the background one has not
    been sent to the slot yet;
  * a running background call is never interrupted by this gate (the existing ``run_background`` preemption is unchanged);
    the damage is bounded by not starting one near an expected turn, and every overlap is logged (below);
  * a background caller's own ``httpx`` timeout starts when it is GRANTED: the wait happens before the request is handed to
    the transport. (A caller-side ``asyncio.wait_for`` around the call would still count the wait; no background caller has
    one today.)
  * nothing waits forever: a background call starts anyway ``2 * max_defer_s`` after it arrived (a leaked turn counter must
    not park it), one per such window, and a holder older than ``HOLD_CEILING_S`` is treated as leaked.
  * an UNCLASSIFIED label is never foreground and never queued: it passes through exactly as today and is logged once
    (``BRAIN_GATE_UNCLASSIFIED``); ``tests/test_brain_gate.py`` fails until every call site in the service is classified.

Log lines (closed codes, labels only, no content):
  ``BRAIN_GATE_FG_WAIT code=<behind_background|background_cancelled> fg=<label> behind=<label> waited_ms=<n> held_ms=<n> n=<n>``
      a foreground turn arrived while a background call held the slot: one line when that call lets go. ``fg`` is the first
      arrival (``flue_turn`` for the Flue bracket) and ``n`` how many foreground arrivals there were; ``waited_ms`` runs from
      the first arrival to the release (an upper bound on the wait: the turn's own preparation overlaps it); ``held_ms`` is
      how long the background call had the slot in all. ``background_cancelled`` = it was cancelled (the guard's preemption).
  ``BRAIN_GATE_BG label=<label> released=<after_background|after_foreground|after_wake|after_quiet|ceiling|skipped>
      blocked_by=<background|queue|foreground|wake|quiet> waited_ms=<n>``   a background call that did not start at once.

Flag off: :func:`enabled` is False, ``brain_scheduler`` never routes a request through here, :func:`foreground` is a no-op and
:func:`note_wake` only stores a timestamp nothing reads. Single process, single event loop by construction (zoe-data is one
uvicorn worker), like ``brain_slot_guard``.

Where each background job SHOULD run instead is not decided here; the list is in
``docs/knowledge/brain-gate-2026-11-28.md``.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterator, Optional

import httpx

import brain_slot_guard
from typed_env import flag

logger = logging.getLogger(__name__)

ENV = "ZOE_BRAIN_GATE"
FOREGROUND, BACKGROUND = "foreground", "background"
WAIT, SKIP = "wait", "skip"
WAKE_GRACE_S = 10.0      # after a wake word: the command is being spoken and transcribed; its turn starts inside this
HOLD_CEILING_S = 300.0   # a hold older than this is a leak (no brain call is allowed that long), not a call
_POLL_S = 0.25


@dataclass(frozen=True)
class Caller:
    cls: str
    why: str
    policy: str = WAIT      # BACKGROUND only: WAIT queues, SKIP is refused when it cannot start at once
    guarded: bool = False   # BACKGROUND only: reaches the slot through brain_slot_guard.run_background (quiet window already applied)


@dataclass(eq=False)
class _Waiter:
    since: float
    caller: Caller


def _fg(why: str) -> Caller:
    return Caller(FOREGROUND, why)


def _bg(why: str, *, policy: str = WAIT, guarded: bool = False) -> Caller:
    return Caller(BACKGROUND, why, policy, guarded)


# Every label a brain generation request can carry (the label is brain_scheduler's: a ``declare()`` context, else the calling
# ``module.function``). A label that starts with ``turn:`` is declared at its call site as part of a person's turn.
CALLERS: dict[str, Caller] = {
    "brain_prefix_keeper._spill": _bg("the member roster's one-token spill between prefix warms (ZOE_PREFIX_PREWARM_MEMBERS); "
                                      "refused rather than queued", policy=SKIP),
    # -- foreground: a person is waiting on this ------------------------------------------------------------------
    "zoe_agent._context_enhance": _fg("legacy agent loop: context for the turn in flight"),
    "zoe_agent._llm_call": _fg("legacy agent loop: the turn's own model round"),
    "zoe_agent.run_zoe_agent_streaming": _fg("legacy agent loop: the turn's streamed answer"),
    "plan_loop_planner.brain_planner": _fg("the plan loop's one planner call for a multi-part ask in flight (declares turn:plan_loop); flag-dark, not wired"),
    "nlu_extractor._call_with_tool": _fg("slot extraction for the command just spoken"),
    "intent_classifier_llm.classify_intent_with_context": _fg("intent classification of the chat message in flight"),
    # -- background, already behind brain_slot_guard.run_background -----------------------------------------------
    "person_extractor_llm": _bg("post-turn people extractor", guarded=True),
    "turn_digest": _bg("post-turn digest of the turn just spoken", guarded=True),
    "latent_intent_detector": _bg("post-turn latent-intent pass", guarded=True),
    "structural_reader": _bg("post-turn structural read (shadow measurement)", guarded=True),
    "structural_verifier": _bg("post-turn verifier of that read (shadow measurement)", guarded=True),
    "quote_retire_judge": _bg("post-turn retirement judge", guarded=True),
    "conversation_notes": _bg("conversation-note pass (nightly, or the owner-run backfill)", guarded=True),
    # -- background, straight to the slot today -------------------------------------------------------------------
    "memory_digest._facts_call": _bg("digest fact extraction over a transcript"),
    "memory_digest._emotional_call": _bg("digest emotional-moment extraction"),
    "memory_digest._is_contradiction": _bg("digest contradiction judge"),
    "memory_digest._extract_concept_tags": _bg("digest concept tagging"),
    "memory_digest._synthesis_pass": _bg("digest synthesis pass"),
    "memory_digest._extract_open_loops": _bg("digest open-loop extraction"),
    "user_portrait._call_llm_for_portrait": _bg("portrait synthesis (up to 90 s); a spoken refresh declares turn:portrait_refresh"),
    "contact_backfill._llm_extract_people": _bg("contact backfill a person started from a screen, not a turn"),
    "proactive.composer.compose_message": _bg("proactive message wording; an in-turn compose declares turn:compose_message"),
    "ui_compose.compose_card": _bg("card composed after the chat answer has streamed; its stream budget is 6 s", policy=SKIP),
    "night_mind._complete": _bg("night mind (the night model on the brain port)"),
    "omi_day_review._complete": _bg("pendant day review (night)"),
    "omi_repass_clean.call": _bg("pendant transcript clean-read (night)"),
}

# Call sites whose runtime label is not their ``module.function``: the label a wrapper declares for them.
SITES: dict[str, str] = {
    "person_extractor_llm._llm": "person_extractor_llm",
    "memory_digest._llm": "turn_digest",
    "latent_intent_detector._llm": "latent_intent_detector",
    "structural_reader._llm": "structural_reader",
    "structural_verifier._llm": "structural_verifier",
    "memory_retire._llm": "quote_retire_judge",
    "conversation_notes._llm_call": "conversation_notes",
}

# Brain users that never pass the httpx choke point (they reach the model through the Flue sidecar or the Pi worker).
# Listed so the caller table is complete; each is bracketed where it runs.
BRACKETED: dict[str, Caller] = {
    "flue_turn": _fg("a person's turn on the Flue lane: brain_slot_guard.turn_started()/turn_finished() around the whole stream"),
    "wake_prewarm": _fg("the wake's prefix warm, the head of the turn being spoken (same bracket, keeper=False)"),
    "zoe_core_turn": _fg("a person's turn on the core (Pi worker) lane: brain_gate.foreground() around the generation"),
    "prefix_keeper": _bg("idle-time prefix re-warm; it declines by itself while must_wait() is true", policy=SKIP),
}

STATS: "collections.Counter[str]" = collections.Counter()


class BrainGateBusy(httpx.HTTPError):
    """A ``skip`` background call could not start at once and was refused. An ``httpx.HTTPError``: 'no result' to its caller."""


_fg_holds: dict[object, tuple[str, float]] = {}   # foreground calls in flight here: token -> (label, since)
_queue: "collections.deque[_Waiter]" = collections.deque()   # background calls waiting, in arrival order
_holder: Optional[tuple] = None                   # the background call holding the gate: (label, granted_at, its _Waiter)
_arrivals: list[tuple[str, float]] = []           # foreground arrivals while _holder was set: (label, at)
_wake_at = 0.0
_ceiling_at = 0.0                                 # the last time a background call started on the ceiling
_unclassified_seen: set = set()
_mutex = threading.Lock()                         # held for a few statements at a time, never across an await


def _clock() -> float:
    return brain_slot_guard._clock()


def enabled() -> bool:
    return bool(flag(ENV))


def reset() -> None:
    """Test hook."""
    global _holder, _wake_at, _ceiling_at
    _fg_holds.clear()
    _queue.clear()
    _arrivals.clear()
    _unclassified_seen.clear()
    _fault_logged.clear()
    _holder = None
    _wake_at = 0.0
    _ceiling_at = 0.0
    STATS.clear()


def classify(label: str) -> Optional[Caller]:
    """The caller's class, or None for a label nobody classified (never foreground, never queued)."""
    if label.startswith("turn:"):
        return Caller(FOREGROUND, "declared at its call site as part of a person's turn")
    return CALLERS.get(label)


def note_wake() -> None:
    """The wake word was heard: a person is about to speak. Called by the ``/api/voice/wake`` handler."""
    global _wake_at
    _wake_at = _clock()


def in_wake_grace(now: Optional[float] = None) -> bool:
    return _wake_at > 0.0 and ((now if now is not None else _clock()) - _wake_at) < WAKE_GRACE_S


def foreground_in_flight(now: Optional[float] = None) -> bool:
    """A person's turn is running or waiting for the slot (either lane, or an in-turn call through the choke point)."""
    now = now if now is not None else _clock()
    for tok, (_label, since) in list(_fg_holds.items()):
        if now - since > HOLD_CEILING_S:
            _fg_holds.pop(tok, None)
            STATS["leaked_foreground"] += 1
    return bool(_fg_holds) or brain_slot_guard.household_turns() > 0


def _current_holder(now: float) -> Optional[tuple]:
    global _holder
    if _holder is not None and now - _holder[1] > HOLD_CEILING_S:
        logger.warning("BRAIN_GATE leaked background hold label=%s dropped after %ds", _holder[0], int(HOLD_CEILING_S))
        STATS["leaked_background"] += 1
        _holder = None
        _arrivals.clear()
    return _holder


def must_wait(now: Optional[float] = None) -> bool:
    """True while a background brain user that is not queued here (the prefix keeper) should not start. False when off."""
    if not enabled():
        return False
    now = now if now is not None else _clock()
    return _current_holder(now) is not None or bool(_queue) or foreground_in_flight(now) or in_wake_grace(now)


# -- foreground ------------------------------------------------------------------------------------------------------

_fault_logged: set = set()


def _note_fault(where: str) -> None:
    """A fault inside the gate's own bookkeeping: counted every time, logged once per place. No labels, no content."""
    STATS["gate_fault"] += 1
    if where not in _fault_logged:
        _fault_logged.add(where)
        logger.warning("BRAIN_GATE_FAULT where=%s (the turn went through; the gate failed open)", where)


def _fg_enter(label: str) -> Optional[object]:
    """Note a person's turn in flight. FAILS OPEN: on any fault returns None and the turn simply goes unnoted."""
    try:
        now = _clock()
        if _current_holder(now) is not None:
            _arrivals.append((label, now))
        tok = object()
        _fg_holds[tok] = (label, now)
        STATS["foreground"] += 1
        return tok
    except Exception:  # noqa: BLE001 - a gate fault must never break a person's turn
        _note_fault("fg_enter")
        return None


def _fg_exit(tok: Optional[object]) -> None:
    if tok is None:
        return
    try:
        _fg_holds.pop(tok, None)
    except Exception:  # noqa: BLE001
        _note_fault("fg_exit")


@contextmanager
def foreground(label: str) -> Iterator[None]:
    """Hold this around a person's turn that does not pass the httpx choke point. Never waits. Off -> a no-op."""
    if not enabled():
        yield
        return
    tok = _fg_enter(label)
    try:
        yield
    finally:
        _fg_exit(tok)


def _on_household_turn() -> None:
    """``brain_slot_guard.turn_started()`` hook: a household turn began. Only notes the arrival for the log line."""
    try:
        if enabled() and _current_holder(_clock()) is not None:
            _arrivals.append(("flue_turn", _clock()))
    except Exception:  # noqa: BLE001 - a logging aid must never break a turn
        pass


if _on_household_turn not in brain_slot_guard.TURN_HOOKS:
    brain_slot_guard.TURN_HOOKS.append(_on_household_turn)


# -- background ------------------------------------------------------------------------------------------------------

def _ceiling_s() -> float:
    return 2 * brain_slot_guard.max_defer_s()


def _own_block(now: float, since: float, caller: Caller) -> Optional[str]:
    """Why a background call that arrived at ``since`` may not start now for reasons of its own, or None."""
    if now - max(since, _ceiling_at) < _ceiling_s():
        if foreground_in_flight(now):
            return "foreground"
        if in_wake_grace(now):
            return "wake"
    if (caller.policy == WAIT and not caller.guarded and brain_slot_guard.enabled()
            and brain_slot_guard.helpers_wait(now) and now - since < brain_slot_guard.max_defer_s()):
        return "quiet"
    return None


def _blocked(me: "_Waiter", now: float) -> Optional[str]:
    """Why this background call may not start now, or None. Arrival order holds among the calls that are free to start:
    one that is still holding off for its own quiet window does not hold back a later one that is not."""
    if _current_holder(now) is not None:
        return "background"
    own = _own_block(now, me.since, me.caller)
    if own is not None:
        return own
    for other in _queue:
        if other is me:
            break
        if _own_block(now, other.since, other.caller) is None:
            return "queue"
    return None


async def _bg_acquire(label: str, caller: Caller) -> "_Waiter":
    global _holder, _ceiling_at
    me = _Waiter(_clock(), caller)
    first = None
    with _mutex:
        _queue.append(me)
    try:
        while True:
            with _mutex:   # check and grant are one step, also for a caller on another thread's event loop
                now = _clock()
                why = _blocked(me, now)
                if why is None:
                    released = "immediate"
                    if first is not None:
                        released = "after_background" if first == "queue" else "after_" + first
                        if foreground_in_flight(now) or in_wake_grace(now):
                            released = "ceiling"   # started although a person's turn is (or looks) in flight
                            _ceiling_at = now
                    _holder = (label, now, me)
                    break
            first = first or why
            if caller.policy == SKIP:
                STATS["skipped"] += 1
                logger.info("BRAIN_GATE_BG label=%s released=skipped blocked_by=%s waited_ms=0", label, why)
                raise BrainGateBusy("brain gate: %s not started (%s)" % (label, why))
            await asyncio.sleep(_POLL_S)
        STATS[released] += 1
        if first is not None:
            STATS["deferred"] += 1
            logger.info("BRAIN_GATE_BG label=%s released=%s blocked_by=%s waited_ms=%d", label, released, first,
                        int((now - me.since) * 1000))
        return me
    finally:
        with _mutex:
            try:
                _queue.remove(me)
            except ValueError:
                pass


def _bg_release(me: "_Waiter", label: str, *, cancelled: bool) -> None:
    global _holder
    with _mutex:
        held = _holder
        if held is None or held[2] is not me:
            return   # this hold was dropped as leaked meanwhile; whoever holds the gate now keeps it
        _holder = None
        arrivals, now = list(_arrivals), _clock()
        _arrivals.clear()
    if arrivals:   # ONE line per background hold that a person waited behind: the first arrival, and how many there were
        fg_label, at = arrivals[0]
        STATS["foreground_waited"] += 1
        logger.info("BRAIN_GATE_FG_WAIT code=%s fg=%s behind=%s waited_ms=%d held_ms=%d n=%d",
                    "background_cancelled" if cancelled else "behind_background", fg_label, label,
                    int((now - at) * 1000), int((now - held[1]) * 1000), len(arrivals))


def _on_close(resp, done: "Callable[[], None]") -> None:
    """A streamed response holds the slot until its body is closed, not until its headers arrive."""
    try:
        orig = resp.aclose
    except Exception:  # noqa: BLE001 - cannot hook the close: release now rather than hold the slot or break the response
        _note_fault("on_close")
        done()
        return
    fired = False

    async def aclose():
        nonlocal fired
        try:
            await orig()
        finally:
            if not fired:
                fired = True
                try:
                    done()
                except Exception:  # noqa: BLE001 - never break the response's close
                    _note_fault("on_close_done")

    try:
        resp.aclose = aclose
    except Exception:  # noqa: BLE001
        _note_fault("on_close")
        if not fired:
            fired = True
            done()


async def send_through(label: str, call: "Callable[[], Awaitable]", *, stream: bool = False):
    """Send ONE brain generation request through the gate. ``call`` starts the real request; it is invoked exactly once.

    Called by ``brain_scheduler``'s httpx wrapper only when :func:`enabled`. A fault in the gate itself fails OPEN: the
    request goes out as it would have without the gate.
    """
    try:
        caller = classify(label)
    except Exception:  # noqa: BLE001
        caller = None
    if caller is None:
        if label not in _unclassified_seen:
            _unclassified_seen.add(label)
            logger.warning("BRAIN_GATE_UNCLASSIFIED label=%s (passed through ungated; classify it in brain_gate.CALLERS)", label)
        STATS["unclassified"] += 1
        return await call()
    if caller.cls == FOREGROUND:
        tok = _fg_enter(label)
        try:
            resp = await call()
        except BaseException:
            _fg_exit(tok)
            raise
        if stream:
            _on_close(resp, lambda: _fg_exit(tok))
        else:
            _fg_exit(tok)
        return resp
    try:
        me = await _bg_acquire(label, caller)
    except (BrainGateBusy, asyncio.CancelledError):
        raise
    except Exception:  # noqa: BLE001 - fail OPEN
        logger.debug("brain_gate: acquire failed; request passed through", exc_info=True)
        return await call()
    try:
        resp = await call()
    except BaseException as exc:
        _bg_release(me, label, cancelled=isinstance(exc, asyncio.CancelledError))
        raise
    if stream:
        _on_close(resp, lambda: _bg_release(me, label, cancelled=False))
    else:
        _bg_release(me, label, cancelled=False)
    return resp
