"""Per-turn voice timing fields: numbers, fixed class names and hashes only (never words, names or transcripts).

Two log shapes, both READ-ONLY instrumentation (no wait, no decision reads anything here):

* ``VOICE TIMING ... packet=<state>`` (``routers.voice_tts._log_voice_timing``) gains, at its END, the fields
  ``voice_timing_suffix`` renders::

      traffic_class=<household|harness|probe|ci> sid=<10 hex> first_audio_ms=<int> first_tts_ms=<int>
      slot=<class> slot_wait_ms=<int> dispatch_epoch_ms=<int>

  ``sid`` is ``zoe_flue_client.sidecar_session_hash`` - the same hash the brain sidecar puts on its ``FLUE_EARLY_TEXT``
  line, so the two join exactly. ``first_audio_ms``: voice_command start (the ``pre_brain_ms`` origin) to the first
  synthesised sentence handed to the panel stream (a tool filler / ack counts: it is what the user hears first);
  ``first_tts_ms``: that sentence's synthesis call. ``dispatch_epoch_ms``: wall clock at brain dispatch (joins the
  sidecar's ``accept_epoch_ms``). -1 = not known / did not happen.

  ``slot`` = what held the brain's one llama slot at dispatch (``slot_snapshot``): ``wake_warm`` / ``keeper_warm`` (the
  KV prefix warm had taken the slot), ``warm_prep`` (a warm was preparing, not yet in the slot), ``bg`` (a preemptible
  background call held it), ``turn`` (another brain turn in flight), ``idle``; ``late_warm`` = idle at dispatch but a
  warm took the slot after dispatch and before the turn's first token. ``slot_wait_ms`` = how long a warm held the slot
  between dispatch and the first token (an upper bound on the queueing behind it); 0 for ``idle``; -1 when the code
  cannot know (``bg`` is preempted at turn start and cancels inside llama-server; ``turn``).

* ``VOICE_EXIT_TIMING exit=<kind> path=<path> traffic_class=<c> <stage>_ms=<int>... total_ms=<int>`` - one line for a
  turn that ends before the brain (empty transcript, utterance gate, mishear clarification, conversation open/end).
  A distinct marker on purpose: tooling reads "a turn with a ``VOICE TIMING`` line" as a brain turn.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

SLOT_CLASSES = ("wake_warm", "keeper_warm", "warm_prep", "late_warm", "bg", "turn", "idle")
EXIT_KINDS = ("empty_transcript", "speculative_empty", "speculative_window", "incomplete", "not_addressed",
              "mishear_clarify", "conversation_open", "conversation_end")
EXIT_STAGES = ("upload", "stt", "gate", "tts")
_TRAFFIC = ("household", "harness", "probe", "ci")


def _ms(v: Optional[float]) -> int:
    try:
        return int(round(float(v) * 1000)) if v is not None and v >= 0 else -1
    except (TypeError, ValueError):
        return -1


def _traffic() -> str:
    try:
        import traffic_class

        cls = traffic_class.current()
    except Exception:  # noqa: BLE001
        return "-"
    return cls if cls in _TRAFFIC else "-"


def slot_snapshot() -> dict:
    """Read, at brain dispatch, what holds the slot. Clocks and counters only; never waits, never raises."""
    snap = {"cls": "idle", "t": time.monotonic(), "epoch": time.time(), "warm_started": 0.0}
    try:
        import brain_slot_guard
        import zoe_flue_client

        w = zoe_flue_client.kv_warm_state()
        if w.get("inflight"):
            snap["warm_started"] = float(w.get("started") or 0.0)
            snap["cls"] = ("keeper_warm" if w.get("keeper") else "wake_warm") if w.get("acquired") else "warm_prep"
        elif brain_slot_guard.holders() > 0:
            snap["cls"] = "bg"
        elif brain_slot_guard.active_turns() > 0:
            snap["cls"] = "turn"
    except Exception:  # noqa: BLE001 - instrumentation must never fail a turn
        pass
    return snap


def slot_fields(snap: Optional[dict], until: Optional[float] = None) -> tuple[str, int]:
    """``(slot class, slot_wait_ms)`` for a dispatch snapshot, read at log time. ``until`` = monotonic first-token time
    (None: now). Never raises."""
    if not snap:
        return "-", -1
    cls = snap.get("cls") if snap.get("cls") in SLOT_CLASSES else "-"
    if cls in ("bg", "turn", "-"):
        return cls, -1
    try:
        import zoe_flue_client

        w = zoe_flue_client.kv_warm_state()
        t0 = float(snap["t"])
        end_at = float(until) if until is not None else time.monotonic()
        started, acquired = float(w.get("started") or 0.0), float(w.get("acquired") or 0.0)
        same = bool(snap.get("warm_started")) and started == snap.get("warm_started")
        if cls == "idle" and not (started >= t0 and acquired and acquired < end_at):
            return "idle", 0
        if cls == "idle":
            cls = "late_warm"
        elif not same:
            return cls, -1   # the record moved on to a later warm: ours is not known any more
        if not acquired:
            return cls, 0    # the warm never took the slot (it saw the turn and skipped)
        held_to = float(w.get("ended") or 0.0) or time.monotonic()
        return cls, max(0, int(round((min(held_to, end_at) - max(acquired, t0)) * 1000)))
    except Exception:  # noqa: BLE001
        return cls, -1


def voice_timing_suffix(
    *,
    session_id: str,
    snap: Optional[dict],
    first_audio_s: Optional[float],
    first_tts_s: Optional[float],
    first_token_at: Optional[float],
) -> str:
    """The fields appended to a ``VOICE TIMING`` line (leading space included). Never raises; never any text."""
    try:
        import zoe_flue_client

        sid = zoe_flue_client.sidecar_session_hash(session_id)
    except Exception:  # noqa: BLE001
        sid = "-"
    slot, wait_ms = slot_fields(snap, first_token_at)
    epoch_ms = int(round(float(snap["epoch"]) * 1000)) if snap and snap.get("epoch") else -1
    return (f" traffic_class={_traffic()} sid={sid} first_audio_ms={_ms(first_audio_s)} first_tts_ms={_ms(first_tts_s)}"
            f" slot={slot} slot_wait_ms={wait_ms} dispatch_epoch_ms={epoch_ms}")


def log_exit_timing(exit_kind: str, *, path: str, stages: dict, total_s: Optional[float]) -> None:
    """One ``VOICE_EXIT_TIMING`` INFO line for a turn that ended before the brain. Only allowlisted kinds and stage names
    are written (anything else becomes ``other`` / is dropped), so no caller can put text on the line. Never raises."""
    try:
        kind = exit_kind if exit_kind in EXIT_KINDS else "other"
        p = path if path in ("turn_stream", "turn", "command") else "other"
        parts = [f"{k}_ms={_ms(stages.get(k))}" for k in EXIT_STAGES if k in stages]
        logger.info("VOICE_EXIT_TIMING exit=%s path=%s traffic_class=%s %s total_ms=%d",
                    kind, p, _traffic(), " ".join(parts) or "-", _ms(total_s))
    except Exception:  # noqa: BLE001
        pass
