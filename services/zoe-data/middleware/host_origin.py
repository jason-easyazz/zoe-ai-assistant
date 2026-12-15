"""Host and Origin check for zoe-data (flag ``ZOE_HOST_ORIGIN_CHECK`` = off | shadow | enforce, default shadow).

The class of weakness this closes: zoe-data did not look at the ``Host`` or ``Origin`` of a request, and its sessions ride a
header rather than a cookie, so a request with no session is judged as a guest. A web page on any site, opened in a browser on
the home network, could therefore (1) re-point its own name at the box (DNS rebinding) and read whatever a guest may read, or
(2) send a cross-site "simple" request (a form or ``text/plain`` POST needs no CORS preflight, and CORS only hides the
response, it never stops the request) that changes state as a guest. The CORS allow-list and the WebSocket origin guard in
``main.py`` cannot see either: rebinding makes the page same-origin, and a simple request is delivered before CORS is asked.

The rules (enforce):

  a. ``Host`` must name this box: loopback, ``host.docker.internal`` (the name the containers use to reach the host), the box's
     own hostname, the hosts of every allowed browser origin (the one list ``main._allowed_browser_origins`` also feeds to CORS
     and the WebSocket guard; it carries the relay origin while relay ingress is on), the hosts of ``ZOE_BASE_URL`` /
     ``ZOE_PUBLIC_URL`` when set, and the extra names in ``ZOE_HOST_ORIGIN_ALLOWED_HOSTS``. An IP literal is also allowed when it is an address of this machine (checked by
     binding to it, cached): a browser that typed the box's IP is not the rebinding class, whichever interface it came in on.
     A request with no ``Host`` at all is not a browser request and passes.
  b. A state-changing request (any method but GET/HEAD/OPTIONS) that carries an ``Origin`` must carry one whose host is in that
     same allow-list (``Origin: null`` is refused: it is what sandboxed and cross-site redirected pages send); a browser request
     marked ``Sec-Fetch-Site: cross-site`` is refused. A request with neither header (the Telegram bot, the panel daemon, the
     brain, the MCP bridges, Home Assistant, Multica, curl) passes: it is not the cross-site class.
  c. A WebSocket upgrade is checked like (a) and (b) whatever its method, since a socket has no preflight at all.

A refusal is a 403 with one plain sentence (a WebSocket is closed with 1008 before accept, which the server sends as a 403).

``shadow`` changes no response: the request goes on untouched and one throttled line says what enforce would have refused, by
class and route template. The header values are never logged; ``fp`` is the first 8 hex of the SHA-256 of the offending host,
so an operator can check a candidate name (``printf %s name | sha256sum``) without the log carrying it. ``off`` is one flag
read and nothing else. A bug in the check itself passes the request in shadow and refuses it in enforce.
"""
from __future__ import annotations

import functools
import hashlib
import ipaddress
import logging
import socket
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from log_throttle import log_throttled
from typed_env import env_str, flag

logger = logging.getLogger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
REFUSAL_SENTENCE = "This request came from a site or address this Zoe does not recognise, so it was refused."

#: Names that always mean "this machine" (rule a). host.docker.internal is how nginx, Home Assistant and Multica reach the host
#: process from their containers (docker-compose ``extra_hosts``); it is not a name a public site can give a browser.
ALWAYS_ALLOWED_NAMES = frozenset({"localhost", "host.docker.internal"})

# refusal classes (the only values that ever reach the log besides the route template)
FOREIGN_HOST = "foreign_host"
FOREIGN_ORIGIN = "foreign_origin"
NULL_ORIGIN = "null_origin"
CROSS_SITE = "cross_site"


def mode() -> str:
    """``off`` | ``shadow`` | ``enforce`` (registry default ``shadow``), read per request."""
    return flag("ZOE_HOST_ORIGIN_CHECK")


def normalise_host(value: Optional[str]) -> Optional[str]:
    """``Host`` header (or a URL's netloc host) to a bare lower-case host: port, IPv6 brackets and a trailing dot removed.
    None for an empty value. Never raises."""
    if value is None:
        return None
    v = value.strip().lower()
    if not v:
        return None
    if v.startswith("["):
        end = v.find("]")
        return v[1:end] if end > 0 else v
    if v.count(":") == 1:
        v = v.split(":", 1)[0]
    return v.rstrip(".") or None


def _origin_host(origin: str) -> Optional[str]:
    try:
        return normalise_host(urlsplit(origin.strip()).hostname)
    except ValueError:
        return None


def _ip(host: str) -> Optional[ipaddress._BaseAddress]:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None


@functools.lru_cache(maxsize=64)
def _is_own_address(host: str) -> bool:
    """True when ``host`` is an IP literal bound to one of this machine's interfaces. Binding to a port-0 socket succeeds only
    for a local address and sends nothing. Cached: the box's addresses do not change per request, and the cache is bounded."""
    ip = _ip(host)
    if ip is None:
        return False
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.bind((str(ip), 0))
        return True
    except OSError:
        return False


def _hosts_of(urls: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for u in urls:
        h = _origin_host(u) if "://" in u else normalise_host(u)
        if h:
            out.add(h)
    return out


def allowed_hosts(origins: Iterable[str] = ()) -> frozenset[str]:
    """The allow-list of names (rule a), from configuration only; IP literals of this machine are checked separately."""
    names: set[str] = set(ALWAYS_ALLOWED_NAMES)
    names |= _hosts_of(origins)
    try:
        own = normalise_host(socket.gethostname())
        if own:
            names.add(own)
            if "." not in own:
                names.add(own + ".local")
    except OSError:
        pass
    names |= _hosts_of(u for u in (env_str("ZOE_BASE_URL", ""), env_str("ZOE_PUBLIC_URL", "")) if u)
    names |= _hosts_of(flag("ZOE_HOST_ORIGIN_ALLOWED_HOSTS"))
    return frozenset(names)


def host_allowed(host: Optional[str], names: frozenset[str]) -> bool:
    if host is None:
        return True
    if host in names:
        return True
    ip = _ip(host)
    if ip is None:
        return False
    return ip.is_loopback or _is_own_address(host)


def _header(scope: dict, name: bytes) -> Optional[str]:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return None


def evaluate(scope: dict, origins: Iterable[str] = ()) -> Optional[tuple[str, Optional[str]]]:
    """``(class, offending_host)`` when enforce would refuse this http/websocket scope, else None."""
    names = allowed_hosts(origins)
    host = normalise_host(_header(scope, b"host"))
    if not host_allowed(host, names):
        return FOREIGN_HOST, host
    is_socket = scope.get("type") == "websocket"
    if not is_socket and str(scope.get("method", "GET")).upper() in SAFE_METHODS:
        return None
    origin = _header(scope, b"origin")
    if origin is not None:
        if origin.strip().lower() == "null":
            return NULL_ORIGIN, None
        o_host = _origin_host(origin)
        if o_host is None or not host_allowed(o_host, names):
            return FOREIGN_ORIGIN, o_host
    site = _header(scope, b"sec-fetch-site")
    if site is not None and site.strip().lower() == "cross-site":
        return CROSS_SITE, None
    return None


def route_template(scope: dict) -> str:
    """The template of the route this request would reach (``/api/lists/{list_id}``), never the concrete path."""
    try:
        from starlette.routing import Match

        router = getattr(scope.get("app"), "router", None)
        partial = None
        for route in getattr(router, "routes", ()):
            match, _ = route.matches(scope)
            if match is Match.FULL:
                return getattr(route, "path", "?") or "?"
            if match is Match.PARTIAL and partial is None:
                partial = getattr(route, "path", "?")
        return partial or "<unmatched>"
    except Exception:
        return "<unknown>"


_KNOWN_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _log_method(method: Any) -> str:
    """A request method is an arbitrary client token: only a known verb is logged, anything else is ``OTHER``."""
    m = method.upper() if isinstance(method, str) else ""
    return m if m in _KNOWN_METHODS else "OTHER"


def _log_text(value: Any, limit: int = 80) -> str:
    """Bound a logged string and drop control characters (newlines, ANSI escapes) so it cannot forge log lines."""
    return "".join(c for c in str(value) if c.isprintable())[:limit]


def _fp(value: Optional[str]) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8] if value else "-"


def _host_kind(value: Optional[str]) -> str:
    if not value:
        return "-"
    return "ip" if _ip(value) is not None else "name"


class HostOriginMiddleware:
    """Pure ASGI middleware applying rules a-c. It never wraps ``receive`` or ``send``: in off and shadow the downstream app
    sees exactly the scope, body and response it would see without it."""

    def __init__(self, app: Any, allowed_origins: Callable[[], Iterable[str]] = lambda: ()):
        self.app = app
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        m = mode()
        if m == "off":
            await self.app(scope, receive, send)
            return
        try:
            verdict = evaluate(scope, self.allowed_origins())
        except Exception:
            logger.exception("host_origin: the check itself failed (%s)", "refusing" if m == "enforce" else "passing, shadow")
            verdict = ("check_error", None) if m == "enforce" else None
        if verdict is None:
            await self.app(scope, receive, send)
            return
        cls, offending = verdict
        kind = scope["type"]
        method = "WS" if kind == "websocket" else _log_method(scope.get("method"))
        template = _log_text(route_template(scope))
        action = "refused" if m == "enforce" else "would_refuse"
        log_throttled(
            logger, logging.WARNING, f"host-origin:{m}:{cls}:{method}:{template}",
            "ZOE_HOST_ORIGIN %s %s class=%s kind=%s method=%s route=%s host_kind=%s fp=%s",
            m, action, cls, kind, method, template, _host_kind(offending), _fp(offending),
        )
        if m != "enforce":
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            from starlette.websockets import WebSocket

            await WebSocket(scope, receive, send).close(code=1008)
            return
        from starlette.responses import JSONResponse

        await JSONResponse({"detail": REFUSAL_SENTENCE}, status_code=403)(scope, receive, send)
