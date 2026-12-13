#!/usr/bin/env python3
"""The production night LLM proxy: a loopback HTTP proxy between the night jobs and the night model's llama-server. Stdlib only.

Profiles (``PROFILES``):
  * ``12b``: every request passes through byte-for-byte; a reply keeps its body, status and Content-Type byte-for-byte (other headers are rebuilt).
  * ``26b-tuned``: thinking ON with a per-request budget and the token room it needs, ``reasoning_content`` stripped so the jobs
    read ``content`` only, and ONE retry with thinking off when the reply is leaked thinking, empty after thinking, or cut at
    max_tokens in ANY choice. A request that turned thinking off itself keeps it off (sent unchanged, reply still stripped, no retry).
    The WINDOW also turns thinking off per JOB (``NightLLMProxy.job_thinking = False`` between jobs; the server's own default is on): every request of that job is
    sent as the thinking-off retry would be (its own token limits, no budget), stripped, never retried. A request's own thinking-off always wins.

Wire format (llama.cpp ``tools/server/server-common.cpp``): thinking is switched by ``chat_template_kwargs.enable_thinking``
(a bool; parsed at :1058-1062), the per-request budget is ``thinking_budget_tokens`` (:1107; the ``reasoning_budget_tokens``
key the lab bench sends is overwritten there at :1113, and a per-request ``reasoning_budget_message`` at :1116, so the budget
message must be the server's ``--reasoning-budget-message``). No night job streams (``omi_day_review`` streams only on its
daytime lane), so ``stream: true`` is refused with a 400 rather than half-supported.

Privacy: no prompt or reply text is ever logged or written; the stats file holds counts and lengths only.
Usage: ``python3 scripts/night/night_llm_proxy.py --upstream http://127.0.0.1:PORT --profile 26b-tuned [--stats FILE]``.
"""
from __future__ import annotations

import argparse
import http.client
import http.server
import json
import math
import os
import re
import signal
import threading
import urllib.parse
from typing import Any, Optional

#: room left for the reply's end of thinking after the budget is spent (the lab bench's ``REPLY_ROOM_AFTER_BUDGET``)
REPLY_ROOM_AFTER_BUDGET = 48
PROFILES: "dict[str, dict[str, Any]]" = {
    "12b": {"passthrough": True, "base_timeout_s": 600.0},
    "26b-tuned": {"passthrough": False, "think_budget": 768, "base_timeout_s": 600.0, "decode_tps_floor": 4.0},
}
COUNTERS = ("calls", "calls_ok", "calls_failed", "upstream_errors", "handler_errors", "think_added", "think_kept_off", "think_job_off", "retries", "retry_bad", "leaked",
            "empty_after_thinking", "length_cut", "stream_refused", "prompt_tokens", "completion_tokens", "reasoning_tokens", "reasoning_chars_stripped")
_TOKEN_KEYS = ("max_tokens", "max_completion_tokens", "n_predict")

# ── leaked thinking (the lab rehearsal proxy's detector, lab/night-hard-cells scripts/night/night_rehearsal.py) ──
_MARKERS = ("<think>", "</think>", "<|channel|>", "<|thought|>", "<thought>", "<start_of_thought>")
_OPENERS = re.compile(r"^\s*(?:\*\*)?(?:the user (?:asked|wants|is asking|said|requested|has)|okay[,.]|ok[,.] (?:so|let)|alright[,.]|let me|let's|i need to|i must|i should|we need to|"
                      r"first,? i|thinking|thought:|analysis:|my task|the task is|so the user|hmm)", re.I)
_PHRASES = re.compile(r"\bthe user (?:asked|wants|is asking|said|requested)\b|\bi must (?:not )?(?:include|mention|output|return|leave|avoid|keep|make sure|use|follow)\b|"
                      r"\bi need to (?:make sure|check|output|return|include|avoid)\b|\blet me (?:think|check|re-?read|draft|count)\b|\bwait[,.] |\bdraft(?:ing)? (?:the )?(?:reply|answer|json)\b|"
                      r"\b(?:constraint|requirement)s? (?:check|met)\b", re.I)
_BULLET = re.compile(r"^\s*(?:[*\-•]|\d+[.)])\s+", re.M)
_DELIB = re.compile(r"\b(?:must|should|need|check|constraint|draft|rule|wait|actually|okay)\b", re.I)


def leaked_thinking(content: str) -> str:
    """Why a reply's CONTENT looks like the model's deliberation rather than the answer ('' = it does not). Valid JSON is an answer."""
    text = (content or "").strip()
    if not text:
        return ""
    low = text.lower()
    for mk in _MARKERS:
        if mk in low:
            return f"marker {mk}"
    for cand in (text, re.sub(r"^```[a-zA-Z]*\s*|\s*```\s*$", "", text) if text.startswith("```") else None):
        if cand is not None:
            try:
                json.loads(cand)
                return ""
            except ValueError:
                pass
    head = text[:600]
    if _OPENERS.match(head):
        return "opens with deliberation"
    if _PHRASES.search(head):
        return "deliberation phrase"
    if len(_BULLET.findall(head)) >= 3 and len(_DELIB.findall(head)) >= 2:
        return "bullet-pointed deliberation"
    return ""


def think_room(profile: "dict[str, Any]") -> int:
    """Tokens added to a thinking request's max_tokens: the budget plus the reply room after it (0 for a pass-through profile)."""
    return 0 if profile.get("passthrough") else int(profile["think_budget"]) + REPLY_ROOM_AFTER_BUDGET


def upstream_timeout_s(profile: "dict[str, Any]") -> float:
    """The proxy's upstream timeout: the base plus the added room at the profile's slowest expected decode rate."""
    room = think_room(profile)
    return float(profile["base_timeout_s"]) + (room / float(profile["decode_tps_floor"]) if room else 0.0)


def timeout_scale(profile: "dict[str, Any]") -> float:
    """What a job's own LLM timeout must be multiplied by (``ZOE_DIGEST_LLM_TIMEOUT_SCALE``): the worst case of ONE job call is the
    thinking call (``upstream_timeout_s``) plus the one thinking-off retry, which is held to the BASE timeout (it adds no room), so
    ``scale * base >= upstream_timeout_s + base`` (rounded UP to 0.1). 1.0 for a pass-through profile."""
    if profile.get("passthrough"):
        return 1.0
    base = float(profile["base_timeout_s"])
    return math.ceil((upstream_timeout_s(profile) + base) / base * 10) / 10


#: the caller's OWN model-call timeout in seconds (B, before the scale). Read, never forwarded upstream (only Content-Type / Accept / Authorization are).
CALLER_TIMEOUT_HEADER = "X-Zoe-Timeout-S"
MAX_CALLER_BASE_S = 86400.0


def caller_base_s(raw: "Optional[str]") -> "Optional[float]":
    """The caller's B from ``CALLER_TIMEOUT_HEADER``, or None when absent, unparseable, not finite, <= 0 or over a day (then the profile base applies)."""
    try:
        b = float(raw) if raw else None
    except ValueError:
        return None
    return b if b is not None and math.isfinite(b) and 0 < b <= MAX_CALLER_BASE_S else None


def call_timeouts(profile: "dict[str, Any]", caller_base: "Optional[float]", speed_scale: float = 1.0) -> "tuple[float, float]":
    """(thinking call, thinking-off retry) upstream timeouts. The guarantee: a caller whose own timeout is B waits W = B x s (s = ``timeout_scale``,
    the same for every caller); with B known the proxy spends at most
        first + retry = (B x (s - 1) - m) + B = W - m <= W,   m = min(5 s, 0.02 B) > 0 for the proxy's own work,
    so the thinking call AND its retry both end before the caller gives up, for ANY B > 0 (s >= 2, so the first call always gets at least B - m). At the
    profile base (600 s) the first call keeps at least its full thinking room. B unknown (no header): the profile base is assumed, which is the old behaviour and
    is only guaranteed for a 600 s caller. Each value bounds one blocking socket read; llama-server sends a non-streamed reply in one piece after the work.
    ``speed_scale`` (k, the window's measured-decode-speed factor, ``night_window.digest_timeout_scale``) multiplies the base first: the caller's wait is
    W = B x ceil(k x s, 0.1) >= (B x k) x s, so the guarantee above holds with B x k in place of B. k = 1 is the unscaled behaviour."""
    if caller_base is None:
        return upstream_timeout_s(profile) * speed_scale, float(profile["base_timeout_s"]) * speed_scale
    b = caller_base * speed_scale
    return b * (timeout_scale(profile) - 1) - min(5.0, 0.02 * b), b


def thinking_off(payload: "dict[str, Any]") -> bool:
    kw = payload.get("chat_template_kwargs")
    return (isinstance(kw, dict) and kw.get("enable_thinking") is False) or payload.get("enable_thinking") is False


def with_thinking(payload: "dict[str, Any]", profile: "dict[str, Any]") -> "dict[str, Any]":
    """The job's request with thinking on, the per-request budget, and the budget's room added to every token limit it set."""
    out = dict(payload)
    kw = payload.get("chat_template_kwargs")
    out["chat_template_kwargs"] = {**(kw if isinstance(kw, dict) else {}), "enable_thinking": True}
    out["thinking_budget_tokens"] = int(profile["think_budget"])
    for key in _TOKEN_KEYS:
        if isinstance(out.get(key), int) and out[key] > 0:
            out[key] += think_room(profile)
    return out


def without_thinking(payload: "dict[str, Any]") -> "dict[str, Any]":
    """The job's ORIGINAL request with thinking off (the retry): its own token limits, no budget."""
    out = {k: v for k, v in payload.items() if k != "thinking_budget_tokens"}
    kw = payload.get("chat_template_kwargs")
    out["chat_template_kwargs"] = {**(kw if isinstance(kw, dict) else {}), "enable_thinking": False}
    return out


def _choices(body: "dict[str, Any]") -> "list[dict[str, Any]]":
    ch = body.get("choices")
    return [c for c in ch if isinstance(c, dict)] if isinstance(ch, list) else []


def _count(v: Any) -> int:
    """A usage count from the upstream, or 0: never raises (a raised value could carry reply text into a traceback)."""
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0


def why_bad(body: "dict[str, Any]") -> str:
    """'' for a usable reply, else the retry trigger of the first bad choice (every choice is checked): 'empty_after_thinking',
    'length_cut' or 'leaked'."""
    for ch in _choices(body):
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        content, reasoning = str(msg.get("content") or ""), str(msg.get("reasoning_content") or "")
        if not content.strip() and reasoning.strip():
            return "empty_after_thinking"
        if ch.get("finish_reason") == "length":
            return "length_cut"
        if leaked_thinking(content):
            return "leaked"
    return ""


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "_Server"

    def log_message(self, *_a: Any) -> None:            # never print a request: it can carry household words
        return

    def log_error(self, *_a: Any) -> None:
        return

    def _upstream(self, method: str, body: bytes, timeout_s: "Optional[float]" = None) -> "tuple[int, bytes, str]":
        px = self.server.proxy
        conn = http.client.HTTPConnection(px.host, px.port_up, timeout=px.timeout_s if timeout_s is None else timeout_s)
        try:
            hdrs = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "accept", "authorization")}
            hdrs["Content-Length"] = str(len(body))
            conn.request(method, self.path, body=body if method == "POST" else None, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.getheader("Content-Type") or "application/json"
        finally:
            conn.close()

    def _handle(self, method: str) -> None:
        px = self.server.proxy
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        chat = method == "POST" and self.path.rstrip("/").endswith("/chat/completions")
        try:
            payload = json.loads(raw or b"{}") if chat else None
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("stream"):
            px.bump(stream_refused=1)
            return self._send(400, _error("night proxy: stream:true is not supported (no night job streams)"), "application/json")
        tune = chat and isinstance(payload, dict) and not px.profile.get("passthrough")
        first_s, retry_s = call_timeouts(px.profile, caller_base_s(self.headers.get(CALLER_TIMEOUT_HEADER)), px.speed_scale) if tune else (None, None)
        if tune and (thinking_off(payload) or not px.job_thinking):     # the job's own choice (sent unchanged) or the window's per-job choice: stripped, never retried
            own = thinking_off(payload)
            px.bump(calls=1, **({"think_kept_off": 1} if own else {"think_job_off": 1}))
            status, data, ctype, _bad = self._tuned(raw if own else json.dumps(without_thinking(payload)).encode(), retry_s)   # no thinking room: the base timeout
            px.bump(**({"calls_ok": 1} if status == 200 else {"calls_failed": 1}))
            return self._send(status, data, ctype)
        if not tune:                                     # byte-for-byte: the 12b profile and non-chat paths
            try:
                status, data, ctype = self._upstream(method, raw)
            except OSError as exc:
                px.bump(**({"calls": 1, "calls_failed": 1, "upstream_errors": 1} if chat else {"upstream_errors": 1}))
                return self._send(502, _error(f"night proxy: upstream unreachable ({type(exc).__name__})"), "application/json")
            if chat:
                px.bump(calls=1, **({"calls_ok": 1} if status == 200 else {"calls_failed": 1}))
            return self._send(status, data, ctype)
        px.bump(calls=1, think_added=1)
        status, data, ctype, bad = self._tuned(json.dumps(with_thinking(payload, px.profile)).encode(), first_s)
        if bad:
            px.bump(retries=1, **{bad: 1})
            status, data, ctype, bad = self._tuned(json.dumps(without_thinking(payload)).encode(), retry_s)   # the retry adds no room: held to the base, so timeout_scale covers both calls
            if bad:
                px.bump(retry_bad=1)
        px.bump(**({"calls_ok": 1} if status == 200 else {"calls_failed": 1}))
        self._send(status, data, ctype)

    def _tuned(self, payload: bytes, timeout_s: "Optional[float]" = None) -> "tuple[int, bytes, str, str]":
        """One upstream call: (status, body, content type, retry trigger). A 200 JSON reply comes back with reasoning_content stripped."""
        px = self.server.proxy
        try:
            status, data, ctype = self._upstream("POST", payload, timeout_s)
        except OSError as exc:
            px.bump(upstream_errors=1)
            return 502, _error(f"night proxy: upstream unreachable ({type(exc).__name__})"), "application/json", ""
        try:
            body = json.loads(data) if status == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return status, data, ctype, ""
        bad = why_bad(body)
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
        stripped = 0
        for ch in _choices(body):
            msg = ch.get("message")
            if isinstance(msg, dict) and "reasoning_content" in msg:
                stripped += len(str(msg.pop("reasoning_content") or ""))
        px.bump(prompt_tokens=_count(usage.get("prompt_tokens")), completion_tokens=_count(usage.get("completion_tokens")),
                reasoning_tokens=_count(details.get("reasoning_tokens")), reasoning_chars_stripped=stripped)
        return status, json.dumps(body).encode(), ctype, bad

    def _send(self, status: int, data: bytes, ctype: str) -> None:
        self.server.proxy.write_stats()                  # before the reply: a job that has its answer sees its call counted
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:                                   # the job went away mid-call: nothing to answer
            pass

    def _guarded(self, method: str) -> None:
        """Any failure is a plain 502 naming the exception TYPE only: its message or a traceback could carry household words."""
        try:
            self._handle(method)
        except Exception as exc:  # noqa: BLE001
            self.server.proxy.bump(handler_errors=1)
            self._send(502, _error(f"night proxy: internal error ({type(exc).__name__})"), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        self._guarded("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._guarded("POST")


def _error(message: str) -> bytes:
    return json.dumps({"error": {"message": message}}).encode()


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    proxy: "NightLLMProxy"

    def handle_error(self, request: Any, client_address: Any) -> None:   # socketserver would print a traceback: never
        return


class NightLLMProxy:
    """``with NightLLMProxy(upstream, profile) as px:`` serves on ``px.url`` (127.0.0.1, an ephemeral port) until the block ends.
    Requests are served on threads; the counters are locked."""

    def __init__(self, upstream: str, profile: str, stats_path: Optional[str] = None, port: int = 0, speed_scale: float = 1.0):
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r} ({', '.join(PROFILES)})")
        if not (isinstance(speed_scale, (int, float)) and math.isfinite(speed_scale) and speed_scale > 0):
            raise ValueError("speed_scale must be a finite number > 0")
        u = urllib.parse.urlsplit(upstream)
        if u.scheme != "http" or not u.hostname:
            raise ValueError("upstream must be an http:// URL")
        self.host, self.port_up = u.hostname, u.port or 80
        self.profile_name, self.profile = profile, PROFILES[profile]
        self.timeout_s, self.timeout_scale = upstream_timeout_s(self.profile), timeout_scale(self.profile)
        self.base_timeout_s = float(self.profile["base_timeout_s"])          # a call with no thinking room (the retry, a job's own thinking-off call)
        self.speed_scale = float(speed_scale)             # the measured-speed factor the caller's wait already carries: upstream deadlines get it too
        self.job_thinking = True                          # the window's per-job switch (set between jobs, which run one at a time): False = thinking off for every request
        self.stats_path, self._want_port = stats_path, port
        self._lock = threading.Lock()
        self._c: "dict[str, int]" = {k: 0 for k in COUNTERS}
        self._srv: Optional[_Server] = None
        self._stats_lock = threading.Lock()
        self.port = 0

    def bump(self, **kw: int) -> None:
        with self._lock:
            for k, v in kw.items():
                self._c[k] = self._c.get(k, 0) + int(v)

    def stats(self) -> "dict[str, Any]":
        with self._lock:
            return {"profile": self.profile_name, "upstream_timeout_s": self.timeout_s, "timeout_scale": self.timeout_scale, "speed_scale": self.speed_scale, **self._c}

    def write_stats(self) -> None:
        if not self.stats_path:
            return
        with self._stats_lock:
            tmp = f"{self.stats_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.stats(), fh)
            os.replace(tmp, self.stats_path)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> "NightLLMProxy":
        self._srv = _Server(("127.0.0.1", self._want_port), _Handler)
        self._srv.proxy = self
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.05}, name="night-llm-proxy", daemon=True).start()
        self.write_stats()
        return self

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None

    def __enter__(self) -> "NightLLMProxy":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def main(argv: "Optional[list[str]]" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--upstream", required=True, help="the night llama-server, e.g. http://127.0.0.1:8080 (the path the job sends is kept)")
    ap.add_argument("--profile", required=True, choices=sorted(PROFILES))
    ap.add_argument("--stats", default=None, help="JSON stats file (counts and lengths only), rewritten after every request")
    ap.add_argument("--port", type=int, default=0, help="loopback port (0 = ephemeral)")
    ap.add_argument("--speed-scale", type=float, default=1.0, help="the measured-decode-speed factor the callers' waits carry (upstream deadlines get it too)")
    a = ap.parse_args(argv)
    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    with NightLLMProxy(a.upstream, a.profile, a.stats, a.port, a.speed_scale) as px:
        print(f"NIGHT_LLM_PROXY profile={a.profile} url={px.url} upstream_timeout_s={px.timeout_s:.0f} timeout_scale={px.timeout_scale}", flush=True)
        done.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
