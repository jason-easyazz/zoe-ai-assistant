import asyncio
import hmac
import json
import logging
import os
import re
import time
from typing import Any, Literal, Optional
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

import kernel_door
import typed_env
import lookup_door
from agent_safety import SSRFBlocked, assert_panel_host, is_allowed_panel_host
from auth import (
    GUEST_USER_ID,
    admin_role_or,
    get_current_user,
    require_admin,
    require_signed_in,
    get_a2a_caller,
    require_intent_dispatch_auth,
    require_internal_token,
)
from database import get_db
from research_evidence import (
    WEB_LOOKUP_ERROR,
    WEB_LOOKUP_WITHHELD,
    WEB_SEARCH_TOOL_DEADLINE_S,
    WEB_SEARCH_TOOL_MAX_RESULTS,
    WEB_SEARCH_TOOL_PROVIDER_TIMEOUT_S,
    WebFallbackOutcome,
    fetch_web_fallback,
    refused_outcome,
    web_lookup_status,
    web_search_tool_enabled,
    web_search_tool_payload,
)
from web_lookup_answer import screen_rows
from web_lookup_provider import LiveProvider, lookup
from web_lookup_scrub import ScrubResult, scrub_query
from web_lookup_terms import household_private_terms
from system_updates import (
    build_updates_snapshot,
    install_component,
    installable_components,
    invalidate_cache as invalidate_updates_cache,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/system", tags=["system"])


def _pi_hybrid_production_public_status() -> dict[str, Any]:
    """Minimal non-admin summary for the live Pi hybrid production lane."""
    status = _pi_hybrid_production_status()
    return {
        "report_kind": "zoe_pi_hybrid_production_summary",
        "ok": bool(status.get("ok")),
        "status": status.get("status") or "unknown",
        "details_endpoint": "/api/system/pi-intent/production-status",
    }


def _pi_hybrid_production_status() -> dict[str, Any]:
    """Read-only status for the live Pi hybrid production lane."""
    try:
        from pi_hybrid_production import PiHybridProductionConfig

        config = PiHybridProductionConfig.from_env()
        config_dict = config.to_dict()
    except ValueError as exc:
        return {
            "report_kind": "zoe_pi_hybrid_production_status",
            "ok": False,
            "status": "invalid_config",
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "report_kind": "zoe_pi_hybrid_production_status",
            "ok": False,
            "status": "unavailable",
            "error": exc.__class__.__name__,
        }

    enabled_groups = config_dict.get("groups") or []
    return {
        "report_kind": "zoe_pi_hybrid_production_status",
        "ok": bool(config.enabled and enabled_groups),
        "status": "enabled_no_groups" if config.enabled and not enabled_groups else "enabled" if config.enabled else "disabled",
        "route": "pi_intent_buffer_plus_zoe_safe_fulfillment",
        "surfaces": ["chat_non_stream", "chat_stream", "voice_non_stream"],
        "config": config_dict,
        "notes": [
            "Production Pi hybrid is separate from shadow/promotion evidence status.",
            "Only allowlisted low-risk groups can be enabled here.",
        ],
    }


@router.get("/self-block")
async def self_block(request: Request):
    """The Flue brain's always-present "about me" block (``self_model.brain_block``; ``ZOE_CAPABILITY_BLOCK`` off = empty
    text). Internal token only, as the user-model block: missing header 401, wrong or unprovisioned 403."""
    from auth import _has_valid_internal_token

    if not request.headers.get("X-Internal-Token"):
        raise HTTPException(status_code=401, detail="self-block requires X-Internal-Token")
    if not _has_valid_internal_token(request):
        raise HTTPException(status_code=403, detail="self-block: invalid X-Internal-Token")
    import self_model

    # Off the event loop: a cold self-model reads lexicons, registry sources and the flag inventory from disk.
    return await asyncio.to_thread(self_model.brain_block)


@router.get("/platform")
async def get_platform():
    return {
        "platform": "zoe-data",
        "version": "1.0.0",
        "engine": "flue",
        "architecture": "aarch64",
    }


@router.get("/health")
async def health_check(db=Depends(get_db)):
    try:
        cursor = await db.execute("SELECT 1")
        await cursor.fetchone()
        return {"status": "healthy", "database": "ok"}
    except Exception as e:
        return {"status": "unhealthy", "database": str(e)}


@router.get("/status")
async def get_system_status(
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """System status for Zoe's active runtime services."""
    db_status = "ok"
    try:
        cursor = await db.execute("SELECT 1")
        await cursor.fetchone()
    except Exception:
        db_status = "error"

    ui_actions_pending = 0
    panels_online = 0
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM ui_actions WHERE status IN ('queued', 'running')")
        row = await cursor.fetchone()
        ui_actions_pending = row[0] if row else 0
        cursor = await db.execute(
            """SELECT COUNT(*) FROM ui_panel_sessions
               WHERE last_seen_at::timestamptz >= CURRENT_TIMESTAMP - INTERVAL '30 seconds'"""
        )
        row = await cursor.fetchone()
        panels_online = row[0] if row else 0
    except Exception:
        pass

    # llama-server health probe (local model on port 11434)
    llama_status = "unconfigured"
    llama_model = None
    llama_url = os.environ.get("ZOE_LLAMA_URL", "http://127.0.0.1:11434")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            lr = await client.get(f"{llama_url}/health")
            if lr.status_code == 200:
                llama_status = "ok"
                ld = lr.json()
                llama_model = ld.get("model") or ld.get("status")
            else:
                llama_status = f"http_{lr.status_code}"
    except httpx.ConnectError:
        llama_status = "offline"
    except Exception as exc:
        llama_status = f"error:{type(exc).__name__}"

    # homeassistant-mcp-bridge health (port 8007)
    ha_bridge_status = "unconfigured"
    ha_bridge_url = os.environ.get("ZOE_HA_BRIDGE_URL", "http://127.0.0.1:8007")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            hr = await client.get(f"{ha_bridge_url}/entities")
            if hr.status_code == 200:
                hd = hr.json()
                entity_count = hd.get("count", len(hd) if isinstance(hd, list) else 0)
                ha_bridge_status = f"ok:{entity_count}_entities"
            else:
                ha_bridge_status = f"http_{hr.status_code}"
    except httpx.ConnectError:
        ha_bridge_status = "offline"
    except Exception as exc:
        ha_bridge_status = f"error:{type(exc).__name__}"

    return {
        "database": db_status,
        "llama_server": llama_status,
        "llama_model": llama_model,
        "ha_bridge": ha_bridge_status,
        "platform": "aarch64",
        "engine": "flue",
        "ui_orchestrator": {
            "pending_actions": ui_actions_pending,
            "online_panels_30s": panels_online,
        },
        "pi_hybrid_production": _pi_hybrid_production_public_status(),
        # B10.0: web-lookup configuration + last outcome (never the query/key).
        "web_lookup": _web_lookup_block_for(user),
    }


def _web_lookup_block_for(user: dict) -> dict[str, Any]:
    """Config fields for everyone; `last_outcome` only for a signed-in member.

    `get_current_user` resolves a credential-less request to the fail-closed
    GUEST principal rather than rejecting it, and the last outcome is
    process-wide — another household member's activity (its timestamp and
    disposition). Same predicate as `auth.require_signed_in`, minus the raise.
    """
    block = web_lookup_status()
    is_guest = user.get("role") in (None, "guest") or user.get("user_id") in (None, GUEST_USER_ID)
    if is_guest:
        block["last_outcome"] = None
    return block


@router.get("/memory-router/status")
async def get_memory_router_status(user: dict = Depends(require_admin)):
    """Read-only status for Zoe's disabled-by-default memory router runtime."""
    from zoe_memory_router_runtime import memory_router_runtime_status

    return memory_router_runtime_status()


@router.get("/pi-intent/status")
async def get_pi_intent_status(user: dict = Depends(require_admin)):
    """Read-only status for Zoe's Pi/Gemma ambiguous-intent governor."""
    from pi_intent_classifier import pi_intent_status

    return pi_intent_status()


@router.get("/pi-intent/shadow-status")
async def get_pi_intent_shadow_status(user: dict = Depends(require_admin)):
    """Read-only status for Zoe's disabled-by-default Pi-vs-Zoe shadow evidence."""
    from pi_intent_shadow import pi_intent_shadow_status

    return pi_intent_shadow_status()


@router.get("/pi-intent/hybrid-buffer-status")
async def get_pi_hybrid_buffer_status(user: dict = Depends(require_admin)):
    """Read-only readiness for Zoe's instant-buffer + Pi evidence mode."""
    from pi_hybrid_buffer import pi_hybrid_buffer_status

    return pi_hybrid_buffer_status()


@router.get("/pi-intent/production-status")
async def get_pi_hybrid_production_status(user: dict = Depends(require_admin)):
    """Read-only status for Zoe's live Pi hybrid production lane."""

    return _pi_hybrid_production_status()


@router.get("/pi-intent/readiness-report")
async def get_pi_readiness_report(user: dict = Depends(require_admin)):
    """Read-only operator report for Pi hybrid promotion readiness."""
    from pi_readiness_report import pi_readiness_report

    return pi_readiness_report()


class PiIntentShadowLabelRequest(BaseModel):
    text_hash: str
    outcome_label: Optional[str] = None
    negative: bool = False
    source: Literal["admin_review", "operator_override"] = "admin_review"


@router.post("/pi-intent/shadow-labels")
async def post_pi_intent_shadow_label(payload: PiIntentShadowLabelRequest, user: dict = Depends(require_admin)):
    """Append one trusted admin label for an existing Pi shadow record."""
    from pi_intent_shadow import append_pi_intent_shadow_label

    try:
        return append_pi_intent_shadow_label(
            text_hash=payload.text_hash,
            outcome_label=payload.outcome_label,
            negative=payload.negative,
            source=payload.source,
            reviewed_by=str(user.get("user_id") or "admin"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class PiHybridProductionLabelRequest(BaseModel):
    text_hash: str
    outcome_label: Optional[str] = None
    negative: bool = False
    source: Literal["admin_review", "operator_override"] = "admin_review"
    route_class: Optional[Literal["deterministic", "fallback", "extraction_failed"]] = None
    baseline_kind: Optional[
        Literal[
            "operator_extraction_failed_override",
            "operator_fallback_override",
            "router",
            "router_extraction_failed_not_comparable",
            "router_only_not_comparable",
            "zoe_agent_extraction_failed_baseline",
            "zoe_agent_extraction_failed_error",
            "zoe_agent_extraction_failed_timeout",
            "zoe_agent_fallback_baseline",
            "zoe_agent_fallback_error",
            "zoe_agent_fallback_timeout",
        ]
    ] = None
    baseline_comparable: Optional[bool] = None
    zoe_latency_ms: Optional[float] = None


@router.get("/pi-intent/production-label-queue")
async def get_pi_hybrid_production_label_queue(
    group: list[str] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    include_labeled: bool = Query(default=False),
    include_rejected: bool = Query(default=False),
    user: dict = Depends(require_admin),
):
    """Read-only queue of sanitized production Pi records awaiting labels."""
    from pi_intent_evidence import (
        apply_pi_hybrid_production_labels,
        build_pi_hybrid_production_label_queue,
        load_pi_hybrid_production_labels,
        load_pi_hybrid_production_records,
    )

    evidence_path = os.environ.get("ZOE_PI_HYBRID_PRODUCTION_EVIDENCE_PATH") or "~/.zoe/data/pi-hybrid-production-evidence.jsonl"
    labels_path = os.environ.get("ZOE_PI_HYBRID_PRODUCTION_LABELS_PATH") or "~/.zoe/data/pi-hybrid-production-labels.jsonl"
    try:
        records = load_pi_hybrid_production_records(evidence_path, limit=max(limit * 10, 500))
        labels = load_pi_hybrid_production_labels(labels_path)
        labeled_records = apply_pi_hybrid_production_labels(records, labels)
        payload = build_pi_hybrid_production_label_queue(
            labeled_records,
            groups=group,
            include_labeled=include_labeled,
            include_rejected=include_rejected,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload["summary"]["path"] = os.path.expanduser(evidence_path)
    payload["summary"]["labels_path"] = os.path.expanduser(labels_path)
    return payload


@router.post("/pi-intent/production-labels")
async def post_pi_hybrid_production_label(
    payload: PiHybridProductionLabelRequest,
    user: dict = Depends(require_admin),
):
    """Append one trusted admin label for an existing Pi hybrid production record."""
    from pi_intent_evidence import append_pi_hybrid_production_label

    try:
        return append_pi_hybrid_production_label(
            text_hash=payload.text_hash,
            outcome_label=payload.outcome_label,
            negative=payload.negative,
            source=payload.source,
            reviewed_by=str(user.get("user_id") or "admin"),
            route_class=payload.route_class,
            baseline_kind=payload.baseline_kind,
            baseline_comparable=payload.baseline_comparable,
            zoe_latency_ms=payload.zoe_latency_ms,
            evidence_path=os.environ.get("ZOE_PI_HYBRID_PRODUCTION_EVIDENCE_PATH")
            or "~/.zoe/data/pi-hybrid-production-evidence.jsonl",
            labels_path=os.environ.get("ZOE_PI_HYBRID_PRODUCTION_LABELS_PATH")
            or "~/.zoe/data/pi-hybrid-production-labels.jsonl",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Nightly memory digest background loop ────────────────────────────────────

def _attach_memory_loop_log_handler() -> None:
    """Attach a durable rotating file handler to this module's logger.

    The zoe-data systemd unit does not reliably capture app stdout, so the
    memory-loop run-status lines (next-run, run-complete, errors) emitted here
    would otherwise be invisible after the fact — which is exactly how the
    nightly digest broke silently for weeks. Mirror the multica poll-loop
    pattern in main.py: handler-scoped level (never mutate the shared logger
    level), idempotent via a marker attr, and never let logging setup break
    the loop.
    """
    try:
        from logging.handlers import RotatingFileHandler

        if any(getattr(h, "_zoe_memory_loop_log", False) for h in logger.handlers):
            return
        path = os.path.expanduser(
            os.environ.get("ZOE_MEMORY_LOOP_LOG_PATH", "~/.zoe/zoe-data-memory-loops.log")
        )
        log_dir = os.path.dirname(path)
        if log_dir:  # a bare filename → dirname "" → os.makedirs("") would raise
            os.makedirs(log_dir, exist_ok=True)
        fh = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        fh.setLevel(logging.INFO)  # handler-scoped; do NOT mutate the shared logger level
        fh._zoe_memory_loop_log = True  # type: ignore[attr-defined]
        logger.addHandler(fh)
        logger.info("memory_loops: diagnostics logging to %s", path)
    except Exception as _log_exc:  # pragma: no cover - logging setup must never break the loop
        logger.warning("memory_loops: could not attach file log: %s", _log_exc)


def _record_memory_loop(loop: str, results, *, input_seen: bool | None = None,
                        newest_turn_age_hours: float | None = None) -> dict:
    """Record a completed loop run for observability, never raising.

    Persists last-run timestamp + aggregate effect counts (Prometheus gauges +
    the queryable ``memory_loop_status`` state). A metrics failure must never
    break the maintenance loop, so it degrades to a plain user count.

    ``input_seen`` is the loop's independent "was there anything to do" answer
    (digest: an owned user turn inside the lookback window). ``False`` with no
    users is an IDLE run — logged as such, never as a ZERO-EFFECT ALERT, and it
    holds the streak rather than extending it. The 44-night alert of
    2026-08-13..09-25 was this: an idle household, not a broken loop.
    """
    try:
        from memory_metrics import record_consolidation_run, record_digest_run

        recorder = record_digest_run if loop == "digest" else record_consolidation_run
        summary = recorder(results, input_seen=input_seen)
        if newest_turn_age_hours is None:
            age_txt = "unknown (probe failed)"
        elif newest_turn_age_hours == float("inf"):
            age_txt = "never (no owned user turns exist)"
        else:
            age_txt = f"{newest_turn_age_hours:.1f}h ago"
        if summary.get("idle"):
            logger.info(
                "memory_%s: run idle — no input to process (newest owned user turn %s, "
                "outside the lookback window); idle_streak=%s, zero-effect streak held at %s",
                loop, age_txt, summary.get("idle_streak"), summary.get("zero_effect_streak"),
            )
        # A loop that runs on schedule and does nothing must not read as
        # healthy. Escalate to WARNING once the zero-effect streak trips its
        # threshold, so the durable memory-loop log carries the same verdict
        # the status endpoint shows — and SAY WHY, so "no eligible input" is
        # never mistaken for "processed N users and got nothing".
        if summary.get("zero_effect_alert"):
            logger.warning(
                "memory_%s: ZERO-EFFECT ALERT — %d consecutive runs produced no "
                "effects (threshold %s). verdict=%s users=%s attempted=%s skipped=%s "
                "errors=%s newest_owned_user_turn=%s. The loop is running but doing nothing.",
                loop, summary.get("zero_effect_streak"), summary.get("zero_effect_alert_after"),
                summary.get("verdict"), summary.get("users"), summary.get("attempted"),
                summary.get("skipped"), summary.get("errors"), age_txt,
            )
        return summary
    except Exception as _rec_exc:  # pragma: no cover - metrics must never break the loop
        logger.warning("memory_%s: metrics record failed (non-fatal): %s", loop, _rec_exc)
        return {
            "users": len(results) if results is not None else 0,
            "effects": {},
            "effect_count": None,
            "zero_effect_streak": None,
            "zero_effect_alert": False,
        }


async def _nightly_memory_pass():
    """The 03:00 body: the digest (skipped ONLY when tonight's night-window report says its own digest finished; any doubt runs it), then the evolution phases."""
    try:
        from memory_digest import run_nightly_digest_pass, window_digest_finished  # type: ignore[import]
        if await asyncio.to_thread(window_digest_finished):      # blocking file reads: off the event loop
            from memory_metrics import record_digest_skipped_by_window  # type: ignore[import]
            record_digest_skipped_by_window()
            logger.info("memory_digest: skipped - tonight's night window already ran the digest (its report says it finished)")
        else:
            # One cutoff instant for selection AND the input probe (see
            # run_nightly_digest_pass) — a turn landing mid-pass cannot make
            # the probe contradict selection.
            passed = await run_nightly_digest_pass()
            results, input_seen = passed["results"], passed["input_seen"]
            newest_age_h = passed["newest_turn_age_hours"]
            summary = _record_memory_loop(
                "digest", results, input_seen=input_seen, newest_turn_age_hours=newest_age_h,
            )
            logger.info(
                "memory_digest: nightly run complete — %d users processed, "
                "effect_count=%s, effects=%s, zero_effect_streak=%s, verdict=%s, "
                "attempted=%s, skipped=%s, errors=%s, input_seen=%s",
                summary["users"], summary.get("effect_count"), summary["effects"],
                summary.get("zero_effect_streak"), summary.get("verdict"),
                summary.get("attempted"), summary.get("skipped"), summary.get("errors"),
                input_seen,
            )
    except Exception as exc:
        logger.error("memory_digest: nightly loop error: %s", exc, exc_info=True)
    # Phase 6: Evolution NOTICE pass
    try:
        from evolution_notice import run_evolution_notice  # type: ignore[import]
        ev_result = await run_evolution_notice()
        logger.info("evolution_notice: phase 6 complete — %s", ev_result)
    except Exception as exc:
        logger.warning("evolution_notice: phase 6 error (non-fatal): %s", exc)
    # Phase 6b: Evolution MEASURE pass (close 48h monitoring windows)
    try:
        from evolution_notice import run_measure_phase  # type: ignore[import]
        measure_result = await run_measure_phase()
        logger.info("evolution_measure: phase 6b complete — %s", measure_result)
    except Exception as exc:
        logger.warning("evolution_measure: phase 6b error (non-fatal): %s", exc)


async def _memory_digest_loop():
    """Wait until 3am, then run LLM digest for all active users daily."""
    import datetime
    _attach_memory_loop_log_handler()
    # Initial delay: sleep until next 3am
    while True:
        now = datetime.datetime.now()
        next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += datetime.timedelta(days=1)
        delay_s = (next_run - now).total_seconds()
        logger.info("memory_digest: next run in %.0f minutes", delay_s / 60)
        await asyncio.sleep(delay_s)
        await _nightly_memory_pass()


def start_memory_digest_background():
    """Start the nightly memory digest loop (if not disabled)."""
    if os.environ.get("MEMORY_DIGEST_ENABLED", "true").lower() != "true":
        return None
    return asyncio.create_task(_memory_digest_loop(), name="memory_digest_nightly")


# ── Weekly memory consolidation (Sunday 04:00) ───────────────────────────────

async def _memory_consolidation_loop():
    """Sleep until the next Sunday 04:00, then run weekly consolidation.

    The consolidation pass merges near-duplicate memories, uses the LLM to
    resolve high-similarity contradictions, and soft-archives low-score
    stale rows. See ``memory_digest.run_weekly_consolidation`` for the
    full algorithm.
    """
    import datetime
    _attach_memory_loop_log_handler()
    while True:
        now = datetime.datetime.now()
        # weekday(): Monday=0 … Sunday=6
        days_ahead = (6 - now.weekday()) % 7
        next_run = (now + datetime.timedelta(days=days_ahead)).replace(
            hour=4, minute=0, second=0, microsecond=0
        )
        if next_run <= now:
            next_run += datetime.timedelta(days=7)
        delay_s = (next_run - now).total_seconds()
        logger.info(
            "memory_consolidation: next run %s (%.1f h)",
            next_run.isoformat(), delay_s / 3600,
        )
        await asyncio.sleep(delay_s)
        try:
            from memory_digest import run_weekly_consolidation_for_all  # type: ignore[import]
            results = await run_weekly_consolidation_for_all()
            summary = _record_memory_loop("consolidation", results)
            logger.info(
                "memory_consolidation: weekly run complete — %d users processed, "
                "effect_count=%s, effects=%s, zero_effect_streak=%s",
                summary["users"], summary.get("effect_count"), summary["effects"],
                summary.get("zero_effect_streak"),
            )
        except Exception as exc:
            logger.error("memory_consolidation: loop error: %s", exc, exc_info=True)


def start_memory_consolidation_background():
    """Start the Sunday 04:00 consolidation loop (if not disabled)."""
    if os.environ.get("MEMORY_CONSOLIDATION_ENABLED", "true").lower() != "true":
        return None
    return asyncio.create_task(
        _memory_consolidation_loop(), name="memory_consolidation_weekly"
    )


@router.get("/memory-loops/status")
async def get_memory_loops_status(user: dict = Depends(require_admin)):
    """Last-run, staleness AND zero-effect health for the two memory loops.

    Two independent unhealthy signals:

    * ``stale: true`` (including a loop that never ran this process) — a
      nightly/Sunday pass was MISSED.
    * ``zero_effect_alert: true`` — the loop ran on schedule and did NOTHING,
      ``zero_effect_streak`` times in a row. This is the signal that was
      missing when the digest processed zero users for ten consecutive nights
      while logging "nightly run complete"; staleness could never catch it
      because the runs were all on time.

    Top-level ``healthy`` + ``alerts`` roll both up so a human glancing at this
    endpoint sees "ran 10 times, did nothing 10 times" instead of a green tick.
    """
    from memory_metrics import memory_loop_health

    return memory_loop_health()


@router.get("/memory-reconcile/failopen-status")
async def get_reconcile_failopen_status(user: dict = Depends(require_admin)):
    """Fail-open-to-ADD rate for the shared ``reconcile_for_ingest`` chokepoint.

    ``sustained: true`` means reconciliation is repeatedly storing facts WITHOUT
    a supersession check (search timing out / empty / erroring) — under load
    that turns the memory store into a duplicate factory. The behaviour is
    unchanged by design (duplicates over lost facts); this only surfaces the
    tradeoff. Prometheus equivalent + PromQL alert rule live in
    ``docs/knowledge/incident-runbook.md`` (metric
    ``zoe_memory_reconcile_failopen_count`` on ``/metrics``).
    """
    from memory_metrics import reconcile_failopen_status

    return {"reconcile_failopen": reconcile_failopen_status()}


@router.post("/memories/consolidate")
async def trigger_memory_consolidation(
    user_id: Optional[str] = None,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Manually trigger the weekly consolidation pass.

    Admin-only when ``user_id`` differs from the caller or is ``all``.
    """
    from memory_digest import (
        run_weekly_consolidation,
        run_weekly_consolidation_for_all,
    )  # type: ignore[import]
    target_user = user_id or user["user_id"]
    is_admin = admin_role_or(user.get("role"), ("admin",))
    if target_user != user["user_id"] and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin role required to consolidate another user",
        )
    if user_id == "all" and is_admin:
        return {"results": await run_weekly_consolidation_for_all(db=db)}
    return await run_weekly_consolidation(target_user)


@router.post("/memories/digest")
async def trigger_memory_digest(
    user_id: Optional[str] = None,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Manually trigger the LLM memory digest for a user (or the requesting user)."""
    from memory_digest import run_memory_digest, run_digest_for_all_active_users  # type: ignore[import]
    target_user = user_id or user["user_id"]
    # Only admins can trigger digest for other users
    is_admin = admin_role_or(user.get("role"), ("admin",))
    if target_user != user["user_id"] and not is_admin:
        raise HTTPException(status_code=403, detail="Admin role required to digest another user")
    if user_id == "all" and is_admin:
        results = await run_digest_for_all_active_users(db=db)
        return {"results": results}
    result = await run_memory_digest(target_user, db=db)
    return result


@router.post("/run-digest")
async def trigger_run_digest(user: dict = Depends(get_current_user)):
    """Manually trigger full nightly dreaming cycle including evolution notice (admin only)."""
    if not admin_role_or(user.get("role"), ("admin",)):
        raise HTTPException(status_code=403, detail="Admin role required")
    from memory_digest import run_digest_for_all_active_users  # type: ignore[import]
    digest_results = await run_digest_for_all_active_users()
    ev_result: dict = {}
    measure_result: dict = {}
    try:
        from evolution_notice import run_evolution_notice, run_measure_phase  # type: ignore[import]
        ev_result = await run_evolution_notice()
        measure_result = await run_measure_phase()
    except Exception as exc:
        ev_result = {"error": str(exc)}
    return {
        "digest": {"users_processed": len(digest_results)},
        "evolution_notice": ev_result,
        "evolution_measure": measure_result,
    }


@router.post("/agent-sync")
async def trigger_agent_sync(user: dict = Depends(get_current_user)):
    """Regenerate ZOE_SELF.md and distribute to all agents (OpenClaw, Hermes, compact).

    Admin-only. Runs the same sync as Phase 5 of the Sunday dreaming cycle.
    Also hot-reloads Multica autopilot schedules into APScheduler.
    """
    if not admin_role_or(user.get("role"), ("admin",)):
        raise HTTPException(status_code=403, detail="Admin role required")
    from agent_sync import run_agent_sync  # type: ignore[import]
    result = await run_agent_sync()

    # Hot-reload Multica autopilot schedules so cron edits in Multica UI take
    # effect without a service restart.
    try:
        from multica_autopilot_sync import sync_autopilots_from_multica  # type: ignore[import]
        from proactive.scheduler import get_scheduler
        n = await sync_autopilots_from_multica(get_scheduler())
        if isinstance(result, dict):
            result["multica_autopilots"] = {"jobs_registered": n}
    except Exception as _aps_exc:
        logger.warning("agent-sync: Multica autopilot sync failed (non-fatal): %s", _aps_exc)
        if isinstance(result, dict):
            result["multica_autopilots"] = {"error": str(_aps_exc)}

    return result


# ── A2A Agent Card ────────────────────────────────────────────────────────────

# No auth required — the card is public identity info (A2A spec §2.1).
# Exposes only capability metadata, not any user data or secrets.

_agent_card_router = APIRouter(prefix="/api/agent", tags=["agent"])


def _build_agent_card() -> dict:
    """Build an A2A v1.0 compliant agent card for Zoe."""
    from pathlib import Path as _Path

    base_url = os.environ.get("ZOE_BASE_URL", "http://localhost:8000").rstrip("/")

    # Count only the tools registered with the MCP server (not all internal tools).
    mcp_tool_count = 0
    try:
        from mcp_server import TOOLS as _mcp_tools  # type: ignore[import]
        mcp_tool_count = len(_mcp_tools)
    except Exception:
        # Fall back to CAPABILITIES.md line count if mcp_server is unavailable
        if True:
            try:
                from agent_sync import read_capabilities_snapshot as _read_caps
                content = _read_caps()
                import re as _re
                tool_lines = [l for l in content.splitlines() if l.startswith("- `")]
                mcp_tool_count = len(tool_lines)
            except Exception:
                pass

    # Runtime health from module-level dict (populated at startup)
    from main import _RUNTIME_HEALTH  # type: ignore[import]

    skills = []
    try:
        from mcp_server import TOOLS as _mcp_tools  # type: ignore[import]

        for spec in _mcp_tools:
            tool_name = spec.get("name", "tool")
            skills.append(
                {
                    "id": tool_name,
                    "name": tool_name.replace("_", " ").title(),
                    "description": (spec.get("description") or "")[:500],
                    "inputModes": ["text", "data"],
                    "outputModes": ["text", "data"],
                }
            )
    except Exception:
        skills = []

    agent_tiers = [
        {"tier": 0, "name": "intent_router", "latency_ms": "<10", "model": "regex", "status": "online"},
        {
            "tier": 1,
            "name": "zoe_agent",
            "model": os.environ.get("ZOE_LOCAL_MODEL", "Gemma 4 E4B-QAT"),
            "status": "online" if _RUNTIME_HEALTH.get("local_llm") else "offline",
        },
    ]

    return {
        "a2aVersion": "1.0",
        "name": "Zoe",
        "version": "2.0",
        "url": base_url,
        "description": (
            "Personal AI companion with persistent memory, voice, home automation, "
            "web capabilities, and a proactive open-loops engine for Zoe-level continuity."
        ),
        "provider": {
            "name": "Zoe",
            "url": base_url,
        },
        "authentication": {
            "schemes": ["Bearer", "ApiKey"],
            "apiKeyHeaders": ["X-Session-ID", "X-Device-Token"],
        },
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text", "data"],
        "skills": skills,
        "agent_tiers": agent_tiers,
        "mcp_tools": mcp_tool_count,
        "protocols": ["MCP", "ACP", "A2A"],
        "endpoints": {
            "chat": "/api/chat/",
            "health": "/api/system/health",
            "a2a_card": "/api/agent/card",
            "a2a_tasks": "/api/agent/tasks",
            "a2a_tasks_stream": "/api/agent/tasks/stream",
        },
    }


@_agent_card_router.get("/card")
async def agent_card():
    """A2A v1.0 agent identity card — public capability advertisement."""
    return _build_agent_card()


class _A2ATaskRequest(BaseModel):
    task: str
    caller: str = "unknown"
    session_id: str | None = None
    context: dict | None = None
    stream: bool = False


class _EngineeringTaskRequest(BaseModel):
    task: str
    title: str | None = None


class _EngineeringGuardRunRequest(BaseModel):
    packet_only: bool = False


@_agent_card_router.post("/tasks/stream")
async def a2a_task_stream(body: _A2ATaskRequest, user: dict = Depends(get_a2a_caller)):
    """A2A streaming task — returns AG-UI SSE events (same format as /api/chat/).

    Dedicated endpoint avoids the 307 redirect issue where some A2A clients
    lose Authorization headers when following redirects.
    """
    from fastapi.responses import StreamingResponse
    import urllib.parse as _up

    user_id = user.get("user_id", "a2a-agent")
    session_id = body.session_id or f"a2a-{body.caller}-{__import__('uuid').uuid4().hex[:8]}"

    async def _stream():
        import panel_principal as _pp

        _pp._note_actor({"user_id": user_id})      # the action doors (music, home): who acts (an outside agent is no one on the roster)
        # locked_chat_stream, NOT chat_stream_generator: `session_id` here is
        # CALLER-SUPPLIED (body.session_id, above), so two A2A agents — or one
        # retrying agent — can drive the same session concurrently. The per-session
        # lock is what keeps a turn's persist and its own replay-window load
        # adjacent; interleaving them makes the seam count a turn twice and decay
        # every seeded tool a turn early. Same acquisition, timeout and
        # `session_busy` error path as /api/chat/. See routers/chat.py.
        from routers.chat import locked_chat_stream  # type: ignore[import]
        _a2a_user = {
            "user_id": user_id,
            "role": user.get("role", "agent"),
            "username": user.get("username", f"a2a:{body.caller}"),
        }
        async for chunk in locked_chat_stream(
            body.task,
            session_id,
            _a2a_user,
        ):
            yield chunk

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "X-A2A-Session-ID": session_id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@_agent_card_router.get("/tasks")
async def list_agent_tasks(
    limit: int = 20,
    status: Literal["running", "pending", "done", "error", "blocked"] | None = None,
    user: dict = Depends(get_current_user),
):
    """List recent background tasks for the current user."""
    from db_pool import get_db_ctx as _get_pg_db

    user_id = user.get("user_id", "")
    if limit < 1 or limit > 100:
        limit = 20

    def _ts(val):
        return val.isoformat() if hasattr(val, "isoformat") else val

    try:
        async with _get_pg_db() as db:
            if status:
                rows = await db.fetch(
                    "SELECT id, task, status, created_at, completed_at, multica_issue_id "
                    "FROM background_tasks WHERE user_id=$1 AND status=$2 "
                    "ORDER BY created_at DESC LIMIT $3",
                    user_id, status, limit,
                )
            else:
                rows = await db.fetch(
                    "SELECT id, task, status, created_at, completed_at, multica_issue_id "
                    "FROM background_tasks WHERE user_id=$1 "
                    "ORDER BY created_at DESC LIMIT $2",
                    user_id, limit,
                )
    except Exception as exc:
        logger.error("list_agent_tasks DB error for user=%s: %s", user_id, exc)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    return {
        "tasks": [
            {
                "task_id": str(r["id"]),
                "task": r["task"],
                "status": r["status"],
                "created_at": _ts(r["created_at"]),
                "completed_at": _ts(r["completed_at"]),
                "multica_issue_id": r["multica_issue_id"],
            }
            for r in rows
        ]
    }


@_agent_card_router.get("/tasks/{task_id}")
async def a2a_task_result(task_id: str, user: dict = Depends(get_a2a_caller)):
    """Poll for the result of a previously submitted A2A task."""

    from db_pool import get_db_ctx as _get_pg_db

    # task IDs are SERIAL integers; reject non-numeric IDs immediately.
    try:
        task_id_int = int(task_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        async with _get_pg_db() as db:
            row = await db.fetchrow(
                "SELECT id, user_id, task, status, result, created_at, completed_at "
                "FROM background_tasks WHERE id=$1",
                task_id_int,
            )
    except Exception as exc:
        logger.error("a2a_task_result DB error for task_id=%s: %s", task_id, exc)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    caller_user_id = user.get("user_id", "")
    # A2A agents (role=agent) can read any task; session users only see their own
    if user.get("role") != "agent" and not admin_role_or(user.get("role"), ("admin",)) and row["user_id"] != caller_user_id:
        raise HTTPException(status_code=403, detail="Not your task")

    def _ts(val):
        return val.isoformat() if hasattr(val, "isoformat") else val

    return {
        "task_id": task_id,
        "status": row["status"],
        "task": row["task"],
        "result": row["result"],
        "created_at": _ts(row["created_at"]),
        "completed_at": _ts(row["completed_at"]),
    }


# ── Engineering board (Multica SoT + Kanban execution) ────────────────────────

@_agent_card_router.post("/engineering/tasks")
async def create_engineering_workflow_task(
    body: _EngineeringTaskRequest,
    user: dict = Depends(require_admin),
):
    """Add a Hermes-assigned Multica issue and dispatch it to the Kanban seam."""
    from executor_registry import dispatch_issue  # type: ignore[import]
    from multica_client import MULClient, get_engineering_multica_agent_id  # type: ignore[import]

    client = MULClient()
    if not client.is_configured():
        return {"ok": False, "reason": "Multica not configured"}
    issue = await client.create_issue(
        title=(body.title or body.task)[:120],
        description=body.task,
        priority="medium",
        assignee_id=get_engineering_multica_agent_id(),
        assignee_type="agent",
    )
    dispatch = await dispatch_issue(issue) if isinstance(issue, dict) and issue.get("id") else None
    return {"ok": True, "issue": issue, "dispatch": dispatch}


@_agent_card_router.get("/engineering/tasks")
async def list_engineering_workflow_tasks(
    limit: int = 20,
    status: str | None = None,
    user: dict = Depends(require_admin),
):
    """Status view: Hermes-assigned Multica issues with journaled driver state."""
    from executor_registry import poll_ref  # type: ignore[import]
    from multica_client import MULClient, get_engineering_multica_agent_id  # type: ignore[import]

    client = MULClient()
    if not client.is_configured():
        return {"tasks": []}
    hermes_id = str(get_engineering_multica_agent_id())
    statuses = [status] if status in ("todo", "in_progress", "in_review", "done") else ["in_progress", "todo"]
    tasks: list[dict] = []
    for st in statuses:
        for issue in await client.list_issues(status=st) or []:
            if str(issue.get("assignee_id") or "") != hermes_id:
                continue
            if (issue.get("title") or "").lower().startswith("autopilot:"):
                continue
            chain = await poll_ref(f"multica:{issue.get('id')}", issue=issue)
            tasks.append({
                "issue_id": issue.get("id"),
                "identifier": issue.get("identifier"),
                "title": issue.get("title"),
                "multica_status": st,
                "chain_status": chain.get("status") if chain.get("found") else None,
                "phases": chain.get("phases"),
                "pr_url": chain.get("pr_url"),
                "blocker": chain.get("blocker"),
            })
            if len(tasks) >= limit:
                return {"tasks": tasks}
    return {"tasks": tasks}


@_agent_card_router.get("/engineering/guard/{pr_number}")
async def get_engineering_guard(pr_number: int, user: dict = Depends(require_admin)):
    """PR-keyed Greptile grep-loop guard state."""
    from greploop_guard import read_observed_guard_state

    return {"ok": True, "pr_number": pr_number, "state": read_observed_guard_state(pr_number)}


@_agent_card_router.post("/engineering/guard/{pr_number}/once")
async def run_engineering_guard_once(
    pr_number: int,
    body: _EngineeringGuardRunRequest | None = None,
    user: dict = Depends(require_admin),
):
    from greploop_guard import GuardError, run_guard_once

    try:
        return await run_guard_once(pr_number, packet_only=bool(body.packet_only if body else False))
    except GuardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@_agent_card_router.post("/engineering/guard/{pr_number}/packet")
async def build_engineering_guard_packet(pr_number: int, user: dict = Depends(require_admin)):
    from greploop_guard import GuardError, run_guard_once

    try:
        return await run_guard_once(pr_number, packet_only=True)
    except GuardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Agent runtimes ────────────────────────────────────────────────────────────
# (The peer-agent registry, /delegate, /squad and /peers/{name}/card are gone: their only peers were the
# retired Hermes/OpenClaw - root AGENTS.md "Engineering agents".)

@_agent_card_router.get("/runtimes")
async def get_agent_runtimes():
    """Return live runtime health for all agent endpoints with last-probe timestamp."""
    from main import _RUNTIME_HEALTH, _RUNTIME_LAST_PROBED  # type: ignore[import]
    return {
        "last_probed": _RUNTIME_LAST_PROBED or None,
        "refresh_interval_s": 300,
        "runtimes": {
            "local_llm": {
                "port": 11434,
                "description": "llama-server (Gemma 4 E4B-QAT, fast-path agent)",
                "online": _RUNTIME_HEALTH.get("local_llm", False),
            },
        },
    }


# ── Cost tracking + LLM stats ────────────────────────────────────────────────

@_agent_card_router.get("/costs")
async def get_agent_costs(
    period: str = "30d",
    user: dict = Depends(require_admin),
):
    """Per-agent cost rollup for the given period (7d, 30d, 90d)."""
    import time as _time
    from db_pool import get_db_ctx as _get_pg_db

    days = {"7d": 7, "30d": 30, "90d": 90}.get(period, 30)
    cutoff = _time.time() - days * 86400

    async with _get_pg_db() as db:
        rows = await db.fetch(
            """SELECT agent_name, model,
                      SUM(input_tokens) as input_tokens,
                      SUM(output_tokens) as output_tokens,
                      SUM(estimated_cost_usd) as total_cost_usd,
                      COUNT(*) as events
               FROM agent_cost_events
               WHERE ts >= $1
               GROUP BY agent_name, model
               ORDER BY total_cost_usd DESC""",
            cutoff,
        )
    return {
        "period": period,
        "agents": [
            {
                "agent_name": r["agent_name"],
                "model": r["model"],
                "input_tokens": r["input_tokens"],
                "output_tokens": r["output_tokens"],
                "total_cost_usd": round(float(r["total_cost_usd"]), 6),
                "events": r["events"],
            }
            for r in rows
        ],
    }


@_agent_card_router.get("/llm-stats")
async def get_llm_stats(
    period: str = "7d",
    user: dict = Depends(require_admin),
):
    """Per-tier LLM call stats for the given period."""
    import time as _time
    from db_pool import get_db_ctx as _get_pg_db

    days = {"7d": 7, "30d": 30}.get(period, 7)
    cutoff = _time.time() - days * 86400

    async with _get_pg_db() as db:
        rows = await db.fetch(
            """SELECT agent_tier, model,
                      COUNT(*) as calls,
                      AVG(latency_ms) as avg_latency_ms,
                      SUM(prompt_tokens) as total_prompt_tokens,
                      SUM(completion_tokens) as total_completion_tokens,
                      SUM(estimated_cost_usd) as total_cost_usd
               FROM llm_call_log
               WHERE ts >= $1
               GROUP BY agent_tier, model
               ORDER BY calls DESC""",
            cutoff,
        )
    return {
        "period": period,
        "tiers": [
            {
                "agent_tier": r["agent_tier"],
                "model": r["model"],
                "calls": r["calls"],
                "avg_latency_ms": round(float(r["avg_latency_ms"] or 0), 1),
                "total_prompt_tokens": r["total_prompt_tokens"],
                "total_completion_tokens": r["total_completion_tokens"],
                "total_cost_usd": round(float(r["total_cost_usd"] or 0), 6),
            }
            for r in rows
        ],
    }


@_agent_card_router.get("/board")
async def get_agent_board(user: dict = Depends(get_current_user)):  # noqa: ARG001 - auth-only
    """Return Multica engineering ticket state for AG-UI display.

    Falls back gracefully if Multica is not configured or unavailable.
    """
    try:
        from executor_registry import poll_ref  # type: ignore[import]
        from multica_client import MULClient, get_engineering_multica_agent_id  # type: ignore[import]

        client = MULClient()
        if not client.is_configured():
            return {"active": [], "groups": {}, "available": False, "reason": "Multica not configured"}

        statuses = ("backlog", "todo", "in_progress", "blocked", "in_review")
        hermes_id = str(get_engineering_multica_agent_id())
        groups: dict[str, list[dict]] = {status: [] for status in statuses}
        active: list[dict] = []
        hermes_issues: list[dict] = []

        status_results = await asyncio.gather(
            *(client.list_issues(status=status) for status in statuses),
            return_exceptions=True,
        )
        for status, issues_or_exc in zip(statuses, status_results):
            if isinstance(issues_or_exc, Exception):
                continue
            for issue in issues_or_exc or []:
                enriched = dict(issue)
                try:
                    from multica_ticket_contract import parse_ticket_block

                    ticket = parse_ticket_block(issue.get("description") or "")
                except Exception:
                    ticket = {}
                enriched["phase"] = ticket.get("phase")
                enriched["blocker"] = ticket.get("blocked_reason")
                enriched["pr_url"] = ticket.get("pr_url")
                enriched["child_count"] = len(ticket.get("child_issue_ids") or [])
                if status in {"in_progress", "blocked", "in_review"} and str(issue.get("assignee_id") or "") == hermes_id:
                    hermes_issues.append(enriched)
                groups[status].append(enriched)
                if status in {"in_progress", "in_review"}:
                    active.append(enriched)

        async def enrich_chain(issue: dict) -> None:
            try:
                chain = await poll_ref(f"multica:{issue.get('id')}", issue=issue)
            except Exception as exc:
                issue["chain_error"] = str(exc)
                return
            issue["chain"] = chain
            pipeline = chain.get("pipeline") if isinstance(chain, dict) else None
            if isinstance(pipeline, dict):
                issue["phase"] = pipeline.get("phase")
                issue["needs_split"] = pipeline.get("needs_split")
                issue["split_packet"] = pipeline.get("split_packet")
            issue["blocker"] = chain.get("blocker") if isinstance(chain, dict) else None
            issue["pr_url"] = chain.get("pr_url") if isinstance(chain, dict) else None

        if hermes_issues:
            await asyncio.gather(*(enrich_chain(issue) for issue in hermes_issues))

        return {"active": active, "groups": groups, "available": True}
    except ImportError:
        return {"active": [], "groups": {}, "available": False, "reason": "Multica client not installed"}
    except Exception as exc:
        return {"active": [], "groups": {}, "available": False, "reason": str(exc)}


@_agent_card_router.post("/board/approve")
async def board_approve(task_id: str, user: dict = Depends(require_admin)):
    """Create a Hermes-assigned Multica issue and dispatch it via the executor seam."""
    try:
        from multica_client import MULClient, get_engineering_multica_agent_id  # type: ignore[import]
        from executor_registry import dispatch_issue  # type: ignore[import]

        client = MULClient()
        if not client.is_configured():
            return {"ok": False, "reason": "Multica not configured — route via Hermes manually"}

        issue = await client.create_issue(
            title=f"Task: {task_id}",
            description=f"Approved via Zoe chat. Task ID: {task_id}",
            priority="medium",
            assignee_id=get_engineering_multica_agent_id(),
            assignee_type="agent",
        )
        issue_id = issue.get("id") if isinstance(issue, dict) else None
        dispatch = None
        if issue_id:
            dispatch = await dispatch_issue(issue)
        return {"ok": True, "issue": issue, "dispatch": dispatch}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


@_agent_card_router.post("/board/review")
async def board_review(task_id: str, user: dict = Depends(get_current_user)):
    """Create a Multica board issue unassigned for human review."""
    try:
        from multica_client import MULClient  # type: ignore[import]
        client = MULClient()
        if not client.is_configured():
            return {"ok": False, "reason": "Multica not configured"}
        issue = await client.create_issue(
            title=f"Task (review): {task_id}",
            description=f"Queued for review. Task ID: {task_id}",
            priority="low",
        )
        return {"ok": True, "issue": issue}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


# No ``/board/cancel``: it answered "cancelled" and did nothing. Nothing reaches Multica before
# "Start now" / "Review first", so ignoring the chat card IS the cancel.


def _multica_webhook_dispatch_allowed(request: Request) -> bool:
    """Return True when a webhook is allowed to start code-changing work."""
    secret = os.environ.get("MULTICA_WEBHOOK_SECRET", "").strip()
    if not secret:
        return False
    auth = request.headers.get("authorization", "")
    token = request.headers.get("x-multica-webhook-token", "")
    return (
        hmac.compare_digest(auth, f"Bearer {secret}")
        or hmac.compare_digest(token, secret)
    )


async def _require_multica_webhook_secret(request: Request) -> None:
    """``MULTICA_WEBHOOK_SECRET`` before the body is read or anything written (unset = 401).
    Fix 2026-10-18: it was checked only before a DISPATCH, so anyone could flip
    ``evolution_proposals.status``. The only sender (``multica_webhook_emitter``) sends it."""
    if not _multica_webhook_dispatch_allowed(request):
        raise HTTPException(status_code=401, detail="webhook secret required")


_BOARD_STATUSES = ("in_progress", "done", "cancelled")


async def _board_status_to_queue(db, multica_issue_id: str, board_status: str) -> int:
    """The Multica board moved an issue: the linked proposals follow through the queue legal moves only (``evolution_queue``).
    in_progress -> approved (a decision; the proposal stays open); done -> applied, then kept (the maintainer PR landed);
    cancelled -> rejected while open, reverted once applied. A move the queue refuses is logged and skipped, never forced.
    Struggle proposals are never board-linked. Returns the number of proposals moved."""
    import evolution_queue as eq  # type: ignore[import]

    rows = await db.fetch(
        "SELECT id, status, decision FROM evolution_proposals WHERE multica_issue_id=$1 AND source <> 'struggle'",
        multica_issue_id,
    )
    moved = 0
    for r in rows:
        pid, st = r["id"], r["status"]
        try:
            if board_status == "in_progress":
                if st in eq.OPEN and r["decision"] != "approved":
                    await eq.decide(db, pid, "approved", actor="multica:board")
                    moved += 1
            elif board_status == "done":
                # ONE transaction: applied -> kept lands together or not at all (a refused second move takes the first back)
                async with eq.atomic(db):
                    if st in eq.OPEN:
                        await eq.transition(db, pid, "applied", actor="multica:board", frm=st, note="board: done")
                        st = "applied"
                    if st in ("applied", "canary"):
                        await eq.transition(db, pid, "kept", actor="multica:board", frm=st, note="board: done")
                        moved += 1
            elif board_status == "cancelled":
                to = "rejected" if st in eq.OPEN else ("reverted" if st in eq.LANDED else None)
                if to:
                    await eq.transition(db, pid, to, actor="multica:board", frm=st, note="board: cancelled")
                    moved += 1
        except eq.QueueError as exc:
            logger.warning("Multica webhook: proposal %s not moved (%s): %s", pid, board_status, exc)
    return moved


@_agent_card_router.post("/board/webhook", dependencies=[Depends(_require_multica_webhook_secret)])
async def multica_webhook(request: Request):
    """Receive Multica webhook events and update evolution proposal status."""
    try:
        payload = await request.json()
        event = payload.get("event", "")
        issue = payload.get("issue", {})

        if event == "issue.status_changed" and issue:
            logger.info(
                "Multica webhook: %s issue=%s status=%s",
                event, issue.get("identifier"), issue.get("status"),
            )
            # If the issue maps to an evolution proposal, sync status back
            multica_issue_id = issue.get("id")
            new_status = issue.get("status", "")
            if multica_issue_id and new_status in _BOARD_STATUSES:
                try:
                    from db_pool import get_db_ctx as _get_pg_db  # type: ignore[import]
                    async with _get_pg_db() as db:
                        moved = await _board_status_to_queue(db, multica_issue_id, new_status)
                        logger.info(
                            "Multica webhook: synced proposal multica_id=%s board=%s moved=%d",
                            multica_issue_id, new_status, moved,
                        )
                except Exception as db_exc:
                    logger.warning("Multica webhook DB sync error: %s", db_exc)

        elif event == "issue.assigned" and issue:
            logger.info(
                "Multica webhook: %s issue=%s assignee=%s",
                event, issue.get("identifier"), issue.get("assignee_id"),
            )
            from multica_client import get_engineering_multica_agent_id  # type: ignore[import]

            if str(issue.get("assignee_id") or "") == get_engineering_multica_agent_id():
                if not _multica_webhook_dispatch_allowed(request):
                    logger.warning(
                        "Multica webhook: skipped Hermes dispatch for issue=%s; webhook dispatch auth missing",
                        issue.get("identifier") or issue.get("id"),
                    )
                    return {"ok": True, "dispatched": False, "reason": "dispatch auth required"}
                try:
                    from executor_registry import dispatch_issue  # type: ignore[import]

                    if str(issue.get("id") or ""):
                        result = await dispatch_issue(issue)
                        return {"ok": True, "dispatched": bool(result.get("ok")), "dispatch": result}
                except Exception as dispatch_exc:
                    logger.warning("Multica webhook: Hermes dispatch failed: %s", dispatch_exc)

        elif event == "issue.created" and issue:
            logger.info(
                "Multica webhook: new issue %s — %s",
                issue.get("identifier"), issue.get("title", "")[:80],
            )

        return {"ok": True}
    except Exception as exc:
        logger.warning("Multica webhook error: %s", exc)
        return {"ok": False, "error": str(exc)}


# ── Evolution proposals ───────────────────────────────────────────────────────

@_agent_card_router.get("/evolution/proposals")
async def get_evolution_proposals(
    status: str = "pending",
    limit: int = 20,
    user: dict = Depends(get_current_user),
):
    """List evolution proposals by status. Takes the pre-0062 names (pending|approved|deployed|validated|failed|rejected; pending =
    open and undecided, approved = open and approved) or the queue names (proposed|probed|applied|canary|kept|reverted|rejected).
    ``status`` in the answer is the legacy name (this API and its readers predate the queue), ``queue_status`` the queue one. The
    struggle detector proposals are decided at /api/system/struggles/proposals and are not listed here. An unknown status lists
    nothing."""
    from db_pool import get_db_ctx as _get_pg_db
    import evolution_queue as _eq  # type: ignore[import]

    if status in _eq.LEGACY_STATUS:
        q_statuses, q_decision = _eq.LEGACY_STATUS[status]
    elif status in _eq.STATUSES:
        q_statuses, q_decision = (status,), None
    else:
        return {"proposals": [], "count": 0}
    args: list = [limit, *q_statuses]
    marks = ", ".join(f"${i}" for i in range(2, 2 + len(q_statuses)))
    by_decision = ""
    if q_decision is not None:
        args.append(q_decision)
        by_decision = f" AND decision=${len(args)}"
    async with _get_pg_db() as db:
        rows = await db.fetch(
            """SELECT id, type, title, description, evidence, target_patterns,
                      status, decision, multica_issue_id, proposed_at, reviewed_at, deployed_at,
                      validation_result, next_review_at
               FROM evolution_proposals
               WHERE status IN (""" + marks + """) AND source <> 'struggle'""" + by_decision + """
               ORDER BY proposed_at DESC
               LIMIT $1""",
            *args,
        )
    return {
        "proposals": [
            {
                "id": r["id"],
                "type": r["type"],
                "title": r["title"],
                "description": r["description"],
                "evidence": r["evidence"],
                "status": _eq.legacy_status(r["status"], r["decision"]),
                "queue_status": r["status"],
                "proposed_at": r["proposed_at"],
            }
            for r in rows
        ],
        "count": len(rows),
    }


@_agent_card_router.post("/evolution/proposals/{proposal_id}/action")
async def evolution_proposal_action(
    proposal_id: str,
    body: dict,
    user: dict = Depends(require_admin),
):
    """Act on an evolution proposal: approve|reject|defer.

    ADMIN ONLY. Approving is a privileged state change even when auto-execution
    is gated separately: it marks a self-modification proposal as sanctioned, and
    an approved+executable proposal is what the board lane implements and merges.
    Previously this took `get_current_user`, so any authenticated caller (and the
    unauthenticated default identity) could persist status='approved'.

    On approve (conditional, decided by may_auto_execute):
      * review-only proposals — sync/update a Multica DISPLAY issue; nothing is
        executed.
      * admin-approved EXECUTABLE proposals (autonomy contract allows it) — skip
        the display sync entirely and bridge the proposal
        to the board runner's lane (todo issue -> Omnigent -> gated PR -> merge).
        Re-approval NEVER re-enqueues: any prior board issue (even a failed one)
        is returned as-is unless the body carries an explicit `retry: true`, and
        even then only failed (blocked/cancelled) runs are retried.
    On reject: archives the proposal.
    On defer: snoozes for 7 days.
    """
    import time as _time
    action = body.get("action", "")
    reason = body.get("reason", "")

    if action not in ("approve", "reject", "defer", "deploy"):
        raise HTTPException(status_code=400, detail="action must be approve|reject|defer|deploy")

    from db_pool import get_db_ctx as _get_pg_db

    async with _get_pg_db() as db:
        rows = await db.fetch(
            "SELECT * FROM evolution_proposals WHERE id=$1", proposal_id
        )
        if not rows:
            raise HTTPException(status_code=404, detail="Proposal not found")
        proposal = dict(rows[0])
        import evolution_queue as _eq  # type: ignore[import]  # every status / decision write goes through the queue
        _actor = str(user.get("user_id") or user.get("username") or "admin")[:80]
        if proposal.get("source") == "struggle":
            raise HTTPException(status_code=409, detail="struggle proposals are decided at /api/system/struggles/proposals")

        if action == "approve":
            if proposal.get("status") in ("rejected", "reverted") and body.get("retry") is True:
                # the explicit retry of a failed board run (cancelled on the board = rejected / reverted here): a REOPEN, the one
                # legal way back to an open proposal; the bridge below then decides whether a new run is enqueued
                try:
                    await _eq.transition(db, proposal_id, "proposed", actor=_actor, note="reopened for retry")
                except _eq.QueueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                proposal["status"] = "proposed"
            if proposal.get("status") not in _eq.OPEN:
                raise HTTPException(
                    status_code=409,
                    detail=f"proposal is {proposal.get('status')}: only an open proposal can be approved",
                )
            # Decide auto-execution ONCE, up front (admin + execution gate,
            # fail-closed), so the REST display-sync below can be skipped for
            # auto-executing proposals.
            from proposal_board_bridge import may_auto_execute  # type: ignore[import]
            _allowed, _exec_reason = may_auto_execute(user, proposal)

            existing_multica_id = proposal.get("multica_issue_id")
            multica_issue_id = existing_multica_id
            # Sync a Multica DISPLAY issue ONLY for review-only proposals. An
            # auto-executing proposal's issue is owned by the board runner (its
            # status flows todo→in_progress→done); calling
            # update_multica_issue_on_proposal_status_change('approved'→in_progress)
            # here — especially on a RE-approve, when multica_issue_id is already
            # the board issue — would clobber that real board status.
            if not _allowed:
                try:
                    from multica_client import (  # type: ignore[import]
                        sync_evolution_proposal_to_multica,
                        update_multica_issue_on_proposal_status_change,
                    )
                    if existing_multica_id:
                        # Issue already created by run_evolution_notice — update status.
                        # NEVER for a board-lane issue: 'approved'→in_progress would
                        # silently RESUME a cancelled/blocked autonomous run from this
                        # review-only path, bypassing the bridge's explicit-retry gate
                        # (a previously-executable proposal whose gate now blocks lands
                        # here with multica_issue_id = the real board issue). Unknown
                        # provenance (probe failure) also skips — fail toward NOT
                        # touching an issue we can't classify.
                        _display_issue = False
                        try:
                            from proposal_board_bridge import is_board_lane_issue  # type: ignore[import]
                            _display_issue = not await is_board_lane_issue(
                                existing_multica_id, proposal_id
                            )
                        except Exception as _pe:  # noqa: BLE001
                            logger.warning(
                                "evolution_approve: cannot classify issue %s (%s) — "
                                "skipping display-status update", existing_multica_id, _pe,
                            )
                        if _display_issue:
                            await update_multica_issue_on_proposal_status_change(
                                existing_multica_id, "approved"
                            )
                    else:
                        # Create issue now (proposal pre-dates the sync or created outside NOTICE)
                        new_id = await sync_evolution_proposal_to_multica(
                            proposal_id=proposal_id,
                            title=proposal["title"],
                            description=proposal["description"],
                            evidence=proposal.get("evidence", ""),
                            proposal_type=proposal.get("type", "intent_pattern"),
                            contract_snapshot=proposal.get("target_patterns"),
                        )
                        if new_id:
                            multica_issue_id = new_id
                            await update_multica_issue_on_proposal_status_change(new_id, "approved")
                except Exception as exc:
                    logger.warning("Could not sync Multica for proposal %s: %s", proposal_id, exc)

            if _allowed:
                # Auto-exec path: do NOT re-write the prior multica_issue_id here —
                # it is a REST display/phantom id about to be superseded. The
                # bridge's link update below is the sole writer of the board issue
                # id, so a link failure leaves the ORIGINAL value (flagged via
                # dispatch.warning) instead of a freshly-written stale one.
                # Conditional on the autonomy contract the gate ACTUALLY checked:
                # a concurrent write to autonomy_class/approval_required between the
                # SELECT and here would decouple "what the gate authorized" from
                # "what was persisted" (TOCTOU). 0 rows → the contract moved under
                # us → refuse rather than execute on a stale authorization.
                # the decision is recorded only while the autonomy contract the gate read still holds (the queue
                # compare-and-swap); 0 rows means it moved under us, so refuse rather than execute on a stale authorization
                try:
                    await _eq.decide(
                        db, proposal_id, "approved", actor=_actor,
                        guard={"autonomy_class": proposal.get("autonomy_class"),
                               "approval_required": proposal.get("approval_required")},
                    )
                except _eq.Conflict:
                    raise HTTPException(
                        status_code=409,
                        detail="Proposal's autonomy contract changed during approval — re-read and retry",
                    )
            else:
                # ONE transaction: the approval and its board link land together or not at all. The detail column goes first,
                # then the queue write (decide), the lock order the rest of the queue takes; a Conflict rolls the link back.
                try:
                    async with _eq.atomic(db):
                        await db.execute(
                            "UPDATE evolution_proposals SET multica_issue_id=$1 WHERE id=$2",
                            multica_issue_id, proposal_id,
                        )
                        await _eq.decide(db, proposal_id, "approved", actor=_actor)
                except _eq.Conflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Land the approved proposal on the board runner's PROVEN lane.
            # The old executor_registry.dispatch_issue path went to the Kanban
            # PHASE pipeline whose consumer (Hermes / the Flue live-runner) is
            # retired — so proposals stranded, reaching no live executor
            # (docs/architecture/multica-executor-migration.md §6). The board
            # runner instead claims 'todo' issues from its workspace and drives
            # them through Omnigent end-to-end; proven on proposal 631f4b5e
            # (bridge -> issue #6112 -> PR #1555 merged). The issue body is built
            # from the proposal's OWN fields only (never caller text).
            # Auto-executing a proposal means Zoe autonomously writes and (via the
            # greploop gate) MERGES her own code. That is gated on TWO fail-closed
            # controls, both required, before the bridge is allowed to run:
            #   1. AUTHORIZATION — the approver must hold the admin role. A plain
            #      authenticated (or the unauthenticated-default) user must not be
            #      able to trigger autonomous code execution.
            #   2. EXECUTION GATE — evaluate_execution_gate must allow it (executable
            #      autonomy_class + satisfied approval_required). Proposals without a
            #      populated autonomy contract fail closed and are NOT auto-executed.
            # Reuse the decision computed up front (_allowed/_exec_reason) — the
            # REST display-sync above already depended on it.
            _dispatch = None
            if not _allowed:
                # A review-only approval is a SUCCESS, not an execution failure —
                # ok reflects the dispatch outcome; auto_executed=False + reason
                # convey that nothing was (intentionally) executed.
                _dispatch = {"ok": True, "auto_executed": False, "reason": _exec_reason}
                logger.info(
                    "evolution_approve: proposal %s approved but NOT auto-executed (%s)",
                    proposal_id, _exec_reason,
                )
            else:
                try:
                    from proposal_board_bridge import create_board_issue_for_proposal  # type: ignore[import]
                    from executors.executor_queue_backend import get_pool  # type: ignore[import]

                    prop_row = {
                        "id": proposal_id,
                        "title": proposal["title"],
                        "description": proposal["description"],
                        "evidence": proposal.get("evidence"),
                        "multica_issue_id": multica_issue_id,
                    }
                    pool = await get_pool()
                    async with pool.acquire() as _mconn:
                        # retry=true in the request body is the ONLY way a prior
                        # failed (blocked/cancelled) run gets a second enqueue —
                        # re-approval alone always returns the existing issue.
                        # STRICT JSON true: bool() would authorize "false", 1, [].
                        bridged = await create_board_issue_for_proposal(
                            _mconn, prop_row, allow_retry=body.get("retry") is True,
                        )
                    _prior = multica_issue_id
                    _link_warning = None
                    if bridged.get("issue_id"):
                        # Point the proposal at the REAL board issue (replacing any
                        # phantom id from the earlier Multica REST create). The board
                        # issue is already COMMITTED at this point — a failure here
                        # must not be reported as an execution failure (the run IS
                        # enqueued); it only degrades the back-link.
                        multica_issue_id = bridged["issue_id"]
                        try:
                            await db.execute(
                                "UPDATE evolution_proposals SET multica_issue_id=$1 WHERE id=$2",
                                multica_issue_id, proposal_id,
                            )
                        except Exception as _le:  # noqa: BLE001
                            _link_warning = f"board issue created but proposal link update failed: {_le}"
                            logger.warning("evolution_approve: %s", _link_warning)
                        # If a NEW board issue superseded a prior REST-synced issue,
                        # cancel that orphan so it doesn't linger on multica-web.
                        if bridged.get("created") and _prior and _prior != multica_issue_id:
                            try:
                                from multica_client import update_multica_issue_on_proposal_status_change  # type: ignore[import]
                                await update_multica_issue_on_proposal_status_change(_prior, "failed")
                            except Exception as _oe:  # noqa: BLE001 - cleanup is best-effort
                                logger.debug("evolution_approve: orphan REST issue cleanup skipped: %s", _oe)
                    # auto_executed is true only when a NEW run was enqueued — a
                    # re-approve that returns an existing (e.g. done) issue did not.
                    _dispatch = {"ok": True, "auto_executed": bool(bridged.get("created")),
                                 "board_issue": bridged["number"], "created": bridged["created"],
                                 "issue_status": bridged.get("status")}
                    if _link_warning:
                        _dispatch["warning"] = _link_warning
                    logger.info(
                        "evolution_approve: proposal %s -> board issue #%s (created=%s)",
                        proposal_id, bridged["number"], bridged["created"],
                    )
                except Exception as exc:
                    # The proposal is approved (persisted), but execution did NOT
                    # start. Say so explicitly — always include auto_executed=false
                    # so a client can't read this as a running implementation. It
                    # is retryable: the bridge's idempotency creates a fresh run on
                    # a later re-approve when no live issue exists.
                    _dispatch = {"ok": False, "auto_executed": False,
                                 "reason": f"approved, but auto-execution failed: {exc}"}
                    logger.warning("evolution_approve: board bridge failed for %s: %s", proposal_id, exc)
            # top-level auto_executed = a NEW run was enqueued this call (false for
            # an idempotent re-approve that returned an already-live/done issue).
            # 'execution_failed' is keyed on the dispatch's OK, not on auto_executed:
            # an idempotent re-approve is a SUCCESS (issue already running), only a
            # bridge error (dispatch ok=false) is a failure.
            _auto_executed = bool(_dispatch and _dispatch.get("auto_executed"))
            _exec_failed = bool(_allowed and _dispatch and not _dispatch.get("ok", True))
            return {
                "ok": True,
                "action": "approved_execution_failed" if _exec_failed else "approved",
                "auto_executed": _auto_executed,
                "multica_issue_id": multica_issue_id,
                "dispatch": _dispatch,
            }

        elif action == "deploy":
            # Called by background runner when Hermes completes implementation
            now = _time.time()
            try:
                await _eq.transition(db, proposal_id, "applied", actor=_actor, note="deployed", now=now)
            except _eq.QueueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Sync deployed status to Multica
            existing_multica_id = proposal.get("multica_issue_id")
            if existing_multica_id:
                try:
                    from multica_client import update_multica_issue_on_proposal_status_change  # type: ignore[import]
                    await update_multica_issue_on_proposal_status_change(
                        existing_multica_id, "deployed"
                    )
                except Exception as exc:
                    logger.warning("Multica deploy sync failed for proposal %s: %s", proposal_id, exc)
            return {"ok": True, "action": "deployed", "deployed_at": now}

        elif action == "reject":
            try:
                await _eq.transition(db, proposal_id, "rejected", actor=_actor, note="rejected")
            except _eq.QueueError as exc:      # an applied change is reverted, not rejected
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "action": "rejected"}

        elif action == "defer":
            next_review = _time.time() + 7 * 86400
            # ONE transaction: the delay and the withdrawn decision land together or not at all. The detail column goes first,
            # then the queue write (decide), the order the rest of the queue takes the row lock in; a Conflict from decide
            # (not open any more) rolls the delay back with it.
            try:
                async with _eq.atomic(db):
                    await db.execute(
                        "UPDATE evolution_proposals SET next_review_at=$1 WHERE id=$2",
                        next_review, proposal_id,
                    )
                    await _eq.decide(db, proposal_id, "", actor=_actor, note="deferred 7 days")
            except _eq.Conflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "action": "deferred", "next_review_in_days": 7}


# ── The evolution queue: the ONE read API (the Zoe score page) ───────────────
#
# Every proposal writer feeds ``evolution_proposals`` through ``evolution_queue`` (self-evolution Phase 0, migration 0062). These
# routes READ it: the queue fields only (class, risk tier, component, status, decision, the JSON gate evidence, lesson id), never the
# legacy free-text evidence. Human admin only.

async def _require_queue_reader(user: dict = Depends(require_admin)) -> dict:
    """The household admin as a person: a panel device token authenticates a panel, not a person."""
    if "device_token_role" in user or str(user.get("username", "")).startswith("panel:"):
        raise HTTPException(status_code=403, detail="Sign in as the household admin to see the evolution queue.")
    return user


def _queue_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(status_code=503, detail=f"evolution queue unavailable ({type(exc).__name__})")


@router.get("/evolution/queue")
async def evolution_queue_list(
    status: Optional[str] = Query(None, max_length=16),
    change_class: Optional[str] = Query(None, alias="class", max_length=16),
    component: Optional[str] = Query(None, max_length=64),
    source: Optional[str] = Query(None, max_length=64),
    limit: int = Query(50, ge=1, le=500),
    user: dict = Depends(_require_queue_reader),
):
    """Newest first, filtered by exact status / class / component / source, with the summary counts."""
    import evolution_queue as eq  # type: ignore[import]

    try:
        rows = await eq.list_queue(status=status, change_class=change_class, component=component, source=source, limit=limit)
        summ = await eq.summary()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - a missing table / DB blip is a 503, never a traceback
        raise _queue_unavailable(exc) from exc
    return {"summary": summ, "proposals": rows}


@router.get("/evolution/queue/summary")
async def evolution_queue_summary(
    days: float = Query(30.0, gt=0, le=365),
    user: dict = Depends(_require_queue_reader),
):
    """Counts only: by class and status, open, kept / reverted in the last ``days``, the oldest open age."""
    import evolution_queue as eq  # type: ignore[import]

    try:
        return await eq.summary(since_s=days * 86400.0)
    except Exception as exc:  # noqa: BLE001
        raise _queue_unavailable(exc) from exc


@router.get("/evolution/queue/{proposal_id}")
async def evolution_queue_item(proposal_id: str, user: dict = Depends(_require_queue_reader)):
    """One proposal with its history (every status move and decision, oldest first)."""
    import evolution_queue as eq  # type: ignore[import]

    try:
        item = await eq.get(proposal_id)
        item["history"] = await eq.history(proposal_id)
        return item
    except eq.NotFound as exc:
        raise HTTPException(status_code=404, detail="no such proposal") from exc
    except Exception as exc:  # noqa: BLE001
        raise _queue_unavailable(exc) from exc


# ── Updates Hub ──────────────────────────────────────────────────────────────

@router.get("/updates")
async def get_updates(
    force: bool = Query(False),
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Aggregated version + health for every component Zoe tracks."""
    return await build_updates_snapshot(db=db, force=force)


@router.get("/updates/history")
async def get_update_history(
    limit: int = Query(50, ge=1, le=500),
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    cursor = await db.execute(
        """SELECT id, component, version_before, version_after, ok,
                  log_excerpt, initiated_by, created_at
           FROM update_history
           ORDER BY id DESC
           LIMIT ?""",
        (limit,),
    )
    rows = await cursor.fetchall()
    return {"history": [dict(r) for r in rows]}


@router.post("/updates/install/{component}")
async def post_install_component(
    component: str,
    request: Request,
    user: dict = Depends(require_admin),
    db=Depends(get_db),
):
    body = {}
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            body = await request.json()
    except Exception:
        body = {}
    if component not in installable_components():
        raise HTTPException(
            status_code=400,
            detail=f"Component '{component}' is not installable. "
                   f"Installable: {', '.join(installable_components())}",
        )
    if not body.get("confirm"):
        raise HTTPException(status_code=400, detail='Set {"confirm": true} to run the install')
    try:
        result = await install_component(db, user, component)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not result["ok"]:
        raise HTTPException(status_code=500, detail={"message": "Install failed", "log": result["log"]})
    return result


# ── Display Preferences (touch-panel dim + screen-off) ──────────────────────

_DEFAULT_DISPLAY_PREFS = {
    "enabled": True,
    "day_brightness": 100,
    "night_enabled": True,
    "night_start": "22:00",
    "night_end": "06:30",
    "night_brightness": 15,
    "idle_enabled": True,
    "idle_seconds": 120,
    "idle_brightness": 30,
    # The panel must never power the screen fully OFF — it drifts to a DIMMED
    # sleep screen instead (idle_brightness + the estate's 'sleep' surface).
    # off_enabled stays a togglable pref, but defaults OFF so the screen stays a
    # dim, visible clock rather than going black.
    "off_enabled": False,
    "off_seconds": 900,
    # Estate idle→dimmed-sleep drift (the touch UI reads these): after
    # sleep_seconds of no touch/voice the panel shows the dim 'sleep' clock.
    "sleep_enabled": True,
    "sleep_seconds": 180,
}

_DEFAULT_PI_HOST = os.environ.get("ZOE_PI_HOST", "192.168.1.61")
_PANEL_AGENT_PORT = int(os.environ.get("ZOE_PANEL_AGENT_PORT", "8765"))


def _row_to_prefs(row) -> dict:
    if not row:
        return dict(_DEFAULT_DISPLAY_PREFS)
    prefs = dict(_DEFAULT_DISPLAY_PREFS)
    for key in _DEFAULT_DISPLAY_PREFS:
        if key in row.keys() and row[key] is not None:
            val = row[key]
            if isinstance(_DEFAULT_DISPLAY_PREFS[key], bool):
                prefs[key] = bool(val)
            else:
                prefs[key] = val
    return prefs


@router.get("/display/preferences")
async def get_display_preferences(
    request: Request,
    device_id: str = Query("default"),
    db=Depends(get_db),
):
    """Fetch the display preferences for a specific panel device.

    Deliberately unauthenticated so the Pi panel agent can poll this without a
    session token. No sensitive data is exposed.
    """
    row, inherited = await _display_row_or_default(db, device_id, request)
    prefs = _row_to_prefs(row)
    # a panel's reload host is its OWN: never inherited from the "default" row
    own = row if not inherited else None
    pi_host = (own["pi_host"] if own and "pi_host" in own.keys() and own["pi_host"] else _DEFAULT_PI_HOST)
    return {
        "device_id": device_id,
        "pi_host": pi_host,
        "preferences": prefs,
        "inherited": inherited,
    }


async def _panel_at_caller_address(db, request) -> Optional[str]:
    """The ``panels.panel_id`` registered at the caller's address, when exactly ONE active panel is, else None.

    The panel agent polls with its own device id (``ZOE_DEVICE_ID`` or ``pi-<MAC>``), while Settings > Display and the
    touch page key a panel's row by ``panel_id``; nothing in the schema links the two ids, so the panel is found the way
    skybridge proves a panel: the machine at its REGISTERED address (``panel_principal.trusted_client_ip``; a request that
    crossed the public tunnel is never located). Two panels at one address, or none: no panel, the default applies."""
    if request is None:
        return None
    try:
        import panel_principal

        if panel_principal._via_public_tunnel(request):
            return None
        ip = panel_principal.trusted_client_ip(request)
        if not ip:
            return None
        cursor = await db.execute("SELECT panel_id FROM panels WHERE ip_address = ? AND is_active = 1", (ip,))
        rows = await cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 - an unreadable registry is "no panel": the default row still applies
        logger.debug("display prefs: panel address lookup failed (%s)", type(exc).__name__)
        return None
    return rows[0]["panel_id"] if rows and len(rows) == 1 else None


async def _display_row_or_default(db, device_id: str, request=None):
    """(row, inherited): the device's own ``display_preferences`` row, else the row of the panel registered at the caller's
    address (the panel agent polls with a device id, Settings saves under the panel id), else the saved ``default`` row
    ("All panels" in Settings), else None. Without the fallback, saving "All panels (default)" wrote a row no panel ever read."""
    cursor = await db.execute("SELECT * FROM display_preferences WHERE device_id = ?", (device_id,))
    row = await cursor.fetchone()
    if row is not None or device_id == "default":
        return row, False
    panel_id = await _panel_at_caller_address(db, request)
    if panel_id and panel_id != device_id:
        cursor = await db.execute("SELECT * FROM display_preferences WHERE device_id = ?", (panel_id,))
        row = await cursor.fetchone()
        if row is not None:
            return row, False       # this machine's panel's own setting: its reload host is its own too
    cursor = await db.execute("SELECT * FROM display_preferences WHERE device_id = ?", ("default",))
    row = await cursor.fetchone()
    return row, row is not None


@router.get("/panel/idle-logout")
async def get_panel_idle_logout():
    """The panel idle-logout window in seconds (no interaction → session lapses).

    Deliberately unauthenticated so the panel settings screen can display it
    without a token — it's not sensitive.
    """
    from routers.voice_tts import _panel_idle_logout_s
    return {"seconds": await _panel_idle_logout_s()}


@router.put("/panel/idle-logout")
async def put_panel_idle_logout(
    request: Request,
    user: dict = Depends(require_signed_in),
):
    """Set the panel idle-logout window (seconds, clamped 0..24h). Requires a
    signed-in, non-guest user — it governs how long a login stays trusted."""
    body = await request.json()
    try:
        seconds = int((body or {}).get("seconds"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="seconds must be an integer")
    from routers.voice_tts import _set_panel_idle_logout_s
    saved = await _set_panel_idle_logout_s(seconds)
    return {"seconds": saved}


async def _proxy_reload_to_pi(pi_host: str) -> None:
    """Fire-and-forget POST /reload so settings apply within ~1s."""
    if not pi_host:
        return
    if not is_allowed_panel_host(pi_host):
        # SSRF guard: never POST to loopback / link-local / metadata / public hosts.
        logger.warning("panel agent reload skipped: %r is not an allowed panel host", pi_host)
        return
    url = f"http://{pi_host}:{_PANEL_AGENT_PORT}/reload"
    try:
        async with httpx.AsyncClient(timeout=2.5) as c:
            await c.post(url)
    except Exception as exc:
        logger.debug("panel agent reload failed: %s", exc)


@router.put("/display/preferences")
async def put_display_preferences(
    request: Request,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    device_id = body.get("device_id") or "default"
    incoming = body.get("preferences") if isinstance(body.get("preferences"), dict) else body
    pi_host_override = body.get("pi_host")
    if pi_host_override:
        # SSRF guard: reject (don't persist) a panel host that points at
        # loopback / link-local / metadata / public addresses.
        try:
            assert_panel_host(str(pi_host_override))
        except SSRFBlocked as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    cursor = await db.execute(
        "SELECT * FROM display_preferences WHERE device_id = ?",
        (device_id,),
    )
    row = await cursor.fetchone()
    merged = _row_to_prefs(row)
    for key, default in _DEFAULT_DISPLAY_PREFS.items():
        if key in incoming and incoming[key] is not None:
            val = incoming[key]
            if isinstance(default, bool):
                merged[key] = bool(val)
            elif isinstance(default, int):
                try:
                    merged[key] = int(val)
                except (TypeError, ValueError):
                    pass
            else:
                merged[key] = val
    pi_host = pi_host_override or (row["pi_host"] if row and "pi_host" in row.keys() and row["pi_host"] else _DEFAULT_PI_HOST)

    await db.execute(
        """INSERT INTO display_preferences (
                device_id, enabled, day_brightness,
                night_enabled, night_start, night_end, night_brightness,
                idle_enabled, idle_seconds, idle_brightness,
                off_enabled, off_seconds,
                sleep_enabled, sleep_seconds, pi_host, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW())
           ON CONFLICT(device_id) DO UPDATE SET
                enabled=excluded.enabled,
                day_brightness=excluded.day_brightness,
                night_enabled=excluded.night_enabled,
                night_start=excluded.night_start,
                night_end=excluded.night_end,
                night_brightness=excluded.night_brightness,
                idle_enabled=excluded.idle_enabled,
                idle_seconds=excluded.idle_seconds,
                idle_brightness=excluded.idle_brightness,
                off_enabled=excluded.off_enabled,
                off_seconds=excluded.off_seconds,
                sleep_enabled=excluded.sleep_enabled,
                sleep_seconds=excluded.sleep_seconds,
                pi_host=excluded.pi_host,
                updated_at=NOW()""",
        (
            device_id,
            1 if merged["enabled"] else 0,
            int(merged["day_brightness"]),
            1 if merged["night_enabled"] else 0,
            str(merged["night_start"]),
            str(merged["night_end"]),
            int(merged["night_brightness"]),
            1 if merged["idle_enabled"] else 0,
            int(merged["idle_seconds"]),
            int(merged["idle_brightness"]),
            1 if merged["off_enabled"] else 0,
            int(merged["off_seconds"]),
            1 if merged["sleep_enabled"] else 0,
            int(merged["sleep_seconds"]),
            pi_host,
        ),
    )
    await db.commit()

    # Best-effort: poke the Pi panel agent so the new prefs apply immediately.
    asyncio.create_task(_proxy_reload_to_pi(pi_host))

    return {
        "device_id": device_id,
        "pi_host": pi_host,
        "preferences": merged,
    }


@router.post("/display/brightness")
async def post_display_brightness(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Immediate brightness preview — forwards to the Pi panel agent."""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    try:
        pct = int(body.get("value", 100))
    except Exception:
        raise HTTPException(status_code=400, detail="value must be an integer 0-100")
    pi_host = body.get("pi_host") or _DEFAULT_PI_HOST
    try:
        assert_panel_host(pi_host)  # SSRF guard
    except SSRFBlocked as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    url = f"http://{pi_host}:{_PANEL_AGENT_PORT}/brightness"
    try:
        async with httpx.AsyncClient(timeout=3.0) as c:
            r = await c.post(url, json={"value": max(0, min(100, pct))})
            if r.status_code != 200:
                raise HTTPException(status_code=502, detail=f"panel agent: HTTP {r.status_code}")
            return r.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"panel agent unreachable: {exc}")


@router.get("/display/volume")
async def get_display_volume(
    user: dict = Depends(get_current_user),
):
    """Return the current ALSA master volume (0-100) via amixer on the local host."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "amixer", "sget", "Master",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        text = stdout.decode(errors="replace")
        m = re.search(r"\[(\d+)%\]", text)
        vol = int(m.group(1)) if m else None
        return {"volume": vol}
    except Exception as exc:
        logger.warning("get_display_volume: amixer failed: %s", exc)
        return {"volume": None, "error": str(exc)}


@router.post("/display/volume")
async def post_display_volume(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Set ALSA master volume (0-100) on the local host via amixer.

    Falls back to forwarding to the Pi panel agent when a pi_host is provided,
    using the /volume endpoint (add that handler to the panel agent if absent).
    """
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    try:
        pct = int(body.get("value", 80))
    except Exception:
        raise HTTPException(status_code=400, detail="value must be an integer 0-100")
    pct = max(0, min(100, pct))

    pi_host = body.get("pi_host") or None

    if pi_host:
        try:
            assert_panel_host(pi_host)  # SSRF guard
        except SSRFBlocked as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # Forward to the Pi panel agent which controls the Pi's ALSA/PulseAudio volume
        url = f"http://{pi_host}:{_PANEL_AGENT_PORT}/volume"
        try:
            async with httpx.AsyncClient(timeout=3.0) as c:
                r = await c.post(url, json={"value": pct})
                if r.status_code == 200:
                    return r.json()
                # Non-fatal: fall through to local amixer attempt
                logger.warning("panel agent /volume returned %d — trying local amixer", r.status_code)
        except httpx.HTTPError as exc:
            logger.warning("panel agent /volume unreachable (%s) — trying local amixer", exc)

    # Local ALSA fallback (Jetson or any host with amixer)
    try:
        proc = await asyncio.create_subprocess_exec(
            "amixer", "sset", "Master", f"{pct}%",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        text = stdout.decode(errors="replace")
        m = re.search(r"\[(\d+)%\]", text)
        confirmed = int(m.group(1)) if m else pct
        # Persist the new volume in the ALSA state file so it survives reboots and
        # USB reconnects (alsactl restore is called by alsa-restore.service at boot).
        asyncio.create_task(_persist_alsa_state())
        return {"volume": confirmed, "ok": True}
    except Exception as exc:
        logger.warning("post_display_volume: amixer failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"amixer error: {exc}")


async def _persist_alsa_state() -> None:
    """Fire-and-forget: persist ALSA mixer state so volume survives reboots."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "alsactl", "store",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except Exception as exc:
        logger.debug("alsactl store failed (non-fatal): %s", exc)


# ─── Internal intent dispatch (zoe-core Pi brain → existing fulfillment) ──────

# Allowlist = the capabilities the zoe-core abilities registry exposes. The
# brain-side permission envelope gates writes before this is called; this
# allowlist is defense-in-depth so the endpoint can't run arbitrary intents.
_DISPATCHABLE_INTENTS = frozenset({
    "calendar_create", "calendar_show",
    "list_add", "list_remove", "list_show",
    "reminder_create", "reminder_list", "timer_create",
    "note_create", "note_search", "note_list",
    "journal_create", "journal_prompt", "journal_streak",
    "people_create", "people_search",
    "music_play", "music_control", "music_volume", "music_setup", "set_volume",
    "smart_home", "weather", "daily_briefing", "time_query", "date_query", "calculate",
    # Wave 3 (cut-list record §3): the ONE new dispatchable intent — the explicit
    # model-callable memory write behind the Flue sidecar's remember_fact tool.
    # Fulfillment is intent_router.execute_intent → MemoryService.ingest.
    "memory_store",
    # Quote-backed retirement (memory_retire.py): the brain's `memory_retire` tool names one of the notes it was SHOWN;
    # the sentence it is about is the turn zoe_flue_client noted, never an argument. Shadow by default.
    "memory_retire",
})
# Alarms (flag-dark ZOE_ALARMS): the brain's `alarm` tool. Kept OUT of _DISPATCHABLE_INTENTS (whose every name has an
# execute_intent handler, tests/test_intent_direct_handlers.py): these are fulfilled by the SAME narrow spoken grammar the voice
# path uses (alarm_voice.run_brain_intent). Only "set" and "list" - cancelling / silencing stays on voice + panel.
_ALARM_DISPATCH_INTENTS = frozenset({"alarm_set", "alarm_list"})

# The fulfilment verdicts a 4xx detail can carry, as fixed slugs: the detail itself can quote the user's words ("due_date
# '15th of Decmber' is not a date"), so it never reaches the log - only which field failed and how.
_DISPATCH_FIELDS = ("due_date", "due_time", "recurring_pattern", "recurrence", "alarm")
_DISPATCH_VERDICTS = (("already past", "past"), ("not a date", "not_a_date"), ("not a clock time", "not_a_time"),
                      ("not a supported", "unsupported"), ("no upcoming", "no_occurrence"), ("no valid next", "no_occurrence"),
                      ("not switched on", "off"), ("not understood", "not_understood"))


def _dispatch_reason(detail: object) -> str:
    """A log-safe reason slug for a dispatch verdict (``due_time_not_a_time``) - never the detail text."""
    d = str(detail or "").strip().lower()
    field = next((f for f in _DISPATCH_FIELDS if d.startswith(f)), "")
    verdict = next((slug for cue, slug in _DISPATCH_VERDICTS if cue in d), "")
    return "_".join(p for p in (field, verdict) if p) or "rejected"


def _log_dispatch(intent_name: str, status: int, ok: bool, reason: str, started: float) -> None:
    # Status and a reason slug only: no slot values, no reply text, no user id (household data stays out of the log).
    log = logger.info if ok else logger.warning
    log("INTENT_DISPATCH intent=%s status=%d ok=%d reason=%s ms=%.0f",
        intent_name, status, int(ok), reason or "-", (time.monotonic() - started) * 1000.0)


_AUTHORITY_SHADOW_TASKS: set = set()


def _authority_shadow(intent_name: str, slots: dict, user_id: str) -> None:
    """Schedule the log-only authority check (household_authority.shadow_check). Never raises; off = nothing scheduled."""
    try:
        import household_authority

        if not household_authority.shadow_enabled():
            return
        task = asyncio.get_running_loop().create_task(household_authority.shadow_check(intent_name, slots, user_id))
        _AUTHORITY_SHADOW_TASKS.add(task)
        task.add_done_callback(_AUTHORITY_SHADOW_TASKS.discard)
    except Exception:  # noqa: BLE001 - evidence gathering must never touch the dispatch
        return


# Brain tool writes whose executor records no write receipt of its own: a confirmed result here is the receipt the write-claim
# guard checks "I've added that to your journal" against (write_receipts kind; the executor's success line is the proof).
_RECEIPT_ON_SUCCESS = {"journal_create": ("journal", "Saved your journal entry.")}
_GUARD_OFF = frozenset({"0", "false", "off", "no", "disabled"})      # write_claim_guard.mode()'s "off" values


def _receipt_on_success(user_id: str, intent_name: str, result: object) -> None:
    if typed_env.env_str("ZOE_WRITE_CLAIM_GUARD", "enforce").strip().lower() in _GUARD_OFF:
        return                          # the guard is off: one flag read, nothing else (no receipt is kept, none is read)
    try:
        kind, ok_line = _RECEIPT_ON_SUCCESS[intent_name]
        if str(result).strip() == ok_line:
            import write_receipts

            write_receipts.record(user_id, kind, "", f"intent_dispatch:{intent_name}")
    except Exception:  # noqa: BLE001 - bookkeeping never touches the dispatch
        return


class _IntentDispatchBody(BaseModel):
    user_id: str
    intent: str
    slots: dict[str, Any] = {}
    # B1.1: echoed by the Flue sidecar when the brain turn that made this call was
    # a SPECULATIVE voice turn (the seam's " zoe-spec:" envelope). Absent = normal.
    speculative_turn_id: str = ""


@router.post("/intent-dispatch")
async def intent_dispatch(body: _IntentDispatchBody, _: None = Depends(require_intent_dispatch_auth)):
    """Run one allowlisted intent for a user via the existing fulfillment path.

    Internal/service endpoint (loopback or X-Internal-Token) — how the zoe-core
    Pi brain's tools execute capabilities, reusing intent_router.execute_intent
    (the same dispatch the live chat path uses). Fails closed on unknown user or
    non-allowlisted intent.
    """
    started = time.monotonic()
    intent_name = (body.intent or "").strip()
    user_id = (body.user_id or "").strip()
    try:
        # The brain's sidecar calls here with the token and no traffic header, so a harness id's tool call was classed
        # household: its INTENT_DISPATCH / AUTHORITY_SHADOW lines then counted as the household's. The acting id decides
        # (only ever AWAY from household, like auth's refine).
        import traffic_class as _tc

        _tc.refine_for_user(user_id)
    except Exception:  # noqa: BLE001 - instrumentation never touches the dispatch
        pass
    if not user_id:
        _log_dispatch("-", 400, False, "no_user", started)
        raise HTTPException(status_code=400, detail="user_id required")
    if intent_name not in _DISPATCHABLE_INTENTS and intent_name not in _ALARM_DISPATCH_INTENTS:
        _log_dispatch("-", 400, False, "not_dispatchable", started)
        raise HTTPException(status_code=400, detail=f"intent not dispatchable: {intent_name}")
    # A write needs an ask (write_intent_gate, ZOE_WRITE_INTENT_GATE): "help me think through the logistics" is not "add these to the
    # calendar", and "add bolts to the list" does not name the shopping list. A 422 detail is what the brain's tool relays to the model.
    import write_intent_gate as _wig

    _not_asked = _wig.check(user_id, intent_name, dict(body.slots or {}))
    if _not_asked:
        _log_dispatch(intent_name, 422, False, "write_not_asked", started)
        raise HTTPException(status_code=422, detail=_not_asked)
    # Home control (2026-10-18): this hop carries only the turn's acting id, so a guest id (incl. ``voice-guest``) may not drive
    # the house from here; a member id may.
    import panel_principal as _pp

    _pp.record_home_control(not (_pp.is_guest_id(user_id) or user_id.lower() in ("anonymous", "voice-daemon")))
    _pp._note_actor({"user_id": user_id})      # the Zoe OS action doors: this dispatch acts for the turn's member
    try:
        import os_shadow as _osh

        if _osh.area_on("home"):
            # the home door's ONE identity rule (home_opening.decide) reads this turn's caller: the trusted dispatch caller is the
            # turn's member, so an adult keeps their level when the kernel is down too (flag off: one flag read, nothing noted)
            import home_opening as _ho

            _ho.note_turn({"user_id": user_id}, None)
    except Exception:  # noqa: BLE001 - identity notes never block the dispatch
        pass
    # Household authority table (flag-dark ZOE_PROBLEM_LOOP=shadow|on): LOG-ONLY evidence of what the table would say about
    # this call (AUTHORITY_SHADOW ... would=allow|ask|refuse). Fire-and-forget: it never delays, changes or refuses the dispatch.
    _authority_shadow(intent_name, dict(body.slots or {}), user_id)
    # B1.1 phase 2: a brain tool write made BY a speculative voice turn (the
    # sidecar echoes its turn id) waits for that turn's verdict and is refused —
    # never run — when the verdict drops it. Any other caller (no id: another
    # session, channel or a normal turn) runs at once.
    import voice_speculation as _vs
    _refused = await _vs.hold_speculative_dispatch(body.speculative_turn_id.strip() or None, intent_name)
    if _refused:
        _log_dispatch(intent_name, 200, False, "speculative_refused", started)
        return {"intent": intent_name, "ok": False, "result": "", "reason": _refused}
    # From here the intent RUNS: mark the acting user's turn as having dispatched a write (reads are ignored), so a
    # brain retry / lane failover of this turn returns what happened instead of doing it again (turn_writes.py).
    try:
        import turn_writes as _tw

        _tw.note_write(user_id, intent_name)
    except Exception:  # noqa: BLE001 - the marker never blocks the dispatch
        pass
    try:
        if intent_name in _ALARM_DISPATCH_INTENTS:
            import alarm_voice

            result = await alarm_voice.run_brain_intent(intent_name, dict(body.slots or {}), user_id)
        else:
            from intent_router import Intent, execute_intent
            import reminder_service as _rs

            _slots = dict(body.slots or {})
            if intent_name == "reminder_create" and not _slots.get("request_id"):
                # a retried tool call (same turn, same arguments) gets the same id; a different reminder in the turn another one
                from reminder_turn_id import dispatch_request_id
                _rid = dispatch_request_id(body.speculative_turn_id, _slots)
                if _rid:
                    _slots["request_id"] = _rid

            # a reminder for a day or time already gone: this endpoint keeps its 422 (its log and the brain's tool read the
            # status); only a spoken fast-path turn is answered with the sentence
            _tok = _rs.PAST_IS_AN_ERROR.set(True)
            try:
                result = await execute_intent(
                    Intent(name=intent_name, slots=_slots), user_id=user_id
                )
            finally:
                _rs.PAST_IS_AN_ERROR.reset(_tok)
    except HTTPException as exc:
        # A validation verdict from the fulfilment path (e.g. reminder_service's
        # 422 for an unfireable due_date) is the answer, not a failure: pass it
        # through so the brain's tool sees 4xx, not a generic 500 (Codex P2, #1686).
        _log_dispatch(intent_name, exc.status_code, False, _dispatch_reason(exc.detail), started)
        raise
    except Exception as exc:  # pragma: no cover - defensive
        _log_dispatch(intent_name, 500, False, f"error_{type(exc).__name__}", started)
        raise HTTPException(status_code=500, detail="intent execution failed") from exc
    _log_dispatch(intent_name, 200, result is not None, "" if result is not None else "no_result", started)
    if intent_name in _RECEIPT_ON_SUCCESS and result is not None:
        _receipt_on_success(user_id, intent_name, result)
    return {"intent": intent_name, "ok": result is not None, "result": result or ""}


# ─── Web search for the brain's flag-gated web_search tool (B10.1) ────────────
#
# The Flue sidecar's `web_search` tool (labs/flue-zoe-brain-2x/src/tools/
# zoe-tools.ts, registered only under its own ZOE_WEB_SEARCH_TOOL=1) is a thin
# wrapper over this endpoint, which is itself just `research_evidence.
# fetch_web_fallback` (B10.0: provider-aware, bounded, honest status) reached
# through the privacy path: query scrubber -> provider seam -> row screen
# (web_lookup_scrub / web_lookup_provider / web_lookup_answer). No new HTTP
# client, no scraping beyond B10.0. Absent (404) unless zoe-data's
# ZOE_WEB_SEARCH_TOOL=1, so the default box is byte-identical to before.
# Same internal gate as intent-dispatch: the model can spend Tavily credits and
# reach the network through it, so it is loopback / X-Internal-Token only.
# The query text is never logged here or below (fetch_web_fallback logs only
# its length).


#: the most the private-names read may take out of the lookup's one end-to-end budget (it is normally a few ms)
WEB_SEARCH_TOOL_NAMES_WAIT_S = 2.0


class _WebSearchBody(BaseModel):
    query: str
    max_results: int = WEB_SEARCH_TOOL_MAX_RESULTS
    #: the turn's member, as the brain's tool sends it (it sends none when it does not know whose turn it is: then nobody is
    #: noted and the lookup is automatic to the Zoe OS lookups door, exactly as before this field existed)
    user_id: Optional[str] = None


@router.post("/web-search")
async def web_search(body: _WebSearchBody, _: None = Depends(require_intent_dispatch_auth)):
    """One bounded web lookup for the brain: ≤5 rows of title/url/snippet plus
    the B10.0 outcome (`status` ∈ results/no_results/blocked/error/off) verbatim.
    Fails closed (404) while ZOE_WEB_SEARCH_TOOL is off."""
    if not web_search_tool_enabled():
        raise HTTPException(status_code=404, detail="web search tool disabled (ZOE_WEB_SEARCH_TOOL=1 to enable)")
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query required")
    max_results = max(1, min(int(body.max_results or WEB_SEARCH_TOOL_MAX_RESULTS), WEB_SEARCH_TOOL_MAX_RESULTS))
    # PRIVACY (docs/knowledge/web-lookup.md): what leaves the house is the SCRUBBED
    # query, never `query`. Names unreadable -> refuse (when in doubt, do not send).
    # The names read sits INSIDE the one end-to-end budget (the brain's tool gives up at its own HTTP deadline): a slow
    # database connection is "names unreadable" (refuse), never a wait past the deadline.
    t_start = time.monotonic()
    try:
        terms = await asyncio.wait_for(household_private_terms(), timeout=WEB_SEARCH_TOOL_NAMES_WAIT_S)
    except asyncio.TimeoutError:
        logger.warning("web_lookup: private names not read within %.1fs - lookup refused", WEB_SEARCH_TOOL_NAMES_WAIT_S)
        terms = None
    if (body.user_id or "").strip():
        # The Zoe OS lookups door: this search leaves the box for the turn's member (as intent-dispatch notes them). Noted
        # BEFORE the thread hop: ``to_thread`` copies the context, so the door on that thread knows who is asking.
        import panel_principal as _pp

        _pp._note_actor({"user_id": body.user_id.strip()})
    # Off the event loop: a cold scrub opens and decompresses the allow-list and reads the lexicon. ``to_thread`` copies the
    # context, so the door-relevant actor noted above is visible inside it (as it is in the lookup's own thread).
    scrub = (
        await asyncio.to_thread(scrub_query, query, terms)
        if terms is not None
        else ScrubResult(False, "", "private_names_unreadable")
    )
    # Blocking urllib/httpx under the hood — keep it off the event loop.
    # ONE end-to-end budget (Greptile + Codex #1702): the per-provider timeout
    # only bounds each socket wait, so the lookup also shares a monotonic
    # deadline across Tavily → DDG (the second provider gets what is left and
    # is never started once it is spent), and this endpoint answers honestly at
    # that deadline instead of waiting on a slow-drip provider (the seam,
    # `web_lookup_provider.lookup`, enforces it; the wait_for is a backstop). No per-row page
    # fetches (the payload drops `price`). A thread cannot be killed, so an
    # in-flight provider call may still finish in the background, bounded by its
    # own (remaining-budget) socket timeout — but nothing new is started.
    lookup_door.begin()      # ZOE_OS_LOOKUPS=kernel: this request's one record per class is made before the thread hop
    provider = LiveProvider(lambda *a, **k: fetch_web_fallback(*a, **k))
    try:
        left = max(0.1, WEB_SEARCH_TOOL_DEADLINE_S - (time.monotonic() - t_start))   # what the names read did not use
        outcome = await asyncio.wait_for(
            asyncio.to_thread(lookup, provider, scrub, max_results=max_results, deadline_s=left),
            timeout=left + 0.5,
        )
    except asyncio.TimeoutError:
        outcome = WebFallbackOutcome(
            WEB_LOOKUP_ERROR, "none", [], f"timeout: lookup exceeded {WEB_SEARCH_TOOL_DEADLINE_S:g}s deadline"
        )
    except kernel_door.Refused as exc:      # the Zoe OS lookups door said no: nothing was sent; the tool is told so, as a
        outcome = refused_outcome(exc)      # status of its own payload (not a 403 it would read as "search is down")
    # Page content is DATA: a row that reads as an instruction to the assistant is
    # withheld here, before the brain sees it. Rows stay rows (the sidecar fences them).
    kept, withheld = await asyncio.to_thread(screen_rows, outcome.results)   # first call loads the lexicon file
    if withheld:
        note = f"{withheld} result(s) withheld: instruction-shaped page text"
        outcome = WebFallbackOutcome(outcome.status if kept else WEB_LOOKUP_WITHHELD, outcome.provider, kept, note)
    return web_search_tool_payload(outcome)


# ─── Telegram account linking (resolve a verified telegram_id → Zoe user) ─────
#
# The Telegram channel (labs/flue-zoe-telegram-2x) forwards NO session, so every
# message would otherwise land as guest with no memory. A user links their
# account by storing their numeric telegram_id in their profile (via
# /api/user/profile, session-authed as themselves). This INTERNAL resolver maps
# a verified sender's telegram_id back to that Zoe user_id so the bot can act as
# them. Loopback / X-Internal-Token gated — it exposes an identity mapping and
# must never be reachable publicly.


@router.get("/resolve-telegram/{telegram_id}")
async def resolve_telegram(
    telegram_id: str,
    _: None = Depends(require_internal_token),
    db=Depends(get_db),
):
    """Return {"user_id": <id>} for the profile that registered telegram_id, else
    {"user_id": null}. Internal-only (loopback or X-Internal-Token).

    The telegram_id lives inside each user's user_preferences.prefs JSON under
    the "telegram_id" key (see routers/user_profile.py). Mapping is unique per
    telegram_id (the profile write enforces it), so at most one row matches; if
    a stale duplicate somehow exists we return the earliest-updated one
    deterministically.
    """
    tid = (telegram_id or "").strip()
    if not tid:
        return {"user_id": None}
    # prefs is a JSON blob; match on the stored telegram_id string. Ordering by
    # updated_at keeps the result deterministic even if a stale duplicate exists.
    cursor = await db.execute(
        """SELECT user_id, prefs FROM user_preferences
           WHERE prefs::jsonb ->> 'telegram_id' = ?
           ORDER BY updated_at ASC
           LIMIT 1""",
        (tid,),
    )
    row = await cursor.fetchone()
    if not row:
        return {"user_id": None}
    return {"user_id": row["user_id"]}


class _ConsumeLinkBody(BaseModel):
    token: str
    telegram_id: str
    telegram_username: Optional[str] = None


@router.post("/telegram/consume-link-token")
async def consume_telegram_link_token(
    body: _ConsumeLinkBody,
    _: None = Depends(require_internal_token),
    db=Depends(get_db),
):
    """Internal-only. The Telegram bot calls this after a user sends `/start
    <token>`. We verify the signed token, recover the user_id it was minted for,
    and link the VERIFIED sender's telegram_id to that profile. The sender id
    comes from Telegram (not the user), and this endpoint is loopback/token-gated,
    so a token can only ever link the redeemer's own Telegram account.
    """
    import telegram_link
    from routers.user_profile import _TELEGRAM_ID_RE
    from user_prefs import delete_pref, set_pref

    token = (body.token or "").strip()
    # verify_link_token validates AND atomically RESERVES the token (single-use).
    # From here on, ANY exit path must either mark_token_consumed (success) or
    # release_token (failure) — otherwise the reservation would strand the token.
    user_id = telegram_link.verify_link_token(token)
    if not user_id:
        raise HTTPException(status_code=400, detail="invalid, expired, or already-used link token")

    try:
        tid = (body.telegram_id or "").strip()
        if not _TELEGRAM_ID_RE.match(tid):
            raise HTTPException(
                status_code=400,
                detail="telegram_id must be a positive numeric Telegram user id",
            )

        # The token's user must still exist (a since-deleted user would otherwise
        # 500 on the FK). Clean 400 instead, and the reservation is released below.
        cur = await db.execute("SELECT 1 FROM users WHERE id = ? LIMIT 1", (user_id,))
        if not await cur.fetchone():
            raise HTTPException(status_code=400, detail="link target user no longer exists")

        # Last-writer-wins uniqueness: a telegram_id maps to at most one Zoe user.
        cursor = await db.execute(
            """SELECT user_id, prefs FROM user_preferences
               WHERE prefs::jsonb ->> 'telegram_id' = ? AND user_id != ?""",
            (tid, user_id),
        )
        # Atomic + conditional key ops (see user_prefs): never a stale full-copy
        # write that could drop a concurrent change to another key.
        for row in await cursor.fetchall():
            await delete_pref(row["user_id"], "telegram_id", db=db, only_if=tid)

        await set_pref(user_id, "telegram_id", tid, db=db)
    except BaseException:
        # Failure before commit → free the reservation so the user can re-scan.
        # BaseException (not Exception) so asyncio.CancelledError — raised when
        # uvicorn cancels the handler on a client disconnect mid-await — ALSO
        # releases, instead of stranding the token in _pending_sigs for the TTL.
        # The bare `raise` re-raises CancelledError, preserving shutdown semantics.
        telegram_link.release_token(token)
        raise

    # Link is durably written — now burn the token so a replay/second scan fails.
    telegram_link.mark_token_consumed(token)
    logger.info("telegram self-service link: %s → user %s", tid, user_id)
    return {"ok": True, "user_id": user_id, "telegram_id": tid}


class _RegisterBotBody(BaseModel):
    username: str


@router.post("/telegram/register-bot")
async def register_telegram_bot(
    body: _RegisterBotBody, _: None = Depends(require_internal_token)
):
    """Internal-only. The Telegram bot self-registers its @username at startup so
    the settings UI can build `https://t.me/<bot>?start=<token>` deep links."""
    import telegram_link
    telegram_link.set_bot_username(body.username)
    return {"ok": True, "bot_username": telegram_link.get_bot_username()}
