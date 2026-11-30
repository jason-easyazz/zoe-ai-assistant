"""The request scope for the Zoe OS doors: ONE erase-stamp snapshot per HTTP request, taken as the request begins.

A plain ASGI middleware (not ``BaseHTTPMiddleware``, which runs the endpoint in another task), added LAST in ``main.py`` so it
is the outermost: the snapshot is taken before any other handler code runs, auth included, and everything the request does
reads that one snapshot (``kernel_door.request_scope`` / ``kernel_door.stamps_now``). With every door off: a flag read per area
and straight through; nothing copied, nothing set. A websocket is NOT scoped here: a socket lives for hours, so its scope is
opened per inbound message by the handler that acts on it (``kernel_door.request_scope``)."""
from __future__ import annotations

import kernel_door


class RequestScopeMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with kernel_door.request_scope():
            await self.app(scope, receive, send)
