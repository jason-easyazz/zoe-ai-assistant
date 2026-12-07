"""When the first speakable text left each stream filter, per voice turn - flag ``ZOE_FIRST_TEXT_LOG`` (default on, log only).

Deep dive 2026-12-05: the dominant first-sound delay (two sentence-level filters in a row holding the first sentence until the
second was complete) was invisible in zoe-data's logs; it took a three-log join (sidecar, zoe-data, panel) to find. The voice
loop now starts a trace at brain dispatch; every wrapper in the brain chain is tapped (``tap``) and records the monotonic time its
FIRST piece of speakable text (a letter or digit, never a sentinel) went out. The voice loop logs ONE line per turn:

    FIRST_TEXT turn=<id> brain=412 role_guess=413 narration=415 mirror=415 polish=980 ... claim_guard=982 loop=983 audio=1290 held_by=polish held_ms=565

ms since brain dispatch for each stage that saw text, in chain order, and ``held_by`` = the stage whose release came latest after
the stage before it (the filter that held the first text longest), with that gap. Ids and numbers only, never text.

Off (``ZOE_FIRST_TEXT_LOG=off``) ``begin`` returns None and ``tap`` returns the stream untouched: nothing wraps the chain.
Stdlib only; never raises into a turn.
"""
from __future__ import annotations

import contextvars
import logging
import time
from typing import AsyncIterator, Optional

from typed_env import env_bool

logger = logging.getLogger(__name__)

FLAG = "ZOE_FIRST_TEXT_LOG"
_SENTINELS = ("__TOOL__:", "__THINKING__:", "__UI__:")
#: the wrappers in the order text flows through them (zoe_flue_client.run_flue_brain_streaming, then brain_dispatch._claim_guarded)
STAGES = ("brain", "role_guess", "narration", "mirror", "emotional", "polish", "goodbye", "contraction", "tool_text",
          "claim_guard", "loop", "unit", "audio")

_TRACE: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("zoe_first_text_trace", default=None)


def enabled() -> bool:
    return env_bool("ZOE_FIRST_TEXT_LOG", default=True)


def begin() -> Optional[dict]:
    """Start this turn's trace (the voice loop, at brain dispatch). The dict is shared by reference with every task that copies
    this context (the prefetched first pull included). None when the flag is off."""
    try:
        if not enabled():
            _TRACE.set(None)
            return None
        trace = {"t0": time.monotonic(), "marks": {}}
        _TRACE.set(trace)
        return trace
    except Exception:  # noqa: BLE001
        return None


def mark(trace: Optional[dict], stage: str, when: Optional[float] = None) -> None:
    """Record ``stage``'s first speakable text (first call wins)."""
    if trace is not None and stage not in trace["marks"]:
        trace["marks"][stage] = time.monotonic() if when is None else when


def _speakable(delta: str) -> bool:
    return bool(delta) and not delta.startswith(_SENTINELS) and any(c.isalnum() for c in delta)


def tap(stream: AsyncIterator[str], stage: str) -> AsyncIterator[str]:
    """``stream`` unchanged, recording when its first speakable text goes out. No trace on this turn: ``stream`` itself."""
    trace = _TRACE.get()
    if trace is None:
        return stream
    return _tapped(stream, stage, trace)


async def _tapped(stream: AsyncIterator[str], stage: str, trace: dict) -> AsyncIterator[str]:
    try:
        async for delta in stream:
            if stage not in trace["marks"] and _speakable(delta):
                trace["marks"][stage] = time.monotonic()
            yield delta
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()


def summary(trace: Optional[dict]) -> Optional[str]:
    """The log line's fields (``brain=412 ... held_by=polish held_ms=565``), or None when no stage saw text."""
    if not trace or not trace.get("marks"):
        return None
    t0, marks = trace["t0"], trace["marks"]
    seen = [s for s in STAGES if s in marks]
    parts = [f"{s}={round((marks[s] - t0) * 1000)}" for s in seen]
    held_by, held = "", -1.0
    for prev, cur in zip(seen, seen[1:]):
        gap = marks[cur] - marks[prev]
        if cur not in ("loop", "unit", "audio") and gap > held:
            held_by, held = cur, gap
    if held_by:
        parts.append(f"held_by={held_by} held_ms={round(held * 1000)}")
    return " ".join(parts)


def log(trace: Optional[dict], turn: str) -> None:
    try:
        line = summary(trace)
        if line:
            logger.info("FIRST_TEXT turn=%s %s", turn or "-", line)
    except Exception:  # noqa: BLE001 - a log line must never break a turn
        pass
