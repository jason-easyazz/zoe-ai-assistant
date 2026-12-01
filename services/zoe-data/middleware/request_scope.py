"""The request scope for the Zoe OS doors: ONE erase-stamp snapshot per HTTP request, taken as the request begins.

A plain ASGI middleware (not ``BaseHTTPMiddleware``, which runs the endpoint in another task), added LAST in ``main.py`` so it
is the outermost: the snapshot is taken before any other handler code runs, auth included, and everything the request does
reads that one snapshot (``kernel_door.request_scope`` / ``kernel_door.stamps_now``). With every door off: a flag read per area
and straight through; nothing copied, nothing set. A websocket is NOT scoped here: a socket lives for hours, so its scope is
opened per inbound message by the handler that acts on it (``kernel_door.request_scope``)."""
from __future__ import annotations

import logging

import kernel_door

logger = logging.getLogger(__name__)


class RequestScopeMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The scope is opened by hand: a failure of its SET-UP must never change what sits inside this middleware (the access gate
        # answers as it would have), so it falls through to the app unscoped; an error of the app itself propagates untouched and
        # the app is called exactly once.
        opened = kernel_door.request_scope()
        try:
            opened.__enter__()
        except Exception as exc:
            logger.warning("request scope not opened (%s); serving unscoped", type(exc).__name__)
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            opened.__exit__(None, None, None)
