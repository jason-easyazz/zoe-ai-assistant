"""Single source of truth for which brain answers a turn.

The Flue sidecar by default (``ZOE_BRAIN_BACKEND`` unset == ``flue``); zoe-core (Pi on local
Gemma) when ``ZOE_BRAIN_BACKEND=core``; the legacy ``zoe_agent`` brain only when
``ZOE_USE_CORE_BRAIN`` is explicitly off (the validation-window fallback). Every
entry point — text chat AND all the voice paths — routes through here so the
cutover flag controls them consistently. ``routers/chat.py`` imports these under
its historical private names (``_use_flue_brain`` / ``_brain_streaming`` /
``_brain_oneshot``), so its call sites and the routing tests that patch those
names on the chat module keep working unchanged.

Lane seam: ``ZOE_BRAIN_BACKEND`` defaults to ``'flue'`` (the live brain since
the 2026-08-09 cutover), so the Flue brain sidecar (``zoe_flue_client``) answers
with the env unset. ``'core'`` (or any other value) selects zoe-core instead;
that is the rollback, reversible by env toggle (no migration).

Lane selection vs. failover
---------------------------
``flue > core > legacy`` is **configured lane selection**, evaluated once per
turn from the env — it is NOT, by itself, runtime failover. With
``ZOE_BRAIN_BACKEND=flue`` and a down sidecar, EVERY turn is answered by the
flue client's canned sentinel even though the core lane is healthy (#1613).

``ZOE_BRAIN_FAILOVER`` (default **OFF**) adds bounded runtime failover on top,
and only on top of the strongest possible evidence that a retry is safe:

* **Trigger — transport only.** ``zoe_flue_client.FlueTransportError``, raised
  exclusively for a pre-admission connect failure (refused / connect timeout /
  connect-time reset — the fast-fail ~100 ms class) with no text yielded and no
  2xx admission. That proves the sidecar never executed the turn. Model errors,
  HTTP status errors, slow generations and read timeouts do NOT trigger it —
  the sidecar is running that turn, and re-dispatching would double-run its
  tools/writes (the #1137 duplicate-write class).
* **Never after the first token.** A turn that already streamed output is never
  re-dispatched under any condition — the voice replay invariant: the panel
  would speak the reply twice. A failure after the first delta ends the turn and
  is surfaced in the log; it is never retried.
* **Exactly once.** One retry, on the next configured lane (core, or legacy when
  ``ZOE_USE_CORE_BRAIN`` is off). No loop, no second lane hop.
* **Short-TTL circuit breaker.** After a transport failure the flue lane is
  skipped outright for ``ZOE_BRAIN_FAILOVER_COOLDOWN_S`` (default 45 s), so
  subsequent turns don't pay the failed-connect tax; the first turn after the
  TTL lapses is the probe that re-checks flue (and re-opens the breaker if it is
  still down, or closes it on success). In-process and per-worker by design —
  a restart clears it, which is the correct fail-toward-probing default.
  **Concurrency-safe:** turns overlap, so the breaker is a (deadline,
  generation) pair mutated only by compare-and-set against the generation the
  turn observed, and the half-open probe is claimed by exactly one turn. A
  stale outcome can neither erase a newer open nor re-arm a breaker a newer
  probe just closed. **The state must match the EVIDENCE, not the exit path:**
  the probe re-arms the deadline as it claims the lapse, so a probe that yields
  a delta and then loses its consumer skips the close after the loop and leaves
  a demonstrably reachable sidecar in the penalty box for another cooldown. The
  streaming cleanup therefore closes it when the turn YIELDED — and only then.
  A consumer that cancels before the first delta proved nothing, and a one-shot
  yields nothing incrementally, so neither ever closes from cleanup. This only
  ever affects WHETHER flue is attempted — the replay, exactly-one-retry and
  flag-off invariants above are independent of it, so the cost of getting it
  wrong was an extra failed connect, not a double-spoken turn.

Every turn emits ONE greppable ``BRAIN_LANE`` line naming the lane attempted and
the lane that served it, so an operator can assert which brain answered
(``grep BRAIN_LANE ~/.zoe-logs/*`` — zoe-data logs to ``~/.zoe-logs/``, not
journald). That line is emitted in BOTH flag states: it is observability, not
dispatch. With the flag off, the lane SELECTION is byte-identical to today.

Two properties make that line trustworthy rather than merely present:

* **Exactly one, on every path a turn can leave by — one-shots included.** The
  streaming wrapper is an async generator, so a consumer that disconnects after
  the first delta throws ``GeneratorExit`` at the yield and skips everything
  after it; a one-shot is routinely CANCELLED (the LiveKit lane awaits it under
  ``asyncio.wait_for``, chat disconnect cleanup cancels its task), which exits
  the await the same way. Both shapes therefore emit through a once-only
  ``_LaneRecord`` wrapped in ``try/finally``: an interrupted turn logs
  ``outcome=interrupted`` from cleanup instead of logging nothing at all.
* **The outcome is the client's verdict, not "the generator finished".**
  ``zoe_flue_client`` renders an HTTP error, a read timeout, an empty 200, a
  rejected wire-2 body and a post-admission stream death alike as its canned
  sentinel and ends the stream normally, so an inferred label called every one
  of them ``ok``. The client reports its terminal verdict through an opt-in
  outcome sink and the line carries it (``ok`` / ``fallback`` / ``error``).
  Labels only — the retry decision remains ``FlueTransportError`` alone. **This
  holds in BOTH flag states**: the default-off flue path takes the same sink
  (``_flue_streaming_labeled`` / ``_flue_oneshot_labeled``), because the live
  deployment is the one whose log has to be readable. Only its LABEL changed —
  it still makes one client call, never passes ``raise_transport_errors``, never
  hops lanes and never touches breaker state in either direction.

The lanes with no outcome-reporting client (core, legacy) keep the pre-existing
``outcome=dispatched`` label, deliberately: there is no verdict to read, and
wrapping them would move ``_drop_flue_only_kwargs``'s fail-closed raise from
call time to first-iteration time.

Imports are lazy inside each function to avoid import-time cycles
(main.py → routers.chat → ... ).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
import traffic_class
from types import SimpleNamespace
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)

# Indirected so tests can drive the circuit breaker with a fake clock instead of
# sleeping. Monotonic: wall-clock jumps must not extend or cancel a cooldown.
_monotonic = time.monotonic

_DEFAULT_COOLDOWN_S = 45.0

# In-process breaker state.
#
# ``_flue_circuit_open_until`` is the monotonic deadline until which the flue
# lane is skipped (0.0 == closed). ``_flue_circuit_generation`` is a counter
# bumped on every state transition, and it is what makes the breaker correct
# under CONCURRENT turns: a turn may only act on the state it OBSERVED.
#
# Without it, two in-flight turns clobber each other. Turns A and B both enter
# with the breaker closed; B's connect fails and arms a fresh deadline; A's
# reply then lands and an unconditional close ERASES B's newer open, so the
# next turn pays another failed connect. That is real even single-threaded:
# both mutations run after their own ``await``, in either order. So every
# mutation is a compare-and-set against the observed generation — a stale
# outcome (from a turn that started before the current state) is dropped,
# because a newer turn has fresher evidence about whether flue is reachable.
#
# The lock is ``threading.Lock``, not ``asyncio.Lock``: the critical sections
# are a few statements with no ``await`` inside, so this never blocks the event
# loop, it has no loop affinity (an ``asyncio.Lock`` binds to the loop that
# created it, which breaks across the per-test loops and across any worker
# thread), and it stays correct if a turn is ever driven from a thread pool.
# Uncontended acquisition is nanoseconds — nothing measurable next to a turn.
_breaker_lock = threading.Lock()
_flue_circuit_open_until: float = 0.0
_flue_circuit_generation: int = 0


def use_core_brain() -> bool:
    """True when the brain is zoe-core (default); read lazily so a .env value
    bootstrapped after import is honored."""
    return (os.environ.get("ZOE_USE_CORE_BRAIN", "true") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def use_flue_brain() -> bool:
    """True when ``ZOE_BRAIN_BACKEND`` is ``'flue'`` (the default, as live).

    Unset selects the Flue brain sidecar; ``'core'`` (or any other value) is
    the rollback to zoe-core / legacy. Read lazily so a .env value
    bootstrapped after import is honored.
    """
    return (os.environ.get("ZOE_BRAIN_BACKEND", "flue") or "").strip().lower() == "flue"


def failover_enabled() -> bool:
    """True when ``ZOE_BRAIN_FAILOVER`` opts into runtime lane failover.

    DEFAULT OFF (lab-prove-before-prod, `docs/VISION.md` principle 3): brain
    dispatch is a gated voice path, so the operator flips this only after the
    voice replay gate passes on real corpus. Read per call so `.env` + restart
    flips and rolls back with no code change.
    """
    return (os.environ.get("ZOE_BRAIN_FAILOVER", "0") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _cooldown_s() -> float:
    """Circuit-breaker TTL. Default 45 s — long enough that a dead sidecar costs
    one failed connect per cooldown rather than one per turn, short enough that a
    restarted sidecar is picked up within a normal conversational pause."""
    # Literal default inline (not the constant) so the generated flag inventory
    # shows the real value; `_DEFAULT_COOLDOWN_S` pins it, and
    # test_flag_default_is_off_and_cooldown_default_is_documented asserts they agree.
    raw = os.environ.get("ZOE_BRAIN_FAILOVER_COOLDOWN_S", "45")
    if not str(raw or "").strip():
        return _DEFAULT_COOLDOWN_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "ZOE_BRAIN_FAILOVER_COOLDOWN_S=%r is not a number — using %ss",
            raw,
            _DEFAULT_COOLDOWN_S,
        )
        return _DEFAULT_COOLDOWN_S
    return value if value > 0 else 0.0


def _circuit_open() -> bool:
    """True while the flue lane is being skipped — a read-only probe of the
    state (tests + diagnostics). Turns use ``_observe_circuit`` instead, which
    also claims the half-open probe."""
    with _breaker_lock:
        return _flue_circuit_open_until > _monotonic()


def _observe_circuit() -> tuple[bool, int]:
    """Take this turn's view of the breaker: ``(skip_flue, generation)``.

    The generation is the token the turn hands back to ``_open_circuit`` /
    ``_close_circuit``; a mutation is applied only while it is still current.

    This is also where the half-open probe is CLAIMED. When the deadline has
    lapsed, the first turn to see it re-arms the deadline (bumping the
    generation) and is the only turn that dials flue; other turns crossing the
    same lapse see an armed breaker and take the fallback lane rather than
    piling a second failed connect onto a sidecar that is probably still down.
    The probe's own outcome supersedes: success closes the breaker for
    everyone, another transport failure re-arms it.
    """
    global _flue_circuit_open_until, _flue_circuit_generation, _probe_claim
    with _breaker_lock:
        now = _monotonic()
        deadline = _flue_circuit_open_until
        if deadline > now:
            return True, _flue_circuit_generation
        if deadline:
            # Lapsed: claim the single half-open probe.
            ttl = _cooldown_s()
            _probe_claim = (_flue_circuit_generation + 1, deadline, _flue_circuit_generation)
            _flue_circuit_generation += 1
            _flue_circuit_open_until = (now + ttl) if ttl > 0 else 0.0
        return False, _flue_circuit_generation


#: the half-open probe claim this process last made: ``(claimed_generation, lapsed_deadline, generation_before)``
_probe_claim: Optional[tuple] = None


def _release_probe(observed: Optional[tuple]) -> None:
    """Undo a half-open probe claim that will never dial Flue (the child floor answered the turn): the breaker goes back to exactly
    the state before the claim - same lapsed deadline, same generation - so the next real turn is the probe. Neither a success nor
    a failure is recorded. A no-op unless ``observed`` is the claim and nothing has moved the breaker since."""
    global _flue_circuit_open_until, _flue_circuit_generation, _probe_claim
    if not observed or observed[0]:
        return
    with _breaker_lock:
        claim = _probe_claim
        if claim and claim[0] == observed[1] == _flue_circuit_generation:
            _flue_circuit_open_until, _flue_circuit_generation, _probe_claim = claim[1], claim[2], None


def _open_circuit(observed_generation: int) -> None:
    """Arm the breaker for a fresh TTL — only if nothing changed underneath.

    A stale failure (a turn that started before the current state was written)
    is dropped: whatever produced the current generation looked at flue more
    recently than this turn did.
    """
    global _flue_circuit_open_until, _flue_circuit_generation
    with _breaker_lock:
        if _flue_circuit_generation != observed_generation:
            return
        ttl = _cooldown_s()
        _flue_circuit_generation += 1
        _flue_circuit_open_until = (_monotonic() + ttl) if ttl > 0 else 0.0


def _close_circuit(observed_generation: int) -> None:
    """Clear ONLY the state this turn observed (compare-and-set).

    The load-bearing half of the fix: an unconditional close lets a turn that
    started earlier erase an open armed by a turn that failed later.
    """
    global _flue_circuit_open_until, _flue_circuit_generation
    with _breaker_lock:
        if _flue_circuit_generation != observed_generation:
            return
        if _flue_circuit_open_until:
            _flue_circuit_generation += 1
            _flue_circuit_open_until = 0.0


def reset_failover_state() -> None:
    """Clear the breaker (tests + an operator-facing reset seam).

    Bumps the generation, so any turn still in flight cannot re-apply its
    outcome on top of the reset.
    """
    global _flue_circuit_open_until, _flue_circuit_generation
    with _breaker_lock:
        _flue_circuit_generation += 1
        _flue_circuit_open_until = 0.0


def _log_lane(
    *,
    attempted: str,
    served: str,
    outcome: str,
    session_id: str = "",
    reason: str = "",
) -> None:
    """ONE greppable line per turn: which lane was tried, which one answered.

    Ids only — never the message text. Deliberately unconditional (both flag
    states): "which brain answered that turn" is the question the #1613 runbook
    has to answer, and a log line that only exists when failover is enabled
    cannot answer it for the lane that is live today.
    """
    # P-2: a non-household turn's line ends ` traffic=<class>` (logging_setup.TrafficClassFormatter); household
    # lines are unchanged, so every parser of BRAIN_LANE keeps working
    traffic = traffic_class.current()
    traffic_class.note_brain_turn(traffic)
    logger.info(
        "BRAIN_LANE lane_attempted=%s lane_served=%s outcome=%s reason=%s session=%s",
        attempted,
        served,
        outcome,
        reason or "-",
        (session_id or "-")[:64],
    )
    try:
        from voice_metrics import brain_turn_count

        brain_turn_count.labels(traffic_class=traffic, lane=str(served or "-")[:24]).inc()
    except Exception:  # noqa: BLE001
        pass
    try:  # the struggle detector: a brain lane served this session's turn (an O(1) deque append; never raises)
        import struggle_detector

        struggle_detector.note_brain(session_id, served, outcome)
    except Exception:  # noqa: BLE001
        pass


class _LaneRecord:
    """The ONE ``BRAIN_LANE`` line a turn owes, emitted at most once.

    Every flue turn — streaming or one-shot, failover enabled or not — has
    several ways to leave: a normal return, a lane hop, a mid-stream death, a
    consumer that closes the generator, a caller that cancels the task. Each
    branch reports what actually happened, and a ``try/finally`` cleanup pays
    the record if none of them got the chance to. This once-only guard is what
    makes "exactly one line per turn" true rather than aspirational: without it
    the cleanup emitter would double-log every turn that already reported, and a
    countable signal becomes an uncountable one.
    """

    __slots__ = ("_session_id", "logged")

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self.logged = False

    def emit(self, **fields: Any) -> None:
        # The flag is set BEFORE the log call, deliberately. If ``_log_lane``
        # ever raised, the alternative ordering would leave the obligation
        # unpaid and send the ``finally`` cleanup straight back into the same
        # broken handler — turning one failed log into two, inside an unwind
        # that may already be carrying an exception. Marking it paid first keeps
        # the failure at one attempt and lets the original exception propagate
        # unmasked. In practice this cannot fire: `logging` routes handler
        # failures through ``Handler.handleError`` rather than raising.
        if self.logged:
            return
        self.logged = True
        _log_lane(session_id=self._session_id, **fields)


def _interrupted_reason(default: str) -> str:
    """Why a turn left without reaching its own terminal bookkeeping.

    Read from the exception currently being handled rather than assumed. The
    ordinary cases are a cancelled task (the LiveKit lane's ``asyncio.wait_for``
    timeout, or chat disconnect cleanup cancelling its one-shot) and a closed
    generator (a consumer that walked away mid-stream) — but an unexpected error
    unwinds the SAME ``finally``, and labelling that "the caller cancelled"
    would point an operator at the wrong end of the turn.
    """
    exc = sys.exc_info()[1]
    if isinstance(exc, asyncio.CancelledError):
        return "caller_cancelled"
    if isinstance(exc, GeneratorExit):
        return "consumer_disconnected"
    if exc is not None:
        return f"unhandled:{type(exc).__name__}"[:160]
    return default


def _sidecar_answered(sink: dict[str, str]) -> bool:
    """False when the turn was answered by the SEAM without reaching the sidecar
    (``zoe_flue_client.FLUE_OUTCOME_SEAM_REPLY``: verify_on_challenge's honest
    "can't check right now"). Such a turn is no evidence the sidecar is healthy,
    so it must never close the breaker. A sink with no verdict (a test double,
    an older client) keeps today's behaviour."""
    return (sink or {}).get("outcome") != "seam_reply"


def _fallback_lane() -> str:
    """The configured lane BELOW flue — the one a failover retries on."""
    return "core" if use_core_brain() else "legacy"


def _flue_outcome(sink: dict[str, str], *, served_any: bool) -> dict[str, str]:
    """The BRAIN_LANE outcome for a flue turn that RETURNED (no transport error).

    Read from the client's outcome sink rather than inferred, because "the
    generator finished" is indistinguishable from success: ``zoe_flue_client``
    renders an HTTP error, a read timeout, an empty 200, a rejected wire-2 body
    and a post-admission stream death all as its canned sentinel and ends the
    stream normally. Logging those as ``outcome=ok`` reported success for
    precisely the failed brain turns an operator greps this line to diagnose.

    LABELS ONLY. Nothing here is consulted before a dispatch decision — whether
    to fail over is still decided solely by ``FlueTransportError``, so a wrong
    label can misinform an operator but can never re-run a turn.

    A sink with no verdict means a client that does not report (a test double, an
    older module): fall back to the pre-existing label rather than inventing a
    failure.
    """
    outcome = (sink.get("outcome") or "").strip()
    if not outcome:
        return {"outcome": "ok" if served_any else "unknown", "reason": ""}
    return {"outcome": outcome, "reason": (sink.get("reason") or "").strip()[:160]}


# Kwargs this module OWNS and never accepts from a caller.
_INTERNAL_KWARGS = ("raise_transport_errors", "outcome_sink")


def _sanitize_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Drop dispatch-internal kwargs a caller may have forwarded blindly.

    ``raise_transport_errors`` belongs to the failover wrapper: it passes the
    value explicitly, so a caller-supplied copy riding in ``**kwargs`` is a
    ``TypeError: got multiple values for keyword argument`` — a turn that dies
    before reaching any brain. Worse on the flag-OFF path, where it would be
    forwarded verbatim and let ``FlueTransportError`` escape into a route that
    has nothing to catch it. No caller passes it today; this makes that a
    contract instead of a coincidence.

    ``outcome_sink`` is the same shape of hazard for the same reason: the
    wrapper passes its own dict explicitly, and a caller-supplied one would both
    collide and let an unrelated caller read/forge this turn's operator label.
    """
    if not any(key in kwargs for key in _INTERNAL_KWARGS):
        return kwargs
    logger.warning(
        "brain dispatch: ignoring caller-supplied internal kwarg(s) %s",
        [k for k in _INTERNAL_KWARGS if k in kwargs],
    )
    return {k: v for k, v in kwargs.items() if k not in _INTERNAL_KWARGS}


def _drop_flue_only_kwargs(kwargs: dict) -> None:
    """Strip FLUE-ONLY controls before dispatching to another brain lane.

    ``replay_isolation`` is honoured by the flue sidecar's tool executor, which is
    what performs the writes (see zoe_flue_client._wrap_message_with_replay). The
    other lanes take keyword-only params with no ``**kwargs``, so forwarding it
    would raise TypeError and turn every replay turn into an ERROR verdict.

    Dropped — but LOUDLY. A caller that asked for write isolation and did not get
    it must not find that out from a dirty database.
    """
    # ``hearing_note`` (unclear_turn.py): the Flue seam appends one line for it; another lane simply answers without it.
    kwargs.pop("hearing_note", None)
    if kwargs.pop("replay_isolation", False):
        # FAIL CLOSED (review P1): a caller that asked for write isolation must
        # get a refused turn, never a committed write with a log line. The only
        # caller is the replay harness — an ERROR verdict on every turn is the
        # loud, correct signal that the gate ran against a non-flue lane.
        raise RuntimeError(
            "replay_isolation requested but this turn is not served by the flue "
            "lane — the sidecar write gate cannot engage, so the turn is refused "
            "rather than allowed to COMMIT brain-tool writes. Re-run the replay "
            "gate with the flue lane serving."
        )


# Caller-supplied LAZY lane context (#1725 follow-up). The Flue sidecar owns its
# own persona/memory/history and ignores ``history`` / ``db_memory_context`` /
# ``portrait`` (see ``zoe_flue_client.run_flue_brain_streaming``), yet building
# them costs ~500 ms per voice turn (measured live: ``memory_packet_ms=502``). A
# caller that knows the turn is headed for Flue passes an async zero-arg
# ``context_loader`` INSTEAD of those kwargs; it is resolved only when a lane
# that reads them is actually dispatched to — a configured core/legacy lane, a
# circuit-open skip, or a failover hop — and is never called on a Flue-served
# turn. Values the caller passed explicitly win over loaded ones.
_CONTEXT_LOADER_KWARG = "context_loader"
_LOADABLE_CONTEXT_KEYS = ("history", "db_memory_context", "portrait")


def _without_context_loader(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The kwargs for a FLUE call: the loader is never forwarded, never called."""
    if _CONTEXT_LOADER_KWARG not in kwargs:
        return kwargs
    return {k: v for k, v in kwargs.items() if k != _CONTEXT_LOADER_KWARG}


async def _resolve_context_loader(loader: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Await ``loader`` and merge its lane context into ``kwargs``.

    Best-effort, like the eager build it replaces: a loader that raises
    degrades the turn to NO context rather than failing it (the lane still
    answers). Cancellation is never swallowed. Only the known context keys are
    merged — a loader cannot smuggle dispatch-internal or flue-only kwargs.
    """
    try:
        loaded = await loader()
    except Exception as exc:
        logger.warning(
            "brain dispatch: lazy lane context failed to load (non-fatal, "
            "dispatching without it): %s",
            exc,
        )
        return kwargs
    merged = dict(kwargs)
    for key in _LOADABLE_CONTEXT_KEYS:
        if key in (loaded or {}):
            merged.setdefault(key, loaded[key])
    return merged


async def _streaming_with_loaded_context(
    loader: Any, message: str, session_id: str, user_id: str, kwargs: dict[str, Any]
) -> AsyncIterator[str]:
    kwargs = await _resolve_context_loader(loader, kwargs)
    async for delta in _fallback_streaming_unheld(message, session_id, user_id, **kwargs):
        yield delta


async def _held_for_speculation(factory: Any, gate: Any) -> AsyncIterator[str]:
    import voice_speculation as _vs

    await _vs.await_commit("brain:non-echoing-lane", gate)
    async for delta in factory():
        yield delta


def _fallback_streaming(message: str, session_id: str, user_id: str, **kwargs: Any) -> AsyncIterator[str]:
    """Non-Flue lanes. B1.1: these lanes cannot echo a speculative turn id back on
    their tool writes (only the Flue sidecar does), so a speculative voice turn
    that lands here — configured lane or runtime failover — waits for the verdict
    before the brain starts, and never runs on a cancel. No-op otherwise."""
    import voice_speculation as _vs

    gate = _vs.bound_gate()
    if gate is not None:
        return _held_for_speculation(
            lambda: _fallback_streaming_unheld(message, session_id, user_id, **kwargs), gate)
    return _fallback_streaming_unheld(message, session_id, user_id, **kwargs)


def _fallback_streaming_unheld(message: str, session_id: str, user_id: str, **kwargs: Any) -> AsyncIterator[str]:
    _drop_flue_only_kwargs(kwargs)
    loader = kwargs.pop(_CONTEXT_LOADER_KWARG, None)
    if loader is not None:
        # The context is built HERE — on the lane that reads it — and only
        # once the consumer starts iterating. The replay-isolation refusal
        # above still fires at call time.
        return _streaming_with_loaded_context(loader, message, session_id, user_id, kwargs)
    if use_core_brain():
        from zoe_core_client import run_zoe_core_streaming

        return run_zoe_core_streaming(message, session_id, user_id, **kwargs)
    from zoe_agent import run_zoe_agent_streaming

    return run_zoe_agent_streaming(message, session_id, user_id, **kwargs)


async def _fallback_oneshot(message: str, session_id: str, user_id: str, **kwargs: Any) -> str:
    import voice_speculation as _vs

    if _vs.bound_gate() is not None:  # see _fallback_streaming: no turn-id echo here
        await _vs.await_commit("brain:non-echoing-lane")
    _drop_flue_only_kwargs(kwargs)
    loader = kwargs.pop(_CONTEXT_LOADER_KWARG, None)
    if loader is not None:
        kwargs = await _resolve_context_loader(loader, kwargs)
    if use_core_brain():
        from zoe_core_client import run_zoe_core

        return await run_zoe_core(message, session_id, user_id, **kwargs)
    from zoe_agent import run_zoe_agent

    return await run_zoe_agent(message, session_id, user_id, **kwargs)


def _writes_snapshot(user_id: str) -> Optional[tuple]:
    """turn_writes marker before a flue attempt (None = unavailable: the failover then behaves as before)."""
    try:
        import turn_writes

        return turn_writes.snapshot(user_id)
    except Exception:  # noqa: BLE001
        return None


def _written_since(user_id: str, snap: Optional[tuple]) -> bool:
    """Did the attempt dispatch a write (turn_writes)? ``FlueTransportError`` already means the sidecar never admitted
    the turn, so this is the second, independent guard: whatever the transport says, a turn that wrote is not re-run."""
    if snap is None:
        return False
    try:
        import turn_writes

        return turn_writes.written_since(user_id, snap)
    except Exception:  # noqa: BLE001
        return False


def _unreachable_text() -> str:
    from zoe_flue_client import _FALLBACK_TEXT

    return _FALLBACK_TEXT


async def _flue_streaming_with_failover(
    message: str, session_id: str, user_id: str, _observed: Optional[tuple] = None, **kwargs: Any
) -> AsyncIterator[str]:
    """Flue streaming turn with ONE bounded retry on the lane below it. ``_observed``: the breaker view ``_route`` already took
    for this turn (it is never taken twice); None = take it here."""
    from zoe_flue_client import FlueTransportError, run_flue_brain_streaming

    other = _fallback_lane()
    kwargs = _sanitize_kwargs(kwargs)

    # EXACTLY ONE lane line per turn, however this generator unwinds. A streaming
    # consumer can vanish after any delta — a closed tab, a cancelled voice turn,
    # a route that stops iterating — which throws GeneratorExit at the `yield`
    # below and skips every statement after it. The success line used to live
    # there, so an interrupted turn produced NO BRAIN_LANE record at all, and
    # interrupted turns are ordinary runtime turns. BRAIN_LANE is the only
    # lane-attribution instrument the #1613 runbook has; a turn that leaves no
    # trace is an outage you cannot reconstruct.
    record = _LaneRecord(session_id)
    # Bound before the observe so cleanup can read it whatever raised first.
    outcome_sink: dict[str, str] = {}
    # ``served_any`` is set ONLY inside the flue loop below. Keep it that way:
    # it is not "this turn produced output", it is the EVIDENCE that flue itself
    # answered, and the cleanup block reads it as exactly that when deciding
    # whether the turn earned the right to close the breaker. A fallback-lane
    # delta must never set it.
    served_any = False
    # Bound before the observe so cleanup can never read an unset name.
    generation = 0

    try:
        skip_flue, generation = _observed if _observed is not None else _observe_circuit()
        if skip_flue:
            record.emit(
                attempted=other,
                served=other,
                outcome="dispatched",
                reason="flue_circuit_open",
            )
            async for delta in _fallback_streaming(message, session_id, user_id, **kwargs):
                yield delta
            return

        outcome_sink: dict[str, str] = {}
        writes_before = _writes_snapshot(user_id)
        try:
            async for delta in run_flue_brain_streaming(
                message,
                session_id,
                user_id,
                raise_transport_errors=True,
                outcome_sink=outcome_sink,
                **_without_context_loader(kwargs),
            ):
                served_any = True
                yield delta
        except FlueTransportError as exc:
            if served_any:
                # Defence in depth: the client contract already forbids raising
                # once text has gone out. If it ever did, the turn STILL must not
                # be replayed — the panel would speak twice. Surface, end, never
                # retry.
                record.emit(
                    attempted="flue",
                    served="flue",
                    outcome="mid_stream_error",
                    reason=f"transport_after_first_token:{exc}"[:160],
                )
                return
            _open_circuit(generation)
            if _written_since(user_id, writes_before):
                # A write was dispatched for this user during the attempt: never replay the turn on another lane (it
                # could do the write twice). Answer as the failover-OFF path does for an unreachable sidecar.
                record.emit(attempted="flue", served="-", outcome="no_failover", reason="write_dispatched")
                yield _unreachable_text()
                return
            record.emit(
                attempted="flue",
                served=other,
                outcome="failover",
                reason=f"flue_transport_error:{exc}"[:160],
            )
            async for delta in _fallback_streaming(message, session_id, user_id, **kwargs):
                yield delta
            return

        if _sidecar_answered(outcome_sink):
            _close_circuit(generation)
        record.emit(
            attempted="flue", served="flue", **_flue_outcome(outcome_sink, served_any=served_any)
        )
    finally:
        # Cleanup pays the record the turn owes if no branch above emitted one —
        # i.e. the consumer walked away mid-stream. Only ever a log call plus the
        # breaker bookkeeping that branch would have done: yielding during
        # GeneratorExit is illegal, and nothing here may alter THIS turn's dispatch.
        if not record.logged:
            if served_any:
                # The half-open probe PROVED the lane: flue admitted the turn and
                # yielded a delta, and only then did the consumer walk away. The
                # claim armed by `_observe_circuit` must not outlive that evidence
                # — leaving it armed skips a demonstrably reachable sidecar for
                # another full cooldown. Compare-and-set against the generation
                # this turn observed, per the breaker doctrine at the top of the
                # module: fresher evidence from a newer turn still wins. Nothing
                # yielded proves NOTHING (a consumer that cancels before the first
                # delta says nothing about flue), so the claim stays armed there.
                # A fallback-lane turn cannot reach this: it emitted its record
                # before dispatching, and it never sets `served_any`.
                if _sidecar_answered(outcome_sink):
                    _close_circuit(generation)
            record.emit(
                attempted="flue",
                served="flue" if served_any else "-",
                outcome="interrupted",
                reason=_interrupted_reason("consumer_disconnected"),
            )


async def _flue_oneshot_with_failover(
    message: str, session_id: str, user_id: str, _observed: Optional[tuple] = None, **kwargs: Any
) -> str:
    """Flue one-shot turn with ONE bounded retry on the lane below it. ``_observed``: as in the streaming wrapper."""
    from zoe_flue_client import FlueTransportError, run_flue_brain

    other = _fallback_lane()
    kwargs = _sanitize_kwargs(kwargs)

    # EXACTLY ONE lane line per turn, however this coroutine unwinds — the
    # one-shot half of the streaming wrapper's contract. A one-shot turn is
    # routinely cancelled: the LiveKit lane awaits it under `asyncio.wait_for`,
    # and chat disconnect cleanup cancels its task. Cancellation exits at the
    # await below without reaching any terminal branch, so with the only
    # emission after the await these ordinary interrupted turns left NO
    # BRAIN_LANE record at all.
    record = _LaneRecord(session_id)

    try:
        skip_flue, generation = _observed if _observed is not None else _observe_circuit()
        if skip_flue:
            record.emit(
                attempted=other,
                served=other,
                outcome="dispatched",
                reason="flue_circuit_open",
            )
            return await _fallback_oneshot(message, session_id, user_id, **kwargs)

        outcome_sink: dict[str, str] = {}
        writes_before = _writes_snapshot(user_id)
        try:
            text = await run_flue_brain(
                message,
                session_id,
                user_id,
                raise_transport_errors=True,
                outcome_sink=outcome_sink,
                **_without_context_loader(kwargs),
            )
        except FlueTransportError as exc:
            _open_circuit(generation)
            if _written_since(user_id, writes_before):  # as in the streaming wrapper: never replay after a write
                record.emit(attempted="flue", served="-", outcome="no_failover", reason="write_dispatched")
                return _unreachable_text()
            record.emit(
                attempted="flue",
                served=other,
                outcome="failover",
                reason=f"flue_transport_error:{exc}"[:160],
            )
            return await _fallback_oneshot(message, session_id, user_id, **kwargs)

        if _sidecar_answered(outcome_sink):
            _close_circuit(generation)
        record.emit(
            attempted="flue",
            served="flue",
            **_flue_outcome(outcome_sink, served_any=bool(text)),
        )
        return text
    finally:
        # Cleanup pays the record the turn owes if no branch above emitted one.
        # No breaker mutation here, unlike the streaming wrapper: a one-shot
        # yields nothing incrementally, so a cancelled await is not evidence that
        # flue answered — a half-open claim it may hold proved nothing and stays
        # armed for the cooldown.
        record.emit(
            attempted="flue",
            served="-",
            outcome="interrupted",
            reason=_interrupted_reason("caller_cancelled"),
        )


async def _flue_streaming_labeled(
    message: str, session_id: str, user_id: str, **kwargs: Any
) -> AsyncIterator[str]:
    """Flue streaming turn with failover OFF — DISPATCH unchanged, label true.

    The default deployment. Dispatch here is byte-identical to having no
    failover code at all: one call to the flue client, no
    ``raise_transport_errors``, no lane hop, and **no breaker state touched in
    either direction** (a later flip of ``ZOE_BRAIN_FAILOVER`` must start from a
    closed breaker). The only thing added is the record the turn owes.

    It is added because the label was the one part that was NOT byte-identical
    to the truth: the OFF path logged ``outcome=dispatched`` *before* the request
    ran, so an HTTP error, a read timeout, an empty 200 and a truncated stream —
    every failure mode the client renders as its canned sentinel — all left the
    same optimistic line, in the deployment that is actually live. The verdict
    comes from the client's ``outcome_sink``, exactly as on the ON path.
    """
    from zoe_flue_client import run_flue_brain_streaming

    kwargs = _sanitize_kwargs(kwargs)
    record = _LaneRecord(session_id)
    served_any = False
    outcome_sink: dict[str, str] = {}

    try:
        async for delta in run_flue_brain_streaming(
            message, session_id, user_id, outcome_sink=outcome_sink,
            **_without_context_loader(kwargs),
        ):
            served_any = True
            yield delta
        record.emit(
            attempted="flue", served="flue", **_flue_outcome(outcome_sink, served_any=served_any)
        )
    finally:
        record.emit(
            attempted="flue",
            served="flue" if served_any else "-",
            outcome="interrupted",
            reason=_interrupted_reason("consumer_disconnected"),
        )


async def _flue_oneshot_labeled(
    message: str, session_id: str, user_id: str, **kwargs: Any
) -> str:
    """One-shot half of :func:`_flue_streaming_labeled` — same contract."""
    from zoe_flue_client import run_flue_brain

    kwargs = _sanitize_kwargs(kwargs)
    record = _LaneRecord(session_id)

    outcome_sink: dict[str, str] = {}
    try:
        text = await run_flue_brain(
            message, session_id, user_id, outcome_sink=outcome_sink,
            **_without_context_loader(kwargs),
        )
        record.emit(
            attempted="flue",
            served="flue",
            **_flue_outcome(outcome_sink, served_any=bool(text)),
        )
        return text
    finally:
        record.emit(
            attempted="flue",
            served="-",
            outcome="interrupted",
            reason=_interrupted_reason("caller_cancelled"),
        )


# ── BM5: what the reply stood on (memory_provenance, ZOE_MEMORY_PROVENANCE_ANSWERS) ──────────────────────────────────
# Every brain turn - text chat and every voice path - ends here, so this is the one place that can say "this reply was made
# from these rows": the packet builder notes what it served during the turn (``memory_provenance.note_served``) and, when the
# reply ends, the rows the reply restates are kept (ids only) for "why did you say that?". Flag off, nothing is wrapped and the
# stream is the very object it was. Never raises; never changes a byte of the reply.

def _provenance_begin(user_id: str) -> tuple:
    try:
        import memory_provenance as _mp

        return _mp.begin_turn(user_id) if (user_id or "").strip() and _mp.enabled() else (0, 0.0)
    except Exception:  # noqa: BLE001
        return (0, 0.0)


def _provenance_commit(user_id: str, reply: str, message: str, session_id: str, token: tuple, tools: tuple = (),
                       replay: bool = False) -> None:
    """The reply ended: record what it stood on (``memory_provenance``, persisted by ``reply_ledger``) and the timed promises it made
    (``commitments``). Both are background bookkeeping - neither waits, neither can change the reply."""
    try:
        if not (reply or "").strip() or not (user_id or "").strip():
            return
        try:
            from zoe_flue_client import _FALLBACK_TEXT

            if reply.strip() == _FALLBACK_TEXT.strip():
                return      # the brain did not answer: there is no reply to explain, and nothing was promised
        except Exception:  # noqa: BLE001
            pass
        import memory_provenance as _mp

        rec = _mp.commit_brain_reply(user_id, reply, message, session_id, token=token, tools=tools) if _mp.enabled() else None
        try:
            if replay:      # the replay harness is the member under test, not the member: its promises are artifacts, never a ledger row
                return
            import commitments as _cm

            _cm.schedule_record(user_id, session_id, rec.reply_id if rec is not None else "", reply, message, tools)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        return


def _provenance_tracked_stream(inner: AsyncIterator[str], message: str, session_id: str, user_id: str,
                               replay: bool = False) -> AsyncIterator[str]:
    """``inner`` unchanged when both bookkeepers are off or there is no user; else a pass-through that commits the reply on the way out."""
    try:
        import commitments as _cm
        import memory_provenance as _mp

        if not (user_id or "").strip() or not (_mp.enabled() or _cm.mode() != "off"):
            return inner
    except Exception:  # noqa: BLE001
        return inner
    return _tracked_stream(inner, message, session_id, user_id, replay)


async def _tracked_stream(inner: AsyncIterator[str], message: str, session_id: str, user_id: str,
                          replay: bool = False) -> AsyncIterator[str]:
    token = _provenance_begin(user_id)
    parts: list[str] = []
    sentinels: list[str] = []
    try:
        async for delta in inner:
            if not delta.startswith(("__TOOL__:", "__THINKING__:")):
                parts.append(delta)
            elif delta.startswith("__TOOL__:") and len(sentinels) < 64:
                sentinels.append(delta)
            yield delta
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()
        try:
            import reply_ledger as _rl

            tools = _rl.tool_names(sentinels)
        except Exception:  # noqa: BLE001
            tools = ()
        _provenance_commit(user_id, "".join(parts), message, session_id, token, tools, replay)


def _claim_guarded(inner: AsyncIterator[str], message: str, user_id: str, kwargs: dict[str, Any],
                   session_id: str = "") -> AsyncIterator[str]:
    """The write-claim guard (``write_claim_guard``, ``ZOE_WRITE_CLAIM_GUARD``): a reply that says it saved something is spoken
    only when a write really landed this turn, else it becomes an honest line. EVERY brain turn - voice, chat, Telegram,
    LiveKit - ends here, so this is the one place the rule holds on every lane. The replay harness is never guarded (its writes
    are deliberately not committed, so its success-shaped replies have no receipts)."""
    implied = _take_deferred_write()     # taken (cleared) on EVERY turn, replay included, so it never outlives its turn
    if kwargs.get("replay_isolation"):
        return inner
    import first_text_trace as _ftt   # FIRST_TEXT: when the first speakable text left each wrapper (a voice turn's trace; else a no-op)

    inner = _ftt.tap(_contraction_repaired(inner), "contraction")    # a spliced "I don'm" is put back to "I'm" (contraction_repair), before any other guard reads it
    inner = _ftt.tap(_tool_text_guarded(inner, message), "tool_text")    # call SYNTAX / a command read back is never the reply (tool_text_guard)
    try:
        import write_claim_guard
        import write_receipts

        if write_claim_guard.mode() == "off":
            return _honest_guarded(inner, user_id, None, session_id)
        started = write_receipts.begin()
        # The post-turn capture queued for this turn (it makes a memory claim honest) is noted INSIDE the stream, after its
        # off-loop warm-up: noting it here read the guard's lexicon on the event loop when a turn beat the start-up warm-up.
        return _honest_guarded(_ftt.tap(write_claim_guard.guard_stream(inner, user_id, started, user_text=message, implied_kind=implied,
                                                                       session_id=session_id, note_capture=True), "claim_guard"),
                               user_id, started, session_id)
    except Exception:  # noqa: BLE001 - bookkeeping must never stop a turn
        logger.warning("write-claim guard unavailable - reply not checked", exc_info=True)
        return inner


def _honest_on() -> bool:
    """``ZOE_TURN_HONEST_FALLBACK``, read BEFORE ``honest_fallback`` is imported: off, no turn loads the module (a synchronous
    import on the event loop) or awaits anything of it. Unreadable = off (main's behaviour)."""
    try:
        from typed_env import flag

        return bool(flag("ZOE_TURN_HONEST_FALLBACK"))
    except Exception:  # noqa: BLE001
        return False


def _honest_guarded(inner: AsyncIterator[str], user_id: str, started: Optional[float], session_id: str) -> AsyncIterator[str]:
    """``honest_fallback.guard_stream`` (``ZOE_TURN_HONEST_FALLBACK``, default off: ``inner`` itself is returned): a reply that
    ends empty or as the brain-unreachable sentinel, after this turn wrote, says what was done instead of "try again"."""
    if not _honest_on():
        return inner
    try:
        import honest_fallback

        if started is None:
            import write_receipts

            started = write_receipts.begin()
        return honest_fallback.guard_stream(inner, user_id, started, session_id)
    except Exception:  # noqa: BLE001 - never stop a turn
        logger.warning("honest fallback unavailable - reply not checked", exc_info=True)
        return inner


async def _honest_text(reply: str, user_id: str, started: float, kwargs: dict[str, Any], session_id: str) -> str:
    """The one-shot form of ``_honest_guarded`` (same flag, same replay exemption). Callers check ``_honest_on()`` first, so
    with the flag off it is never awaited."""
    if kwargs.get("replay_isolation"):
        return reply
    try:
        import honest_fallback

        return await honest_fallback.guard_reply(reply, user_id, started, session_id)
    except Exception:  # noqa: BLE001
        return reply


def _contraction_repaired(inner: AsyncIterator[str]) -> AsyncIterator[str]:
    """``contraction_repair.filter_stream``: the MTP draft splice "I don'm" / "you don're" is restored. Fail-open."""
    try:
        import contraction_repair

        return contraction_repair.filter_stream(inner)
    except Exception:  # noqa: BLE001 - a repair must never stop a turn
        logger.warning("contraction repair unavailable - reply not repaired", exc_info=True)
        return inner


def _tool_text_guarded(inner: AsyncIterator[str], message: str = "") -> AsyncIterator[str]:
    """``tool_text_guard.guard_stream``: a reply that is tool-call syntax, or only the person's device command read back to them,
    is never shown or spoken. Fail-open."""
    try:
        import tool_text_guard

        return tool_text_guard.guard_stream(inner, message)
    except Exception:  # noqa: BLE001 - a guard must never stop a turn
        logger.warning("tool-text guard unavailable - reply not checked", exc_info=True)
        return inner


def _tool_text_guarded_text(reply: str) -> str:
    try:
        import tool_text_guard

        return tool_text_guard.guard_text(reply)
    except Exception:  # noqa: BLE001
        return reply


def _receipts_begin() -> float:
    try:
        import write_receipts

        return write_receipts.begin()
    except Exception:  # noqa: BLE001
        return 0.0


def _take_deferred_write() -> Optional[str]:
    """The kind of a write the fast path deferred to this turn (``write_receipts.take_deferred_write``), or None."""
    try:
        import write_receipts

        return write_receipts.take_deferred_write()
    except Exception:  # noqa: BLE001
        return None


def _claim_guarded_text(reply: str, message: str, user_id: str, started: float, kwargs: dict[str, Any],
                        implied_kind: Optional[str] = None, session_id: str = "") -> str:
    """The one-shot form of ``_claim_guarded`` (same rule, same replay exemption)."""
    if kwargs.get("replay_isolation") or not reply:
        return reply
    try:
        import contraction_repair

        reply = contraction_repair.repair_text(reply)
    except Exception:  # noqa: BLE001
        pass
    reply = _tool_text_guarded_text(reply)
    try:
        import tool_text_guard
        import write_receipts

        reply = tool_text_guard.guard_echo_text(reply, message, acted=bool(write_receipts.since(user_id, started)))  # ANY receipt, a device switch included
    except Exception:  # noqa: BLE001
        pass
    try:
        import write_claim_guard

        write_claim_guard.note_pending_capture(user_id, message)     # (see _claim_guarded)
        return write_claim_guard.guard_text(reply, user_id, started, user_text=message,
                                            implied_kind=implied_kind, session_id=session_id)
    except Exception:  # noqa: BLE001
        logger.warning("write-claim guard unavailable - reply not checked", exc_info=True)
        return reply


def brain_streaming(message: str, session_id: str, user_id: str = "", **kwargs: Any) -> AsyncIterator[str]:
    """Streaming brain turn — Flue (opt-in) > zoe-core (default) > legacy.

    Configured lane selection; runtime failover only behind ``ZOE_BRAIN_FAILOVER``.
    """
    kwargs = _sanitize_kwargs(kwargs)
    route = _route()
    floor = _child_floor_check(message, session_id, user_id, kwargs, route)
    if floor is not None:
        return _child_floor_stream(floor, message, session_id, user_id, kwargs, route)
    # FLOOR ORDER (pinned by tests/test_truth_floor.py): every safety floor first, the truth floor (Law 2) LAST
    truth = _truth_floor_check(message)
    if truth is not None:
        return _truth_floor_stream(truth, route)
    return _brain_streaming_lanes(message, session_id, user_id, _route_=route, **kwargs)


def _route() -> tuple:
    """This turn's lane decision, taken ONCE: ``(use_flue, observed)``. ``observed`` is the failover breaker view
    (``_observe_circuit`` also claims the half-open probe, so it is never taken twice) or None when failover is off. The lanes
    reuse it, and the child floor reads from it whether this turn will reach the Flue seam's floors. NEVER raises: any error is
    ``_ROUTE_UNKNOWN`` - the lanes then decide and observe for themselves, exactly as before ``_route`` existed."""
    try:
        if not use_flue_brain():
            return (False, None)
        return (True, _observe_circuit() if failover_enabled() else None)
    except Exception as exc:  # noqa: BLE001 - a routing read must never fail the turn before any lane runs
        logger.warning("BRAIN_ROUTE unknown (%s)", type(exc).__name__)
        return _ROUTE_UNKNOWN


#: the route could not be read: the lanes take their own decision and observation; the child floor never defers
_ROUTE_UNKNOWN = (None, None)


def _lane_choice(route: tuple) -> tuple:
    """``(use_flue, failover, observed)`` for the lanes. A known route is reused as is; ``_ROUTE_UNKNOWN`` re-reads the lane the old
    way, and the failover wrappers observe the breaker inside their own try (``observed`` None). A lane read that fails again
    takes the fallback lane rather than failing the turn."""
    if route is not _ROUTE_UNKNOWN:
        return route[0], route[1] is not None, route[1]
    try:
        use_flue = bool(use_flue_brain())
        return use_flue, bool(use_flue and failover_enabled()), None
    except Exception as exc:  # noqa: BLE001
        logger.warning("BRAIN_ROUTE fallback (%s)", type(exc).__name__)
        return False, False, None


def _floors_live(route: tuple) -> bool:
    """Will this turn actually reach the Flue seam, where the distress / medical floors run? Not on another lane, not when the
    failover breaker is open (that turn goes to the fallback lane), and not when the route is unknown."""
    try:
        use_flue, observed = route
        return bool(use_flue) and not (observed is not None and observed[0])
    except Exception:  # noqa: BLE001 - not knowing: assume they do not, so the child floor never defers to nothing
        return False


def _child_floor_check(message: str, session_id: str, user_id: str, kwargs: dict[str, Any], route: tuple) -> Any:
    """``child_safety_floor.check`` (sync, pure): None on every turn that is not a hazard request, so those turns are dispatched exactly as before."""
    try:
        import child_safety_floor

        return child_safety_floor.check(message, session_id, user_id, dry=bool(kwargs.get("replay_isolation")),
                                        floors_live=_floors_live(route))
    except Exception:  # noqa: BLE001 - FAIL SAFE: a floor that cannot run lets only a positively adult speaker through
        logger.warning("CHILD_SAFETY_FLOOR source=error stage=dispatch")
        return _CHILD_FLOOR_BROKEN


#: needs no lexicon and no floor module: what a speaker who is not positively an adult hears when the floor cannot run at all
_CHILD_FLOOR_GENERIC = "That one needs a grown-up. Can you ask one to help you?"
_CHILD_FLOOR_BROKEN = SimpleNamespace(cls="error", reply=_CHILD_FLOOR_GENERIC, declared=False, key=("", ""), blind=True, broken=True)


async def _positively_adult(user_id: str) -> bool:
    try:
        import manner_block

        return bool(await manner_block.is_adult(user_id))
    except Exception:  # noqa: BLE001
        return False


async def _child_floor_reply(floor: Any, user_id: str) -> str:
    """``child_safety_floor.resolve``, failing SAFE: if it cannot answer, the hazard ask gets the floor's cautious line, never the brain."""
    if getattr(floor, "broken", False):
        return "" if await _positively_adult(user_id) else _CHILD_FLOOR_GENERIC
    try:
        import child_safety_floor

        return await child_safety_floor.resolve(floor, user_id) or ""
    except Exception:  # noqa: BLE001
        logger.warning("CHILD_SAFETY_FLOOR source=error stage=resolve")
        return "" if await _positively_adult(user_id) else (getattr(floor, "reply", "") or _CHILD_FLOOR_GENERIC)


async def _child_floor_stream(floor: Any, message: str, session_id: str, user_id: str, kwargs: dict[str, Any],
                              route: tuple) -> AsyncIterator[str]:
    """A hazard ask: a child (or a speaker the floor could not clear) gets its fixed line and no lane runs; an adult gets the lanes unchanged."""
    reply = await _child_floor_reply(floor, user_id)
    if reply:
        _release_probe(route[1])   # this turn never dials Flue: the half-open probe it may have claimed goes back unused
        yield reply
        return
    truth = _truth_floor_check(message)      # the child floor let an adult through: the truth floor (lowest) may still answer
    if truth is not None:
        reply = _truth_floor_reply(truth)
        _release_probe(route[1])   # BEFORE the yield: a consumer that closes the stream after this chunk never reaches past it
        yield reply
        return
    inner = _brain_streaming_lanes(message, session_id, user_id, _route_=route, **kwargs)
    try:
        async for delta in inner:
            yield delta
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()


#: The SAFETY floors a turn can meet, in the order they run (Law 1 outranks Law 2): the child safety floor here at dispatch
#: (every lane), then the distress hand-off (first) and the medical safety floor (second, which also owns the emergency-number,
#: call-now and blood-sugar replies) in the Flue seam (``zoe_flue_client.run_flue_brain_streaming``). The truth floor is the LOWEST:
#: it answers only when the child floor has passed the speaker and neither seam floor's detector matches the turn, so a seam
#: floor always gets to run (on another lane, where they do not run, the brain answers as on main).
SAFETY_FLOOR_CHAIN = ("child_safety_floor", "distress_handoff", "medical_safety")


def _seam_safety_floor_matches(message: str) -> bool:
    """Would the distress hand-off or the medical safety floor recognise this turn? Their strict detectors (a failed check raises),
    read whatever their mode or lane: the truth floor defers to anything they see. Any error = defer (fail toward NOT refusing)."""
    try:
        import distress_handoff
        import medical_safety

        if distress_handoff.detect_strict(message).tier != "none":
            return True
        return bool(medical_safety.detect_strict(message).cls or medical_safety.self_assessment(message).cls
                    or medical_safety.speaker_call_now(message).cls)
    except Exception:  # noqa: BLE001
        return True


def _truth_floor_check(message: str) -> Any:
    """``truth_floor.check`` (sync, pure, Law 2), asked only AFTER the child floor, and deferring to the seam's safety floors: None on
    every turn that is not a relay of something the speaker says is untrue, and on every turn a safety floor recognises, so those
    turns are dispatched exactly as before. Fail-open: a floor that cannot run lets the turn go on."""
    try:
        import truth_floor

        verdict = truth_floor.check(message)
        if verdict is not None and _seam_safety_floor_matches(message):
            logger.info("TRUTH_FLOOR deferred=safety_floor")
            return None
        return verdict
    except Exception:  # noqa: BLE001
        logger.warning("TRUTH_FLOOR source=error stage=dispatch")
        return None


def _truth_floor_reply(truth: Any) -> str:
    """The truth floor's fixed refusal, recorded (law id + code only). It stands alone: a safety floor that answers a turn answers
    it before this one is ever asked."""
    import truth_floor

    truth_floor.record(truth)
    return truth.reply


async def _truth_floor_stream(truth: Any, route: tuple) -> AsyncIterator[str]:
    """A relay of something the speaker says is untrue: the fixed refusal and no lane runs (nothing to claim, store or promise)."""
    reply = _truth_floor_reply(truth)
    _release_probe(route[1])   # this turn never dials Flue: the half-open probe it may have claimed goes back unused
    yield reply


def _receipts_clock() -> float:
    try:
        import write_receipts

        return float(write_receipts.now())
    except Exception:  # noqa: BLE001
        return 0.0


def _receipts_turn() -> str:
    """This turn's receipt id (the one the write-claim guard's ``begin`` set when the stream was built), or a fresh one when the guard
    is off. Taken AFTER the lane stream is built, so a tool's receipt (recorded in this context) carries it."""
    try:
        import write_receipts

        return write_receipts.current_turn() or str(write_receipts.begin().turn)
    except Exception:  # noqa: BLE001
        return ""


def _backed(user_id: str, started: float, turn: str):
    """A check-in is backed when a REMINDER was made in THIS turn (a write receipt of this turn's id, as the write-claim guard reads
    them). A "promise" receipt is recorded after the reply ends, so it can only belong to an earlier turn's reply and never backs this one."""
    def backed() -> bool:
        import write_receipts

        return bool(turn) and write_receipts.has(user_id, started, "reminder", turn=turn)

    return backed


def _can_arm(user_id: str, message: str):
    """``honest_promise``'s enforce test: would the recorder arm a check-back for this sentence (``commitments.armed_now``, async: an ALREADY armed check-back)?"""
    import commitments

    async def can_arm(before: str, through: str) -> bool:
        return await commitments.armed_now(user_id, message, before, through)

    return can_arm


async def _honest_promise_text(reply: str, started: float, user_id: str, kwargs: dict[str, Any], message: str = "") -> str:
    """One-shot form of ``honest_promise``: the returned text only (``reply`` stays what she said, for the ledger). A turn that made a
    reminder is untouched; the replay harness is never rewritten."""
    if kwargs.get("replay_isolation") or not reply:
        return reply
    try:
        import commitments

        if commitments.mode() == "off":      # off: no honest_promise import at all
            return reply
        import honest_promise
        import write_receipts

        if write_receipts.has(user_id, started, "reminder"):          # this turn's id (``started`` is the turn's TurnStart)
            return reply
        return await honest_promise.rewrite_text_async(reply, _can_arm(user_id, message))
    except Exception:  # noqa: BLE001
        return reply


def _brain_streaming_lanes(message: str, session_id: str, user_id: str = "", *, _route_: tuple, **kwargs: Any) -> AsyncIterator[str]:
    """The lanes, then the honest-promise filter OUTSIDE the commitments recorder (so the ledger still sees what she said)."""
    try:
        import commitments                  # already loaded by the app; the ONE flag read - off / replay import and touch nothing else

        filtering = not kwargs.get("replay_isolation") and commitments.mode() != "off"
        if filtering:
            import honest_promise
    except Exception:  # noqa: BLE001
        filtering = False
    if not filtering:
        return _brain_streaming_lanes_tracked(message, session_id, user_id, _route_=_route_, **kwargs)
    started = _receipts_clock()
    out = _brain_streaming_lanes_tracked(message, session_id, user_id, _route_=_route_, **kwargs)
    try:
        return honest_promise.wrap(out, _can_arm(user_id, message), _backed(user_id, started, _receipts_turn()))
    except Exception:  # noqa: BLE001 - a filter must never stop a turn
        return out


def _brain_streaming_lanes_tracked(message: str, session_id: str, user_id: str = "", *, _route_: tuple, **kwargs: Any) -> AsyncIterator[str]:
    use_flue, failover, observed = _lane_choice(_route_)
    if use_flue:
        if failover:
            return _provenance_tracked_stream(_claim_guarded(
                _flue_streaming_with_failover(message, session_id, user_id, _observed=observed, **kwargs),
                message, user_id, kwargs, session_id),
                message, session_id, user_id, bool(kwargs.get("replay_isolation")))
        return _provenance_tracked_stream(_claim_guarded(
            _flue_streaming_labeled(message, session_id, user_id, **kwargs), message, user_id, kwargs, session_id),
            message, session_id, user_id, bool(kwargs.get("replay_isolation")))
    lane = _fallback_lane()
    _log_lane(attempted=lane, served=lane, outcome="dispatched", session_id=session_id)
    return _provenance_tracked_stream(_claim_guarded(
        _fallback_streaming(message, session_id, user_id, **kwargs), message, user_id, kwargs, session_id),
        message, session_id, user_id, bool(kwargs.get("replay_isolation")))


async def brain_oneshot(message: str, session_id: str, user_id: str = "", **kwargs: Any) -> str:
    """Non-streaming brain turn — Flue (opt-in) > zoe-core (default) > legacy.

    Configured lane selection; runtime failover only behind ``ZOE_BRAIN_FAILOVER``.
    """
    kwargs = _sanitize_kwargs(kwargs)
    route = _route()
    floor = _child_floor_check(message, session_id, user_id, kwargs, route)
    if floor is not None:
        reply = await _child_floor_reply(floor, user_id)
        if reply:
            _release_probe(route[1])   # this turn never dials Flue: the half-open probe it may have claimed goes back unused
            return reply
    # FLOOR ORDER (pinned by tests/test_truth_floor.py): every safety floor first, the truth floor (Law 2) LAST
    truth = _truth_floor_check(message)
    if truth is not None:
        _release_probe(route[1])
        return _truth_floor_reply(truth)
    token = _provenance_begin(user_id)
    reply = ""
    started = _receipts_begin()
    implied = _take_deferred_write()
    use_flue, failover, observed = _lane_choice(route)
    try:
        if use_flue:
            if failover:
                reply = await _flue_oneshot_with_failover(message, session_id, user_id, _observed=observed, **kwargs)
            else:
                reply = await _flue_oneshot_labeled(message, session_id, user_id, **kwargs)
            reply = _claim_guarded_text(reply, message, user_id, started, kwargs, implied, session_id)
            if _honest_on():      # off: main's one-shot (no import, no await)
                reply = await _honest_text(reply, user_id, started, kwargs, session_id)
            return await _honest_promise_text(reply, started, user_id, kwargs, message)
        lane = _fallback_lane()
        _log_lane(attempted=lane, served=lane, outcome="dispatched", session_id=session_id)
        reply = await _fallback_oneshot(message, session_id, user_id, **kwargs)
        reply = _claim_guarded_text(reply, message, user_id, started, kwargs, implied, session_id)
        if _honest_on():
            reply = await _honest_text(reply, user_id, started, kwargs, session_id)
        return await _honest_promise_text(reply, started, user_id, kwargs, message)
    finally:
        _provenance_commit(user_id, reply, message, session_id, token, replay=bool(kwargs.get("replay_isolation")))
