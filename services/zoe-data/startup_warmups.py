"""Start-up warm-ups that move one-time first-use costs OFF the event loop (A6 step 2).

1. The HTTP client stack (``warm_http_stack_sync``).

The first ``httpx`` request a process makes pays one-time costs inside ``AsyncClient.send`` (the lazy imports of the
connection pool, HTTP/1.1 and async backends): the stall recorder caught it on the live box as a 1 s
``EVENT_LOOP_BLOCK top=brain_scheduler.py:send`` 8 s after a restart, on the brain readiness probe (``main._check_brain_ready``,
the first request after start). ``warm_http_stack_sync`` makes ONE throwaway GET through the same construction every caller
uses (a per-call ``httpx.AsyncClient``) to a throwaway HTTP server on 127.0.0.1 inside its OWN thread's event loop. Imports
are process-wide, so the real first request then finds them loaded. Never leaves the machine, no side effects, never raises.

2. The route tables (``prebuild_route_tables``). FastAPI 0.162 (the py312 pin) keeps every ``include_router`` as a lazy
``_IncludedRouter`` and builds its effective routes (dependants, pydantic ModelFields / TypeAdapters) on the FIRST request
that is matched against it: the live box logged it as a 1.3 s ``EVENT_LOOP_BLOCK top=- via=pydantic`` 10 s after a restart
(no zoe-data frame on the stack: routing runs before any endpoint). ``prebuild_route_tables`` asks every included router for
its effective routes once, in a thread; FastAPI caches them under its own lock. On a FastAPI without lazy includes it finds
nothing to do.

3. The medical-safety patterns (``warm_safety_patterns``). ``medical_safety`` builds its large detector regexes lazily
(``lru_cache``) on the first turn after a start: the live box logged it as a 450-763 ms ``EVENT_LOOP_BLOCK ...
medical_safety.py:_sa_present_re`` on 13 of 72 voice turns (every one the first after a restart; 2026-12-05 first-sound deep
dive). ``warm_safety_patterns`` runs the pure detectors once on a neutral line, in a thread, so the patterns are built
before anyone speaks.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

WARM_TIMEOUT_S = 3.0


async def _once() -> bool:
    import httpx

    async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(_serve, "127.0.0.1", 0)
    try:
        port = srv.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(timeout=2.0) as client:
            return (await client.get(f"http://127.0.0.1:{port}/warm")).status_code == 204
    finally:
        srv.close()
        await srv.wait_closed()


def warm_http_stack_sync(timeout_s: float = WARM_TIMEOUT_S) -> bool:
    """Blocking (run it in a thread). True when the throwaway request completed; False (never an exception) otherwise, and
    callers simply pay today's lazy first-use cost."""
    try:
        return bool(asyncio.run(asyncio.wait_for(_once(), timeout_s)))
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up
        logger.info("http warm-up skipped (%s)", type(exc).__name__)
        return False


def prebuild_route_tables(app) -> int:
    """Blocking (run it in a thread). Build every lazily included router's effective routes now. Returns how many routers were
    built; never raises (a failure leaves FastAPI's own lazy path, which builds them on the first request as before)."""
    built = 0
    try:
        stack = list(getattr(app, "routes", ()) or ())
        while stack:
            route = stack.pop()
            candidates = getattr(route, "effective_candidates", None)
            if not callable(candidates):
                continue
            children = list(candidates())
            low = getattr(route, "effective_low_priority_routes", None)
            if callable(low):
                low()
            built += 1
            stack.extend(c for c in children if callable(getattr(c, "effective_candidates", None)))
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up
        logger.info("route table pre-build stopped (%s) after %d router(s)", type(exc).__name__, built)
    return built


def write_claim_guard_wanted() -> bool:
    """Is the write-claim guard on? ONE flag read, no import of the guard: start-up creates no warm-up task or thread when it
    is off (``ZOE_WRITE_CLAIM_GUARD`` = off / 0 / false / no / disabled). Never raises."""
    try:
        import typed_env

        return typed_env.env_str("ZOE_WRITE_CLAIM_GUARD", "enforce").strip().lower() not in ("0", "false", "off", "no", "disabled")
    except Exception:  # noqa: BLE001 - unreadable = the guard's own default (on)
        return True


def warm_write_claim_guard() -> bool:
    """Blocking (run it in a thread): the write-claim guard's lexicon and tool table (two small JSON files), so the first judged
    claim of a voice reply reads no file on the event loop. Guard off = nothing read. Never raises."""
    try:
        import write_claim_guard

        return write_claim_guard.warm()
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up
        logger.info("write-claim guard warm-up skipped (%s)", type(exc).__name__)
        return False


def schedule_honest_fallback_warm(spawn) -> bool:
    """Start-up: with ``ZOE_TURN_HONEST_FALLBACK`` ON, import ``honest_fallback`` (and its phrase table) off the loop via
    ``spawn(fn)``, so the first brain turn's guard pays no cold import on the event loop. OFF: one flag read and nothing is
    imported or scheduled (the flag-off path never loads the module). True when scheduled. Never raises."""
    try:
        from typed_env import flag

        if not flag("ZOE_TURN_HONEST_FALLBACK"):
            return False
        spawn(warm_honest_fallback)
        return True
    except Exception:  # noqa: BLE001 - a warm-up must never break start-up
        return False


def warm_honest_fallback() -> bool:
    """Blocking (run it in a thread): import ``honest_fallback`` and read its fallback sentinel phrase. Never raises."""
    try:
        import honest_fallback

        honest_fallback._unreachable_text()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.info("honest fallback warm-up skipped (%s)", type(exc).__name__)
        return False


def warm_safety_patterns() -> bool:
    """Blocking (run it in a thread): build medical_safety's lazy detector regexes. True when done; False (never an exception)
    otherwise, and the first turn simply pays today's lazy cost. Pure: the detectors only read the line they are given."""
    try:
        import medical_safety

        line = "warm-up line with nothing in it"
        medical_safety.detect(line)
        medical_safety.detect_strict(line)
        medical_safety.self_assessment(line)
        medical_safety.speaker_call_now(line)
        return True
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break start-up
        logger.info("safety pattern warm-up skipped (%s)", type(exc).__name__)
        return False


def schedule_honest_promise_warm(spawn) -> bool:
    """Start-up: have ``honest_promise.warm`` (the commitments lexicon load) run off the loop via ``spawn(fn)`` - unless
    ``ZOE_COMMITMENTS`` is off, where the filter is never built, so nothing is imported, loaded or scheduled (main exactly). True when
    scheduled. The one flag read is ``commitments.mode()`` itself. Never raises."""
    try:
        import commitments

        if commitments.mode() == "off":       # the flag's own parser (0|false|no|none|off), not a private list
            return False
        import honest_promise

        spawn(honest_promise.warm)
        return True
    except Exception:  # noqa: BLE001 - a warm-up must never break start-up
        return False


def schedule_truth_cue_warm(spawn) -> bool:
    """Start-up: with ``ZOE_TRUTH_CUE`` shadow / on, import ``truth_cue`` and read its lexicon off the loop via ``spawn(fn)`` - the turn
    itself never does. OFF: one flag read, nothing imported or scheduled. True when scheduled. Never raises."""
    try:
        from typed_env import env_str

        if env_str("ZOE_TRUTH_CUE", "off").lower() in ("", "off"):
            return False
        spawn(warm_truth_cue)
        return True
    except Exception:  # noqa: BLE001 - a warm-up must never break start-up
        return False


def warm_truth_cue() -> bool:
    """Blocking (run it in a thread). False = no turn gets the truth note until the next start, so it is a warning. Never raises."""
    try:
        import truth_cue

        return truth_cue.warm()
    except Exception as exc:  # noqa: BLE001
        logger.warning("TRUTH_CUE warm-up failed (%s): no turn will carry the note", type(exc).__name__)
        return False
