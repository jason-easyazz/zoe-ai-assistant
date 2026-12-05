"""Prometheus metrics for the Zoe voice pipeline.

Per-stage latency histograms for `/api/voice/turn` and `/api/voice/command`
so Pass 2 speed work can be gated on measured improvements (see
`docs/performance/VOICE_BASELINE_2026-04.md`).

All metrics share the same ``REGISTRY`` as ``memory_metrics`` so the existing
``/metrics`` scrape endpoint picks them up with no additional wiring.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

from memory_metrics import REGISTRY


# Buckets span 10 ms - 20 s so we can watch the ~800 ms target without losing
# the ~8 s baseline during Pass 2.
_STAGE_BUCKETS = (0.010, 0.025, 0.050, 0.075, 0.100, 0.150, 0.200, 0.300,
                  0.500, 0.750, 1.0, 1.5, 2.0, 3.0, 5.0, 8.0, 12.0, 20.0)

voice_stage_seconds = Histogram(
    "zoe_voice_stage_seconds",
    "Per-stage latency (seconds) for /api/voice/turn and /api/voice/command.",
    ["stage"],
    buckets=_STAGE_BUCKETS,
    registry=REGISTRY,
)

voice_turn_count = Counter(
    "zoe_voice_turn_count",
    "Voice turn outcomes.",
    ["outcome", "path"],
    registry=REGISTRY,
)

voice_intent_hit_count = Counter(
    "zoe_voice_intent_hit_count",
    "Intent-router hits observed on the voice path, labelled by intent name.",
    ["intent"],
    registry=REGISTRY,
)

voice_identity_source_count = Counter(
    "zoe_voice_identity_source_count",
    "Where the effective user_id came from on a voice turn.",
    ["source"],
    registry=REGISTRY,
)

voice_failure_reason_count = Counter(
    "zoe_voice_failure_reason_count",
    "Voice failure/degraded outcomes by path and reason.",
    ["path", "reason"],
    registry=REGISTRY,
)


voice_speculation_count = Counter(
    "zoe_voice_speculation_count",
    "B1.1 speculative turn-start verdicts on /api/voice/turn_stream "
    "(commit | equivalent | cancel | hold_timeout).",
    ["outcome"],
    registry=REGISTRY,
)


voice_stt_snap_count = Counter(
    "zoe_voice_stt_snap_count",
    "STT snap decisions on voice turns (stt_snap.decide), to judge the shadow trial: reason "
    "(length | claimed | question | no_candidate | no_match | ambiguous | likelier_unserved | snapped | error), "
    "safety class of a snap (act | read | confirm | none) and the mode it ran in.",
    ["reason", "safety", "mode"],
    registry=REGISTRY,
)


voice_ack_count = Counter(
    "zoe_voice_ack_count",
    "Early acknowledgements on brain turns (ZOE_ACK_CACHED / ZOE_ACK_CHAT): kind (tool_ack | chat) and outcome "
    "(spoken | miss | skip:<reason>).",
    ["kind", "outcome"],
    registry=REGISTRY,
)


__all__ = [
    "voice_stage_seconds",
    "voice_turn_count",
    "voice_speculation_count",
    "voice_stt_snap_count",
    "voice_ack_count",
    "voice_intent_hit_count",
    "voice_identity_source_count",
    "voice_failure_reason_count",
]


# Traffic class (P-2, ``traffic_class.py``): one count per brain turn (the BRAIN_LANE line), so a dashboard
# can separate the household from the harness that was 97% of the brain's turns (2026-10-19).
brain_turn_count = Counter(
    "zoe_brain_turn_count",
    "Brain turns by traffic class (household | harness | probe | ci) and the lane that served them.",
    ["traffic_class", "lane"],
    registry=REGISTRY,
)

# P-3: a PANEL brain turn of the household that re-prefilled more than ZOE_PANEL_KV_MISS_TOKENS (default 500)
# prompt tokens: its KV left the single llama slot. ``kind`` = warm (the session's previous panel turn was
# under 5 min ago - the miss the harness causes) | first (the session's first turn, expected cold).
panel_kv_miss_count = Counter(
    "zoe_panel_kv_miss_count",
    "Household panel brain turns whose first model call re-prefilled more than the alarm threshold.",
    ["kind"],
    registry=REGISTRY,
)

