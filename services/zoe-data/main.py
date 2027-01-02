import asyncio
import os
import time
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Request, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
import httpx
from database import init_db
from gemma_endpoint import gemma_base
from typed_env import env_bool, env_float, env_int, env_list, env_str
from push import broadcaster
from auth import admin_role_or, require_internal_token
import relay_ingress
from routers import (
    calendar_router,
    lists_router,
    people_router,
    memories_router,
    reminders_router,
    notes_router,
    journal_router,
    transactions_router,
    weather_router,
    system_router,
    notifications_router,
    chat_router,
    ui_router,
    voice_tts_router,
    user_profile_router,
    panel_auth_router,
    panel_provision_router,
    capability_matrix_router,
    music_router,
    skybridge_router,
    autoresearch_router,
    pi_intent_lab_router,
)
from routers.dashboard import router as dashboard_router
from routers.board import router as board_router
from routers.stubs import router as stubs_router
from routers.push import router as push_router
from routers.proactive import router as proactive_router
from routers.system import (
    start_memory_digest_background,
    start_memory_consolidation_background,
    _agent_card_router,
)
from system_updates import start_zoe_update_background_tasks
import logging
from middleware.logging import setup_json_logging
from log_throttle import log_throttled

# Setup JSON logging
setup_json_logging()
logger = logging.getLogger(__name__)

# Legacy variable kept for backward compatibility during transition
_REQUEST_ID_CTX_VAR = None
_digest_bg_task = None
_consolidation_bg_task = None
_runtime_health_task = None
_zoe_update_bg_task = None
_loop_lag_task = None
_skills_observer = None
_memory_capture_health: dict[str, str] = {"status": "unknown", "detail": "startup pending"}

# Runtime health dict — populated by _probe_runtimes() at startup; exported so
# routers.system can read it for agent card tier status.
_RUNTIME_HEALTH: dict[str, bool] = {
    "local_llm": False,
}
# Timestamp of the last probe (ISO string); exposed via GET /api/agent/runtimes
_RUNTIME_LAST_PROBED: str = ""
_READINESS_CACHE: dict[str, object] = {"expires_at": 0.0, "report": None}
_READINESS_CACHE_LOCK = asyncio.Lock()


def _ws_idle_timeout_seconds() -> float:
    # typed_env (Wave-4 W4-T4): absent/empty/invalid -> default, same as the old
    # local try/except, + typed_env's warn-once on invalid values.
    value = env_float("ZOE_WS_IDLE_TIMEOUT_SECONDS", 120.0)
    if value <= 0:
        return 120.0
    return value


WS_IDLE_TIMEOUT_SECONDS = _ws_idle_timeout_seconds()


def _gemma_base_url() -> str:
    return gemma_base()


def _canonical_gemma_model(model_id: str) -> bool:
    normalized = (model_id or "").lower()
    return "gemma" in normalized and "e4b" in normalized


def _env_float(name: str, default: float) -> float:
    # Delegates to typed_env (Wave-4 W4-T4). Same absent/empty/invalid -> default
    # semantics as the old local try/except, + typed_env's warn-once on invalid.
    return env_float(name, default)


async def _check_brain_ready(timeout_s: float = 2.0) -> dict:
    base_url = _gemma_base_url()
    detail: dict = {"ok": False, "url": base_url}
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            health = await client.get(f"{base_url}/health")
            detail["health_status"] = health.status_code
            if health.status_code != 200:
                detail["error"] = f"health_http_{health.status_code}"
                return detail

            detail["ok"] = True
            try:
                models = await client.get(f"{base_url}/v1/models")
                detail["models_status"] = models.status_code
                if models.status_code == 200:
                    payload = models.json()
                    model_ids = [
                        str(item.get("id") or item.get("model") or "")
                        for item in payload.get("data", [])
                        if isinstance(item, dict)
                    ]
                    detail["models"] = model_ids[:5]
                    # Telemetry only: current llama-server exposes a model id/path
                    # containing "gemma" and "e4b", but readiness is gated on the
                    # server's own /health so model-list shape drift cannot block boot.
                    detail["canonical_model_seen"] = any(
                        _canonical_gemma_model(model_id) for model_id in model_ids
                    )
            except Exception as models_exc:
                detail["models_error"] = models_exc.__class__.__name__
            return detail
    except Exception as exc:
        detail["error"] = exc.__class__.__name__
        return detail


def _stt_disabled() -> bool:
    """``ZOE_STT_DISABLED=1``: the isolated text-harness instance never transcribes (no model, no download), so it neither warms
    Moonshine nor waits on it for readiness. Never set on the live service."""
    return env_bool("ZOE_STT_DISABLED", default=False)


async def _check_stt_ready() -> dict:
    if _stt_disabled():
        return {"ok": True, "engine": "moonshine", "disabled": True, "loaded": False}
    try:
        from routers import voice_tts

        loaded = bool(voice_tts.moonshine_ready())
        load_error = voice_tts.moonshine_error()
        return {
            "ok": loaded or load_error is None,
            "engine": "moonshine",
            "arch": voice_tts.moonshine_arch(),
            "loaded": loaded,
            # ZOE_MOONSHINE_KEYTERMS visibility: configured/applied/supported, so a
            # biasing list that the installed moonshine-voice cannot apply is seen
            # here rather than inferred from a transcript.
            "keyterms": voice_tts.moonshine_keyterms_state(),
            **({"error": load_error} if load_error else {}),
        }
    except Exception as exc:
        return {"ok": False, "engine": "moonshine", "error": exc.__class__.__name__}


async def _check_tts_ready(timeout_s: float = 2.0) -> dict:
    from routers import voice_tts

    mode = voice_tts.tts_mode()
    sidecar_url = os.environ.get("ZOE_KOKORO_SIDECAR_URL", "http://127.0.0.1:10201").rstrip("/")
    detail: dict = {
        "ok": False,
        # Default mode is Kokoro-only (owner decision 2026-10-21): no fallback
        # voice, so readiness is exactly "is the Kokoro sidecar up".
        "engine": "kokoro" if mode == voice_tts.TTS_MODE_KOKORO else "kokoro-waterfall",
        "mode": mode,
        "sidecar_url": sidecar_url,
    }
    if mode == "offline":
        detail["ok"] = True
        detail["provider"] = mode
        return detail
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.get(f"{sidecar_url}/health")
        detail["status_code"] = response.status_code
        if response.status_code == 200:
            payload = response.json()
            detail["pipeline_loaded"] = bool(payload.get("pipeline_loaded"))
            detail["voice"] = payload.get("voice")
            detail["device"] = payload.get("device")
            # A sidecar that fell back to CPU still loads its pipeline and serves
            # audio, so ok stays True (flipping it would make the waterfall drop
            # Kokoro for espeak — worse). But CPU synthesis is slower than real time
            # and makes replies choppy, so surface it here: watchdogs gate only on
            # pipeline_loaded/ok and would otherwise never see the regression.
            if payload.get("degraded"):
                detail["degraded"] = True
                detail["degraded_reason"] = payload.get("degraded_reason")
            detail["ok"] = bool(payload.get("pipeline_loaded"))
            if not detail["ok"]:
                detail["error"] = "pipeline_not_loaded"
            else:
                detail["provider"] = "kokoro-sidecar"
                return detail
        detail["error"] = f"http_{response.status_code}"
    except Exception as exc:
        detail["error"] = exc.__class__.__name__
    if mode == voice_tts.TTS_MODE_KOKORO:
        # No fallback voice in kokoro-only mode: Kokoro down = TTS not ready.
        return detail
    detail["espeak_available"] = bool(voice_tts._has_espeak_ng())
    if mode in {"hybrid", "local", "offline"} and detail["espeak_available"]:
        detail["ok"] = True
        detail["provider"] = "espeak-ng"
        return detail
    if mode in {"hybrid", "local"}:
        detail["error"] = "no_tts_provider_available"
    return detail


async def _build_readiness_report_uncached() -> dict:
    brain, stt, tts = await asyncio.gather(
        _check_brain_ready(),
        _check_stt_ready(),
        _check_tts_ready(),
    )
    dependencies = {"brain": brain, "stt": stt, "tts": tts}
    ready = all(bool(dep.get("ok")) for dep in dependencies.values())
    # A dependency can be up (ok) yet degraded — e.g. Kokoro serving on CPU instead
    # of CUDA: replies still play but slower-than-realtime, so they come out choppy.
    # This is a quality regression, not an outage, so it must NOT flip `ready`/HTTP
    # 503 (that restarts zoe-data — the wrong service, and a busy box would just flap
    # since it's the sidecar that needs to re-grab CUDA). Instead we lift it to the
    # top-level `status`, which deploy/watchdog checks already gate on, so a silent
    # CPU fallback stops reading as fully healthy.
    degraded_reasons = {
        name: dep.get("degraded_reason") or True
        for name, dep in dependencies.items()
        if dep.get("degraded")
    }
    degraded = bool(degraded_reasons)
    # status is "ok" only when fully ready AND no dependency is degraded; unchanged
    # "degraded" for the not-ready case (was already that), now also for ready-but-degraded.
    status = "ok" if (ready and not degraded) else "degraded"
    report = {
        "status": status,
        "service": "zoe-data",
        "version": "1.0.0",
        "memory_capture": _memory_capture_health,
        "ready": ready,
        "dependencies": dependencies,
    }
    if degraded:
        report["degraded"] = True
        report["degraded_reasons"] = degraded_reasons
    return report


async def _build_readiness_report(*, use_cache: bool = True) -> dict:
    now = time.monotonic()
    cached_report = _READINESS_CACHE.get("report")
    if use_cache and isinstance(cached_report, dict) and now < float(_READINESS_CACHE.get("expires_at") or 0.0):
        return dict(cached_report)

    async with _READINESS_CACHE_LOCK:
        now = time.monotonic()
        cached_report = _READINESS_CACHE.get("report")
        if use_cache and isinstance(cached_report, dict) and now < float(_READINESS_CACHE.get("expires_at") or 0.0):
            return dict(cached_report)

        total_timeout_s = max(0.1, _env_float("ZOE_READINESS_TIMEOUT_S", 4.0))
        cache_ttl_s = max(0.0, _env_float("ZOE_READINESS_CACHE_TTL_S", 3.0))
        try:
            report = await asyncio.wait_for(_build_readiness_report_uncached(), timeout=total_timeout_s)
        except Exception as exc:
            report = {
                "status": "degraded",
                "service": "zoe-data",
                "version": "1.0.0",
                "memory_capture": _memory_capture_health,
                "ready": False,
                "dependencies": {"readiness": {"ok": False, "error": exc.__class__.__name__}},
            }
        _READINESS_CACHE["report"] = dict(report)
        _READINESS_CACHE["expires_at"] = time.monotonic() + cache_ttl_s
        return report


async def _wait_for_brain_startup() -> None:
    deadline = time.monotonic() + max(0.0, _env_float("ZOE_BRAIN_STARTUP_WAIT_S", 30.0))
    last: dict = {}
    try:  # A6: the HTTP stack's first-use cost off the loop, before this probe makes the first real request (bounded, best-effort)
        import startup_warmups
        await asyncio.wait_for(asyncio.to_thread(startup_warmups.warm_http_stack_sync), startup_warmups.WARM_TIMEOUT_S + 0.5)
    except Exception:  # noqa: BLE001 - never delays readiness beyond the bound, never raises into lifespan
        pass
    while time.monotonic() < deadline:
        last = await _check_brain_ready(timeout_s=2.0)
        if last.get("ok"):
            logger.info("Brain readiness gate passed")
            return
        await asyncio.sleep(1.0)
    logger.warning("Brain readiness gate timed out; /readyz will report not ready: %s", last)


# These legacy logging filters are no longer needed with the new JSON middleware
# but kept for backward compatibility during transition



# Rotating cursor for the blocked-resume scan (see _bounded_blocked_resume_window).
_BLOCKED_RESUME_CURSOR: dict[str, int] = {"offset": 0}


def _bounded_blocked_resume_window(
    blocked: list[dict], offset: int, budget: int
) -> tuple[list[dict], int]:
    """Return a rotating slice of at most ``budget`` blocked issues, plus the next offset.

    Resuming a blocked chain requires an expensive (and memory-heavy) executor
    poll, so polling *every* blocked chain each 30s cycle can starve admission and
    dispatch — and on constrained hardware it can OOM. Bound the work per cycle to
    ``budget`` chains and rotate the starting offset so, across consecutive cycles,
    every blocked chain is still eventually polled (no chain is permanently
    skipped). Returns the whole list when ``budget`` covers it.
    """
    count = len(blocked)
    if count == 0 or budget <= 0:
        return [], 0
    if budget >= count:
        # Whole list covered this cycle; preserve the caller's place so a list
        # that briefly shrinks below budget and grows back keeps rotating.
        return list(blocked), offset % count
    start = offset % count
    window = [blocked[(start + step) % count] for step in range(budget)]
    return window, (start + budget) % count


def _multica_poll_interval_s(paused: bool, *, active_s: float, paused_s: float) -> float:
    """Cadence for the Multica poll loop.

    Throttle to ``paused_s`` while dispatch is paused — the per-issue chain
    reconcile (worktree + git ops) is expensive and pointless when nothing is
    being dispatched — and use the normal ``active_s`` otherwise.

    Floors the paused cadence at ``active_s`` so a misconfigured
    ``ZOE_MULTICA_PAUSED_POLL_S`` of 0 or a negative value can't turn the paused
    path into a tight spin loop that burns *more* CPU than the active cadence.
    """
    if not paused:
        return active_s
    return max(paused_s, active_s)


async def _poll_chain_guarded(ref: str, *, issue: dict | None, timeout: float) -> dict:
    """Poll a chain without letting one dead ref wedge the whole poll loop.

    ``poll_ref`` has no internal timeout, so a died executor reference can hang
    indefinitely and freeze the entire Multica poll loop (observed: a single
    stale ``in_progress`` chain stalled all admission/dispatch for days). Bound
    the call and, on timeout/error, return a safe not-found sentinel so callers
    treat the chain as inactive and simply skip it this cycle.
    """
    from executor_registry import poll_ref  # type: ignore[import]

    try:
        return await asyncio.wait_for(poll_ref(ref, issue=issue), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("multica_poll: poll_ref timed out for %s after %ss", ref, timeout)
        return {"found": False, "status": "poll_timeout", "timed_out": True}
    except Exception as exc:
        logger.warning("multica_poll: poll_ref error for %s: %s", ref, exc)
        return {"found": False, "status": "poll_error", "error": str(exc)}


async def _resolve_chain_for_dispatch(chain, *, ref, issue, poll_guarded, poll_timeout):
    """Re-poll once with a longer timeout when the first poll failed.

    ``_poll_chain_guarded`` returns a timeout/error sentinel on a slow/failed
    poll. An *existing* multi-row chain's poll (worktree + git ops) is expensive
    and can time out under event-loop load, while a fresh todo's poll is cheap —
    so without a retry the sentinel made the backfill skip the chain forever
    (stranding it past implement). If the chain isn't a sentinel, return it
    unchanged (no extra poll).
    """
    from multica_poll_dispatch import chain_poll_failed  # type: ignore[import]

    if not chain_poll_failed(chain):
        return chain
    return await poll_guarded(ref, issue=issue, timeout=max(float(poll_timeout) * 2, 60.0))


async def _recover_stale_in_progress_issues(
    client,
    in_progress_issues: list[dict],
    *,
    hermes_id: str,
    poll_chain,
    now,
    max_age_hours: float,
) -> list[dict]:
    """Reset dead ``in_progress`` chains to ``blocked`` so a zombie can't hold the lane.

    The single-ticket lane is guarded by the presence of an ``in_progress``
    issue. If a chain dies mid-run, its ticket sits ``in_progress`` forever and
    the guard correctly — but unhelpfully — refuses to admit anything else. This
    mirrors the existing stale ``Autopilot:`` todo cleanup: detect Hermes-owned
    ``in_progress`` chains that are no longer active and untouched for
    ``max_age_hours``, reset them to ``blocked`` (operator-visible), and return
    the issues that are still legitimately in progress.
    """
    from multica_poll_dispatch import is_stale_in_progress  # type: ignore[import]

    live: list[dict] = []
    for issue in in_progress_issues or []:
        if str(issue.get("assignee_id") or "") != hermes_id:
            live.append(issue)
            continue
        if (issue.get("title") or "").lower().startswith("autopilot:"):
            live.append(issue)
            continue
        chain = await poll_chain(issue)
        if not is_stale_in_progress(issue, chain, now=now, max_age_hours=max_age_hours):
            live.append(issue)
            continue
        try:
            await client.record_progress(
                str(issue.get("id")),
                status="blocked",
                blocker=(
                    "stale in_progress reset: chain inactive and no metadata update "
                    f"for >= {max_age_hours}h; freed the single ticket lane"
                ),
            )
            logger.info(
                "multica_poll: recovered stale in_progress %s -> blocked",
                issue.get("identifier") or issue.get("id"),
            )
        except Exception as exc:
            logger.warning(
                "multica_poll: stale in_progress recovery failed for %s: %s",
                issue.get("id"),
                exc,
            )
            live.append(issue)
    return live


async def _record_running_multica_chain_progress(
    client,
    issue_id: str,
    chain: dict,
    *,
    issue: dict | None = None,
) -> bool:
    """Persist operator-visible PR/phase progress for a non-terminal chain."""
    pipeline = chain.get("pipeline") if isinstance(chain.get("pipeline"), dict) else {}
    phase = pipeline.get("phase") or None
    pr_url = chain.get("pr_url") or None
    if not phase and not pr_url:
        return False

    target_status = "in_review" if pr_url else None
    try:
        from multica_ticket_contract import parse_ticket_block

        current_issue = issue if isinstance(issue, dict) else {}
        if not current_issue.get("description"):
            current_issue = await client.get_issue(issue_id)
        metadata = parse_ticket_block(current_issue.get("description") or "")
        if (
            metadata.get("phase") == phase
            and metadata.get("pr_url") == pr_url
            and not metadata.get("blocked_reason")
            and (not target_status or current_issue.get("status") == target_status)
        ):
            return False
    except Exception:
        pass

    progress_kwargs = {
        key: value
        for key, value in {
            "phase": phase,
            "evidence": "Engineering PR opened; validation/review in progress" if pr_url else "Engineering run in progress",
            "pr_url": pr_url,
            "clear_blocker": True,
        }.items()
        if value is not None
    }
    if target_status:
        progress_kwargs["status"] = target_status

    await client.record_progress(issue_id, **progress_kwargs)
    return True


async def _record_completed_multica_chain(client, issue_id: str, chain: dict) -> None:
    """Persist operator-visible completion metadata for a finished Multica chain."""
    pipeline = chain.get("pipeline") or {}
    phase = pipeline.get("phase") or "closeout"
    progress_kwargs = {
        key: value
        for key, value in {
            "phase": phase,
            "evidence": "Engineering run done after retro" if phase == "retro" else "Engineering run done",
            "pr_url": chain.get("pr_url"),
            "clear_blocker": True,
            "status": "done",
        }.items()
        if value is not None
    }
    await client.record_progress(issue_id, **progress_kwargs)
    follow_up = pipeline.get("retro_followup") if isinstance(pipeline, dict) else None
    if phase != "retro" or not isinstance(follow_up, dict) or not follow_up.get("title"):
        return
    try:
        from multica_ticket_contract import describe_ticket

        parent = await client.get_issue(issue_id)
        parent_ident = parent.get("identifier") or issue_id
        description = describe_ticket(
            str(follow_up.get("description") or follow_up.get("title")),
            zoe_kind="harness_fix",
            evidence_profile="code",
            engineering_mode="interactive",
            acceptance_criteria=["Address the retro-identified harness improvement in a small, reviewable change."],
            evidence_expectations=["Focused tests or validators", "PR URL when code changes are made"],
            source="retro_followup",
            parent_issue_id=issue_id,
        )
        issue = await client.create_issue(
            title=str(follow_up.get("title"))[:140],
            description=description,
            priority="medium",
            status="backlog",
            assignee_id=parent.get("assignee_id"),
            assignee_type=parent.get("assignee_type") or "agent",
            project_id=parent.get("project_id"),
        )
        child_id = str(issue.get("id") or "")
        if child_id:
            await client.attach_label(child_id, "harness-fix")
            await client.append_issue_note(
                issue_id,
                f"Retro follow-up created: {issue.get('identifier') or child_id} from {parent_ident}",
            )
    except Exception as exc:
        logger.warning("multica_poll: retro follow-up creation failed for %s: %s", issue_id, exc)


def _tracked_multica_engineering_issues(*groups: list[dict]) -> list[dict]:
    """Return unique active/review issues whose engineering chain needs reconciliation."""
    tracked: list[dict] = []
    seen: set[str] = set()
    for group in groups:
        for issue in group or []:
            issue_id = str(issue.get("id") or "")
            if not issue_id or issue_id in seen:
                continue
            seen.add(issue_id)
            tracked.append(issue)
    return tracked


async def _read_multica_board_statuses(
    client, statuses: tuple[str, ...]
) -> tuple[dict[str, list[dict]], set[str]]:
    """Read Multica board statuses, tolerating partial failures.

    A total outage must still raise so the poll cycle is skipped as observable
    downtime. If at least one status read succeeds, keep that work moving and
    log the missing statuses rather than starving the whole cycle. The returned
    failed-status set keeps unknown board state distinct from a real empty lane.
    """
    results: dict[str, list[dict]] = {}
    failures: dict[str, Exception] = {}

    for status in statuses:
        try:
            results[status] = await client.list_issues(status=status, raise_on_error=True) or []
        except Exception as exc:
            failures[status] = exc
            results[status] = []

    if failures and len(failures) == len(statuses):
        first_status = next(iter(failures))
        logger.warning(
            "multica_poll: all Multica status reads failed (%s); skipping this cycle",
            ", ".join(statuses),
        )
        raise failures[first_status]

    if failures:
        logger.warning(
            "multica_poll: partial Multica status read failure for %s; "
            "continuing with successfully-read statuses %s",
            ", ".join(failures),
            ", ".join(status for status in statuses if status not in failures),
        )

    return results, set(failures)


def _blocked_multica_chain_reason(chain: dict) -> str:
    """Return the operator-visible reason for a blocked engineering chain."""
    pipeline = chain.get("pipeline") or {}
    phase = pipeline.get("phase") or "implement"
    blocker = (
        chain.get("blocker")
        or pipeline.get("block_reason")
        or pipeline.get("block_classification")
        or f"pipeline blocked at {phase}"
    )
    if pipeline.get("terminal_block") and "terminal" not in str(blocker).lower():
        blocker = f"terminal block: {blocker}"
    return str(blocker)


def _blocker_followup_marker(phase: str, blocker: str) -> str | None:
    """Return the harness blocker class that should create a follow-up ticket."""
    if phase != "implement":
        return None
    upper = blocker.upper()
    for marker in ("IMPLEMENT_BUDGET", "ITERATION_BUDGET", "PROTOCOL_VIOLATION"):
        if marker in upper:
            return marker
    return None


async def _ensure_blocker_followup_ticket(client, issue_id: str, chain: dict, blocker: str) -> dict:
    """Create or reuse one harness-fix follow-up for implement budget/protocol blocks."""
    pipeline = chain.get("pipeline") or {}
    phase = str(pipeline.get("phase") or "implement")
    marker = _blocker_followup_marker(phase, blocker)
    if marker is None:
        return {}

    try:
        from multica_ticket_contract import (
            append_child_id,
            describe_ticket,
            parse_ticket_block,
        )

        parent = await client.get_issue(issue_id)
        if not parent.get("id"):
            return {}
        parent_metadata = parse_ticket_block(parent.get("description") or "")
        if parent_metadata.get("source") == "engineering_blocker_followup":
            logger.info(
                "multica_poll: not creating recursive harness follow-up for %s (%s)",
                parent.get("identifier") or issue_id,
                marker,
            )
            return {}
        parent_ident = parent.get("identifier") or issue_id
        # Dedup across the whole ticket system, not just active columns. A done/no-op
        # follow-up for the same parent and blocker is still the canonical audit trail;
        # creating another ticket hides the recurring harness failure in backlog noise.
        seen_candidates: set[str] = set()

        def matching_followup(candidate: dict) -> dict | None:
            candidate_id = str(candidate.get("id") or "")
            if candidate_id and candidate_id in seen_candidates:
                return None
            if candidate_id:
                seen_candidates.add(candidate_id)
            metadata = parse_ticket_block(candidate.get("description") or "")
            if (
                metadata.get("source") == "engineering_blocker_followup"
                and str(metadata.get("parent_issue_id") or "") == str(issue_id)
                and metadata.get("source_blocker") == marker
            ):
                return candidate
            return None

        for status in ("backlog", "todo", "in_progress", "blocked", "in_review", "done", "canceled"):
            for candidate in await client.list_issues(status=status, limit=1000) or []:
                if match := matching_followup(candidate):
                    return match
        for candidate in await client.list_issues(limit=5000) or []:
            if match := matching_followup(candidate):
                return match

        description = describe_ticket(
            (
                f"Follow up from {parent_ident}: the engineering driver blocked in "
                f"implement with {marker}. Fix the harness so this class of block "
                "is surfaced or prevented without manual product-ticket rescue."
            ),
            zoe_kind="harness_fix",
            evidence_profile="code",
            engineering_mode="interactive",
            acceptance_criteria=[
                f"{marker} implement blockers create or surface exactly one harness follow-up",
                "Blocked source ticket remains dispatch_approved=false",
                "Repeated poll cycles do not create duplicate follow-ups",
                "Focused tests cover the blocker path",
                "PR URL is recorded for code changes",
            ],
            evidence_expectations=["Focused tests", "Greptile 5/5", "PR URL"],
            source="engineering_blocker_followup",
            parent_issue_id=issue_id,
        )
        metadata = parse_ticket_block(description)
        metadata["source_blocker"] = marker
        metadata["source_block_reason"] = blocker
        from multica_ticket_contract import write_ticket_block

        issue = await client.create_issue(
            title=f"Harness: follow up {marker} for {parent_ident}"[:140],
            description=write_ticket_block(description, metadata),
            priority="medium",
            status="backlog",
            assignee_id=parent.get("assignee_id"),
            assignee_type=parent.get("assignee_type") or "agent",
            project_id=parent.get("project_id"),
        )
        child_id = str(issue.get("id") or "")
        if child_id:
            await client.attach_label(child_id, "harness-fix")
            await client.attach_label(child_id, marker.lower().replace("_", "-"))
            await client.update_issue(
                issue_id,
                description=append_child_id(parent.get("description") or "", child_id),
            )
            await client.append_issue_note(
                issue_id,
                f"Harness follow-up created for {marker}: {issue.get('identifier') or child_id}",
            )
        return issue
    except Exception as exc:
        logger.warning("multica_poll: blocker follow-up creation failed for %s: %s", issue_id, exc)
        return {}


async def _record_blocked_multica_chain(client, issue_id: str, chain: dict) -> str:
    """Persist operator-visible block metadata for a stopped Multica chain."""
    pipeline = chain.get("pipeline") or {}
    phase = pipeline.get("phase") or "implement"
    blocker = _blocked_multica_chain_reason(chain)
    await client.record_progress(
        issue_id,
        phase=phase,
        evidence="Engineering run blocked",
        pr_url=chain.get("pr_url"),
        blocker=blocker,
        status="blocked",
        dispatch_approved=False,
    )
    await _ensure_blocker_followup_ticket(client, issue_id, chain, blocker)
    return blocker


async def _reconcile_diverged_board_status(client, issue_id: str, issue: dict, chain: dict) -> bool:
    """Converge a board status that diverged from a regressed (partial) chain.

    When a found, non-terminal ``partial`` chain (ready next phase) is paired with
    a board status that is not ``in_progress`` — e.g. stuck ``in_review`` after a
    verify bounce — the issue is neither a dispatch candidate nor advanced by the
    done/blocked/running reconcile branches, so it freezes the single lane (and
    blocks auto-admission while it sits ``in_review``). Move the board back to
    ``in_progress`` so the next cycle's backfill re-dispatches the ready phase.

    Returns True iff a reconcile write was made. No-ops (returns False) when the
    chain is not a reconcilable partial or the board is already ``in_progress``.
    """
    from multica_poll_dispatch import chain_needs_reconcile  # type: ignore[import]

    if not (chain.get("found") and chain_needs_reconcile(chain)):
        return False
    if str(issue.get("status") or "") == "in_progress":
        return False
    await client.record_progress(
        str(issue_id),
        evidence="Engineering run reconciled (board/journal divergence)",
        status="in_progress",
        clear_blocker=True,
    )
    return True


async def _run_memory_capture_startup_probe() -> None:
    """Validate memory capture plumbing at startup.

    This is a non-invasive probe: it verifies extractor import/patterns and
    MemoryService read paths without writing synthetic rows.

    Timeouts are generous (10 s) because at cold boot the vector index and
    ONNX runtime are both initialising concurrently with DB setup.  A
    background retry fires 45 s later so transient cold-boot failures
    self-heal without requiring a service restart.
    """
    global _memory_capture_health
    try:
        from memory_extractor import extract_candidates
        from memory_service import get_memory_service

        probe = "remember that i met startup-probe person"
        candidates = extract_candidates(probe, "")
        if not candidates:
            raise RuntimeError("memory_extractor produced no candidates for probe")

        svc = get_memory_service()
        await asyncio.wait_for(svc.load_for_prompt("family-admin", limit=1), timeout=10.0)
        await asyncio.wait_for(
            svc.search("startup probe", user_id="family-admin", limit=1, timeout_s=3.0),
            timeout=10.0,
        )
        # Correctness, not just plumbing: a torn HNSW persist (2026-07-31) had
        # search "working" while returning garbage neighbours for hours. Verify
        # a real stored row can recall itself; a MISS marks memory degraded so
        # /health (and the ground-truth script) surface it immediately.
        #
        # Deliberately isolated in its own try/except so it can NEVER reach the
        # strict-mode re-raise below. A corrupt index is precisely when the
        # service must stay up and observable — lexical recall may still answer,
        # and an operator needs a live /health to diagnose from. Crash-looping on
        # a bad index is the failure this whole probe exists to catch, not a
        # response to it.
        recall = {"status": "skipped", "detail": "not run"}
        try:
            from memory_recall_probe import run_self_recall_check

            recall = await asyncio.wait_for(
                svc._run_sync(lambda: run_self_recall_check(svc._collection())),
                timeout=15.0,
            )
            # Old rows recall fine while every NEW write is dropped (2026-12-27): ask whether the write queue is behind.
            from memory_residue import sequence_behind

            behind = await asyncio.wait_for(svc._run_sync(lambda: sequence_behind(svc._data_dir)), timeout=15.0)
            if behind:
                recall = {"status": "degraded", "detail": f"new memory writes are being DROPPED: the write queue is {behind} behind what is "
                                                          "applied; POST /api/memories/maintenance/scrub-residue repairs it"}
        except Exception as _recall_exc:
            recall = {"status": "degraded",
                      "detail": f"self-recall check did not complete: {_recall_exc}"}

        if recall["status"] == "degraded":
            _memory_capture_health = {"status": "degraded", "detail": recall["detail"][:240]}
            logger.error("Memory capture startup probe: %s", recall["detail"])
        else:
            _memory_capture_health = {
                "status": "ok",
                "detail": f"extractor+service ready; self-recall {recall['status']}",
            }
            logger.info("Memory capture startup probe: OK (self-recall %s)", recall["status"])
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        _memory_capture_health = {"status": "degraded", "detail": detail[:240]}
        logger.error("Memory capture startup probe FAILED: %s", detail)
        if os.environ.get("ZOE_MEMORY_STARTUP_STRICT", "false").strip().lower() == "true":
            raise


async def _memory_capture_retry_task() -> None:
    """Background retry: re-run the startup probe once, 45 s after boot.

    Clears false-degraded status caused by cold-boot timeouts without
    requiring a full service restart.
    """
    await asyncio.sleep(45)
    if _memory_capture_health.get("status") == "ok":
        return
    logger.info("Memory capture retry probe starting...")
    await _run_memory_capture_startup_probe()


async def _probe_runtimes() -> None:
    """Probe agent runtime ports at startup; update _RUNTIME_HEALTH."""
    import asyncio as _asyncio

    async def _check_port(port: int, timeout: float = 2.0) -> bool:
        try:
            reader, writer = await _asyncio.wait_for(
                _asyncio.open_connection("127.0.0.1", port), timeout=timeout
            )
            writer.close()
            await writer.wait_closed()
            return True
        except Exception:
            return False

    _RUNTIME_HEALTH["local_llm"] = await _check_port(11434)
    global _RUNTIME_LAST_PROBED
    from datetime import datetime, timezone
    _RUNTIME_LAST_PROBED = datetime.now(timezone.utc).isoformat()
    logger.info("Runtime health probe: local_llm=%s", _RUNTIME_HEALTH["local_llm"])


async def _sync_alerting_notice() -> None:
    """Owner alerting broken (recorded by the shared ops helper, maybe from a timer with no DB) -> the owner's panel
    notification, created on this tick without anyone's request. Never raises."""
    try:
        import notifications_store

        await notifications_store.sync_alerting_broken()
    except Exception as exc:  # noqa: BLE001
        logger.warning("alerting notice sync failed (non-fatal): %s", type(exc).__name__)


async def _runtime_health_refresh_loop() -> None:
    """Re-probe runtime health every 5 minutes (and surface a broken owner-alert path on the panel)."""
    while True:
        await asyncio.sleep(300)
        await _probe_runtimes()
        await _sync_alerting_notice()


_MEMPALACE_MIG_FLAG_KEY = "mempalace_wing_migration_done"


def _schedule_unclear_turn_warm() -> bool:
    """Load the unclear-turn check's lexicons and modules in a thread at start-up, so the first wake turn never reads them on the
    loop. Flag off (``ZOE_UNCLEAR_TURN_NOTE=0``): one flag read and nothing else, no import, no thread. Never raises."""
    try:
        from typed_env import flag

        if not flag("ZOE_UNCLEAR_TURN_NOTE"):
            return False
        import unclear_turn

        asyncio.create_task(asyncio.to_thread(unclear_turn.warm), name="unclear_turn_warm")
        return True
    except Exception:  # noqa: BLE001 - never raises into lifespan
        return False


#: set when v1 did its re-tag work in THIS process (it may have made new wing-only rows); cleared once a v2 pass completes after it
_OWNER_CHAIN = {"v1_ran": False}


#: how long the owner backfill's worker thread waits for the users read (on the loop) before the pass gives up (not done)
_MEMBER_IDS_TIMEOUT_S = 10.0


async def _known_member_ids() -> list:
    """The KNOWN member ids for the owner backfill's case/whitespace step: every ``users.id`` (the household's member list; never
    derived from the memory rows). Awaited on the loop through the pool (non-blocking); only the chain calls it, so only with the
    provenance answers on. Raises on a DB failure (the chain then reports not done)."""
    from db_pool import get_db_ctx

    async with get_db_ctx() as db:
        rows = await db.fetch("SELECT id, role FROM users")
    from user_filters import real_member_rows

    return [str(r["id"]) for r in real_member_rows(rows, id_of=lambda r: r["id"], keep_guests=True)
            if r["id"] is not None]


async def _owner_backfill_chain(backfill=None, members=None) -> bool:
    """The single-flight owner backfill (v2, ``zoe_agent.backfill_owner_user_id``, in a thread; ``memory_service
    .start_owner_backfill`` runs it, one task at a time). v1 is NOT part of it: the lifespan awaits v1 before serving, as main does.
    v2 runs whatever v1 returned (v1 only concerns ``wing="zoe"`` rows, which v2 skips). But v1 rewrites only ``wing``, so when v1
    actually ran its re-tag in this process (``_OWNER_CHAIN["v1_ran"]``, from the gate's ``report["ran"]``) v2 is forced to run a
    pass even if its marker exists from an earlier start, until one completes. The known member ids (``members``, default
    ``_known_member_ids``) are handed to the pass as a callable it calls only when a pass must run (a current marker with the
    ``canon 1`` line = done with no users read); if they cannot be read, that pass is not done (nothing scanned or written). True = done (lookups go strict); False = not done (store-down, back-off, retry)."""
    if backfill is None:
        from zoe_agent import backfill_owner_user_id as backfill
    loop = asyncio.get_running_loop()
    fetch = members or _known_member_ids

    def member_ids() -> list:
        """Called by the pass in its worker thread ONLY when it must run (a current marker = no users read): the read runs on the
        loop (non-blocking there) and this thread waits for it. Raises on failure or timeout: the pass is then not done."""
        fut = asyncio.run_coroutine_threadsafe(fetch(), loop)
        try:
            return fut.result(timeout=_MEMBER_IDS_TIMEOUT_S)
        except BaseException:
            fut.cancel()
            raise
    force = _OWNER_CHAIN["v1_ran"]
    result = await asyncio.to_thread(backfill, force=force, member_ids=member_ids)
    if result is None:
        return False
    _OWNER_CHAIN["v1_ran"] = False
    return True


def _start_owner_backfill(v1_report: dict, start=None) -> bool:
    """With the provenance answers ON (the caller, ``_run_mempalace_startup``, read the flag): note whether v1 ran its re-tag this
    process, register the v2 task and start it in the background. With the flag off this is never called (a lookup can only happen
    with the flag on, and the flag is per process). True = started. Never raises."""
    try:
        import memory_service as _ms_chain

        if (v1_report or {}).get("ran"):
            _OWNER_CHAIN["v1_ran"] = True
        _ms_chain.set_owner_backfill_runner(_owner_backfill_chain)
        (start or _ms_chain.start_owner_backfill)()
        return True
    except Exception as exc:  # noqa: BLE001 - never raises into lifespan
        logger.warning("MemPalace owner backfill not started (non-fatal): %s", type(exc).__name__)
        return False


async def _run_mempalace_startup() -> None:
    """The lifespan's MemPalace step. ONE lone flag read (``ZOE_MEMORY_PROVENANCE_ANSWERS``, ``memory_provenance.enabled()``'s exact
    read, default on). OFF: the v2 runner is REGISTERED only (``memory_service.set_owner_backfill_runner``: two assignments; no
    task, thread, read or new import - the module is already loaded by the routers), so a flag turned on later in this process
    has a backfill its first missed lookup can start; then exactly main's call, ``await _run_mempalace_migration_gate()`` - no
    marker removal, no deferral, nothing started; an error reaches the lifespan's own handler as on main. ON: v1 is awaited (its gate also
    removes v2's done-marker when v1 ran), then v2 starts in the background whatever v1 did. A v1 that ran while the flag was off
    is caught later, durably, by v2 itself: its marker records the v1 flag file it saw, so a changed v1 flag forces a pass
    (``zoe_agent.owner_backfill_marker_stale``)."""
    if not env_bool("ZOE_MEMORY_PROVENANCE_ANSWERS", True):
        import memory_service as _ms_reg     # already in sys.modules (routers): a lookup, not an import

        _ms_reg.set_owner_backfill_runner(_owner_backfill_chain)     # registers only; the first flag-on missed lookup starts it
        await _run_mempalace_migration_gate()
        return
    report: dict = {}
    try:
        await _run_mempalace_migration_gate(report=report)
    except Exception as exc:  # noqa: BLE001 - as the lifespan's handler; v2 still starts
        logger.warning("MemPalace migration (non-fatal): %s", exc)
    _start_owner_backfill(report)


async def _run_mempalace_migration_gate(get_db_ctx=None, migrate=None, flag_path=None, report=None, invalidate=None) -> bool:
    """Run the one-time MemPalace wing migration, gated by a DB flag.

    The expensive ChromaDB re-tag only runs on first startup. ``migrate``
    swallows its own errors and only writes its filesystem flag on a *truly*
    successful run, so the DB gate flag is persisted only when that filesystem
    flag exists afterwards — otherwise a silently-failed migration would be
    permanently skipped on every future restart. Returns True when the DB gate
    flag is (or already was) set. ``report`` is given ONLY with the provenance
    answers on (``_run_mempalace_startup``); without it this is main's gate,
    unchanged. With it: ``report["ran"] = True`` when THIS call ran the migration
    (not merely found the DB flag), so the owner backfill knows v1 may have made
    new wing-only rows; and before the DB gate flag is written, v2's done-marker
    (beside v1's flag) is removed (``invalidate``, default
    ``zoe_agent.invalidate_owner_backfill_marker``): its absence records durably
    that a v2 pass is owed, so a process that dies before v2 runs still scans on
    the next start. If it cannot be removed, the DB flag is deferred (v1 is a
    no-op next start and the removal is retried).
    """
    if get_db_ctx is None:
        from db_pool import get_db_ctx as get_db_ctx  # noqa: PLW0127
    async with get_db_ctx() as db:
        rows = await db.execute_fetchall(
            "SELECT value FROM system_preferences WHERE key = $1",
            (_MEMPALACE_MIG_FLAG_KEY,),
        )
    if rows:
        logger.debug("MemPalace migration already done (DB flag present); skipping")
        return True

    if migrate is None:
        from zoe_agent import migrate_mempalace_legacy_records as migrate
    if flag_path is None:
        from zoe_agent import _MIGRATION_DONE_FLAG as flag_path
    await asyncio.get_event_loop().run_in_executor(None, migrate)
    if report is not None:     # provenance answers on only; off = main's gate exactly
        report["ran"] = True
        if invalidate is None:
            from zoe_agent import invalidate_owner_backfill_marker as invalidate
        if not invalidate(os.path.dirname(flag_path)):
            logger.warning("MemPalace migration: owner backfill marker not cleared; deferring DB gate flag so it retries next startup")
            return False

    if not os.path.exists(flag_path):
        logger.warning(
            "MemPalace migration did not complete (filesystem flag %s absent);"
            " deferring DB gate flag so it retries next startup",
            flag_path,
        )
        return False

    async with get_db_ctx() as db:
        await db.execute(
            "INSERT INTO system_preferences (key, value, updated_by, updated_at)"
            " VALUES ($1, $2, $3, NOW()::text)"
            " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,"
            " updated_at = NOW()::text",
            (_MEMPALACE_MIG_FLAG_KEY, "true", "startup"),
        )
    logger.info("MemPalace migration complete; DB flag set (%s=true)", _MEMPALACE_MIG_FLAG_KEY)
    return True




# ── Scheduled job callables — MODULE LEVEL ON PURPOSE ────────────────────────
#
# APScheduler's SQLAlchemyJobStore PICKLES the callable, and a function nested
# inside lifespan() has no importable reference, so add_job() raises:
#
#   "This Job cannot be serialized since the reference to its callable
#    (<function lifespan.<locals>._run_music_discovery_batch ...>) could not be
#    determined."
#
# The surrounding try/except swallowed that as a logger.warning, so
# music_discovery_weekly NEVER registered while its flag was on (2026-07-19
# onward) and the Zoe Discovery playlist was never refreshed.
# The (since removed) weekly router self-train job carried the identical latent
# defect — correctly unregistered while its flag was off, and guaranteed to fail
# the same silent way the moment self-training was enabled.
#
# Keep these at module level. Both are self-contained (they capture nothing from
# lifespan), and the jobs that always worked — music_history.observe_once,
# ytmusic_signin.refresh_now — are module-level references for this same reason.

async def _run_music_discovery_batch() -> None:
    """Weekly digarr batch. Spawns OFF the event loop.

    asyncio.create_subprocess_exec forks ON the loop thread, which in this
    large multi-threaded process can deadlock pre-exec and freeze the whole
    API — the 2026-06-29 outage (see services/zoe-data/AGENTS.md). This job
    was never registered until the closure-serialization fix, so the
    dangerous spawn had never actually run; it must not start now.
    run_to_completion does the whole spawn+communicate+timeout+kill inside a
    worker thread.
    """
    import subprocess as _sp
    import sys as _sys

    from async_subprocess import run_to_completion as _run_off_loop

    _script = os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..", "..", "scripts", "maintenance", "music_discovery_batch.py"))
    from async_subprocess import QueueTimeout as _QT
    from async_subprocess import env_float_failsafe
    # Scheduled job: no latency budget — wait for a worker rather than skipping
    # the nightly run because background Hermes happened to hold the pool. The
    # default must EXCEED a full background runtime (900s): a 600s wait expires
    # before a pool of freshly-started 900s workers can free a single slot.
    _qwait = env_float_failsafe("ZOE_SCHEDULED_QUEUE_WAIT_S", 1200.0)
    try:
        proc = await _run_off_loop([_sys.executable, _script], timeout=2400,
                                   queue_timeout=_qwait)
    except _QT:
        # NO child ever started — the subprocess pool was saturated. There is
        # nothing to clean up, and running the recovery below would report a
        # phantom "timed out (killed)" incident for a batch that never ran.
        logger.error("music discovery batch never started: subprocess pool saturated")
        return
    except _sp.TimeoutExpired:
        # run_to_completion already killed the child. Force-remove the
        # container regardless — a leaked 768MB digarr container on this
        # memory-tight box is an incident, and the script's `finally` may not
        # have run.
        logger.error("music discovery batch timed out (killed); removing digarr container")
        try:
            await _run_off_loop(["docker", "rm", "-f", "zoe-digarr-batch"], timeout=120,
                                queue_timeout=_qwait)
        except Exception as _rm_exc:
            logger.error("could not remove zoe-digarr-batch after timeout: %s", _rm_exc)
        return
    except Exception as _exc:
        logger.error("music discovery batch failed to run: %s", _exc)
        return

    tail = (proc.stdout or b"").decode(errors="replace")[-2000:]
    if proc.returncode == 0:
        logger.info("music discovery batch ok:\n%s", tail)
    else:
        logger.error("music discovery batch rc=%s:\n%s", proc.returncode, tail)


# (The weekly in-process router self-train job was removed 2026-12-01: the router trains as a stage of
# the night window - scripts/night/night_window.py --post-jobs router_train, docs/knowledge/night-window.md
# section 21. Crash recovery for a killed run is the window unit's own ExecStopPost + router_selftrain.py --recover.)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _digest_bg_task, _zoe_update_bg_task, _consolidation_bg_task, _runtime_health_task, _loop_lag_task

    # First thing at startup: without this the root logger has no handler, so
    # every logger.info() in the service is discarded and WARNING+ falls through
    # to logging.lastResort unformatted (hence undatable). See logging_setup.
    #
    # Deliberately here rather than at module import: 10+ test modules import
    # `main`, and configuring at import time wrote test noise into the
    # operator's real ~/.zoe-logs. uvicorn runs the lifespan before serving, so
    # production still gets logging configured before the first request.
    from logging_setup import configure_logging  # type: ignore[import]

    configure_logging()

    try:  # forgotten means forever only with the ledger secret set: say which, loudly (enum only, never the value)
        import memory_forgotten

        memory_forgotten.log_startup_state()
    except Exception:  # noqa: BLE001
        # fail closed: a status that cannot be established is "unconfigured", never "unknown" (enum + reason token only)
        logger.warning("FORGET_LEDGER state=unconfigured reason=module_error")

    # Reasoning scheduler (ZOE_BRAIN_SCHEDULER, default log-only): one httpx choke point that counts/refuses a daytime 4B call
    # made outside a person's turn. Installed first, right after logging, before any background loop can reach the brain.
    try:
        import brain_scheduler

        brain_scheduler.install()
    except Exception as _bs_exc:
        logger.warning("Brain scheduler not installed (non-fatal): %s", _bs_exc)

    try:
        from runtime_env import bootstrap_runtime_env  # type: ignore[import]

        bootstrap_runtime_env()
    except Exception as _env_exc:
        logger.warning("runtime_env bootstrap (non-fatal): %s", _env_exc)

    # Fail loud on a retired ZOE_SPEAKER_MODEL (resemblyzer / dual / a typo): refuse to start rather than run a server that can
    # recognise nobody. Deliberately outside any try/except (speaker_models.UnsupportedSpeakerModel carries the fix).
    import speaker_models

    logger.info("speaker model: %s", speaker_models.speaker_mode())

    logger.info("Initializing zoe-data database...")
    await init_db()
    logger.info("Database initialized. zoe-data is ready.")
    try:  # which active panels have a registered address at all (codes only; panel_principal's address proof needs one)
        import panel_principal as _pp_start

        _pp_start.start_registered_address_report()   # background, bounded; never awaited
    except Exception as _pp_exc:  # noqa: BLE001 - a report line never blocks startup
        logger.warning("panel address report (non-fatal): %s", type(_pp_exc).__name__)
    try:  # Zoe OS door: its worker starts HERE (in a thread, bounded), so silencing an alarm never starts a thread on a turn.
        import os_shadow  # With every door flag off nothing is started and no thread is used: flag reads only.

        if os_shadow.doors_on():        # never awaited: start-up does not wait for the roster read (start-up time is main's)
            asyncio.create_task(asyncio.to_thread(os_shadow.start_doors), name="zoe_os_door_start").add_done_callback(
                os_shadow.door_start_done)   # nothing awaits it: a failed start is logged, never lost
    except Exception:  # noqa: BLE001 - never raises into lifespan; the next asked change starts the door off the loop
        logger.warning("ZOE_OS door worker not started at start-up (non-fatal)")
    try:  # the instrument-log writer thread starts HERE, before serving, so no emit() on the event loop ever starts a thread or waits on a lock
        import perf_summary

        # in a thread: the hook takes a lock and calls Thread.start, neither of which may run on the loop (lifespan is on it)
        await asyncio.to_thread(perf_summary.start_worker_if_needed)   # only when an instrument can emit (perf_summary.INSTRUMENTS)
    except Exception:  # noqa: BLE001 - never raises into lifespan; an off-loop emit/flush starts it later
        logger.warning("perf_summary log worker not started at start-up (non-fatal)")
    asyncio.create_task(_wait_for_brain_startup(), name="brain_startup_readiness_probe")
    try:  # A6: FastAPI builds included routers' route tables (pydantic) on the first request; build them now, off the loop
        import startup_warmups
        asyncio.create_task(asyncio.to_thread(startup_warmups.prebuild_route_tables, app), name="route_table_prebuild")
        asyncio.create_task(asyncio.to_thread(startup_warmups.warm_safety_patterns), name="safety_pattern_warm")   # first-sound 12-05
        startup_warmups.schedule_honest_promise_warm(     # the promise rules, off the loop; ZOE_COMMITMENTS=off: nothing at all
            lambda fn: asyncio.create_task(asyncio.to_thread(fn), name="honest_promise_warm"))
        if startup_warmups.write_claim_guard_wanted():       # guard off: one flag read, no task, no thread
            asyncio.create_task(asyncio.to_thread(startup_warmups.warm_write_claim_guard), name="write_claim_guard_warm")
        startup_warmups.schedule_honest_fallback_warm(     # ZOE_TURN_HONEST_FALLBACK off: one flag read, nothing imported
            lambda fn: asyncio.create_task(asyncio.to_thread(fn), name="honest_fallback_warm"))
    except Exception:  # noqa: BLE001 - never raises into lifespan
        pass
    _schedule_unclear_turn_warm()
    # One-time MemPalace migration: re-tag legacy records from wing="zoe" to wing="family-admin".
    # Gated behind a DB flag so the expensive ChromaDB scan only runs on first startup.
    # With ZOE_MEMORY_PROVENANCE_ANSWERS on, then the owner backfill (v2) as a single-flight background task; off = main's call.
    try:
        await _run_mempalace_startup()
    except Exception as _mig_exc:
        logger.warning("MemPalace migration (non-fatal): %s", _mig_exc)
    # Load device tokens into memory so voice daemons can authenticate.
    try:
        from routers.panel_auth import load_device_tokens
        from db_pool import get_db_ctx as _get_pg_db
        async with _get_pg_db() as _db_conn:
            await load_device_tokens(_db_conn)
    except Exception as _exc:
        logger.warning("Could not pre-load device tokens: %s", _exc)
    # Warm the memory-recall path FIRST — before the capture startup probe below,
    # which itself runs a real MemoryService.search() and would otherwise be the
    # cold first search (ticking real rows' access metadata while cold — Greptile).
    # Background: search() fails OPEN to [] on its 2s timeout, and the process's
    # FIRST search cold-loads the embedder (~1.7s idle, worse under load) — so the
    # first recall after every restart (incl. every auto-deploy) silently returned
    # an empty packet and Zoe denied knowing stored facts ("I don't have any
    # information about Caitlin", 2026-07-12). Warm by embedding ONLY: a raw
    # collection query scoped to a user that owns no rows loads the embedder with
    # zero rows returned and zero access-count ticks. AWAITED (bounded) rather than
    # backgrounded so traffic served right after startup cannot race a still-cold
    # embedder; fail-open on timeout/error.
    try:
        from memory_service import get_memory_service
        import time as _t

        _svc_warm = get_memory_service()

        def _embed_only_warmup() -> None:
            _svc_warm._collection().query(
                query_texts=["startup warmup"],
                n_results=1,
                where={"user_id": {"$eq": "_warmup_no_such_user"}},
            )

        _t0 = _t.monotonic()
        await asyncio.wait_for(_svc_warm._run_sync(_embed_only_warmup), timeout=20.0)
        logger.info("memory embedder warmed in %.1fs", _t.monotonic() - _t0)
    except Exception as _exc:
        logger.warning("memory embedder warmup failed (non-fatal): %s", _exc)
    await _run_memory_capture_startup_probe()
    asyncio.create_task(_memory_capture_retry_task(), name="memory_capture_retry")
    _digest_bg_task = start_memory_digest_background()
    _consolidation_bg_task = start_memory_consolidation_background()
    # Idle-triggered "live → idle → store" consolidation (self-gates on
    # ZOE_IDLE_CONSOLIDATION_ENABLED; off by default until lab-proven).
    try:
        from memory_idle_consolidation import start_idle_consolidation_loop
        asyncio.create_task(start_idle_consolidation_loop(), name="memory_idle_consolidation")
    except Exception as _exc:
        logger.warning("idle consolidation loop not started: %s", _exc)
    # Segment-stitch vocabulary prewarm (flag-gated, default OFF): synth the finite
    # weather/time phrase vocabulary once so stitched replies are cache-hit-instant.
    # Paced + best-effort; a no-op when the flag is off.
    if os.environ.get("ZOE_VOICE_STITCH_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on"):
        try:
            from voice_stitch import prewarm_vocabulary
            from tts_waterfall import _synthesize_kokoro_sidecar
            asyncio.create_task(
                prewarm_vocabulary(_synthesize_kokoro_sidecar), name="voice_stitch_prewarm"
            )
        except Exception as _exc:
            logger.warning("voice_stitch prewarm not started: %s", _exc)
    # Pre-rendered acknowledgement bank (ZOE_ACK_CACHED / ZOE_STT_EMPTY_REPAIR, default OFF): render the spacer + repair lines
    # once in the live voice, paced, in the background (voice_ack_bank). A no-op with both flags off.
    try:
        from typed_env import flag as _flag_ack

        if _flag_ack("ZOE_ACK_CACHED") or _flag_ack("ZOE_STT_EMPTY_REPAIR"):
            import voice_ack_bank as _ack_bank_warm
            asyncio.create_task(_ack_bank_warm.warm(), name="voice_ack_bank_warm")
    except Exception as _exc:
        logger.warning("voice ack bank warm not started: %s", _exc)
    _zoe_update_bg_task = start_zoe_update_background_tasks()
    # Event-loop lag gauge (A1): zoe_event_loop_lag_seconds on /metrics + an EVENT_LOOP_LAG warning when a blocking call
    # holds the single worker. Never breaks startup.
    try:
        import event_loop_lag as _event_loop_lag
        _loop_lag_task = _event_loop_lag.start()
    except Exception as _lag_exc:  # noqa: BLE001
        logger.warning("event-loop lag monitor unavailable (non-fatal): %s", _lag_exc)

    try:
        if _stt_disabled():
            logger.info("Voice STT warmup skipped (ZOE_STT_DISABLED=1: isolated text-harness instance)")
        else:
            from routers.voice_tts import warm_moonshine
            asyncio.create_task(warm_moonshine(), name="moonshine_warmup")
            logger.info("Voice STT warmup scheduled (Moonshine — the only STT engine)")
        try:
            import semantic_router as _sr
            if _sr.is_enabled():
                asyncio.create_task(asyncio.to_thread(_sr.warm), name="semantic_router_warmup")
                logger.info("Semantic router (Tier-1) warmup scheduled — mode=%s", _sr.mode())
        except Exception as _sr_exc:
            logger.warning("Semantic router warmup scheduling failed (non-fatal): %s", _sr_exc)
        try:  # A6: the deterministic tiers' lazy imports, off the loop, before the first turn needs them
            import fast_tiers as _ft
            asyncio.create_task(asyncio.to_thread(_ft.warm), name="fast_tiers_warmup")
        except Exception as _ft_exc:  # noqa: BLE001
            logger.warning("fast_tiers warmup scheduling failed (non-fatal): %s", type(_ft_exc).__name__)
    except Exception as _voice_warmup_exc:
        logger.warning("Voice STT worker warmup scheduling failed (non-fatal): %s", _voice_warmup_exc)

    # Omi pendant recordings: the background transcriber (flag-dark ZOE_OMI_SYNC_ENABLED; a no-op when off). It defers to the
    # night window, a voice turn in flight and the RAM floor on its own, so starting it can never contend with the voice path.
    try:
        import omi_recordings as _omi_rec
        if _omi_rec.enabled():
            asyncio.create_task(_omi_rec.run_loop(), name="omi_transcription")
        # expiry (unconfirmed voiceprints, held voice embeddings, WAV retention) runs whatever the sync flag says
        asyncio.create_task(_omi_rec.run_retention_loop(), name="omi_retention")
    except Exception as _omi_exc:
        logger.warning("omi transcription loop not started (non-fatal): %s", _omi_exc)
    try:  # non-member corpus clips expire (flag-dark ZOE_VOICE_CLIP_RETENTION, read per pass); the loop is a sleep when off
        import voice_clips as _voice_clips_ret
        asyncio.create_task(_voice_clips_ret.run_retention_loop(), name="voice_clip_retention")
    except Exception as _vc_exc:
        logger.warning("voice clip retention loop not started (non-fatal): %s", _vc_exc)
    try:
        import omi_health as _omi_health
        import omi_recordings as _omi_rec_h
        if _omi_rec_h.enabled() and _omi_health.enabled():
            asyncio.create_task(_omi_health.run_loop(), name="omi_health")
    except Exception as _omi_h_exc:
        logger.warning("omi health sweep not started (non-fatal): %s", _omi_h_exc)
    try:  # change notices (flag-dark ZOE_CHANGE_NOTICES=off|shadow|on): the owner's Telegram feed of raised / live PRs
        import change_notices as _change_notices
        if _change_notices.mode() != "off":
            asyncio.create_task(_change_notices.run_loop(), name="change_notices")
    except Exception as _cn_exc:
        logger.warning("change notices loop not started (non-fatal): %s", _cn_exc)
    try:  # the owner's once-a-day Telegram digest of pending day-review candidates (flag-dark ZOE_OMI_REVIEW_TELEGRAM)
        import omi_review_digest as _omi_rd
        if _omi_rd.enabled():
            asyncio.create_task(_omi_rd.run_loop(), name="omi_review_digest")
    except Exception as _omi_rd_exc:
        logger.warning("omi review digest loop not started (non-fatal): %s", _omi_rd_exc)
    try:  # the pendant day review's DAYTIME fallback lane (flag-dark ZOE_OMI_DAY_REVIEW; the night window is the primary lane)
        import omi_day_review as _omi_dr
        if _omi_dr.enabled() and _omi_dr.lane() != "night":
            asyncio.create_task(_omi_dr.run_loop(), name="omi_day_review")
    except Exception as _omi_dr_exc:
        logger.warning("omi day review loop not started (non-fatal): %s", _omi_dr_exc)

    try:  # wake-up alarms (flag-dark ZOE_ALARMS=off|on): the ring engine; docs/architecture/alarms.md
        import alarm_music as _alarm_music
        import alarms as _alarms
        if _alarms.enabled():
            _alarm_music.register()  # clock-radio music starts/stops with a ring
            import alarm_push as _alarm_push
            _alarm_push.register()  # panels hear "the ringing set changed" at once (ZOE_ALARMS_RINGING_PUSH); the poll stays
            asyncio.create_task(_alarm_push.beat_loop(), name="alarms_ring_push_beat")
            asyncio.create_task(_alarms.run_loop(), name="alarms_ring")
    except Exception as _alarms_exc:
        logger.warning("alarm ring loop not started (non-fatal): %s", _alarms_exc)

    # Runtime health probe — run once immediately, then refresh every 5 min
    await _probe_runtimes()
    _runtime_health_task = asyncio.create_task(_runtime_health_refresh_loop(), name="runtime_health_refresh")

    # Background task watchdog — detects tasks stuck in 'running' state
    try:
        from background_runner import _watchdog_loop
        asyncio.create_task(_watchdog_loop(), name="task_watchdog")
        logger.info("Background task watchdog started")
    except Exception as _wd_exc:
        logger.warning("Task watchdog not started (non-fatal): %s", _wd_exc)
    # No boot-time legacy KV warm: it filled the brain's one slot with prompts the Flue sidecar never sends. The prefix
    # keeper below warms the household prefix the sidecar actually uses.
    # Keep the household's brain prefix resident in the one llama slot between conversations (re-warms it after a helper
    # batch / brain restart displaced it, so the next wake is a cache hit). ZOE_BRAIN_PREFIX_KEEPER (default on).
    try:
        import brain_prefix_keeper

        _roster_on = brain_prefix_keeper.roster_enabled()   # ZOE_PREFIX_PREWARM_MEMBERS: the ONE read; off = no import, task or file call
        if _roster_on:   # the warm memo and the forgotten-member tombstones are loaded now, both on a worker thread
            import warm_memo as _warm_memo

            asyncio.create_task(asyncio.to_thread(_warm_memo.preload), name="warm_memo_preload")
            asyncio.create_task(asyncio.to_thread(brain_prefix_keeper.load_tombs_if_state), name="prefix_tombstones_load")
        if brain_prefix_keeper.enabled() or _roster_on:
            asyncio.create_task(brain_prefix_keeper.run_loop(), name="brain_prefix_keeper")
    except Exception as _pk_exc:
        logger.warning("Brain prefix keeper not started (non-fatal): %s", _pk_exc)

    # Proactive engine: APScheduler (Tier 1) + slow-loop (Tier 2).
    try:
        # Schema guard: the claim/generation logic depends on migration 0012.
        # Fail fast & LOUD (and don't start the engine in a broken state) rather
        # than letting every reminder silently error on the missing columns.
        from proactive.engine import verify_proactive_schema
        _missing_cols = await verify_proactive_schema()
        if _missing_cols:
            raise RuntimeError(
                "proactive DB schema out of date — missing columns: "
                f"{_missing_cols}. Run: alembic upgrade head (migration 0012). "
                "Proactive engine NOT started."
            )

        from proactive.engine import start_proactive_engine, register_trigger
        from proactive.triggers.reminder_scan import ReminderScanTrigger
        from proactive.triggers.morning_checkin import MorningCheckInTrigger
        from proactive.triggers.evening_windown import EveningWindDownTrigger
        from proactive.triggers.people_health import PeopleHealthTrigger
        from proactive.triggers.people_birthday import PeopleBirthdayTrigger
        from proactive.triggers.emotional_followup import EmotionalFollowUpTrigger
        register_trigger(ReminderScanTrigger())
        register_trigger(MorningCheckInTrigger())
        register_trigger(EveningWindDownTrigger())
        register_trigger(PeopleHealthTrigger())
        register_trigger(PeopleBirthdayTrigger())
        # Samantha proactivity: gentle follow-up on captured worries. Registered
        # always; gated OFF by ZOE_EMOTIONAL_FOLLOWUP_ENABLED (check() no-ops when off).
        register_trigger(EmotionalFollowUpTrigger())
        # EvolutionWeeklyDigestTrigger registered after evolve-weekly-digest is built
        try:
            from proactive.triggers.evolution_weekly_digest import EvolutionWeeklyDigestTrigger
            register_trigger(EvolutionWeeklyDigestTrigger())
            logger.info("Proactive engine started (+ EvolutionWeeklyDigestTrigger registered)")
        except ImportError:
            logger.info(
                "Proactive engine started (ReminderScanTrigger, MorningCheckInTrigger,"
                " EveningWindDownTrigger registered)"
            )
        start_proactive_engine()
        # Reconcile after the scheduler is live: re-register any unfired reminder
        # whose one-shot job was dropped while the service was down (>misfire
        # grace) so a missed reminder still fires after restart.
        try:
            from proactive.engine import reconcile_scheduled_jobs
            _recovered = await reconcile_scheduled_jobs()
            if _recovered:
                logger.info("Proactive reconcile recovered %d missed reminder(s)", _recovered)
        except Exception as _rec_exc:
            logger.warning("Proactive reconcile skipped (non-fatal): %s", _rec_exc)
    except Exception as _pe_exc:
        # Loud + explicit: reminders/proactive nudges will NOT fire until this is
        # resolved (commonly: run alembic migrations). Not silently swallowed.
        logger.error("Proactive engine NOT started — reminders will not fire: %s", _pe_exc)

    # Multica autopilot schedule sync — register cron jobs from Multica into APScheduler.
    # Must run after start_proactive_engine() so the scheduler is already running.
    if os.environ.get("ZOE_MULTICA", "false").lower() == "true":
        try:
            from multica_autopilot_sync import sync_autopilots_from_multica
            from proactive.scheduler import get_scheduler as _get_aps
            _n = await sync_autopilots_from_multica(_get_aps())
            logger.info("Multica autopilot sync: %d job(s) registered", _n)
        except Exception as _mas_exc:
            logger.warning("Multica autopilot sync skipped (non-fatal): %s", _mas_exc)

    # YouTube Music cookie auto-refresh — the anti-expiry path. Opens the
    # persistent profile HEADLESS on a cadence, re-harvests the login cookie, and
    # re-saves it to MA so the connection never silently expires. Must run after
    # start_proactive_engine() so the APScheduler is already live. Gated OFF by
    # default (ZOE_YTMUSIC_REFRESH_ENABLED) — additive, operator-enabled.
    if os.environ.get("ZOE_YTMUSIC_REFRESH_ENABLED", "false").lower() == "true":
        try:
            import ytmusic_signin  # noqa: F401 — ensure importable before scheduling
            from proactive.scheduler import get_scheduler as _get_aps
            _ytm_hours = float(os.environ.get("ZOE_YTMUSIC_REFRESH_HOURS", "12"))
            _get_aps().add_job(
                ytmusic_signin.refresh_now,
                trigger="interval",
                hours=_ytm_hours,
                id="ytmusic_cookie_refresh",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            logger.info("YouTube Music cookie auto-refresh scheduled (every %sh)", _ytm_hours)
        except Exception as _ytm_exc:
            logger.warning("YouTube Music auto-refresh not scheduled (non-fatal): %s", _ytm_exc)

    # Listening-journal observed-events poll — back-fills plays Zoe didn't
    # initiate (radio-mode auto-continuation) from MA's recently-played into
    # music_play_history (music_history.observe_once: cheap, idempotent,
    # quiet when MA is down). Default ON; disable with ZOE_MUSIC_HISTORY=off.
    if os.environ.get("ZOE_MUSIC_HISTORY", "on").lower() in ("on", "true", "1"):
        try:
            import music_history as _music_history
            from proactive.scheduler import get_scheduler as _get_aps
            _mh_interval = float(os.environ.get("ZOE_MUSIC_HISTORY_INTERVAL_S", "300"))
            _get_aps().add_job(
                _music_history.observe_once,
                trigger="interval",
                seconds=_mh_interval,
                id="music_history_observe",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            logger.info("Music listening-journal observer scheduled (every %ss)", _mh_interval)
        except Exception as _mh_exc:
            logger.warning("Music listening-journal observer not scheduled (non-fatal): %s", _mh_exc)

    # First-boot pairing: revoke confirmed kiosk tokens nobody collected (the
    # pairing device went away) WITHOUT waiting for a poll that may never come.
    # Always on — it is credential hygiene, cheap, and a no-op on an empty table.
    try:
        from routers import panel_provision as _panel_provision
        from proactive.scheduler import get_scheduler as _get_aps

        _get_aps().add_job(
            _panel_provision.sweep_uncollected_tokens,
            trigger="interval",
            seconds=_panel_provision._SWEEP_INTERVAL_S,
            id="panel_provision_token_sweep",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
    except Exception as _pp_exc:
        logger.warning("Panel pairing token sweep not scheduled (non-fatal): %s", _pp_exc)

    # HA presence reader (flag-dark ZOE_HA_PRESENCE=off|shadow|on): OBSERVED person/device_tracker rows; `off` registers nothing.
    try:
        from presence import ha_presence as _ha_presence
        from proactive.scheduler import get_scheduler as _get_aps

        if _ha_presence.register(_get_aps()):
            logger.info("HA presence poll scheduled (mode=%s)", _ha_presence.mode())
    except Exception as _hap_exc:
        logger.warning("HA presence poll not scheduled (non-fatal): %s", _hap_exc)

    # Weekly music discovery — ephemeral digarr batch refreshing the
    # "Zoe Discovery" MA playlist (scripts/maintenance/music_discovery_batch.py;
    # the script owns its own memory + brain-idle gates and container cleanup).
    # DISABLED by default (ZOE_MUSIC_DISCOVERY=off) — the operator flips it
    # only after verifying a manual run. Cadence via ZOE_MUSIC_DISCOVERY_DOW
    # (default sun) + ZOE_MUSIC_DISCOVERY_HOUR (default 3, a quiet window).
    if os.environ.get("ZOE_MUSIC_DISCOVERY", "off").lower() in ("on", "true", "1"):
        try:
            from proactive.scheduler import get_scheduler as _get_aps

            _get_aps().add_job(
                _run_music_discovery_batch,
                trigger="cron",
                day_of_week=os.environ.get("ZOE_MUSIC_DISCOVERY_DOW", "sun"),
                hour=int(os.environ.get("ZOE_MUSIC_DISCOVERY_HOUR", "3")),
                id="music_discovery_weekly",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            logger.info("Weekly music discovery scheduled (%s @ %sh)",
                        os.environ.get("ZOE_MUSIC_DISCOVERY_DOW", "sun"),
                        os.environ.get("ZOE_MUSIC_DISCOVERY_HOUR", "3"))
        except Exception as _md_exc:
            logger.warning("Music discovery not scheduled (non-fatal): %s", _md_exc)

    # (The weekly router self-train job is no longer scheduled here: it is a stage of the night
    # window now - docs/knowledge/night-window.md section 21. ZOE_ROUTER_SELFTRAIN still arms it, in the script.)

    # Multica board polling loop (30s interval, no-op if ZOE_MULTICA=false)
    async def _multica_poll_loop():
        import time as _t
        # Observability: the systemd unit doesn't capture app stdout (journalctl
        # shows nothing for zoe-data), so persist poll-loop diagnostics to a
        # dedicated rotating file. Isolated to this module logger — does not touch
        # uvicorn's logging config. Without this, dispatch stalls are invisible.
        try:
            from logging.handlers import RotatingFileHandler

            if not any(getattr(_h, "_zoe_poll_log", False) for _h in logger.handlers):
                _poll_log_path = os.path.expanduser("~/.zoe/zoe-data-poll.log")
                os.makedirs(os.path.dirname(_poll_log_path), exist_ok=True)
                _fh = RotatingFileHandler(_poll_log_path, maxBytes=2_000_000, backupCount=3)
                _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
                _fh.setLevel(logging.INFO)  # handler-scoped; do NOT mutate the shared logger level
                _fh._zoe_poll_log = True  # type: ignore[attr-defined]
                logger.addHandler(_fh)
                logger.info("multica_poll: diagnostics logging to %s", _poll_log_path)
        except Exception as _log_exc:  # pragma: no cover - logging setup must never break the loop
            logger.warning("multica_poll: could not attach poll-loop file log: %s", _log_exc)
        _last_worktree_prune = 0.0
        _prune_interval_s = env_float("ZOE_WORKTREE_PRUNE_INTERVAL_S", 86400.0)
        # Cadence when dispatch is paused. The per-issue chain reconcile below
        # (poll_ref → worktree+git ops) costs ~30s CPU and a multi-GB transient
        # allocation each pass; running it every 30s while nothing is being
        # dispatched is pure waste. Poll every 30s when active, every
        # ZOE_MULTICA_PAUSED_POLL_S (default 300s) when paused.
        _paused_poll_s = env_float("ZOE_MULTICA_PAUSED_POLL_S", 300.0)
        _ACTIVE_POLL_S = 30.0
        _pause_check_warned = False
        # Bind the typed outage exception once so the loop-level handler can tell a
        # Multica OUTAGE apart from a genuinely empty board. Defensive fallback to an
        # empty tuple (matches nothing) keeps the handler safe even if the import
        # fails — never let this kill the poll task.
        try:
            from multica_client import MulticaUnavailableError
        except Exception:  # pragma: no cover - import guard
            MulticaUnavailableError = ()  # type: ignore[assignment,misc]
        while True:
            try:
                # Re-checked inside the cycle, so a resume still takes effect
                # promptly on the next pass.
                try:
                    from multica_dispatch_control import dispatch_is_paused as _dispatch_is_paused
                    _poll_interval = _multica_poll_interval_s(
                        _dispatch_is_paused(), active_s=_ACTIVE_POLL_S, paused_s=_paused_poll_s
                    )
                    _pause_check_warned = False
                except Exception as _pause_exc:
                    # A pause-check failure must not silently disable the throttle
                    # forever with no trace. Warn once (then debug), and fall back
                    # to the active cadence until it recovers.
                    if not _pause_check_warned:
                        logger.warning(
                            "multica_poll: pause check failed (%s); using active poll "
                            "cadence until it recovers", _pause_exc,
                        )
                        _pause_check_warned = True
                    else:
                        logger.debug("multica_poll: pause check still failing: %s", _pause_exc)
                    _poll_interval = _ACTIVE_POLL_S
                await asyncio.sleep(_poll_interval)
                from multica_client import MULClient  # type: ignore[import]
                client = MULClient()
                if not client.is_configured():
                    continue
                try:
                    from multica_autopilot_sync import close_stale_autopilot_wrappers

                    _n_stale = await close_stale_autopilot_wrappers()
                    if _n_stale:
                        logger.info("multica_poll: close_stale_autopilot_wrappers closed %d", _n_stale)
                except Exception as _stale_exc:
                    logger.debug("multica_poll: stale wrapper cleanup failed: %s", _stale_exc)
                # Daily safety-net: reclaim merged/squash-merged task worktrees that
                # crashed or lost their terminal handoff and never self-cleaned.
                if _t.time() - _last_worktree_prune >= _prune_interval_s:
                    _last_worktree_prune = _t.time()
                    try:
                        from worktree_bootstrap import prune_merged_worktrees

                        _pruned = await asyncio.to_thread(prune_merged_worktrees)
                        _removed = [r for r in _pruned if r.get("decision") == "removed"]
                        if _removed:
                            logger.info(
                                "multica_poll: pruned %d stale merged worktree(s)", len(_removed)
                            )
                    except Exception as _prune_exc:
                        logger.warning("multica_poll: worktree prune sweep failed: %s", _prune_exc)
                # Board-state reads must distinguish a Multica outage from an empty
                # board, but a partial status-read failure should not starve work
                # from statuses already read this cycle.
                (
                    _board_statuses,
                    _failed_board_statuses,
                ) = await _read_multica_board_statuses(
                    client,
                    ("todo", "in_progress", "in_review", "blocked"),
                )
                _can_start_new_multica_work = not _failed_board_statuses
                stale_todos = _board_statuses["todo"]
                _now_ts = _t.time()
                _closed_stale_ids: set[str] = set()
                for _stale in stale_todos or []:
                    _stale_title = _stale.get("title", "")
                    _stale_id = _stale.get("id")
                    if not _stale_id or not _stale_title.startswith("Autopilot:"):
                        continue
                    _created = _stale.get("created_at", "")
                    try:
                        import datetime as _dt
                        _age_h = (_dt.datetime.now(_dt.timezone.utc) - _dt.datetime.fromisoformat(
                            _created.replace("Z", "+00:00")
                        )).total_seconds() / 3600
                        if _age_h >= 2:
                            await client.update_issue(_stale_id, status="done")
                            _closed_stale_ids.add(str(_stale_id))
                            logger.info("multica_poll: auto-closed stale todo '%s'", _stale_title[:50])
                    except Exception as _se:
                        logger.debug("multica_poll: stale-todo close error: %s", _se)
                if _closed_stale_ids:
                    stale_todos = [
                        issue
                        for issue in stale_todos
                        if str(issue.get("id") or "") not in _closed_stale_ids
                    ]

                in_progress_issues = _board_statuses["in_progress"]
                in_review_issues = _board_statuses["in_review"]
                blocked_issues = _board_statuses["blocked"]

                # Webhook bridge: Hermes-assigned todos / in_progress (no chain) → issue.assigned.
                try:
                    from multica_webhook_emitter import is_configured as _wh_ok
                    from multica_client import get_engineering_multica_agent_id  # type: ignore[import]
                    from multica_poll_dispatch import chain_is_running, chain_needs_dispatch, chain_poll_failed  # type: ignore[import]
                    from multica_dispatch_control import dispatch_is_paused, pause_reason

                    _dispatch_paused = dispatch_is_paused()
                    if _wh_ok() and not _dispatch_paused:
                        _hermes = str(get_engineering_multica_agent_id())

                        # Bound every chain poll and reclaim zombie in_progress
                        # chains, so one dead executor ref can neither wedge the
                        # loop nor jam the single lane indefinitely.
                        _poll_timeout = env_float("ZOE_MULTICA_POLL_REF_TIMEOUT_S", 20.0)
                        _stale_ip_hours = env_float("ZOE_MULTICA_STALE_IN_PROGRESS_HOURS", 6.0)
                        _chain_cache: dict[str, dict] = {}

                        async def _poll_chain(_issue: dict) -> dict:
                            _tid = str(_issue.get("id") or "")
                            if _tid not in _chain_cache:
                                _chain_cache[_tid] = await _poll_chain_guarded(
                                    f"multica:{_tid}", issue=_issue, timeout=_poll_timeout
                                )
                            return _chain_cache[_tid]

                        # Recover dead in_progress chains before the idle check so a
                        # freed lane can admit new work this same cycle.
                        if _stale_ip_hours > 0 and in_progress_issues:
                            import datetime as _dt

                            in_progress_issues = await _recover_stale_in_progress_issues(
                                client,
                                in_progress_issues,
                                hermes_id=_hermes,
                                poll_chain=_poll_chain,
                                now=_dt.datetime.now(_dt.timezone.utc),
                                max_age_hours=_stale_ip_hours,
                            )

                        # Throttle first-dispatch: cap new chains per cycle so a
                        # wave of assigned todos can't spawn N concurrent chains
                        # (mirrors the compatibility sync limit / kanban.max_in_progress).
                        _wh_limit = env_int("ZOE_MULTICA_POLL_DISPATCH_LIMIT", 1)
                        if (
                            _wh_limit > 0
                            and os.environ.get("ZOE_MULTICA_AUTO_ADMIT", "false").lower() == "true"
                            and _can_start_new_multica_work
                            and not stale_todos
                            and not in_progress_issues
                            and not in_review_issues
                        ):
                            from multica_admission import select_next_approved_issue

                            _backlog = await client.list_issues(status="backlog") or []
                            _all_issues = await client.list_issues() or []
                            _admitted, _held = select_next_approved_issue(
                                _backlog,
                                _all_issues,
                                hermes_agent_id=_hermes,
                            )
                            for _reason in _held:
                                logger.info("multica_poll: admission held %s", _reason)
                            if _admitted and _admitted.get("id"):
                                _admitted = await client.update_issue(
                                    str(_admitted["id"]),
                                    status="todo",
                                )
                                if _admitted.get("id"):
                                    stale_todos.append(_admitted)
                                    logger.info(
                                        "multica_poll: admitted %s from backlog into the single ticket lane",
                                        _admitted.get("identifier") or _admitted.get("id"),
                                    )

                        _running_chains = 0
                        for _ip_issue in in_progress_issues:
                            if str(_ip_issue.get("assignee_id") or "") != _hermes:
                                continue
                            if (_ip_issue.get("title") or "").lower().startswith("autopilot:"):
                                continue
                            _ip_tid = str(_ip_issue.get("id") or "")
                            if _ip_tid and chain_is_running(await _poll_chain(_ip_issue)):
                                _running_chains += 1

                        _wh_dispatched = min(_running_chains, _wh_limit)
                        _wh_dispatched_ids: set[str] = set()
                        if _running_chains >= _wh_limit:
                            logger.info(
                                "multica_poll: dispatch paused; %d running Hermes chain(s) already at limit %d",
                                _running_chains,
                                _wh_limit,
                            )

                        async def _maybe_dispatch_hermes_issue(_candidate: dict, *, from_todo: bool) -> None:
                            nonlocal _wh_dispatched
                            if _wh_dispatched >= _wh_limit:
                                return
                            if str(_candidate.get("assignee_id") or "") != _hermes:
                                return
                            if (_candidate.get("title") or "").lower().startswith("autopilot:"):
                                return
                            _tid = str(_candidate.get("id") or "")
                            if not _tid:
                                return
                            _chain = await _poll_chain(_candidate)
                            # A failed poll (timeout/error sentinel) on a known in-progress
                            # chain must NOT silently skip it — that stranded chains past
                            # implement forever (an existing multi-row chain's poll can time
                            # out under load). Re-poll once fresh with a generous timeout; if
                            # it still can't resolve, fall through to dispatch_issue anyway —
                            # dispatch is idempotent + re-derives state from the journal, so it
                            # safely creates the next ready phase or no-ops if a row exists.
                            if chain_poll_failed(_chain) and not from_todo:
                                logger.info(
                                    "multica_poll: chain poll failed for %s (%s); re-polling before skip",
                                    _candidate.get("identifier") or _tid,
                                    _chain.get("status"),
                                )
                                _chain = await _resolve_chain_for_dispatch(
                                    _chain,
                                    ref=f"multica:{_tid}",
                                    issue=_candidate,
                                    poll_guarded=_poll_chain_guarded,
                                    poll_timeout=_poll_timeout,
                                )
                                # Keep the per-cycle cache consistent with the re-poll so the
                                # later todo loop sees the resolved state, not the stale sentinel.
                                _chain_cache[_tid] = _chain
                                # If the re-poll revealed an active worker, the single lane is
                                # genuinely occupied (the earlier running-count missed it via the
                                # sentinel). Mark the lane full so the todo loop can't over-dispatch.
                                if chain_is_running(_chain):
                                    _wh_dispatched = _wh_limit
                                    return
                            if not chain_needs_dispatch(_chain) and not chain_poll_failed(_chain):
                                return
                            _phase = (_chain.get("pipeline") or {}).get("phase")
                            # Dispatch the next ready phase IN-PROCESS. The poll loop runs
                            # inside zoe-data, so it calls dispatch_issue() directly rather
                            # than POSTing issue.assigned to its own :8000 webhook receiver.
                            # That loopback hop (a self-HTTP call with a 10s timeout against a
                            # busy event loop) could silently no-op and strand a chain at its
                            # next phase — e.g. implement done but verify never dispatched,
                            # which blocked autonomous verify→review→closeout advancement.
                            try:
                                from executor_registry import dispatch_issue  # type: ignore[import]

                                _result = await dispatch_issue(_candidate)
                            except Exception as _disp_exc:
                                logger.warning(
                                    "multica_poll: dispatch_issue failed for %s (phase=%s): %s",
                                    _candidate.get("identifier") or _tid,
                                    _phase,
                                    _disp_exc,
                                )
                                return
                            if not (isinstance(_result, dict) and _result.get("ok")):
                                logger.info(
                                    "multica_poll: dispatch_issue(%s) phase=%s not dispatched: %s",
                                    _candidate.get("identifier") or _tid,
                                    _phase,
                                    (_result or {}).get("reason")
                                    if isinstance(_result, dict)
                                    else _result,
                                )
                                return
                            if from_todo:
                                try:
                                    await client.update_issue(_tid, status="in_progress")
                                except Exception as _ip_exc:
                                    logger.debug(
                                        "multica_poll: set in_progress failed for %s: %s",
                                        _tid,
                                        _ip_exc,
                                    )
                            elif (_candidate.get("status") or "") == "blocked":
                                try:
                                    await client.record_progress(
                                        _tid,
                                        phase=_phase,
                                        evidence="Engineering run resumed",
                                        status="in_progress",
                                        clear_blocker=True,
                                    )
                                except Exception as _resume_exc:
                                    logger.debug(
                                        "multica_poll: clear stale blocked status failed for %s: %s",
                                        _tid,
                                        _resume_exc,
                                    )
                            _wh_dispatched += 1
                            _wh_dispatched_ids.add(_tid)
                            logger.info(
                                "multica_poll: dispatched %s phase=%s (%s)",
                                _candidate.get("identifier") or _tid,
                                _phase,
                                "todo" if from_todo else "in_progress-backfill",
                            )

                        # Backfill existing in-progress runs before starting fresh todo work.
                        # A partial chain owns the one active ticket lane but still needs this
                        # dispatch path to create its next ready phase.
                        if _wh_dispatched < _wh_limit:
                            for _ip_issue in in_progress_issues:
                                if str(_ip_issue.get("id") or "") in _wh_dispatched_ids:
                                    continue
                                await _maybe_dispatch_hermes_issue(_ip_issue, from_todo=False)
                                if _wh_dispatched >= _wh_limit:
                                    break
                        # Resume blocked issues only when the journal says a non-terminal next
                        # phase is ready; terminal/fingerprint blocks remain operator-visible.
                        # Each resume check is an expensive executor poll, so bound how many
                        # blocked chains we probe per cycle (rotating across cycles) — probing
                        # all of them every cycle can starve admission and OOM the host.
                        if _wh_dispatched < _wh_limit:
                            _blk_budget = env_int("ZOE_MULTICA_BLOCKED_RESUME_BUDGET", 4)
                            if _blk_budget <= 0:
                                logger.warning(
                                    "multica_poll: ZOE_MULTICA_BLOCKED_RESUME_BUDGET=%s is not "
                                    "positive; blocked-resume polling disabled this cycle",
                                    _blk_budget,
                                )
                            _blk_window, _BLOCKED_RESUME_CURSOR["offset"] = _bounded_blocked_resume_window(
                                list(blocked_issues or []),
                                _BLOCKED_RESUME_CURSOR["offset"],
                                _blk_budget,
                            )
                            for _blocked in _blk_window:
                                if str(_blocked.get("id") or "") in _wh_dispatched_ids:
                                    continue
                                await _maybe_dispatch_hermes_issue(_blocked, from_todo=False)
                                if _wh_dispatched >= _wh_limit:
                                    break
                        # Reuse the todo list already fetched above for the stale autopilot pass.
                        if _wh_dispatched < _wh_limit and _can_start_new_multica_work:
                            for _todo in stale_todos or []:
                                await _maybe_dispatch_hermes_issue(_todo, from_todo=True)
                                if _wh_dispatched >= _wh_limit:
                                    break
                    elif _dispatch_paused:
                        logger.info(
                            "multica_poll: runtime dispatch pause active (%s)",
                            pause_reason(),
                        )
                except Exception as _wh_exc:
                    logger.debug("multica_poll: webhook dispatch failed: %s", _wh_exc)

                issues = _tracked_multica_engineering_issues(
                    in_progress_issues,
                    in_review_issues,
                )
                in_review_ids = {
                    str(issue.get("id") or "")
                    for issue in in_review_issues
                    if issue.get("id")
                }
                # Read the poll timeout once per cycle (not per tracked issue). The
                # dispatch path resolves the same env var separately; this branch may
                # run when that block was skipped, so it keeps its own local.
                _reconcile_timeout = env_float("ZOE_MULTICA_POLL_REF_TIMEOUT_S", 20.0)
                from multica_poll_dispatch import chain_needs_reconcile  # type: ignore[import]

                for issue in issues:
                    # Check whether a linked engineering workflow has reached a terminal state.
                    issue_id = issue.get("id")
                    title = issue.get("title", "")
                    if not issue_id:
                        continue
                    if title.startswith("Autopilot:"):
                        if str(issue_id) in in_review_ids:
                            continue
                        try:
                            import datetime as _dt

                            _created = issue.get("created_at", "")
                            _age_h = 0.0
                            try:
                                _age_h = (
                                    _dt.datetime.now(_dt.timezone.utc)
                                    - _dt.datetime.fromisoformat(_created.replace("Z", "+00:00"))
                                ).total_seconds() / 3600
                            except Exception:
                                _age_h = 2.0
                            if _age_h >= 2:
                                await client.update_issue(issue_id, status="done")
                                logger.info(
                                    "multica_poll: closed stale autopilot '%s' (was %s)",
                                    title[:50],
                                    issue.get("status", "in_progress"),
                                )
                        except Exception as _ap_exc:
                            logger.debug("multica_poll: autopilot in_progress close: %s", _ap_exc)
                        continue
                    try:
                        # Use the timeout-guarded poller (not raw poll_ref): a died
                        # executor reference must not hang the whole poll iteration.
                        # On timeout/error this returns a sentinel with found=False,
                        # so every branch below is safely skipped this cycle. See
                        # test_reconcile_branch_skips_on_poll_timeout_sentinel
                        # (tests/test_main_multica_poll.py) for the skip-on-sentinel
                        # regression coverage of this call site.
                        chain = await _poll_chain_guarded(
                            f"multica:{issue_id}", issue=issue, timeout=_reconcile_timeout
                        )
                        if chain.get("found") and chain.get("status") == "done":
                            pr_url = chain.get("pr_url")
                            await _record_completed_multica_chain(client, str(issue_id), chain)
                            logger.info(
                                "multica_poll: advanced issue %s (%s) - engineering run done%s",
                                issue_id,
                                title[:40],
                                f" PR={pr_url}" if pr_url else "",
                            )
                            # Push WebSocket notification to all connected clients
                            try:
                                await broadcaster.broadcast(
                                    "all",
                                    "multica_task_done",
                                    {
                                        "multica_issue_id": str(issue_id),
                                        "title": title,
                                        "pr_url": chain.get("pr_url"),
                                    },
                                )
                            except Exception as _push_exc:
                                logger.debug("multica_poll: ws push failed: %s", _push_exc)
                        elif chain.get("found") and chain.get("status") == "blocked":
                            blocker = await _record_blocked_multica_chain(client, str(issue_id), chain)
                            logger.info(
                                "multica_poll: blocked issue %s (%s) - %s",
                                issue_id,
                                title[:40],
                                blocker,
                            )
                            try:
                                await broadcaster.broadcast(
                                    "all",
                                    "multica_task_blocked",
                                    {
                                        "multica_issue_id": str(issue_id),
                                        "title": title,
                                        "blocker": blocker,
                                    },
                                )
                            except Exception as _push_exc:
                                logger.debug("multica_poll: ws block push failed: %s", _push_exc)
                        elif chain.get("found") and chain.get("status") == "running":
                            if await _record_running_multica_chain_progress(
                                client,
                                str(issue_id),
                                chain,
                                issue=issue,
                            ):
                                logger.info(
                                    "multica_poll: synced running issue %s (%s) progress%s",
                                    issue_id,
                                    title[:40],
                                    f" PR={chain.get('pr_url')}" if chain.get("pr_url") else "",
                                )
                                try:
                                    await broadcaster.broadcast(
                                        "all",
                                        "multica_task_progress",
                                        {
                                            "multica_issue_id": str(issue_id),
                                            "title": title,
                                            "phase": (chain.get("pipeline") if isinstance(chain.get("pipeline"), dict) else {}).get("phase"),
                                            "pr_url": chain.get("pr_url"),
                                            **({"status": "in_review"} if chain.get("pr_url") else {}),
                                        },
                                    )
                                except Exception as _push_exc:
                                    logger.debug("multica_poll: ws progress push failed: %s", _push_exc)
                        elif chain.get("found") and chain_needs_reconcile(chain):
                            try:
                                if await _reconcile_diverged_board_status(
                                    client, str(issue_id), issue, chain
                                ):
                                    logger.warning(
                                        "multica_poll: reconciled diverged issue %s (%s) %s->in_progress "
                                        "(partial chain needs re-dispatch)",
                                        issue_id,
                                        title[:40],
                                        issue.get("status"),
                                    )
                            except Exception as _rec_exc:
                                logger.debug(
                                    "multica_poll: divergence reconcile failed for %s: %s",
                                    issue_id,
                                    _rec_exc,
                                )
                    except Exception as _inner_exc:
                        logger.debug("multica_poll: inner error for issue %s: %s", issue_id, _inner_exc)

                for _review in in_review_issues:
                    _rt = _review.get("title", "")
                    _rid = _review.get("id")
                    if _rid and _rt.startswith("Autopilot:"):
                        try:
                            await client.update_issue(_rid, status="done")
                            logger.info(
                                "multica_poll: closed in_review autopilot '%s'",
                                _rt[:50],
                            )
                        except Exception as _rev_exc:
                            logger.debug("multica_poll: in_review autopilot close: %s", _rev_exc)
            except asyncio.CancelledError:
                return
            except MulticaUnavailableError as _outage_exc:
                # Multica OUTAGE (not an empty board): log loudly and skip this cycle.
                # The loop keeps running and retries next pass — dispatch/sync are
                # deferred, never silently suppressed, until Multica recovers.
                logger.warning(
                    "multica_poll: Multica unavailable (%s) — skipping this cycle; "
                    "dispatch/sync deferred until it recovers", _outage_exc,
                )
            except Exception as _exc:
                logger.debug("multica_poll: loop error (non-fatal): %s", _exc)

    if os.environ.get("ZOE_MULTICA", "false").lower() == "true":
        asyncio.create_task(_multica_poll_loop(), name="multica_poll")
        logger.info("Multica board polling loop started (30s interval)")

    # Start the LiveKit server-side voice agent (connects to the LiveKit room and handles VAD/STT/TTS).
    try:
        from routers.voice_livekit import start_livekit_agent
        asyncio.create_task(start_livekit_agent(), name="livekit_agent")
        logger.info("LiveKit voice agent task created")
    except Exception as _lk_exc:
        logger.warning("LiveKit setup (non-fatal): %s", _lk_exc)

    try:  # one-time timer snapshot read, off the event loop, before the first request is served
        import skybridge_service as _sky_timers
        await _sky_timers.preload_timers()
    except Exception as _tm_exc:  # noqa: BLE001
        logger.warning("timer store preload (non-fatal): %s", _tm_exc)

    yield
    # Reap run_to_completion children BEFORE interpreter teardown:
    # ThreadPoolExecutor's exit hook joins workers ahead of ordinary atexit
    # callbacks, so atexit alone cannot terminate a live child — by then
    # communicate() has already returned. Lifespan shutdown runs first.
    try:
        from async_subprocess import terminate_live_children
        terminate_live_children()
    except Exception as _exc:
        logger.warning("child reap on shutdown failed: %s", _exc)

    # Stop skills watcher thread
    try:
        if _skills_observer is not None:
            _skills_observer.stop()
            _skills_observer.join(timeout=3)
    except Exception:
        pass
    try:
        from proactive.engine import stop_proactive_engine
        stop_proactive_engine()
    except Exception:
        pass
    try:
        from zoe_core_client import shutdown_workers
        await shutdown_workers(reset_timeout_s=2.0)
    except asyncio.TimeoutError:
        logger.warning("zoe-core worker shutdown timed out (non-fatal)")
    except Exception:
        logger.warning("zoe-core worker shutdown failed (non-fatal)", exc_info=True)
    for task in (_digest_bg_task, _zoe_update_bg_task,
                 _consolidation_bg_task, _runtime_health_task, _loop_lag_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    logger.info("zoe-data shutting down.")


app = FastAPI(
    title="zoe-data",
    description="Structured data backend for Zoe family assistant",
    version="1.0.0",
    lifespan=lifespan,
)





from middleware.logging import StructuredLoggingMiddleware

app.add_middleware(StructuredLoggingMiddleware)

# Browser origins permitted to make credentialed requests. This base list plus
# the ZOE_ALLOWED_WS_ORIGINS extras (resolved by _allowed_browser_origins) are
# the single source of truth for BOTH the HTTP CORS policy (below) and the
# WebSocket CSWSH origin guard (_ws_origin_allowed) so the two cannot drift
# apart — an operator-added kiosk origin is honoured by credentialed HTTP calls
# and WebSocket handshakes alike.
ALLOWED_ORIGINS = [
    "https://zoe.local",
    "https://zoe.the411.life",
    "http://zoe.local",
    "http://localhost",
    "http://localhost:8080",
]


def _self_lan_origins() -> frozenset[str]:
    """Origins that point at THIS host's own LAN address (https://<own-ip>).

    The touch kiosk loads the UI from the server's LAN IP
    (https://192.168.1.218/touch/home.html — see
    scripts/setup/touchscreen/config.json), so its browser sends
    ``Origin: https://<this-host's-ip>``. That origin is same-site by
    construction — the page was served BY this stack — yet the name-based
    allowlist above can't express it, and when the CSWSH guard shipped without
    it the panel's voice+push websockets were 403'd and the kiosk went dead
    (2026-07-03 incident). Deriving it from the host's own addresses keeps the
    allowlist correct on any deployment without hardcoding an IP; it can never
    admit a foreign origin because it only ever names this machine.

    ZOE_HOST_LAN_IP overrides discovery when set (multi-homed hosts).
    """
    ips: set[str] = set()
    env_ip = env_str("ZOE_HOST_LAN_IP")
    if env_ip:
        ips.add(env_ip)
    else:
        try:
            import socket

            # UDP "connect" selects the primary outbound interface without
            # sending traffic; works headless and needs no DNS.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ips.add(s.getsockname()[0])
        except OSError as exc:
            # Do NOT stay silent: with no self origin the kiosk's websockets are
            # 403'd again (the exact 2026-07-03 incident) and nothing would say
            # why. Surface it and point at the manual overrides.
            logger.warning(
                "Self-LAN origin discovery failed (%s) — the touch kiosk's "
                "Origin (https://<host-ip>) will NOT be allowlisted; set "
                "ZOE_HOST_LAN_IP or ZOE_ALLOWED_WS_ORIGINS to restore it",
                exc,
            )
    return frozenset(f"https://{ip}" for ip in ips if ip)


_SELF_LAN_ORIGINS = _self_lan_origins()  # resolved once at import


def _allowed_browser_origins() -> frozenset[str]:
    """The credentialed-origin allowlist shared by HTTP CORS and the WebSocket
    CSWSH guard: the base ALLOWED_ORIGINS, this host's own LAN origin(s)
    (see _self_lan_origins — the kiosk connects with Origin:https://<own-ip>),
    plus any extra panel/kiosk hosts configured via ZOE_ALLOWED_WS_ORIGINS
    (comma-separated).

    The env var lets an operator add a LAN hostname/IP-based origin the browser
    kiosk uses without a code change; it is empty by default. Because both the
    CORS middleware and the WS guard read this one function, adding an origin
    here cannot leave the HTTP and WebSocket policies inconsistent.
    """
    extra = env_list("ZOE_ALLOWED_WS_ORIGINS")
    # The relay origin (https://<hid>.zoe.internal, from ZOE_RELAY_HOSTNAME) joins ONLY while ZOE_RELAY_INGRESS is on: the kiosk
    # opened over the relay presents it, and without it the push socket refuses the kiosk (the 2026-07-03 incident class).
    relay_origin = relay_ingress.origin()
    return frozenset(ALLOWED_ORIGINS) | _SELF_LAN_ORIGINS | frozenset(extra) | (frozenset({relay_origin}) if relay_origin else frozenset())


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    """CSWSH guard: True if this WS handshake's Origin may connect.

    Policy:
    - No Origin header → allow. Browsers ALWAYS send Origin on a WS handshake,
      so a missing Origin means a non-browser client (the native kiosk/voice
      panel, CLI tools, internal services). Those are not reachable by the
      cross-site-request threat CSWSH defends against, so we do not block them.
    - Origin present and in the allowlist → allow.
    - Origin present and NOT in the allowlist → reject (foreign web origin).
    """
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    return origin in _allowed_browser_origins()


async def _enforce_ws_origin(websocket: WebSocket) -> bool:
    """Apply the CSWSH origin allowlist to a WS handshake.

    Returns True when the connection may proceed. On rejection it closes the
    handshake before accept (the ASGI server turns a pre-accept close into an
    HTTP 403; the 1008 policy-violation code is recorded for clients that see
    it) and returns False — the caller MUST return immediately.
    """
    if _ws_origin_allowed(websocket):
        return True
    # Throttled per (origin, path): a browser tab that keeps reconnecting after
    # a 403 (2026-10-04: a verification harness on :8443, 65 lines in 3 h, each
    # tripled by uvicorn's own 403 lines) must not bury real warnings. The first
    # rejection logs at once; repeats fold into one "(+N similar suppressed)".
    log_throttled(
        logger,
        logging.WARNING,
        f"ws-origin-reject:{websocket.headers.get('origin')}:{websocket.url.path}",
        "Rejected cross-origin WebSocket handshake: origin=%r path=%s",
        websocket.headers.get("origin"),
        websocket.url.path,
    )
    await websocket.close(code=1008)
    return False


app.add_middleware(
    CORSMiddleware,
    # Same allowlist the WS CSWSH guard uses (base list + ZOE_ALLOWED_WS_ORIGINS
    # extras) so HTTP CORS and WebSocket origin policy can never drift apart.
    allow_origins=sorted(_allowed_browser_origins()),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Host and Origin check (ZOE_HOST_ORIGIN_CHECK=off|shadow|enforce, default shadow = log only, no response changes;
# middleware/host_origin.py). Outside CORS, so a cross-site simple request is judged before CORS lets it through; inside the
# relay gate, which stays outermost. It reads the same browser-origin list as CORS and the WebSocket guard.
from middleware.host_origin import HostOriginMiddleware  # noqa: E402

app.add_middleware(HostOriginMiddleware, allowed_origins=_allowed_browser_origins)

# Relay ingress gate (flag-dark, ZOE_RELAY_INGRESS - a no-op while it is off). Added LAST so it is the OUTERMOST middleware: a
# relayed request without a bound client certificate AND a matching device credential is refused before CORS or any route runs.
app.add_middleware(relay_ingress.RelayIngressMiddleware)
# The Zoe OS request scope (middleware/request_scope.py): the ONE erase-stamp snapshot of an HTTP request, taken before anything
# else runs (the relay gate included; it only takes a small copy, and only while a door is on). Added last = outermost.
from middleware.request_scope import RequestScopeMiddleware  # noqa: E402

app.add_middleware(RequestScopeMiddleware)

app.include_router(calendar_router)
app.include_router(lists_router)
# a change the Zoe OS kernel refused at any area's door (kernel_door.Refused: list_service.ListRefused, ...) is a 403 with that
# area's plain sentence. ONE handler for every area: Starlette finds it for a subclass through the exception's class chain.
from kernel_door import Refused as _DoorRefused, refused_response as _door_refused_response  # noqa: E402
app.add_exception_handler(_DoorRefused, _door_refused_response)
app.include_router(people_router)
app.include_router(memories_router)
app.include_router(reminders_router)
app.include_router(notes_router)
app.include_router(journal_router)
app.include_router(transactions_router)
app.include_router(weather_router)
app.include_router(system_router)
app.include_router(_agent_card_router)
app.include_router(notifications_router)
app.include_router(chat_router)
app.include_router(ui_router)
app.include_router(voice_tts_router)
from routers.voice_settings import router as voice_settings_router  # noqa: E402
from routers.face_id import router as face_id_router  # noqa: E402
from routers.voice_speaker_adapt import router as voice_speaker_adapt_router  # noqa: E402
from routers.enrollment import router as enrollment_router  # noqa: E402

app.include_router(voice_settings_router)
app.include_router(face_id_router)
app.include_router(voice_speaker_adapt_router)
app.include_router(enrollment_router)
app.include_router(user_profile_router)
app.include_router(dashboard_router)
app.include_router(board_router)
app.include_router(stubs_router)
app.include_router(push_router)
app.include_router(proactive_router)
app.include_router(panel_auth_router)
app.include_router(panel_provision_router)
# The kiosk credential (panel-remote-access design 4.2): POST /api/panels/PANEL/kiosk-ticket + /api/panels/kiosk-enter.
# Flag-dark (ZOE_PANEL_KIOSK_CREDENTIAL); both routes 404 while it is off.
from routers.panel_kiosk import router as panel_kiosk_router
app.include_router(panel_kiosk_router)
# Relay client-certificate binding (panel-anywhere R1): /api/panels/PANEL/client-certs. 404 while ZOE_RELAY_INGRESS is off.
from routers.panel_relay import gate_router as panel_relay_gate_router, router as panel_relay_router
app.include_router(panel_relay_router)
app.include_router(panel_relay_gate_router)
# Registered AFTER panel_provision on purpose: that router's more specific
# /api/panels/provision/{code} must win over /api/panels/{device_id}/config
# (FastAPI matches routes in registration order).
from routers.panel_config import router as panel_config_router
app.include_router(panel_config_router)
from routers.rooms import router as rooms_router
app.include_router(rooms_router)
# GET /api/system/stats - the desktop dashboard's System card (member-only, read-only).
from routers.system_stats import router as system_stats_router
app.include_router(system_stats_router)
app.include_router(capability_matrix_router)
app.include_router(music_router)
from routers.music_setup import router as music_setup_router
app.include_router(music_setup_router)
from routers.multica_ui import router as multica_ui_router
app.include_router(multica_ui_router)
from routers.music_ma_ui import router as music_ma_ui_router
app.include_router(music_ma_ui_router)
from routers.handoff import router as handoff_router
app.include_router(handoff_router)
from routers.routines import router as routines_router      # flag-dark (ZOE_ROUTINES): every route 404 while off
app.include_router(routines_router)
from routers.routines import follow_flag_in_openapi
follow_flag_in_openapi(app)          # the cached /openapi.json follows ZOE_ROUTINES when it flips
from routers.smart_home_setup import router as smart_home_setup_router
app.include_router(smart_home_setup_router)
app.include_router(skybridge_router)
app.include_router(autoresearch_router)
app.include_router(pi_intent_lab_router)

from routers.portrait import router as portrait_router
app.include_router(portrait_router)

from routers.geo import router as geo_router
app.include_router(geo_router)

from routers.ha_control import router as ha_control_router
app.include_router(ha_control_router)
from routers.ha_ui import router as ha_ui_router
app.include_router(ha_ui_router)

from routers.auth import router as auth_router
app.include_router(auth_router)

# The struggles report (struggle_detector, ZOE_STRUGGLE_DETECT): admin persons only, read-only.
from routers.struggles import router as struggles_router  # noqa: E402
app.include_router(struggles_router)

# The owner's decide page over the evolution queue (evolution_inbox; page evolution.html): admin persons only, approving applies nothing.
from routers.evolution_inbox import router as evolution_inbox_router  # noqa: E402
app.include_router(evolution_inbox_router)

# Change notices (change_notices, ZOE_CHANGE_NOTICES): the owner's preferences, status and kill switch; admin persons only.
from routers.change_notices import router as change_notices_router  # noqa: E402
app.include_router(change_notices_router)

# Zoe's own iPhone app, M0 (phone_app, ZOE_PHONE_APP, default off = every route 404s): pairing by panel QR + push-token registry.
from routers.phone_app import router as phone_app_router  # noqa: E402
app.include_router(phone_app_router)
# Wake-up alarms (alarms, ZOE_ALARMS, default off = every route 404s): docs/architecture/alarms.md.
from routers.alarms import router as alarms_router  # noqa: E402
app.include_router(alarms_router)
from routers.presence import router as presence_router  # noqa: E402  (flag-dark ZOE_HA_PRESENCE=on)
app.include_router(presence_router)

try:
    from routers.voice_livekit import router as voice_livekit_router
    app.include_router(voice_livekit_router)
    logger.info("LiveKit audio upload endpoint registered")
except Exception as _lk_router_exc:
    logger.warning("LiveKit router not loaded (non-fatal): %s", _lk_router_exc)

# Telegram voice notes (flag-dark): the two internal media contracts for the
# Telegram lane. Mounted ONLY when ZOE_TELEGRAM_MEDIA is on — flag off = 404.
# Calls the service's existing Moonshine/Kokoro helpers; voice path untouched.
from routers import telegram_media as _telegram_media  # noqa: E402
_telegram_media.register(app)

# Persona layer, phase 0 (flag-dark): GET/PUT /api/persona, reset, per-member mode. Mounted
# ONLY when ZOE_PERSONA_LAYER is on — flag off = 404. See docs/governance/emotional-safety-note.md.
from routers import persona as _persona_router  # noqa: E402
_persona_router.register(app)

# Member register (flag-dark): GET/PUT/DELETE /api/member-register/... Mounted ONLY when ZOE_MEMBER_REGISTER is on.
from routers import member_register as _member_register_router  # noqa: E402
_member_register_router.register(app)

# Omi pendant recordings (flag-dark): the Pi sync service's upload endpoint + the owner's list/get/patch/delete. Mounted ONLY
# when ZOE_OMI_SYNC_ENABLED is on — flag off = 404. Calls the existing Moonshine helper; the voice path is untouched.
from routers import omi_recordings as _omi_router  # noqa: E402
_omi_router.register(app)
from routers import omi_day_review as _omi_dr_router  # noqa: E402
_omi_dr_router.register(app)
# Panel review cards (flag-dark): taps on the "on your plate" / day review cards a voice turn pushes to its panel. Mounted ONLY when
# ZOE_PANEL_REVIEW_CARDS is on - flag off = 404. The voice side is a fast tier (panel_review_cards.tier).
from routers import panel_review_cards as _panel_cards_router  # noqa: E402
_panel_cards_router.register(app)
# Household notifications (ZOE_NOTIFICATIONS, default on): taps on the notifications card an orb press / "read them" pushes to its
# panel. Mounted ONLY when the flag is on - off = 404. Spec: docs/knowledge/notifications.md.
from routers import notifications as _notifications_router  # noqa: E402
_notifications_router.register(app)
# Transcript check (flag-dark): the panel screen for the words the night re-pass could not settle. Mounted ONLY when
# ZOE_TRANSCRIPT_CHECK=on - off/shadow = 404 (shadow shows nothing). The voice side is transcript_check.tier + the appended ask.
from routers import transcript_check as _transcript_check_router  # noqa: E402
_transcript_check_router.register(app)
# Check Zoe (flag-dark): the panel's plain-words health page (Settings > System). Mounted ONLY when ZOE_CHECK_PAGE is on - off = 404,
# and the panel then shows no menu entry. Read-only; checks + fixed sentences in check_zoe.py.
from routers import check_zoe as _check_zoe_router  # noqa: E402
_check_zoe_router.register(app)
# Memories card (flag-dark): taps on the "what I know about you" card a voice turn pushes to its panel (That's wrong / Forget /
# Where's this from). Mounted ONLY when ZOE_MEMORIES_VOICE is on - flag off = 404. The voice side is memories_voice.tier.
from routers import memories_card as _memories_card_router  # noqa: E402
_memories_card_router.register(app)
# Caregiver curation (flag-dark, memories-space P7): an adult admin adds memories for a child (and for an adult who opted a category
# in). Always mounted; every route answers 404 while ZOE_MEMORIES_CURATORS is off (read per request).
from routers.memories_curation import router as _memories_curation_router  # noqa: E402
app.include_router(_memories_curation_router)

# Contact cards (flag-dark): the member's own multi-value contact fields with provenance, vCard export/import and the merge-review
# queue (migration 0053, contacts_store.py). Mounted ONLY when ZOE_CONTACTS_API is on — flag off = 404. No sync engine.
from routers import contacts as _contacts_router  # noqa: E402
_contacts_router.register(app)

# Settings > Bluetooth devices (flag-dark): the household admin's scan/connect/disconnect/forget/update controls and the per-panel
# agent's poll/report lane. Mounted ONLY when ZOE_BLUETOOTH_SETTINGS is on — flag off = 404. Never touches the voice path.
from routers import bluetooth as _bluetooth_router  # noqa: E402
_bluetooth_router.register(app)


@app.get("/.well-known/agent.json", include_in_schema=False)
async def a2a_well_known():
    """A2A v1.0 agent discovery — served inline to avoid redirect caching issues."""
    from routers.system import _build_agent_card
    return _build_agent_card()


from db_pool import PoolExhaustedError as _PoolExhaustedError


@app.exception_handler(_PoolExhaustedError)
async def _pool_exhausted_handler(request: Request, exc: _PoolExhaustedError):
    """Map pool exhaustion to a diagnosable 503 instead of a generic 500.

    Any endpoint using Depends(get_db) raises PoolExhaustedError before its
    handler body runs when the pool is drained; without this mapping clients
    would see FastAPI's opaque 500 and lose the outage signature."""
    return JSONResponse(
        {"detail": str(exc), "error": "db_pool_exhausted"}, status_code=503
    )


# /health pool-check cache: watchdogs poll /health frequently, so the pooled
# acquire+SELECT 1 probe runs at most once per TTL and the verdict is reused.
# Keeps the fast path allocation-free while still catching exhaustion within ~5s.
# Only a HEALTHY verdict is cached — see below.
_POOL_HEALTH_TTL_S = 5.0
_pool_health_cache = {"checked_at": 0.0, "healthy": True, "detail": "not checked yet"}


@app.get("/health")
async def root_health():
    # Honest health: verify a pooled DB connection is actually acquirable.
    # The 2026-07-12 outage drained the pool while /health stayed 200 — every
    # chat request hung, invisible to monitoring. Conservative by design:
    # only a genuine acquire timeout reports 503 (check_pool_health fails open
    # on every other condition), because a false 503 triggers watchdog restarts.
    # Only a healthy verdict is cached: while unhealthy we re-probe every call
    # (bounded at 2s) so a recovered pool flips back to 200 immediately instead
    # of holding a stale 503 for the TTL and triggering a needless watchdog restart.
    now = time.monotonic()
    if (not _pool_health_cache["healthy"]) or (
        now - _pool_health_cache["checked_at"] > _POOL_HEALTH_TTL_S
    ):
        try:
            from db_pool import check_pool_health
            healthy, detail = await check_pool_health(timeout_s=2.0)
        except Exception as exc:  # health must never crash on a probe error
            healthy, detail = True, f"pool check unavailable: {exc}"
        _pool_health_cache.update(checked_at=now, healthy=healthy, detail=detail)

    body = {
        "status": "ok" if _pool_health_cache["healthy"] else "unhealthy",
        "service": "zoe-data",
        "version": "1.0.0",
        "memory_capture": _memory_capture_health,
        "db_pool": {
            "healthy": _pool_health_cache["healthy"],
            "detail": _pool_health_cache["detail"],
        },
    }
    # Deploy quiet-wait signal (scripts/maintenance/wait_household_quiet.sh): seconds since the
    # newest panel voice turn, null when none since this process started. A bare number, no
    # household data; never allowed to fail /health.
    try:
        # Household-filtered stamp only: _VOICE_SESSIONS is refreshed by probe/harness panel commands too.
        from voice_activity import last_activity_age_s
        _age = last_activity_age_s()
        body["last_voice_turn_age_s"] = None if _age is None else round(max(0.0, _age), 1)
    except Exception:  # noqa: BLE001
        body["last_voice_turn_age_s"] = None
    # Panel speaker model (panel_speaker_health): alarm = a panel has reported it cannot score voices for longer than
    # ZOE_PANEL_SPEAKER_ALARM_MIN. States + minutes only. Never fails /health (and never turns it 503: the API itself is fine).
    try:
        import panel_speaker_health as _psh
        body["panel_speaker"] = _psh.snapshot()
    except Exception:  # noqa: BLE001
        body["panel_speaker"] = None
    # Forget ledger (memory_forgotten): "configured" | "unconfigured", read by scripts/maintenance/zoe_health.py. An enum only.
    try:
        import memory_forgotten
        body["forget_ledger"] = memory_forgotten.ledger_state()
    except Exception:  # noqa: BLE001
        body["forget_ledger"] = "unconfigured"      # fail closed: unreadable ledger state is never reported as fine
        body["forget_ledger_reason"] = "module_error"
    if not _pool_health_cache["healthy"]:
        return JSONResponse(body, status_code=503)
    return body


@app.get("/readyz")
async def root_readyz():
    report = await _build_readiness_report(use_cache=True)
    return JSONResponse(report, status_code=200 if report["ready"] else 503)


@app.get("/api/router/classify")
async def router_classify(text: str, _: None = Depends(require_internal_token)):
    """Tier-1 semantic router test endpoint: classify an utterance into a domain.
    Internal-token gated (like /metrics) — it exposes per-domain scores, the
    active mode and the threshold, which could be used to calibrate utterances
    to influence routing if the service were LAN-exposed."""
    import semantic_router as _sr
    return {"enabled": _sr.is_enabled(), "mode": _sr.mode(),
            "threshold": _sr.threshold(), **(await asyncio.to_thread(_sr.route, text))}


@app.get("/api/settings")
async def app_settings():
    """Public settings consumed by frontend widgets (e.g. music widget HA deep-link)."""
    import os
    return {
        "homeassistant_url": os.environ.get("HA_BASE_URL", "http://homeassistant.local:8123"),
    }


@app.get("/metrics")
async def prometheus_metrics(_: None = Depends(require_internal_token)):
    """Prometheus scrape endpoint.

    Exposes counters/gauges from `memory_metrics.REGISTRY` (MemPalace ingest,
    search latency, PII rejects, feedback, training, routing). Refreshes the
    per-user collection-size gauge inline so dashboards always see current
    values, and re-syncs the memory-loop zero-effect alert gauges against the
    current threshold. Uses `prometheus_client.generate_latest` with our
    dedicated registry to avoid leaking default Python/process metrics.
    """
    from fastapi.responses import Response
    from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
    from memory_metrics import REGISTRY, refresh_memory_loop_gauges, snapshot_collection_sizes

    await snapshot_collection_sizes()
    refresh_memory_loop_gauges()
    return Response(
        content=generate_latest(REGISTRY),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.post("/api/internal/broadcast")
async def internal_broadcast(payload: dict, _: None = Depends(require_internal_token)):
    """Internal endpoint for MCP server to trigger WebSocket broadcasts."""
    channel = payload.get("channel", "all")
    event_type = payload.get("event_type", "update")
    data = payload.get("data", {})
    if channel == "lists":       # these carry a list item's words: a private list's go to its owner only
        import list_sharing

        await list_sharing.push_list_change(broadcaster, event_type, data)
        return {"ok": True}
    await broadcaster.broadcast(channel, event_type, data)
    return {"ok": True}


def _is_ws_guest(user: dict) -> bool:
    """True for the guest sentinel identity (user_id ``guest`` or role ``guest``)."""
    from auth import GUEST_USER_ID
    return str(user.get("user_id") or "") == GUEST_USER_ID or str(user.get("role") or "").lower() == "guest"


def _push_channel_is_panel(channel: str) -> bool:
    """``panel_<id>`` and ``push.NO_PANEL_CHANNEL`` (``panel:none``): channels only a panel's own socket joins."""
    return str(channel or "").strip().lower().startswith(("panel_", "panel:"))


def _device_token_may_join(device_info: dict, panel_id: str) -> bool:
    """A device token joins only ITS OWN panel's channel (``ZOE_PANEL_PUSH_PROOF``: enforce refuses another
    panel's, shadow admits and logs, off skips). A token row without a panel id names no panel: refused too."""
    import panel_principal

    token_panel = str((device_info or {}).get("panel_id") or "").strip()
    if token_panel and token_panel == str(panel_id or "").strip():
        return True
    mode = panel_principal.panel_push_mode()
    if mode == "off":
        return True
    log_throttled(
        logger, logging.WARNING, f"panel-push-token:{token_panel}:{panel_id}",
        "panel push: %s panel %s's device token joining panel %s",
        "WOULD REFUSE (shadow)" if mode == "shadow" else "refused", token_panel[:64], str(panel_id)[:64],
    )
    return mode == "shadow"


async def _panel_push_proven(websocket, panel_id: str) -> bool:
    """A socket WITHOUT a member session may join ``panel_<panel_id>`` only when it proves it IS that
    panel (``panel_principal.request_is_this_panel``: the kiosk credential naming it, or its registered
    address via nginx's X-Real-IP). The device-token path is checked in ``websocket_push`` itself.

    ``ZOE_PANEL_PUSH_PROOF`` (per call): ``enforce`` (default) refuses, ``shadow`` admits and logs
    "would refuse", ``off`` skips the check. No socket (a direct call) cannot prove anything: refused
    under enforce. Never raises."""
    import panel_principal

    mode = panel_principal.panel_push_mode()
    if mode == "off":
        return True
    try:
        proven = websocket is not None and await panel_principal.request_is_this_panel(websocket, panel_id)
    except Exception:  # noqa: BLE001 - fail closed
        proven = False
    if proven:
        return True
    try:
        peer = panel_principal.trusted_client_ip(websocket) if websocket is not None else ""
    except Exception:  # noqa: BLE001
        peer = ""
    log_throttled(
        logger, logging.WARNING, f"panel-push-proof:{panel_id}:{peer}",
        "panel push: %s a subscriber for panel %s from %s without the panel's credential (no member session, "
        "no device token, kiosk credential or registered address)",
        "WOULD REFUSE (shadow)" if mode == "shadow" else "refused", str(panel_id)[:64], str(peer)[:64],
    )
    return mode == "shadow"


async def _resolve_subscribable_panel(panel_id: str, session_id: str | None, websocket=None) -> str | None:
    """Resolve the *canonical* panel channel a browser push socket may subscribe to.

    Returns the panel_id whose ``panel_{id}`` channel the socket should join, or
    ``None`` to reject the connection.

    A single physical browser may hold several ``ui_panel_sessions`` rows for one
    session over its life: a generated ``panel_xxxx`` alias captured from
    localStorage, plus the REGISTERED id (e.g. ``zoe-touch-pi``). But server pushes
    (``broadcast_to_panel``) are addressed to the registered panel, and the
    registered ids are exactly the rows in the ``panels`` table — generated aliases
    are written to ``ui_panel_sessions`` by bind but never to ``panels``.

    Resolution prefers the session's REGISTERED panel (a bound row whose id is in
    ``panels``) over a generated alias, which closes the whole "stale alias wins /
    rebinds" class instead of fixing it per-permutation. Crucially the selected
    registered row is TIED TO THE CONNECTING panel, so a session that holds rows for
    SEVERAL registered panels (e.g. A and B) can't misroute:
      1. Among the session's registered bound rows, prefer the one whose
         ``panel_id`` IS the connecting id; only when none is (the connecting id is
         a generated alias, not a registered row) fall back to the foreground /
         most-recently-seen registered row. So panel A reconnecting always joins
         ``panel_A`` even when panel B is foreground in the same session, while a
         generated ``panel_xxxx`` still resolves to the registered
         ``panel_zoe-touch-pi``. (An alias has no column linking it to a specific
         registered panel; the session's foreground/most-recent registered panel is
         the documented best-guess target for it.)
      2. Else (the session has only generated aliases, or no session_id) fall back
         to the connecting id when it is itself a bound row the user owns — under
         this session, or a NULL-session legacy/device bind.
      * admin/agent roles may target any explicit panel_id.
      * an unresolved session defers to the registered-panel guest policy.
      * a VALID guest session (role/user_id ``guest``) uses its bound row when it has one,
        else the SAME registered-panel guest policy (``panels.allow_guest``) -- no wider
        than a session-less socket, so the member->guest reclaim window cannot deafen it.
      * a socket with NO member session (none, invalid, or a guest) must ALSO prove it is the
        panel it joins (``_panel_push_proven``; ``websocket`` is the handshake it is judged by).
    A user can never reach a panel their session/account isn't bound to (every
    query filters on ``user_id``).
    """
    user = await _resolve_ws_session(session_id)
    if user is None:
        if panel_id and await _panel_allows_guest_push(panel_id) and await _panel_push_proven(websocket, panel_id):
            return panel_id
        return None
    user_id = str(user.get("user_id") or "")
    role = str(user.get("role") or "").lower()
    if not user_id:
        return None
    if _is_ws_guest(user):
        # A guest session is not evidence of anything (POST /api/auth/guest mints one for any
        # caller), so every panel channel a guest reaches - its bound row or the guest policy -
        # also needs the panel's own proof (_panel_push_proven, 2026-10-19).
        # A VALID guest session (a kiosk that recovered from an expired PIN session mints one).
        # Its own ui_panel_sessions row does not exist yet while the panel is still owned by the
        # member it replaced (routers/ui_actions._authorize_panel refuses the guest's bind with
        # 403 until that row is 300 s stale), so the row-based rules below would refuse the socket
        # for up to 5 minutes and a non-home touch page that loads websocket-sync.js would miss
        # every voice:* event. Fall back to EXACTLY the policy a session-less socket gets: the
        # registered panel must explicitly allow guests. A guest therefore sees nothing an
        # anonymous panel socket could not already join; it never reaches a member's user
        # channels (this returns only a panel channel, never a user_id) nor a panel that
        # disallows guests. A bound guest row (checked first) still wins on any panel.
        if not panel_id:
            return None
        resolved = await _resolve_bound_panel(user_id, session_id, panel_id)
        if resolved:
            return resolved if await _panel_push_proven(websocket, resolved) else None
        if await _panel_allows_guest_push(panel_id) and await _panel_push_proven(websocket, panel_id):
            return panel_id
        return None
    if role == "agent" or admin_role_or(role, ("admin",)):
        # Trusted roles may subscribe to an explicit panel channel as-is.
        return panel_id or None
    if not panel_id:
        return None
    return await _resolve_bound_panel(user_id, session_id, panel_id)


async def _resolve_bound_panel(user_id: str, session_id: str | None, panel_id: str) -> str | None:
    """The row-based half of :func:`_resolve_subscribable_panel`: the panel channel this
    user's session is BOUND to (see that docstring for the resolution rules), or None."""
    try:
        # get_db_ctx, NOT `async for db in get_db()`: this guard RETURNS from inside
        # the DB block, and returning out of get_db()'s generator LEAKS the pooled
        # connection (see #953). The panel kiosk retries its push socket every few
        # seconds, so each leaked conn compounds — max_size=10 drained the WHOLE
        # pool within a minute of deploy and took every DB-backed endpoint down
        # (voice, chat, API) while /health stayed green. The context manager
        # releases on ANY exit path.
        from db_pool import get_db_ctx

        async with get_db_ctx() as db:
            # (1) CANONICAL: a REGISTERED panel (a bound row whose panel_id exists
            # in `panels`) for this session + user. The connecting id is tied into
            # the choice via `(s.panel_id = ?) DESC`, which ranks the row for the
            # CONNECTING panel first. So when the session holds rows for several
            # registered panels (A and B), panel A's socket resolves to panel_A —
            # never whichever row happens to win is_foreground/last_seen_at. Only
            # when the connecting id is NOT one of the session's registered rows
            # (it is a generated alias) does the foreground/recency order decide;
            # that is the documented fallback (an alias has no column linking it to
            # a specific registered panel, so the foreground/most-recent registered
            # panel is the best canonical target — this still routes panel_<alias>
            # to panel_zoe-touch-pi). user_id scoping keeps it the session's own.
            if session_id:
                cursor = await db.execute(
                    "SELECT s.panel_id FROM ui_panel_sessions s "
                    "JOIN panels p ON p.panel_id = s.panel_id "
                    "WHERE s.chat_session_id = ? AND s.user_id = ? "
                    "ORDER BY (s.panel_id = ?) DESC, "
                    "s.is_foreground DESC, s.last_seen_at DESC LIMIT 1",
                    (session_id, user_id, panel_id),
                )
                row = await cursor.fetchone()
                if row and row["panel_id"]:
                    return str(row["panel_id"])

            # (2) No registered panel for this session (only generated aliases, or
            # no session_id). Authorise the connecting id when it is itself a bound
            # row the user owns — under this session, or a NULL-session legacy/device
            # bind — and subscribe to its own channel.
            cursor = await db.execute(
                "SELECT 1 FROM ui_panel_sessions "
                "WHERE panel_id = ? AND user_id = ? "
                "AND (chat_session_id = ? OR chat_session_id IS NULL) LIMIT 1",
                (panel_id, user_id, session_id),
            )
            if await cursor.fetchone():
                return panel_id
            return None
    except Exception as exc:
        logger.debug("push websocket panel session validation failed: %s", exc)
        return None


async def _panel_allows_guest_push(panel_id: str) -> bool:
    """Return true when a registered active panel explicitly allows guest use."""
    try:
        # get_db_ctx, NOT `async for db in get_db()` — returning from inside the
        # generator leaks the pooled connection (#953); this function returns from
        # inside the block and runs on every kiosk push reconnect. See
        # _resolve_subscribable_panel for the incident this caused.
        from db_pool import get_db_ctx

        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT allow_guest, is_active FROM panels WHERE panel_id = ? LIMIT 1",
                (panel_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return False
            return bool(row["allow_guest"]) and bool(row["is_active"])
    except Exception as exc:
        logger.debug("push websocket guest panel validation failed: %s", exc)
        return False
    return False


async def _receive_ws_text_with_deadline(websocket: WebSocket) -> str:
    return await asyncio.wait_for(
        websocket.receive_text(),
        timeout=WS_IDLE_TIMEOUT_SECONDS,
    )


async def _run_push_ws_loop(
    websocket: WebSocket,
    disconnect_channel: str,
    *,
    allow_catchup: bool = False,
):
    try:
        while True:
            data = await _receive_ws_text_with_deadline(websocket)
            if data == "ping":
                await broadcaster.send_to(websocket, {"type": "pong"})
            elif allow_catchup and data.startswith("catchup:"):
                _, _, raw_seq = data.partition(":")
                try:
                    seq = int(raw_seq)
                except (TypeError, ValueError):
                    await broadcaster.send_to(websocket, {
                        "type": "error",
                        "error": "invalid_catchup_sequence",
                    })
                    continue
                if seq < 0:
                    await broadcaster.send_to(websocket, {
                        "type": "error",
                        "error": "invalid_catchup_sequence",
                    })
                    continue
                await broadcaster.catchup(websocket, seq)
    except WebSocketDisconnect:
        pass
    except asyncio.TimeoutError:
        logger.info("WebSocket idle timeout on channel %s", disconnect_channel)
        try:
            await websocket.close(1001, "Idle timeout")
        except Exception:
            pass
    finally:
        broadcaster.disconnect(websocket, disconnect_channel)


@app.websocket("/ws/push")
async def websocket_push(
    websocket: WebSocket,
    channel: str = Query("all"),
    panel_id: str = Query(default=""),
):
    """WebSocket push endpoint.

    Clients may connect with ?panel_id=<id> to subscribe to their dedicated
    panel channel (receives both global 'all' events AND panel-specific events).
    Without panel_id, falls back to the plain channel subscription.
    """
    # CSWSH guard: reject foreign browser origins before any auth/session work.
    if not await _enforce_ws_origin(websocket):
        return
    # -----------------------------------------------------------------
    # WebSocket auth and session validation
    # -----------------------------------------------------------------
    # 1. Panel connections are exempted as long as a valid device token is present
    if panel_id:
        token_header = websocket.headers.get("X-Device-Token", "")
        device_info = None
        if token_header:
            from routers.panel_auth import lookup_device_token
            device_info = lookup_device_token(token_header)
        session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
        # A valid device token (the Pi kiosk) subscribes under its own connecting
        # id. Browser WebSockets cannot send X-Device-Token; for them resolve the
        # CANONICAL bound panel id from the session and subscribe there, so the
        # socket joins the channel pushes are actually sent to even when the client
        # connected under a different alias id.
        subscribe_panel_id = panel_id
        if device_info and not _device_token_may_join(device_info, panel_id):
            await websocket.close(1008, "Device token is for another panel")
            return
        if not device_info:
            subscribe_panel_id = await _resolve_subscribable_panel(panel_id, session_id, websocket)
            if not subscribe_panel_id:
                await websocket.close(1008, "Invalid device token")
                return
        # RELAYED socket: it may only join the channel of the panel its certificate + credential were proven to be (a stolen panel
        # must not listen in on the household's other panels). `subscribe_panel_id` is the RESOLVED id (an alias maps to its
        # registered panel first), so an alias of its own panel still works.
        if not relay_ingress.panel_subscription_allowed(subscribe_panel_id):
            await websocket.close(1008, "Panel not bound to this certificate")
            return
        # Panel token or bound browser session verified; subscribe to panel push.
        await broadcaster.connect_panel(websocket, subscribe_panel_id, alias=panel_id)
        # Clean up under the RESOLVED id we actually subscribed to — not the
        # connecting alias. A browser that connected as panel_<alias> but resolved
        # to panel_<registered> would otherwise hand disconnect the wrong channel.
        # (disconnect() self-heals via the broadcaster's per-socket panel map, so
        # this isn't a live leak, but aligning the channel keeps cleanup correct,
        # explicit, and robust to future broadcaster refactors.)
        disconnect_channel = f"panel_{subscribe_panel_id}"
    else:
        # Non-panel: perform lightweight session validation via zoe-auth HTTP.
        session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
        if not session_id:
            await websocket.close(1008, "Missing session identifier")
            return
        # Use a direct zoe-auth call rather than a fake Starlette Request to avoid
        # fragility around scope fields and the fail-open degraded-user path.
        user = await _resolve_ws_session(session_id)
        if user is None:
            await websocket.close(1008, "Invalid session")
            return
        # One role policy for every socket (_ws_role_signed_in): any signed-in
        # zoe-auth role, never a guest. A degraded pass-through session (zoe-auth
        # unreachable, role=member) is still permitted — intentional for a
        # single-family LAN; do not assume this allowlist blocks anonymous callers
        # during an auth-service outage.
        if not _ws_role_signed_in(user):
            await websocket.close(1008, "Insufficient privileges")
            return
        # A panel's channel is joined through ?panel_id= (the panel's own proof, above), never
        # by NAME: ?channel=panel_<id> let any signed-in socket read another panel's per-turn
        # cards and counted as a live panel subscriber. Admin/agent keep it (as with panel_id).
        if _push_channel_is_panel(channel) and not _ws_may_subscribe_for_anyone(user):
            import panel_principal

            if panel_principal.panel_push_mode() == "enforce":
                await websocket.close(1008, "Panel channels need the panel")
                return
            if panel_principal.panel_push_mode() == "shadow":
                log_throttled(
                    logger, logging.WARNING, f"panel-push-by-name:{channel}",
                    "panel push: WOULD REFUSE (shadow) a member socket joining %s by name", str(channel)[:64],
                )
        # Auth OK – connect to requested channel
        await broadcaster.connect(
            websocket, channel, user_id=str(user.get("user_id") or "")
        )
        disconnect_channel = channel
    # -----------------------------------------------------------------
    # Normal data relay loop
    await _run_push_ws_loop(websocket, disconnect_channel, allow_catchup=True)


@app.websocket("/api/calendar/ws/{user_id}")
async def calendar_ws(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    # Validate user_id against the session: member role may only subscribe to their own channel.
    # admin/agent roles may subscribe on behalf of any user (e.g. background sync).
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "calendar", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "calendar")


@app.websocket("/api/lists/ws/{user_id}")
async def lists_ws_with_user(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    # Validate user_id against the session: member role may only subscribe to their own channel.
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "lists", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "lists")


@app.websocket("/api/lists/ws")
async def lists_ws(websocket: WebSocket):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    await broadcaster.connect(
        websocket, "lists", user_id=str(user.get("user_id") or "")
    )
    await _run_push_ws_loop(websocket, "lists")


@app.websocket("/api/people/ws/{user_id}")
async def people_ws(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    # Validate user_id against the session: member role may only subscribe to their own channel.
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "people", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "people")


@app.websocket("/api/reminders/ws/{user_id}")
async def reminders_ws(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    # Validate user_id against the session: member role may only subscribe to their own channel.
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "reminders", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "reminders")


@app.websocket("/api/notes/ws/{user_id}")
async def notes_ws(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    # Validate user_id against the session: member role may only subscribe to their own channel.
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "notes", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "notes")


@app.websocket("/api/journal/ws/{user_id}")
async def journal_ws(websocket: WebSocket, user_id: str):
    if not await _enforce_ws_origin(websocket):
        return
    session_id = websocket.query_params.get("session_id") or websocket.headers.get("X-Session-ID")
    user = await _resolve_ws_session(session_id)
    if not _ws_role_signed_in(user):
        await websocket.close(1008, "Unauthorized")
        return
    if _ws_channel_forbidden(user, user_id):
        await websocket.close(1008, "Forbidden")
        return
    await broadcaster.connect(
        websocket, "journal", user_id=user_id  # the channel OWNER (ownership enforced above); delegated admin/agent sockets must register under the member, or scoped broadcasts never reach them
    )
    await _run_push_ws_loop(websocket, "journal")


# ── WebSocket role policy (one rule, every socket) ───────────────────────────
# A socket is a SIGNED-IN channel. zoe-auth's built-in roles are admin, user (the
# DEFAULT for every ordinary account), family_member, child, guest — and admins can
# create ARBITRARY roles (api/admin.py::create_role) and assign them, so signed-in is
# decided by EXCLUSION (a real identity that is not the guest sentinel and carries a
# non-empty role), never by enumerating roles zoe-auth can extend. Until 2026-10-08
# every socket accepted only member/admin/agent, so every real "user" account was
# closed 1008 on EVERY socket — push and per-resource alike — and reconnected forever.
# Admin is decided by auth.is_admin_role (honours the family-admin alias, fail-closed);
# "agent" is the internal background-sync caller. Those two may subscribe on behalf of
# any user; everyone else only to their OWN {user_id} channel.
def _ws_role_signed_in(user: dict | None) -> bool:
    from auth import GUEST_USER_ID
    if not isinstance(user, dict):
        return False
    uid = user.get("user_id")
    role = user.get("role")
    if not isinstance(uid, str) or not uid or uid == GUEST_USER_ID:
        return False
    return isinstance(role, str) and bool(role) and role != "guest"


def _ws_may_subscribe_for_anyone(user: dict) -> bool:
    from auth import is_admin_role
    return is_admin_role(user.get("role")) or user.get("role") == "agent"


def _ws_channel_forbidden(user: dict, user_id: str) -> bool:
    """True when a session that is not admin/agent asks for a channel that is not its own."""
    return (not _ws_may_subscribe_for_anyone(user)) and user.get("user_id") != user_id


async def _resolve_ws_session(session_id: str | None) -> dict | None:
    """Resolve a browser session_id to a full user dict via zoe-auth HTTP.

    Returns a dict with at least ``user_id`` and ``role`` keys on success, or
    ``None`` if the session is absent, invalid, or explicitly rejected (401/403).

    On transient zoe-auth failures (5xx, timeout, connection error) the function
    returns a degraded-user dict (role=member) via auth._validate_with_auth_service.
    Because "member" is in every endpoint's allowlist, any caller that supplies a
    non-empty session_id string will be granted access while zoe-auth is unreachable
    (degraded pass-through).  This is intentional for single-family LAN deployments
    but callers must not assume the allowlist prevents unauthenticated access during
    an auth-service outage.
    """
    if not session_id:
        return None
    from auth import _validate_with_auth_service
    from fastapi import HTTPException

    try:
        user = await _validate_with_auth_service(session_id)
    except HTTPException:
        return None
    if user is not None and relay_ingress.current_panel() is not None:
        # RELAYED socket: a bare session id is not enough for a member (the kiosk's browser keeps one in storage). The member
        # needs a fresh sign-in at the panel the socket was proven to be; a guest session passes unchanged (panel-guest policy),
        # and an auth-outage principal is refused (never downgraded to a guest over the relay).
        if user.get("auth_degraded") or user.get("__zoe_degraded__"):
            return None
        if _ws_role_signed_in(user) and not await relay_ingress.member_allowed_here(str(user.get("user_id") or "")):
            return None
    return user


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
