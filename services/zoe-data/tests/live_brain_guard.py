"""No test reaches the LIVE brain's llama-server (installed for the whole suite by ``conftest.py``).

Found 2026-12-05 (brain prompt-cache deep dive): a recurring 388/488/466-token chain of brain prompts with no ``BRAIN_SCHED`` line
displaced the household's voice prefix from the brain's one slot. All six occurrences (11-23 .. 12-05) fell 22-38 min after the
nightly ``self-hosted-tests.yml`` host-tests job started, at ~63% of ``services/zoe-data/tests``: a test reaching the real
``127.0.0.1:11434`` from the runner on the same box. Agent worktree runs on this box do the same. One of those landed 7 s after a
member's voice turn and turned the next turn into a full 5k-token re-prefill.

The guard sits at the REAL network transports (``httpx.HTTPTransport`` / ``httpx.AsyncHTTPTransport``), so a test's own
``MockTransport`` / respx fake for the same URL is untouched. A generation request (the paths ``brain_scheduler`` counts) to a
loopback host on the brain port raises ``httpx.ConnectError`` - what every caller already treats as "brain unreachable" - and the
test id is appended to ``$ZOE_TEST_STORE_DIR/live-brain-offenders.txt`` and logged. ``ZOE_LIVE_TESTS=1`` (the opt-in live suites)
disables it.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger("live_brain_guard")

BRAIN_PORT = 11434
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_GENERATION_PATHS = ("/v1/chat/completions", "/chat/completions", "/completion", "/v1/completions", "/completions")
_orig: dict = {}


def blocked(url: "httpx.URL") -> bool:
    try:
        host = (url.host or "").strip("[]").lower()
        port = url.port or (443 if url.scheme == "https" else 80)
        return host in _LOOPBACK and port == BRAIN_PORT and url.path.rstrip("/") in _GENERATION_PATHS
    except Exception:  # noqa: BLE001
        return False


def _record(url: "httpx.URL", log_path: Optional[str]) -> None:
    who = os.environ.get("PYTEST_CURRENT_TEST", "?")
    logger.warning("LIVE_BRAIN_GUARD refused %s %s (test=%s)", url.host, url.path, who)
    if log_path:
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"{who}\t{url.path}\n")
        except OSError:
            pass


def install(log_path: Optional[str] = None) -> bool:
    """Idempotent. Returns False when already installed or when ``ZOE_LIVE_TESTS=1``."""
    if _orig or os.environ.get("ZOE_LIVE_TESTS") == "1":
        return False
    _orig["sync"] = httpx.HTTPTransport.handle_request
    _orig["async"] = httpx.AsyncHTTPTransport.handle_async_request

    def handle_request(self, request):
        if blocked(request.url):
            _record(request.url, log_path)
            raise httpx.ConnectError("live brain is off limits to tests (tests/live_brain_guard.py)", request=request)
        return _orig["sync"](self, request)

    async def handle_async_request(self, request):
        if blocked(request.url):
            _record(request.url, log_path)
            raise httpx.ConnectError("live brain is off limits to tests (tests/live_brain_guard.py)", request=request)
        return await _orig["async"](self, request)

    httpx.HTTPTransport.handle_request = handle_request
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request
    return True


def uninstall() -> None:
    if _orig:
        httpx.HTTPTransport.handle_request = _orig.pop("sync")
        httpx.AsyncHTTPTransport.handle_async_request = _orig.pop("async")
