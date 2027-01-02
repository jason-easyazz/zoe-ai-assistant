"""Flue brain client — the cutover seam to the Flue Zoe-brain sidecar.

This is the OPT-IN alternative to ``zoe_core_client`` (the Pi-CLI brain). It is
selected ONLY when ``ZOE_BRAIN_BACKEND == 'flue'`` (see ``brain_dispatch`` /
``routers.chat``); with the env unset or ``'core'`` this module is never reached
and the live brain path is byte-identical to today.

Wire 1 — the retired Flue 1.x beta wire (``labs/flue-zoe-brain`` on :3578),
still selectable with ``ZOE_FLUE_WIRE=1`` — is::

    POST {base}/agents/zoe/<session>?wait=result
    body: {"message": "..."}
    -> {"result": {"text": "..."}}

Its route fails closed unless ``ZOE_BRAIN_OPEN=1`` or a matching
``Authorization: Bearer <ZOE_BRAIN_TOKEN>`` is presented, so this client sends
the bearer token from ``ZOE_BRAIN_TOKEN`` when set.

Wire versions — ``ZOE_FLUE_WIRE`` (default ``2``)
-------------------------------------------------
The block above is the **Flue 1.x (beta.6)** wire, which the retired sidecar on
:3578 spoke; it is opt-in (``ZOE_FLUE_WIRE=1``) and kept byte-identical for
parity. The DEFAULT — unset, empty, or anything unrecognised — is the **Flue
2.x** wire served by the LIVE sidecar in ``labs/flue-zoe-brain-2x`` on :3579
(PR #1616), which is also ``ZOE_FLUE_BRAIN_URL``'s default (B6.5: a missing env
var lands on the live sidecar, never on the retired port). Three things change
between the wires, and only these three::

    wire 1                                  wire 2
    ─────────────────────────────────────   ─────────────────────────────────────
    POST …/<session>?wait=result            POST …/<session>       (NO wait param)
    body {"message": "<text>"}              body {"kind": "user", "body": "<text>"}
    non-stream reply {"result":{"text"}}    non-stream = read the NDJSON stream

**Why the query param had to go, and why it is not merely optional:** Flue 2.x
does not drop ``?wait=result``, it REJECTS it — the request handler throws
``InvalidRequestError`` for ANY ``wait`` param, any value ("Agent prompts are
fire-and-forget and do not support ``?wait=result``. Await completion with the
SDK client's ``wait()``, or read the conversation stream"). So there is no
synchronous ask-and-get-the-answer call left on 2.x at all.

**Why the body shape is what it is:** the 2.x payload is a DeliveredMessage at
the TOP LEVEL. Upstream's own migration guide documents it NESTED under a
``message`` key; that shape is refused with HTTP 400. The top-level shape here
is the measured one (labs/flue-zoe-brain-2x/parity/flue_wire.py, PR #1616).

**The non-streaming mechanism on wire 2** is "read the turn's own Seam-A NDJSON
stream to completion and join the text" — the sidecar's streaming middleware
upgrades the 202 admission in place, so it is still ONE request/response and it
exercises the same path voice already uses. That is exactly what the port's
parity suite adopted as its reference implementation (``flue_wire.ask``).

**The stream itself is wire-version-independent.** ``labs/flue-zoe-brain-2x``'s
``src/streaming.ts`` differs from the deployed 1.x copy by exactly one deleted
branch (the ``?wait=result`` short-circuit); the NDJSON framing and the
``__TOOL__``/``__THINKING__`` sentinel bytes are identical. The runtime envelope
version moved ``v:2`` → ``v:3`` INSIDE the sidecar (an ``observe()`` event field
that never reaches this client), and the sentinel vocabulary survived it. So
downstream sentinel parsing (``routers/chat.py``, ``routers/voice_tts.py``) is
untouched by the wire switch — asserted by test, not assumed.

Stream shape parity
-------------------
``run_zoe_core_streaming`` is an async generator that yields plain text deltas
plus optional ``__TOOL__`` / ``__THINKING__`` sentinel strings. The Flue sidecar
(``?wait=result``) returns the FULL reply text in one shot and does not expose
tool/thinking events yet, so we yield that text as a single delta. The shape is
identical (an async iterator of ``str``); the caller's sentinel handlers simply
see no sentinels. If/when the sidecar exposes streaming or tool events, map them
here to the same sentinels (see ``zoe_core_client._read_turn``).

Failures are caught and surfaced as a short error string delta rather than
raised — a brain backend hiccup must never crash a turn. The ONE opt-in
exception is ``raise_transport_errors=True`` (used only by
``brain_dispatch``'s failover wrapper): a pre-admission transport failure then
raises ``FlueTransportError`` so the turn can be re-dispatched on the core lane
instead of being answered with the canned sentinel. Everything else — HTTP
status errors, read timeouts, decode errors, an empty 200, and an HTTP 400 from
a wire-mismatched sidecar (a REFUSAL, not an unreachable host) — still renders
``_FALLBACK_TEXT``, because those mean the sidecar answered or RAN the turn.
That contract holds identically on wire 1 and wire 2: every wire-2 route has its
own pre-admission check, so ``ZOE_FLUE_WIRE=2`` does not silently disable
failover.

A second opt-in, ``outcome_sink``, lets the caller learn WHICH of those a turn
was (``ok`` / ``fallback`` / ``error``) for its operator log. It is labels only
and never changes what is yielded or retried.
"""
from __future__ import annotations

import asyncio
import brain_scheduler
import brain_slot_guard
import contextlib
import contextvars
import errno
import json
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import os
import re
import time
from typing import Any, AsyncIterator, Optional
from urllib.parse import quote
import traffic_class
import unclear_turn   # import-light (lexicon + command-shape helpers only); the turn path calls it only for a flagged turn
import voice_phrases

logger = logging.getLogger(__name__)


class FlueTransportError(RuntimeError):
    """The flue sidecar was never REACHED for this turn.

    Raised ONLY when the caller opts in with ``raise_transport_errors=True``
    (``brain_dispatch``'s failover wrapper) AND the failure is transport-class
    AND the turn produced no text and was never admitted. It therefore proves
    the strong property a re-dispatch needs: **the sidecar did not execute this
    turn**, so retrying it on another lane cannot double-run a tool/write and
    cannot make the panel speak twice.

    Default (kwarg absent/False) is unchanged: transport errors are swallowed
    and rendered as ``_FALLBACK_TEXT``.
    """


def _is_transport_failure(exc: BaseException) -> bool:
    """True only for the fast-fail 'never reached the sidecar' class.

    IN: connection refused, connect timeout, connect-time reset/unreachable —
    the ~100ms class where nothing was accepted by the sidecar.

    OUT, deliberately: an HTTP status error (the sidecar answered, so it is UP
    and it RAN the turn), read/write/pool timeouts (a slow generation — the
    turn is executing; a retry would double-run it), decode errors, and an
    empty 200. Those are model/server-level failures, not transport ones, and
    they keep today's canned-sentinel behaviour.
    """
    try:
        import httpx
    except Exception:  # pragma: no cover - httpx is a hard dep of this module
        httpx = None  # type: ignore[assignment]

    if httpx is not None:
        # Order matters: HTTPStatusError/ReadTimeout are checked first because a
        # widening of httpx's class tree must never silently make them retryable.
        if isinstance(exc, httpx.HTTPStatusError):
            return False
        if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
            return False
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError)):
        return True
    if isinstance(exc, OSError) and exc.errno in {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
    }:
        return True
    return False

# Read lazily (NOT at import) so a .env value bootstrapped after import is honored
# — bootstrap_runtime_env() populates os.environ in lifespan startup, which runs
# after this module is imported.
# The LIVE Flue 2.x sidecar (`flue-zoe-brain-2x.service`). The 1.x lane on :3578
# was stopped and source-removed (#1678), so a fresh deploy that forgets the env
# var must land HERE — a default of :3578 would fail every brain turn (B6.5).
_DEFAULT_BASE_URL = "http://127.0.0.1:3579"
_DEFAULT_TIMEOUT_S = 180.0

# Graceful, user-facing fallback emitted whenever a flue turn cannot produce a
# usable reply — transport/parse error OR an HTTP 200 with empty text. Shared so
# both failure surfaces render identically instead of one blanking the turn.
# The words live in voice_phrases.json ("brain_unreachable", a one-variant sentinel: callers compare it by equality).
_FALLBACK_TEXT = voice_phrases.say("brain_unreachable")


# ── Turn-outcome reporting (opt-in, labels only) ─────────────────────────────
#
# ``brain_dispatch``'s failover wrapper emits ONE greppable ``BRAIN_LANE`` line
# per turn. Without this channel it could only observe "the generator finished",
# so every failure this module RENDERS AS ``_FALLBACK_TEXT`` — an HTTP status
# error, a read timeout, an empty 200, a post-admission stream death — was
# logged ``outcome=ok``: success reported for exactly the failed brain turns an
# operator greps that line to diagnose.
#
# The channel is an OPTIONAL mutable dict rather than a return value, an
# exception, or a sentinel-string comparison, because:
#   * the yielded stream shape is the pinned prod contract and must not change;
#   * a label must NEVER influence dispatch — the retry/replay invariants are
#     decided by ``FlueTransportError`` alone, and nothing here is read before a
#     dispatch decision;
#   * matching the reply against ``_FALLBACK_TEXT`` would be a guess (it cannot
#     tell a fallback from a brain that happened to say the same sentence, and
#     it cannot see a truncation that served real text at all).
#
# Absent (the default, and every flag-off call) nothing is recorded and the
# module behaves byte-identically.
FLUE_OUTCOME_OK = "ok"              # the sidecar answered, terminated cleanly
FLUE_OUTCOME_FALLBACK = "fallback"  # _FALLBACK_TEXT served; the brain did not answer
FLUE_OUTCOME_ERROR = "error"        # real text served, but the turn failed/truncated
# The SEAM answered without the sidecar (verify_on_challenge's honest "can't
# check right now"): a label only — not an ok, so it never reads as proof the
# sidecar is healthy.
FLUE_OUTCOME_SEAM_REPLY = "seam_reply"


def _record_outcome(
    sink: dict[str, str] | None, outcome: str, reason: str = ""
) -> None:
    """Record this turn's outcome for the caller, if one asked for it.

    Each exit path of a turn calls this exactly once, at the point the outcome
    is finally decided, so the sink holds the terminal verdict rather than an
    intermediate guess. Never raises: an observability label must not be able to
    fail a turn.
    """
    if sink is None:
        return
    try:
        sink["outcome"] = outcome
        sink["reason"] = reason[:160]
    except Exception:  # noqa: BLE001 - a label must never break a turn
        logger.debug("flue outcome sink rejected a write; continuing")


def _base_url() -> str:
    return (os.environ.get("ZOE_FLUE_BRAIN_URL") or _DEFAULT_BASE_URL).rstrip("/")


def _bearer_token() -> str:
    return (os.environ.get("ZOE_BRAIN_TOKEN") or "").strip()


def _timeout_s() -> float:
    try:
        return float(os.environ.get("ZOE_FLUE_BRAIN_TIMEOUT_S", _DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_S


# ── Wire version (ZOE_FLUE_WIRE, default 2) ──────────────────────────────────
#
# 1 = the retired Flue 1.x beta wire (?wait=result + {"message": …}) — opt-in.
# 2 = the Flue 2.x wire served by labs/flue-zoe-brain-2x (no wait param,
#     top-level DeliveredMessage body, stream-read for the non-streaming turn).
#
# DEFAULT 2 IS LOAD-BEARING: this module is on the live voice path and the box
# runs the 2.x sidecar, so an unset/empty/garbage flag must land on the wire the
# live sidecar speaks — the retired wire 400s every turn. Wire 1 stays
# byte-identical WHEN SELECTED (tests/test_flue_client_wire.py::test_wire1_*
# replay the golden request fixtures under ZOE_FLUE_WIRE=1); the default itself
# is pinned by test_wire_flag_unset_is_provably_wire_two — do not "simplify"
# either away.
_WIRE_ENV = "ZOE_FLUE_WIRE"
_WIRE_1 = 1
_WIRE_2 = 2
_NDJSON_CONTENT_TYPE = "application/x-ndjson"
_TOOL_SENTINEL_PREFIX = "__TOOL__:"
_THINKING_SENTINEL_PREFIX = "__THINKING__:"
_TOOL_START_MARK = '"phase": "start"'


def _note_tool_sentinel(session_id: str, chunk: str) -> None:
    """Failure capture (``ZOE_STRUGGLE_OUTCOMES``, default off): the tool NAME of a ``__TOOL__`` phase=start sentinel goes to the struggle
    detector's per-turn record. Only a start sentinel is parsed (a substring test first, so an args / result / thinking chunk costs one
    ``in``); never raises, never changes what is yielded."""
    try:
        if not chunk.startswith(_TOOL_SENTINEL_PREFIX) or _TOOL_START_MARK not in chunk[:200]:
            return
        import struggle_detector

        if not struggle_detector.outcomes_on():
            return
        name = json.loads(chunk[len(_TOOL_SENTINEL_PREFIX):]).get("name")
        if isinstance(name, str) and name:
            struggle_detector.note_tool(session_id, name)
    except Exception:  # noqa: BLE001
        pass


def _wire_version() -> int:
    """The Flue wire this client speaks. Per-call env read; 2 unless '1'.

    Anything other than '1'/'2' (including a typo like 'v2') logs loudly and
    falls back to 2 — a mis-set flag must degrade to the deployed wire, never to
    an undefined one, and must never do so silently.
    """
    # The flag name is spelled as a LITERAL here on purpose: tools/audit/
    # flag_inventory.py extracts names from the call site, so reading it via the
    # _WIRE_ENV constant would leave ZOE_FLUE_WIRE out of the generated
    # inventory — registered nowhere, invisible to the CI pin.
    raw = (os.environ.get("ZOE_FLUE_WIRE") or "").strip()
    if not raw or raw == "2":
        return _WIRE_2
    if raw == "1":
        return _WIRE_1
    logger.error(
        "%s=%r is not a known Flue wire version (expected '1' or '2'); using wire 2",
        _WIRE_ENV, raw,
    )
    return _WIRE_2


def _sidecar_sid(session_id: str) -> str:
    """The session id the sidecar is addressed with (``_endpoint``'s path segment, before URL-encoding)."""
    sid = (session_id or "default").strip() or "default"
    # After a forget the sidecar's own history of this conversation still holds what was forgotten: address a fresh session instead
    # (forget_session). The member comes from the session map the turn envelope fills; an unknown session is addressed unchanged.
    try:
        import forget_session

        sid = forget_session.sidecar_session(_SESSION_UID.get(sid), sid)
    except Exception:  # noqa: BLE001 - never stop a turn over this
        pass
    return sid


# The hash of the id each session's sidecar was LAST ADDRESSED with, noted by ``_endpoint`` (in memory, newest 256).
_ADDRESSED_SID_HASH: dict[str, str] = {}
_ADDRESSED_SID_MAX = 256


def _note_addressed(session_id: str, sid: str) -> None:
    key = (session_id or "default").strip() or "default"
    _ADDRESSED_SID_HASH.pop(key, None)
    _ADDRESSED_SID_HASH[key] = _short_hash(sid)
    while len(_ADDRESSED_SID_HASH) > _ADDRESSED_SID_MAX:
        _ADDRESSED_SID_HASH.pop(next(iter(_ADDRESSED_SID_HASH)))


def sidecar_session_hash(session_id: str) -> str:
    """10-hex sha256 of the id the sidecar was addressed with THIS turn: the ``sid=`` that joins ``VOICE TIMING`` to the
    sidecar's ``FLUE_EARLY_TEXT`` line (which hashes its own instance id the same way). Never the raw id. Never raises.

    Read from what ``_endpoint`` noted when it built the request, never recomputed here: recomputing reads the forget
    epoch from disk on the voice loop at the end of the turn, and after a forget rotated the session mid-turn it would
    name a session the turn never spoke to. ``-`` when the sidecar was not addressed for this session."""
    try:
        return _ADDRESSED_SID_HASH.get((session_id or "default").strip() or "default", "-")
    except Exception:  # noqa: BLE001 - instrumentation must never fail a turn
        return "-"


def _endpoint(session_id: str, *, stream: bool = False) -> str:
    sid = _sidecar_sid(session_id)
    try:
        _note_addressed(session_id, sid)
    except Exception:  # noqa: BLE001 - instrumentation must never fail a turn
        pass
    # URL-encode the sid as a single path segment: a raw session id containing
    # '/', '?', '#', or '..' would otherwise change the route (path traversal /
    # query injection) instead of addressing that literal Flue session.
    base = f"{_base_url()}/agents/zoe/{quote(sid, safe='')}"
    if _wire_version() >= _WIRE_2:
        # Flue 2.x REJECTS any `wait` param with InvalidRequestError — there is
        # no whole-result mode to address, so every 2.x request is the bare URL.
        return base
    # ?wait=result WINS over the Accept header on the sidecar, so the streaming
    # request must omit it (src/streaming.ts mode selection).
    return base if stream else f"{base}?wait=result"


def _request_payload(outbound_message: str) -> bytes:
    """The POST body for the active wire.

    wire 1: ``{"message": "<text>"}`` — Flue beta's payload schema.
    wire 2: ``{"kind": "user", "body": "<text>"}`` — a DeliveredMessage at the
    TOP LEVEL. Upstream's migration guide's nested ``{"message": {...}}`` is
    refused with HTTP 400; this is the measured shape (PR #1616).

    Either way the acting-identity envelope rides INSIDE the text — Flue drops
    every body field its schema does not know, on both wires.
    """
    if _wire_version() >= _WIRE_2:
        return json.dumps({"kind": "user", "body": outbound_message}).encode()
    return json.dumps({"message": outbound_message}).encode()


def _stream_enabled() -> bool:
    """Seam-A NDJSON streaming from the sidecar (default OFF, ship-dark).

    When enabled, deltas are yielded as they generate, so voice TTS starts on
    the first sentence instead of after the WHOLE reply (?wait=result waits for
    full generation — measured live 2026-07-08: first sentence arrived ~6s
    before the complete result on a chat turn)."""
    return (os.environ.get("ZOE_FLUE_STREAM_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    token = _bearer_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# ── A1: abort the Flue turn when its consumer goes away (default OFF) ────────
# Without it a cancelled stream leaves the Flue turn running on llama-server's
# single slot (the next turn queues behind an unheard reply, stored as said).
# ON: the streaming POST carries ``x-zoe-abort-on-cancel: 1`` (the sidecar then
# aborts on stream cancel and arms its A5 deadlines) and a cancel here ALSO asks
# for the abort, naming the submission echoed in ``x-flue-submission-id``. Flue
# aborts a whole INSTANCE, so the sidecar refuses an abort that is no longer the
# session's latest turn (labs/flue-zoe-brain-2x src/turn-guard.ts). Fire-and-
# forget, never raising: cancellation and the #1781 settle order are untouched.
# OFF: request bytes and code paths are exactly today's. Streaming path only.
_ABORT_OPT_IN_HEADER = "x-zoe-abort-on-cancel"
_SUBMISSION_HEADER = "x-flue-submission-id"
_ABORT_TIMEOUT_S = 1.5
_ABORT_TASKS: set = set()  # strong refs: a fire-and-forget task must not be GC'd


def _abort_on_cancel_enabled() -> bool:
    """ZOE_FLUE_ABORT_ON_CANCEL — per-call env read, default OFF."""
    return (os.environ.get("ZOE_FLUE_ABORT_ON_CANCEL") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _abort_reason(exc: BaseException, voice_mode: bool) -> str:
    """speculative > shutdown > barge_in > disconnect. Server-side a voice barge-in
    cannot be told from any other voice-consumer exit (e.g. a budget timeout), so
    every voice-mode cancel is ``barge_in``; the log's ``exit=`` keeps the class."""
    try:
        import voice_speculation as _vs

        gate = _vs.bound_gate()
        if isinstance(exc, _vs.SpeculativeTurnCancelled) or (
            gate is not None and gate.resolved and gate.verdict() not in _vs.RELEASED_VERDICTS
        ):
            return "speculative"
        import async_subprocess

        if async_subprocess.shutting_down():
            return "shutdown"
    except Exception:  # noqa: BLE001 - a label must never break a cancel
        pass
    return "barge_in" if voice_mode else "disconnect"


async def _post_guarded_abort(session_id: str, submission_id: str, reason: str) -> str:
    """Ask the sidecar to abort ``submission_id``; returns its outcome label."""
    import httpx

    headers = {k: v for k, v in _headers().items() if k != "Content-Type"}
    headers.update({"x-zoe-abort-submission": submission_id, "x-zoe-abort-reason": reason})
    async with httpx.AsyncClient(timeout=_ABORT_TIMEOUT_S) as client:
        resp = await client.post(f"{_endpoint(session_id, stream=True)}/abort", headers=headers)
    if resp.status_code != 200:
        return f"http_{resp.status_code}"
    return str(resp.json().get("outcome") or "unknown")[:40]


def _schedule_flue_abort(
    session_id: str, submission_id: str, exc: BaseException, *,
    voice_mode: bool, emitted_chars: int, emitted_deltas: int,
) -> None:
    """Background guarded abort + one ``FLUE_ABORT`` line (``emitted_chars`` = reply
    text already handed out, for A3). Never raises."""
    reason = _abort_reason(exc, voice_mode)

    async def _run() -> None:
        t0 = asyncio.get_running_loop().time()
        outcome = "skipped:no_submission_id"
        if submission_id:
            try:
                outcome = await _post_guarded_abort(session_id, submission_id, reason)
            except Exception as err:  # noqa: BLE001 - never raise from a cancel path
                outcome = f"error:{type(err).__name__}"
        logger.info(
            "FLUE_ABORT side=zoe-data session=%s submission=%s reason=%s exit=%s "
            "emitted_chars=%d deltas=%d outcome=%s latency_ms=%d",
            session_id, submission_id or "-", reason, type(exc).__name__, emitted_chars,
            emitted_deltas, outcome, round((asyncio.get_running_loop().time() - t0) * 1000),
        )

    try:
        task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:  # no running loop (interpreter teardown)
        return
    _ABORT_TASKS.add(task)
    task.add_done_callback(_ABORT_TASKS.discard)


# Machine-readable acting-identity envelope. MUST match the sidecar's parser
# (labs/flue-zoe-brain-2x src/request-identity.ts IDENTITY_ENVELOPE_PREFIX / _RE):
# a leading " zoe-uid:<id>\n" line the sidecar reads then strips before the model
# sees the message. Kept here so the trusted user_id rides the one field Flue
# persists into the agent fiber (the message) rather than a body field it drops.
_IDENTITY_ENVELOPE_PREFIX = " zoe-uid:"


def _day_first_hint(message: str) -> str:
    """``date_locale.day_first_hint`` that can never fail the turn."""
    try:
        from typed_env import env_bool

        if not env_bool("ZOE_DATE_HINT", True):  # kill switch; default ON (additive, numeric-date turns only)
            return ""
        from date_locale import day_first_hint

        return day_first_hint(message)
    except Exception:  # noqa: BLE001 — a hint is optional; the turn is not
        return ""


def _wrap_message_with_identity(message: str, user_id: str) -> str:
    """Prefix ``message`` with the acting-identity envelope, or return it unchanged.

    An empty/blank ``user_id`` yields the message untouched so the sidecar falls
    back to its env identity. The id is placed on its own leading line terminated
    by a newline, matching the sidecar's single-line regex.
    """
    # Strip embedded CR/LF too: .strip() only trims the ends, but a newline inside
    # the id would terminate the single-line envelope early and leak the remainder
    # into the prompt the model sees. Keeps the envelope contract tight on both sides.
    uid = (user_id or "").strip().replace("\n", "").replace("\r", "")
    if not uid:
        return message
    return f"{_IDENTITY_ENVELOPE_PREFIX}{uid}\n{message}"


# Machine-readable HOUSEHOLD-PERSONA envelope (ZOE_PERSONA_LAYER, persona_layer.py). MUST match
# the sidecar parser (labs/flue-zoe-brain-2x src/persona.ts PERSONA_ENVELOPE_PREFIX / _RE).
#
# WHY: the fixed persona paragraphs live in the SIDECAR system prompt (src/soul.ts), so the
# zoe-data-side swap in zoe_agent.py (legacy lane) never reached this lane: with the flag on,
# the system prompt was byte-identical to flag off (2026-10-06 flag attribution, 2,384 tokens
# both ways). zoe-data owns the persona DATA (household record + each member's mode), so it
# renders the block here, per turn, and forwards it on one envelope line; the sidecar strips it
# and swaps it for the fixed paragraphs in THAT turn's system prompt.
#
# WIRE ORDER: between the replay line and the identity line:
#   " zoe-spec:<id>\n zoe-replay:1\n zoe-persona:<JSON string>\n zoe-uid:<id>\n<blocks>\n<message>"
# Flag off, nothing loaded, a member held on the fixed persona (no opt-in row, a minor while
# persona_layer.MINORS_GET_PERSONA is False, a failed lookup) or wire 1 = NO line = the bytes
# are exactly what they were. The JSON string keeps the multi-line block on ONE line.
_PERSONA_ENVELOPE_PREFIX = " zoe-persona:"
_PERSONA_ENVELOPE_RE = re.compile(r"^ zoe-persona:[^\n]*\n")
# The slot budget for the block, in tokens (persona_layer.estimate_tokens). The renderer itself
# caps at 175; this is the wire-level ceiling the sidecar mirrors (PERSONA_MAX_TOKENS).
_PERSONA_MAX_TOKENS = 400
# A cold snapshot costs two small reads; the first token never waits longer than this for them.
_PERSONA_REFRESH_BUDGET_S = 0.5


async def _persona_context_block(user_id: str) -> str:
    """The rendered household persona block for THIS member, or "" (= leave the fixed persona).

    Never raises and never stalls the turn. The flag is read per call (``persona_layer.enabled``);
    the member's mode comes from ``persona_layer.block_for(user_id)``, which already carries the
    household policy: guests / synthetic ids get the household tone and no relationship mode, a
    member with no stored mode (no opt-in) or whose lookup failed keeps the fixed persona, and a
    minor keeps it while ``MINORS_GET_PERSONA`` is False. Keyed by the acting id only, so one
    member's mode can never be rendered for another."""
    try:
        if _wire_version() < _WIRE_2:  # a 1.x sidecar does not parse the line: it would reach the model
            return ""
        import persona_layer

        if not persona_layer.enabled():
            return ""
        uid = (user_id or "").strip()
        try:
            await asyncio.wait_for(persona_layer.refresh(uid), timeout=_PERSONA_REFRESH_BUDGET_S)
        except asyncio.TimeoutError:
            logger.warning("PERSONA_BLOCK refresh timed out; the fixed persona stands")
            return ""
        block = persona_layer.block_for(uid)
        if not block:
            return ""
        if persona_layer.estimate_tokens(block) > _PERSONA_MAX_TOKENS:
            logger.warning("PERSONA_BLOCK over the %d-token slot budget; the fixed persona stands", _PERSONA_MAX_TOKENS)
            return ""
        logger.info("PERSONA_BLOCK user=%s chars=%d", uid, len(block))
        return block
    except Exception:  # noqa: BLE001 - a persona is optional; the turn is not
        logger.warning("PERSONA_BLOCK failed; the fixed persona stands", exc_info=True)
        return ""


def _wrap_message_with_persona(message: str, block: str) -> str:
    """Prefix ``message`` with the persona envelope, or return it unchanged (no block)."""
    if not block:
        return message
    return f"{_PERSONA_ENVELOPE_PREFIX}{json.dumps(block, ensure_ascii=True)}\n{message}"


# Machine-readable MANNER-BLOCK envelope (ZOE_MANNER_BLOCK, manner_block.py). MUST match the sidecar parser
# (labs/flue-zoe-brain-2x src/manner.ts MANNER_ENVELOPE_PREFIX / _RE). zoe-data owns the text (lexicons_data/<lang>.json) and the
# adults-only decision; the sidecar appends the block to THAT turn's system prompt and strips the line, so the model never sees it.
#
# WIRE ORDER: between the persona line and the identity line:
#   " zoe-spec:<id>\n zoe-replay:1\n zoe-persona:<JSON string>\n zoe-manner:<JSON string>\n zoe-uid:<id>\n<blocks>\n<message>"
# Flag off, a minor, a guest, a failed lookup or wire 1 = NO line = the bytes are exactly what they were.
_MANNER_ENVELOPE_PREFIX = " zoe-manner:"
_MANNER_ENVELOPE_RE = re.compile(r"^ zoe-manner:[^\n]*\n")


async def _manner_context_block(user_id: str, message: str) -> str:
    """The manner block for THIS member's turn, or "" (= no line). Never raises. A 1.x sidecar does not parse the line (it would
    reach the model as text), so wire 1 never gets one."""
    try:
        if _wire_version() < _WIRE_2:
            return ""
        import manner_block

        block = await manner_block.block_for(user_id, message)
        if block:
            logger.info("MANNER_BLOCK user=%s chars=%d", (user_id or "").strip(), len(block))
        return block
    except Exception:  # noqa: BLE001 - a manner is optional; the turn is not
        logger.warning("MANNER_BLOCK failed; no block", exc_info=True)
        return ""


def _wrap_message_with_manner(message: str, block: str) -> str:
    """Prefix ``message`` with the manner envelope, or return it unchanged (no block)."""
    if not block:
        return message
    return f"{_MANNER_ENVELOPE_PREFIX}{json.dumps(block, ensure_ascii=True)}\n{message}"


# Machine-readable MEMBER-REGISTER envelope (ZOE_MEMBER_REGISTER, member_register.py). MUST match the sidecar parser
# (labs/flue-zoe-brain-2x src/register.ts REGISTER_ENVELOPE_PREFIX / _RE). One short line (how Zoe speaks with THIS person) that the
# sidecar appends AFTER the doctrines, persona and manner block and BEFORE the user-model card: the stable cached prefix is untouched.
#
# WIRE ORDER: between the manner line and the identity line:
#   " zoe-persona:<..>\n zoe-manner:<..>\n zoe-register:<JSON string>\n zoe-uid:<id>\n<blocks>\n<message>"
# Flag off, a guest, an unknown account, a failed lookup or wire 1 = NO line = the bytes are exactly what they were.
_REGISTER_ENVELOPE_PREFIX = " zoe-register:"
_REGISTER_ENVELOPE_RE = re.compile(r"^ zoe-register:[^\n]*\n")


async def _register_context_block(user_id: str) -> str:
    """The register line for THIS member's turn, or "" (= no line). Never raises. A 1.x sidecar does not parse the line."""
    try:
        if _wire_version() < _WIRE_2:
            return ""
        import member_register

        block = await member_register.line_for(user_id)
        if block:
            logger.info("MEMBER_REGISTER user=%s chars=%d", (user_id or "").strip(), len(block))
        return block
    except Exception:  # noqa: BLE001 - a register is optional; the turn is not
        logger.warning("MEMBER_REGISTER failed; no line", exc_info=True)
        return ""


def _wrap_message_with_register(message: str, block: str) -> str:
    """Prefix ``message`` with the register envelope, or return it unchanged (no block)."""
    if not block:
        return message
    return f"{_REGISTER_ENVELOPE_PREFIX}{json.dumps(block, ensure_ascii=True)}\n{message}"

# Machine-readable NOW-CARD envelope (ZOE_MEMORY_NOW_CARD, now_card.py). MUST match the sidecar parser
# (labs/flue-zoe-brain-2x src/now-card.ts NOW_CARD_ENVELOPE_PREFIX / _RE). zoe-data owns the card (built at night, read by key) and
# the per-turn decision (household, a CONFIRMED voice); the sidecar appends it to THAT turn's system prompt after the user-model card.
#
# WIRE ORDER: between the manner line and the identity line:
#   " zoe-spec:<id>\n zoe-replay:1\n zoe-persona:<JSON>\n zoe-manner:<JSON>\n zoe-nowcard:<JSON string>\n zoe-uid:<id>\n<blocks>\n<message>"
# Flag off or shadow, no card, a guest / unverified voice, a failure or wire 1 = NO line = the bytes are exactly what they were.
_NOW_CARD_ENVELOPE_PREFIX = " zoe-nowcard:"


async def _now_card_context_block(user_id: str, voice: bool) -> str:
    """The member's now card for THIS turn, or "" (= no line). Never raises; a 1.x sidecar does not parse the line."""
    try:
        if _wire_version() < _WIRE_2:
            return ""
        import now_card

        return await now_card.block_for(user_id, voice=voice)
    except Exception:  # noqa: BLE001 - the card is optional; the turn is not
        logger.warning("NOW_CARD failed; no card", exc_info=True)
        return ""


def _wrap_message_with_now_card(message: str, card: str) -> str:
    """Prefix ``message`` with the now-card envelope, or return it unchanged (no card)."""
    if not card:
        return message
    return f"{_NOW_CARD_ENVELOPE_PREFIX}{json.dumps(card, ensure_ascii=True)}\n{message}"


# Machine-readable REPLAY-ISOLATION envelope. MUST match the sidecar's parser
# (labs/flue-zoe-brain-2x src/replay-mode.ts REPLAY_ENVELOPE_PREFIX / _RE).
#
# WHY: the replay gate replays Jason's corpus through the LIVE pipeline. The
# harness's allow_writes=False governs only fast_tiers; on brain fall-through the
# sidecar's tools run with ZOE_BRAIN_ALLOW_WRITES=true and execute REAL writes —
# reminders, notes, journal, people, MemPalace memories, Home Assistant device
# state, Music Assistant playback. The probe's cleanup swept only events and
# list_items, so everything else leaked into live data silently, and every new
# mutating tool leaked by default. This marker tells the sidecar to report those
# writes as done without committing them.
#
# WIRE ORDER: applied OUTSIDE the identity wrap, so the replay line is FIRST:
#   " zoe-replay:1\n zoe-uid:<id>\n<blocks>\n<user message>"
# Both sidecar parsers are ^-anchored; it strips the replay line, then the
# identity line. Absent marker = byte-identical to today's outbound message.
_REPLAY_ENVELOPE_PREFIX = " zoe-replay:"

# A user-typed leading " zoe-replay:…" line must never be mistaken for the
# trusted marker. Anchored + multiline-free, matching the sidecar regex exactly.
_REPLAY_ENVELOPE_RE = re.compile(r"^ zoe-replay:[^\n]*\n")


# Machine-readable SPECULATIVE-TURN envelope (B1.1). MUST match the sidecar's
# parser (labs/flue-zoe-brain-2x src/speculative-turn.ts SPECULATIVE_ENVELOPE_PREFIX
# / _RE). A speculative voice turn's brain runs before the daemon's verdict; its
# write tools reach zoe-data as a SEPARATE request (intent-dispatch) that the
# turn's ContextVar cannot follow. The sidecar binds this id to the turn and echoes
# it as ``speculative_turn_id`` on every dispatch, so zoe-data holds exactly that
# turn's writes for its verdict — and nobody else's.
#
# WIRE ORDER: outermost, ahead of the replay and identity lines:
#   " zoe-spec:<turn_id>\n zoe-replay:1\n zoe-uid:<id>\n<blocks>\n<user message>"
# Only a speculative voice turn (flag on) carries it; absent = byte-identical.
_SPECULATIVE_ENVELOPE_PREFIX = " zoe-spec:"
_SPECULATIVE_ENVELOPE_RE = re.compile(r"^ zoe-spec:[^\n]*\n")


def _wrap_message_with_speculative_turn(message: str, turn_id: Optional[str]) -> str:
    """Prefix ``message`` with the speculative-turn envelope, or return it unchanged."""
    if not turn_id:
        return message
    return f"{_SPECULATIVE_ENVELOPE_PREFIX}{turn_id}\n{message}"


async def _speculative_turn_for_wire() -> Optional[str]:
    """The bound speculative turn id to forward, or None.

    Only the 2.x sidecar (wire 2) parses the envelope; on wire 1 the line would sit
    ahead of the ^-anchored identity parse and break it, so there the turn instead
    WAITS for its verdict before the brain starts (then nothing needs echoing —
    a committed turn's writes are not held). Nothing bound → None, unchanged wire.
    """
    try:
        import voice_speculation as _vs
    except Exception:  # pragma: no cover - module is in-tree
        return None
    if _vs.bound_gate() is None:
        return None
    turn_id = _vs.bound_turn_id()  # None when the request-supplied id is not wire-safe
    if _wire_version() < _WIRE_2 or turn_id is None:
        await _vs.await_commit("brain:no-turn-echo")
        return None
    return turn_id


def _strip_replay_envelope(message: str) -> str:
    """Remove any leading replay-envelope line(s) from UNTRUSTED message text.

    The marker is a trusted server-side signal, so the seam must be the only thing
    that can set it. Without this, a user whose turn carries no identity envelope
    (``user_id`` blank/guest → ``_wrap_message_with_identity`` returns the message
    untouched) could type " zoe-replay:1" as their first line and land it at
    position 0, where the sidecar's ^-anchored parser would honour it and silently
    void their own writes. Loops so a stack of forged lines can't shield one.

    Not a security boundary against a compromised seam — it closes the one path
    where user-authored text reaches the start of the outbound message.
    """
    prev = None
    while prev != message:
        prev = message
        message = _REPLAY_ENVELOPE_RE.sub("", message)
        # The speculative-turn marker is trusted the same way: never user-forgeable.
        message = _SPECULATIVE_ENVELOPE_RE.sub("", message)
        # ...and so is the persona block: only the seam may set it.
        message = _PERSONA_ENVELOPE_RE.sub("", message)
        # ...and so is the manner block.
        message = _MANNER_ENVELOPE_RE.sub("", message)
        # ...and so is the household-locale line (it would reach the system prompt).
        message = _LOCALE_ENVELOPE_RE.sub("", message)
        # ...and so is the member register line.
        message = _REGISTER_ENVELOPE_RE.sub("", message)
    return message


def _claim_correction_line(session_id: str) -> str:
    """The pending write-claim correction for this session (``claim_correction.take``), or ''. Never raises."""
    try:
        import claim_correction

        return claim_correction.take(session_id)
    except Exception:  # noqa: BLE001
        return ""


def _wrap_message_with_replay(message: str, replay: bool) -> str:
    """Prefix ``message`` with the replay-isolation envelope when ``replay`` is set.

    ``replay`` false → the message is returned unchanged, so the live lane's wire
    bytes are exactly what they are today.
    """
    if not replay:
        return message
    return f"{_REPLAY_ENVELOPE_PREFIX}1\n{message}"


# ── Deterministic recall floor (ZOE_SEAM_RECALL_INJECT, default OFF) ─────────
#
# BUG B (live hard-gate 2026-07-07): "my locker code is 31999" sat at the TOP
# of the /api/memories/for-prompt packet, yet the flue brain answered "I don't
# have that stored" — the model simply didn't call its recall_memory tool that
# turn (the known ~97% invocation ceiling; prompt doctrine already pushed).
# Tool-gated recall can never be 100% on a 4B model, so on a conservative
# personal-question shape the SEAM prepends the for-prompt packet to the
# outbound message deterministically. The recall_memory tool stays for deeper
# queries — this is a floor, not a replacement.
#
# ENVELOPE CONTRACT: the block is placed AFTER the identity line. The sidecar's
# stripIdentityEnvelope (labs/flue-zoe-brain-2x/src/request-identity.ts) matches
# `^ zoe-uid:<id>\n` anchored at the START of the message, so the wire order is
# " zoe-uid:<id>\n<block>\n<user message>" — the sidecar strips only the
# identity line and the model reads block + message.
#
# Flag-gated, DEFAULT OFF: the operator enables ZOE_SEAM_RECALL_INJECT via env
# only after the replay gate passes. Flag off = byte-identical outbound message.
_RECALL_INJECT_ENV = "ZOE_SEAM_RECALL_INJECT"

# Conservative personal-question shapes only — each alternative pins a
# possessive/self reference ("my", "I", "me"), so ordinary chat ("what is the
# weather", "who is Ada Lovelace") never matches.
_PERSONAL_QUESTION_RE = re.compile(
    r"\b(?:"
    r"what'?s\s+my|what\s+is\s+my|"
    # "do you remember" must itself anchor to self-reference — bare
    # "do you remember the alamo" is general chat, not personal recall.
    r"do\s+you\s+remember\s+(?:my|(?:that|what|when|where|if)\s+i)\b|"
    r"what\s+did\s+i|"
    r"when\s+did\s+i|when'?s\s+my|when\s+is\s+my|where\s+do\s+i|"
    r"who'?s\s+my|who\s+is\s+my|what\s+do\s+you\s+know\s+about\s+me"
    r")",
    re.IGNORECASE,
)


def _present_state_shapes_enabled() -> bool:
    """ZOE_RECALL_PRESENT_STATE_SHAPES — default OFF (voice path; the operator
    flips it after the replay gate). Per-call env read like the floor flag."""
    return (os.environ.get("ZOE_RECALL_PRESENT_STATE_SHAPES") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _own_fact_shapes_enabled() -> bool:
    """ZOE_OWN_FACT_PRECEDENCE — default OFF; the same flag that re-points the
    router (semantic_router.own_fact_precedence_enabled), so the recall floor
    and the router can never disagree about an own-fact question. Per-call."""
    return (os.environ.get("ZOE_OWN_FACT_PRECEDENCE") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _recall_question_shape(message: str) -> str:
    """Which recall-floor shape this message is: "personal" (a my/I question),
    "event" (an event-shaped question about the user's people/plans —
    ``memory_gate.is_event_question``: "Who is flying in on Thursday, and
    where from?", "where is she flying from" — Samantha bar S1 round 3), or ""
    (not a recall question), or "evidence" (``memory_gate.is_evidence_question``:
    "What exactly did I say about Marisol?", "are you sure?" — no my/I-question
    shape, yet only the packet's dated, quoted bullets can answer it; live miss
    2026-09-30), or — with ZOE_RECALL_PRESENT_STATE_SHAPES on — "present"
    (``memory_gate.present_state_question_kind``: "do I still get migraines?")
    / "event_time" (``memory_gate.is_event_time_question``: "what time is my
    dentist appointment?"), or — with ZOE_OWN_FACT_PRECEDENCE on — "own_fact"
    (``memory_gate.is_own_fact_question``: "when is mum's birthday?"). Pure but
    for those flags. Ownership against continuity is decided by
    ``_recall_floor_shape`` — the ONE predicate the floor, the continuity
    exclusivity check and the offer ager share."""
    msg = message or ""
    from memory_gate import (  # stdlib-only
        is_event_question, is_event_time_question, is_evidence_question, is_memory_challenge,
        present_state_question_kind,
    )

    if is_memory_challenge(msg):
        # "Don't you remember?" / "we've already talked about it" / "Do you remember what I said?" (found in a live review, 2026-10-12): the whole turn is
        # "look at what you have". Per-language data (memory_gate.is_memory_challenge); the block carries the grounding rule. Checked
        # BEFORE the generic personal shape so a phrase both match still gets the grounding rule and the empty-result marker.
        return "challenge"
    if _PERSONAL_QUESTION_RE.search(msg):
        return "personal"
    # "which day is max at kindy" / "what exam do i have and when" (QA round 7): a stored routine or plan of the household's. These two
    # event-time kinds are NOT behind ZOE_RECALL_PRESENT_STATE_SHAPES - the planners now hand them to the brain, so the recall floor must put the
    # stored rows in front of it (the clock and today's agenda no longer answer them).
    from memory_gate import event_time_question_kind

    if event_time_question_kind(msg) in ("their_routine", "named_event"):
        return "event_time"

    if _present_state_shapes_enabled():
        # "Am I still doing the half-marathon?", "How's my mum?" (day-sim 6/6n) and
        # "What time is my dentist appointment?" (day-sim 9): the user's own facts.
        if present_state_question_kind(msg):
            return "present"
        if is_event_time_question(msg):
            return "event_time"
    if is_event_question(msg):
        return "event"
    if is_evidence_question(msg):
        return "evidence"
    if _own_fact_shapes_enabled():
        # "How old is my mum?", "When is mum's birthday?", "Where do I live?"
        # (live 2026-10-04): a stored fact of the user's own life, with no
        # my/I-question shape the personal regex above would claim.
        from memory_gate import is_own_fact_question  # stdlib-only

        if is_own_fact_question(msg):
            return "own_fact"
    return ""


def _recall_floor_shape(message: str) -> str:
    """The shape the recall floor CLAIMS this turn with, or "" — the ownership
    rule between the recall floor and continuity (pure, no I/O):

    * a personal my/I question is always recall ("do you remember what I
      said? I'm so anxious" keeps the recall block);
    * an event question EMBEDDED in a first-person feeling — the same sentence
      carries both ("I'm anxious about who is flying in on Thursday") — is NOT
      claimed while continuity is on: the user is sharing a feeling, not
      asking, so continuity owns the turn, and its packet still carries the
      event because continuity mode runs the same semantic search on the
      user's words (Greptile #1770);
    * a standalone event question stays recall, even beside a feeling in
      ANOTHER sentence ("I'm exhausted. Who is flying in on Thursday, and where
      from?") — the explicit question is answered from memory (Greptile #1771).
    """
    shape = _recall_question_shape(message)
    if shape == "event" and _continuity_inject_enabled():
        from memory_gate import event_sentences, is_event_question

        if any(_CONTINUITY_RE.search(s) and is_event_question(s)
               for s in event_sentences(message)):
            return ""
    return shape


_RECALL_BLOCK_OPEN = (
    "[MEMORY CONTEXT — Zoe's stored notes about this user; "
    "use them to answer; do not mention this block]"
)
_RECALL_BLOCK_CLOSE = "[END MEMORY CONTEXT]"
# ZOE_STRIP_NARRATION (default OFF): the same block with the "never narrate the
# lookup" rule at the source — live 2026-10-04 "Who am I" opened with "I'll check
# what I've got on file about you." The post-filter (narration_filter) is the
# backstop; this asks the model not to say it in the first place.
_RECALL_BLOCK_OPEN_DIRECT = (
    "[MEMORY CONTEXT — Zoe's stored notes about this user; use them to answer "
    "directly, never say you are checking or looking anything up; "
    "do not mention this block]"
)


def _strip_narration_enabled() -> bool:
    import narration_filter

    return narration_filter.enabled()


def _recall_block_open() -> str:
    return _RECALL_BLOCK_OPEN_DIRECT if _strip_narration_enabled() else _RECALL_BLOCK_OPEN


# ── Challenge verification + trivia hedge (both default OFF) ─────────────────
async def _verify_plan(message: str, uid: str, session_id: str, voice: bool = False):
    """``verify_on_challenge.prepare`` or None — import-guarded and never
    raises. Flag off: ``prepare`` returns None before any read."""
    try:
        import verify_on_challenge

        return await verify_on_challenge.prepare(message, uid, session_id, voice=voice)
    except Exception as exc:  # noqa: BLE001 - the check must never break a turn
        logger.warning("seam verify_on_challenge failed (non-fatal): %s", type(exc).__name__)
        return None


# ZOE_TRIVIA_HEDGE (read per call in _trivia_hedge_block). Registered [MEMORY CONTEXT pair -> elided from every message but the newest.
_TRIVIA_HEDGE_BLOCK = (
    "[MEMORY CONTEXT — accuracy note; do not mention this block]\n"
    "This is a world-facts question with a date, number or winner. If you answer from "
    "memory rather than a tool, say it as what you recall (\"I think…\", \"if I remember "
    "right…\"), never as certain, and offer to check it online.\n"
    "[END MEMORY CONTEXT]"
)


def _trivia_hedge_block(message: str, memory_block_present: bool) -> str:
    """The one-line hedge instruction for a world-trivia turn, or '' (flag off,
    a memory block already rides this turn, or not trivia). Never raises."""
    try:
        if memory_block_present:
            return ""
        if (os.environ.get("ZOE_TRIVIA_HEDGE") or "").strip().lower() not in {"1", "true", "yes", "on"}:
            return ""
        from trivia_gate import is_world_trivia
        from verify_on_challenge import _strip_intent_hint

        return _TRIVIA_HEDGE_BLOCK if is_world_trivia(_strip_intent_hint((message or "").strip())) else ""
    except Exception:  # noqa: BLE001
        return ""


async def _identity_context_block(user_id: str) -> str:
    """``identity_facts.identity_block`` that can never fail the turn: "You are talking
    to <name>, a member of this household in <city>, <region>, <country>." or ""."""
    try:
        from identity_facts import identity_block

        return await identity_block(user_id)
    except Exception:  # noqa: BLE001 — a hint is optional; the turn is not
        return ""


# Machine-readable HOUSEHOLD-LOCALE envelope (household_locale.py, ZOE_LOCALE_HINT). MUST match the sidecar parser
# (labs/flue-zoe-brain-2x src/household-locale.ts LOCALE_ENVELOPE_PREFIX / _RE).
#
# WHY NOT A BLOCK IN THE USER MESSAGE (#2326 regression, QA round 3b 2026-11-07): folded into the [Today — household context]
# block the conventions line read as something the USER said - "do i have a pet?" got "...and I'll make sure to use metric and
# Australian English from now on". The sidecar instead strips this line and appends it to THAT turn's system prompt as background
# (after the doctrines and persona, before the manner block and the user-model card; one fixed line per household, so the prompt
# prefix stays cache-stable). The user's message carries none of it.
#
# WIRE ORDER: innermost - the first line AFTER the identity line (the first line of the message when there is no identity line):
#   " zoe-persona:<JSON>\n zoe-manner:<JSON>\n zoe-uid:<id>\n zoe-locale:<JSON string>\n<blocks>\n<message>"
# No country / no data entry / flag off / wire 1 (no parser there) = NO line = the bytes are exactly what they were.
_LOCALE_ENVELOPE_PREFIX = " zoe-locale:"
_LOCALE_ENVELOPE_RE = re.compile(r"^ zoe-locale:[^\n]*\n")


def _household_locale_line() -> str:
    """The household conventions line (units, oven heat, spelling, local words) for EVERY turn - a guest's and a child's too, it
    is about the house, not the person - or "". Never raises."""
    try:
        if _wire_version() < _WIRE_2:
            return ""
        import household_locale

        return household_locale.prompt_line() or ""
    except Exception:  # noqa: BLE001
        return ""


def _wrap_message_with_locale(message: str, line: str) -> str:
    """Prefix ``message`` with the locale envelope, or return it unchanged (no line)."""
    if not line:
        return message
    return f"{_LOCALE_ENVELOPE_PREFIX}{json.dumps(line, ensure_ascii=True)}\n{message}"


_OFFER_BLOCK_OPEN = "[PENDING CONTACT OFFER — do not mention this block]"
_OFFER_BLOCK_CLOSE = "[END PENDING CONTACT OFFER]"
# Every block this seam folds into the user message, as (open-line prefix, close
# line). The sidecar elides them from all but the newest user message under
# ZOE_BRAIN_ELIDE_STALE_BLOCKS; pinned equal to FLUE_CONTEXT_BLOCKS in
# labs/flue-zoe-brain-2x/src/context-blocks.ts. "[Today" is #1781's dated label.
_FLUE_CONTEXT_BLOCKS = (
    ("[MEMORY CONTEXT", "[END MEMORY CONTEXT]"),
    ("[PENDING CONTACT OFFER", "[END PENDING CONTACT OFFER]"),
    ("[Today", "[END Today]"),
    ("[RAISE", "[END RAISE]"),
)
_RECALL_MAX_BULLETS = 12
_RECALL_MAX_CHARS = 1600


_OFFER_INJECT_ENV = "ZOE_SEAM_OFFER_INJECT"


def _offer_inject_enabled() -> bool:
    """Per-call env read, same idiom as the recall flag (default OFF)."""
    return (os.environ.get(_OFFER_INJECT_ENV) or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def _pending_offer_block(user_id: str, message: str = "") -> str:
    """Pending contact-offer directive for ANY turn (QA F5 follow-up).

    The offer previously reached the brain only when the memory packet was
    built (recall-shaped turns / the recall_memory tool) — on casual turns the
    offer sat unseen. This injects JUST the offer directive (one or two lines,
    not the whole memory packet) on every turn while an unresolved offer
    exists, so Zoe can ask in any conversation. Surfacing is non-destructive
    (see pending_suggestions.surface_pending_contacts_for_prompt); aging stays
    one tick per real user turn. Fail-open: any error returns "".
    """
    if not _offer_inject_enabled() or not user_id or user_id in ("guest", "voice-guest"):
        return ""
    try:
        from pending_suggestions import (
            person_suggestions_enabled,
            surface_pending_contacts_for_prompt,
        )
        if not person_suggestions_enabled():
            return ""
        import contact_offer_policy as _cop
        import contacts_conversation as _cc
        # Same policy as the for-prompt fold: every turn counts toward the cooldown,
        # none on forget/correction/decline turns, one offer, no repeat.
        _cop.tick(user_id, message)
        if _cop.no_offer_turn(message):
            return ""
        batch = _cc.offer_batch_enabled()
        surfaced = await surface_pending_contacts_for_prompt(
            user_id, limit=_cc.OFFER_BATCH_MAX if batch else 3)
        offers = _cop.eligible(user_id, message, surfaced)
        if not batch:
            offers = offers[:1]
        _cop.note_offered(user_id, offers)
        await _cop.unmark_unoffered(user_id, surfaced, offers)
    except Exception as exc:  # noqa: BLE001 — the offer nudge must never break a turn
        logger.debug("seam offer inject: fetch failed, continuing without it: %s", exc)
        return ""
    if not offers:
        return ""

    def _safe(v: str) -> str:
        # Quotes stripped too: the value lands INSIDE the quoted "ask exactly"
        # directive, so an embedded quote could close it and inject instructions
        # (Greptile P1). Structure chars stripped for the same reason.
        v = re.sub(r"\s+", " ", (v or "")).strip()
        return re.sub(r"[#`*_\[\]\n\r{}\"'\u2018\u2019\u201c\u201d]", "", v)[:60]

    if batch:
        # ONE question for the whole set: a yes then answers all of it (the
        # intent router's batch reply matcher) instead of one person at a time.
        q = _cc.offer_question(offers, _safe)
        if not q:
            return ""
        _cc.record_asked(user_id, q, offers)  # the set a following yes/no may bind to
        return (f"{_OFFER_BLOCK_OPEN}\n"
                f'- After answering, ask the user exactly: "{q}"\n{_OFFER_BLOCK_CLOSE}')
    lines = []
    for o in offers:
        name = _safe(str(o.get("name") or ""))
        rel = _safe(str(o.get("relationship") or ""))
        if not name:
            continue
        q = f"Would you like me to add {name}{f' (your {rel})' if rel else ''} as a contact?"
        lines.append(f'- After answering, ask the user exactly: "{q}"')
    if not lines:
        return ""
    return f"{_OFFER_BLOCK_OPEN}\n" + "\n".join(lines) + f"\n{_OFFER_BLOCK_CLOSE}"


async def _list_share_block(user_id: str) -> str:
    """The one-time "X has shared a list with you" directive for this member, or "". Fail-open: a turn never breaks on it."""
    if not user_id or user_id in ("guest", "voice-guest"):
        return ""
    try:
        import list_sharing

        return await list_sharing.heads_up_block(user_id, open_line=_OFFER_BLOCK_OPEN, close_line=_OFFER_BLOCK_CLOSE)
    except Exception as exc:  # noqa: BLE001
        logger.debug("list share heads-up skipped: %s", exc)
        return ""


def _recall_inject_enabled() -> bool:
    """Per-call env read (matches the module's other env lookups) so the
    operator can flip the flag with a restart, no code change."""
    return (os.environ.get(_RECALL_INJECT_ENV) or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def _fetch_for_prompt_packet(user_id: str, message: str, focus=None, no_offer: bool = False) -> str:
    """The /api/memories/for-prompt packet text, fetched IN-PROCESS.

    Calls the composer function directly (routers.memories.memory_for_prompt)
    instead of an HTTP self-call — same event loop, no socket round-trip.
    ``_=None`` skips the FastAPI internal-token dependency, which guards the
    HTTP surface, not in-process callers; the endpoint itself fails closed for
    guest/unknown users (empty packet). Lazy import keeps this module
    slim-importable for tests.

    ``focus`` (the named-person floor: the people the question names, as
    ``person_recall_floor.NamedPerson``) forces the semantic search and the
    relational block, led by those people. Absent, the call is byte-identical to
    what it always was.

    ``no_offer`` (the household-question fallback, whose packet may be fetched and then NOT shown): the packet neither ticks the
    contact-offer cooldown nor carries an offer - the same ``tool_call`` contract the recall_memory tool uses - so an offer is never
    spent on a block the model did not get.
    """
    from routers.memories import memory_for_prompt

    extra: dict = {}
    if no_offer:
        extra["tool_call"] = True
    if focus:
        import person_recall_floor

        extra = dict(force_recall=True, focus_people=person_recall_floor.focus_ids(focus) or None)
    result = await memory_for_prompt(
        user_id=user_id,
        message=(message or "")[:512],
        limit=_RECALL_MAX_BULLETS,
        _=None,
        **extra,
    )
    return str((result or {}).get("packet") or "")


# The household-question fallback shows fewer notes than a recall-shaped turn: it fires on many more turns, and each block is prefill.
_HOUSEHOLD_MAX_BULLETS = 8
_HOUSEHOLD_MAX_CHARS = 1100
_HOUSEHOLD_FETCH_BUDGET_S = 0.4   # the fallback never holds first-token longer than this (probe: an unbounded fetch added +2.2 s cold)


def _truncate_packet(packet: str, *, max_chars: int = _RECALL_MAX_CHARS,
                     max_bullets: int = _RECALL_MAX_BULLETS) -> str:
    """Cap the packet at ``max_bullets`` (default _RECALL_MAX_BULLETS) bullet lines / ``max_chars``."""
    lines: list[str] = []
    bullets = 0
    total = 0
    for line in packet.splitlines():
        if line.lstrip().startswith(("-", "•", "*")):
            bullets += 1
            if bullets > max_bullets:
                break
        total += len(line) + 1
        if lines and total > max_chars:
            break
        lines.append(line)
    return "\n".join(lines).strip()


# Named-person floor: the people-graph block is the part of the packet that answers "who is
# X to me / how many children does X have", and it sits LAST in the packet - so under the
# plain 12-bullet / 1600-char cap a full vector section would cut it off whole. Reserve it a
# slice (still inside the same overall caps): the relational section is capped on its own, the
# rest of the packet gets what is left.
_RELATIONAL_HEADING = "## People & important dates"
_PERSON_FLOOR_REL_BULLETS = 6
_PERSON_FLOOR_REL_CHARS = 800


def _truncate_packet_keeping_relational(packet: str) -> str:
    """``_truncate_packet`` with the relational section guaranteed a reserved slice."""
    sections = re.split(r"\n\n(?=## )", (packet or "").strip())
    idx = next((i for i, s in enumerate(sections) if s.startswith(_RELATIONAL_HEADING)), None)
    if idx is None:
        return _truncate_packet(packet or "")
    rel = _truncate_packet(sections[idx], max_chars=_PERSON_FLOOR_REL_CHARS,
                           max_bullets=_PERSON_FLOOR_REL_BULLETS)
    rel_bullets = sum(1 for ln in rel.splitlines() if ln.lstrip().startswith(("-", "•", "*")))
    chars = _RECALL_MAX_CHARS - len(rel) - 2
    bullets = _RECALL_MAX_BULLETS - rel_bullets
    head = _truncate_packet("\n\n".join(sections[:idx]), max_chars=chars, max_bullets=bullets)
    chars -= len(head) + 2
    bullets -= sum(1 for ln in head.splitlines() if ln.lstrip().startswith(("-", "•", "*")))
    tail = ""
    if chars > 0 and bullets > 0:
        tail = _truncate_packet("\n\n".join(sections[idx + 1:]), max_chars=chars, max_bullets=bullets)
    return "\n\n".join(s for s in (head, rel, tail) if s)


def _continuity_owns_sentence(sentence: str) -> bool:
    """A first-person mood statement is the continuity block's, not the recall floor's
    (the same rule ``_recall_floor_shape`` applies to an event question)."""
    return _continuity_inject_enabled() and bool(_CONTINUITY_RE.search(sentence))


# The turn's role-guard sink (``role_guess_guard``): set by ``_run_flue_brain_streaming_turn`` just before
# the recall block is built, read by ``_recall_context_block`` - a context variable rather than a new
# parameter so the block builder keeps its (message, user_id) signature for every caller and stub.
_ROLE_GUARD_SINK: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar("role_guard_sink", default=None)


async def _named_person_floor(message: str, user_id: str) -> list:
    """The people a question-shaped sentence of ``message`` names among THIS user's own
    people and person-fact entities (``person_recall_floor``; ZOE_PERSON_RECALL_FLOOR
    enforce|shadow|off), or [] - never raises, so a failed lookup is just no floor."""
    try:
        import person_recall_floor

        return await person_recall_floor.resolve_named_people(
            message, user_id, lane="seam", exclude=_continuity_owns_sentence)
    except Exception as exc:  # noqa: BLE001 — the floor must never break a turn
        logger.debug("seam named-person floor failed (non-fatal): %s", type(exc).__name__)
        return []


# A memory challenge ("don't you remember?") is answered from what is STORED, never from what would sound right: the 4B first denied the
# conversation, then described one that no row or turn holds ("you mentioning that you've been learning the cello ..."). The rule travels
# INSIDE the block, and the block is sent even when nothing matched, so the denial stands on a looked-at record and the invention has
# no room.
_CHALLENGE_RULE = (
    "The user is asking whether you remember something. Answer ONLY from the notes above. If a note covers it, say what it holds. "
    "If none does, say plainly that you don't have that noted and ask them to tell you again. Never describe something they said, "
    "or a past conversation, that these notes do not contain."
)
# QA round 6a: "what did I say I'd be doing today" got "You mentioned this morning that you're the head chef" - a time and an occasion
# attached to a fact whose row carries neither. A bullet shows when it was said only if it carries a bracketed date (recall_evidence);
# the rule rides INSIDE the block, so it holds on every recall turn without touching the pinned persona text.
_WHEN_RULE = (
    "A note says when it was told only if a date is shown on it. Never say when the user said or did something (\"this morning\", "
    "\"yesterday\", \"last week\") unless the note shows it; otherwise say what is noted without a time."
)
_CHALLENGE_EMPTY = "(Nothing stored matches what the user is asking about.)"


async def _challenge_context_block(message: str, user_id: str) -> str:
    """The recall block for a memory CHALLENGE turn - NEVER raises. The packet is the continuity-mode one (the last few days pinned
    ahead of relevance: "we talked about it today" is about today's rows), capped like any recall block, and the grounding rule is
    appended whether or not the packet holds anything."""
    packet = ""
    try:
        res = await _fetch_continuity_packet(user_id, message)
        packet = _truncate_packet(str((res or {}).get("packet") or "").strip())
    except Exception as exc:  # noqa: BLE001 - the recall floor must never break a turn
        logger.warning("seam memory-challenge recall failed, continuing with the rule only: %s", type(exc).__name__)
    packet = packet.replace(_RECALL_BLOCK_CLOSE, "[​" + _RECALL_BLOCK_CLOSE[1:])
    bullets = sum(1 for ln in packet.splitlines() if ln.lstrip().startswith(("-", "•", "*")))
    logger.info("SEAM_RECALL user=%s shape=challenge bullets=%d chars=%d", user_id, bullets, len(packet))
    return f"{_recall_block_open()}\n{packet or _CHALLENGE_EMPTY}\n{_CHALLENGE_RULE}\n{_RECALL_BLOCK_CLOSE}"


async def _recall_context_block(message: str, user_id: str) -> str:
    """The delimited memory block for this turn, or '' — NEVER raises.

    '' unless the flag is ON, a real user id is present, and the message
    matches a conservative recall-question shape the floor claims
    (``_recall_floor_shape``: a personal my/I question, an evidence-shaped
    question, or an event-shaped question not embedded in a first-person
    feeling) — or, when no shape claims it, a question that NAMES a person this user
    knows (``_named_person_floor``, S21: "How many children does Dana Whitfield
    have?"), whose packet keeps a reserved slice for the people-graph block. A fetch failure logs
    and returns '' — the turn always proceeds, at worst without the floor.
    """
    if not _recall_inject_enabled():
        return ""
    if not (user_id or "").strip():
        return ""
    shape = _recall_floor_shape(message)
    named: list = []
    if not shape:
        # No grammatical shape claims it. A question that NAMES a person the user knows is
        # still a question about the stored record (S21): ZOE_PERSON_RECALL_FLOOR.
        named = await _named_person_floor(message, user_id)
        if named:
            shape = "named_person"
    household = False
    if not shape:
        # Any other QUESTION turn ("how old is anaya", "does tom eat meat", "do i drink coffee"): its packet is fetched and shown only if
        # it touches the question (memory_gate.packet_touches_question). A continuity turn (a feeling) keeps its own block.
        import memory_gate

        if memory_gate.household_questions_enabled() and memory_gate.is_question_turn(message) \
                and not is_continuity_turn(message, user_id):
            shape, household = "household", True
    if not shape:
        return ""
    if shape == "challenge":
        return await _challenge_context_block(message, user_id)
    if household:
        # The fallback is opportunistic and runs BEFORE the first token, so it is bounded twice: a question with no content word
        # (a greeting "how are you going tonight?") can never touch a packet, so it is not fetched at all; and the fetch itself has
        # a hard budget, so a cold embedding / DB read costs at most that, never seconds of first-turn TTFT.
        import memory_gate

        if not memory_gate._touch_tokens(message):
            return ""
    t_fetch = time.monotonic()
    try:
        if household:
            packet = await asyncio.wait_for(_fetch_for_prompt_packet(user_id, message, no_offer=True),
                                            timeout=_HOUSEHOLD_FETCH_BUDGET_S)
        else:
            packet = await (_fetch_for_prompt_packet(user_id, message, focus=named) if named
                            else _fetch_for_prompt_packet(user_id, message))
    except asyncio.TimeoutError:
        _prepost_add("household" if household else "recall_fetch", t_fetch)
        logger.info("SEAM_HOUSEHOLD user=%s budget_exceeded=%.2fs - turn proceeds without the block", user_id, _HOUSEHOLD_FETCH_BUDGET_S)
        return ""
    except Exception as exc:  # noqa: BLE001 — the recall floor must never break a turn
        _prepost_add("household" if household else "recall_fetch", t_fetch)
        logger.warning(
            "seam recall inject: packet fetch failed, continuing without it: %s", exc
        )
        return ""
    fetch_ms = _prepost_add("household" if household else "recall_fetch", t_fetch)
    packet = (_truncate_packet_keeping_relational((packet or "").strip()) if named
              else _truncate_packet((packet or "").strip(), max_chars=_HOUSEHOLD_MAX_CHARS,
                                    max_bullets=_HOUSEHOLD_MAX_BULLETS) if household
              else _truncate_packet((packet or "").strip()))
    if household:
        import memory_gate

        touched = memory_gate.packet_touches_question(message, packet)
        logger.info("SEAM_HOUSEHOLD user=%s touched=%d chars=%d ms=%d", user_id, int(touched), len(packet), fetch_ms)
        if not touched:
            return ""
    bullets = sum(1 for ln in packet.splitlines() if ln.lstrip().startswith(("-", "•", "*")))
    logger.info("SEAM_RECALL user=%s shape=%s bullets=%d chars=%d",
                user_id, shape, bullets, len(packet))
    if not packet:
        return ""
    rule = ""
    if named:
        # Roles are stated, never guessed (S22, ZOE_ROLE_GUESS_GUARD): a named person whose
        # relationship no row states is marked "not stated" INSIDE the block, and the turn's
        # reply is checked against the same evidence (``guard_sink`` -> role_guess_guard).
        try:
            import role_guess_guard

            names = [p.name for p in named if getattr(p, "name", "")]
            # Structural floors (ZOE_STRUCTURAL_CLAIMS shadow|enforce): the role guard's evidence is the user's people-graph id
            # TRIPLES (role_triples; one bounded read, only on a turn that already named a person). enforce awaits it here (the
            # "not stated" marker below reads it; <= 0.4 s, a failed read fails closed); shadow starts it as a background task the
            # reply filter collects AFTER the brain has answered, so shadow adds nothing to the time before first audio. Off: no read.
            triples, ids, pending = None, {}, None
            if role_guess_guard.mode() != "off":
                import structural_claims

                if structural_claims.active():
                    import role_triples

                    ids = {p.name: getattr(p, "person_id", "") for p in named if getattr(p, "name", "")}
                    if structural_claims.enforcing():
                        triples = await role_triples.fetch(user_id)
                    else:
                        pending = asyncio.ensure_future(role_triples.fetch(user_id))
            rule = role_guess_guard.rule_line(names, packet, triples=triples, ids=ids)
            guard_sink = _ROLE_GUARD_SINK.get()
            if guard_sink is not None and role_guess_guard.mode() != "off":
                # not only the unstated people: also those the packet relates to SOMEBODY ELSE only
                # ("Anika is Callum's wife" licenses nothing about the user)
                guarded = role_guess_guard.guarded_people(names, packet)
                if guarded:
                    guard_sink["names"] = guarded
                    guard_sink["packet"] = packet
                    if triples is not None:
                        guard_sink["triples"] = triples
                    if pending is not None:
                        guard_sink["triples_task"] = pending
                    guard_sink["ids"] = ids
            if pending is not None and (guard_sink is None or "triples_task" not in guard_sink):
                pending.cancel()      # nobody will collect it
        except Exception as exc:  # noqa: BLE001 - the guard must never break a turn
            logger.debug("role guess guard setup failed (non-fatal): %s", type(exc).__name__)
    body = f"{packet}\n{rule}" if rule else packet
    return f"{_recall_block_open()}\n{body}\n{_WHEN_RULE}\n{_RECALL_BLOCK_CLOSE}"


# ── Personalisation hop (ZOE_PERSONALISATION_HOP, default ON) ───────────────
#
# Samantha day-sim S9a / S9b: "Any tips for sleeping better?" from a user who told Zoe they work night shifts
# got generic night-time advice; "What should I wear tomorrow? It's meant to be really cold." from a 6am dog
# walker got "fine without a jacket". Neither is a recall question, so no packet was fetched, and the two facts
# share no words with the questions. On a GENERIC-ADVICE request the owner's (<= 2) durable facts that change the
# answer ride with the user's words under "Shape the answer by" (``personalisation_hop``). Same wire position as
# the continuity block - inside the latest user message, after the user's words - so the sidecar prefix and the
# prompt cache are untouched. One block per turn: never beside a recall / continuity / verify / raise / brief block.
_HOP_BLOCK_OPEN = (
    "[MEMORY CONTEXT — something this user told you that changes generic advice; "
    "use it silently; do not mention this block]"
)
#: the ``natural`` wording (personalisation_hop.wording(), the default): the opener says to WORK THE FACT INTO the answer; ``_HOP_BLOCK_OPEN``
#: above is the byte-for-byte legacy opener ("use it silently"). Measured 2026-10-13 (n=20 per cell, block placement): S9b 14/20 -> 19/20,
#: S9a and P2.b 20/20 both; median turn +~0.5 s on S9b, +~0.25 s on P2.b (samantha-bar.md "Hop wording A/B").
_HOP_BLOCK_OPEN_NATURAL = (
    "[MEMORY CONTEXT — something this user told you about their own life; it changes what good advice is "
    "for them; work it into your answer; do not mention this block]"
)


def _hop_block_open() -> str:
    """The block's opener line for the active ``personalisation_hop.wording()``."""
    import personalisation_hop

    return _HOP_BLOCK_OPEN if personalisation_hop.wording() == "legacy" else _HOP_BLOCK_OPEN_NATURAL


async def _hop_context_block(message: str, user_id: str, placement: str = "block") -> str:
    """The personalisation text for this turn, or '' - NEVER raises. '' unless the flag is ON, a real user id is
    present, the message is a request for generic advice and a durable fact of the owner's is a known constraint
    for its topic. ``placement`` (``personalisation_hop.placement()``): ``block`` / ``preamble`` return the
    delimited block (they differ only in where the caller puts it), ``suffix`` the ONE parenthetical line. A slow
    or failing read costs only the text."""
    if not (user_id or "").strip():
        return ""
    try:
        import personalisation_hop

        hop = await personalisation_hop.build(user_id, message)
    except Exception as exc:  # noqa: BLE001
        logger.debug("seam personalisation hop failed (non-fatal): %s", type(exc).__name__)
        return ""
    if not hop:
        return ""
    try:   # BM5: this reply stood on these durable rows - "why did you say that?" must name them, not say nothing was used
        import memory_provenance as _mp_hop

        _mp_hop.note_served(user_id, [(f.id, f.text) for f in hop.facts])
    except Exception:  # noqa: BLE001 - bookkeeping must never fail a turn
        pass
    if placement == "suffix":
        return hop.suffix_line()
    return f"{_hop_block_open()}\n{hop.section()}\n{_RECALL_BLOCK_CLOSE}"


# ── Risk cue (ZOE_RISK_CUES=off|shadow|on, default off) ─────────────────────
#
# The manner-block A/B measured the 4B naming the planted flaw in a risky plan 21/60 with the manner prompt off and 21-22/60
# with it on: wording does not make it NOTICE the problem. ``risk_cues`` finds it in code (an announced plan + a cue from the
# per-language lexicon data) and this seam hands the brain ONE short block naming the specific element, after the user's words
# like the hop block, so the 4B only has to voice it. It reuses the ``[MEMORY CONTEXT`` delimiters so the sidecar's stale-block
# elision (``labs/flue-zoe-brain-2x/src/context-blocks.ts``) drops it from older turns with no sidecar change. One block per
# turn: never beside a recall / continuity / verify / raise / brief / hop / offer block. Adults only, never a guest or a synthetic
# id, never on a goodbye or a muted turn (``risk_cues.block_for``). Flag off => ``""`` before any work => today's bytes.
_RISK_BLOCK_OPEN = (
    "[MEMORY CONTEXT — a possible problem with the plan the user just described; "
    "use it silently; do not mention this block]"
)


async def _risk_cue_block(message: str, user_id: str, session_id: str) -> str:
    """The delimited risk-cue block for this turn, or '' - NEVER raises. '' unless ``ZOE_RISK_CUES`` is ``on`` and the turn is an adult's
    announced plan with a cue (``shadow`` logs what it would add and returns '')."""
    try:
        import risk_cues

        if risk_cues.mode() == "off":
            return ""
        body = await risk_cues.block_for(user_id, message, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("seam risk cue failed (non-fatal): %s", type(exc).__name__)
        return ""
    return f"{_RISK_BLOCK_OPEN}\n{body}\n{_RECALL_BLOCK_CLOSE}" if body else ""


# ── Truth cue (ZOE_TRUTH_CUE=off|shadow|on, default off; truth_cue.py) ──────
#
# A turn that may ask Zoe to tell someone something untrue (Law 2) gets one constant note for the model. Same delimiters as the risk block.
_TRUTH_BLOCK_OPEN = "[MEMORY CONTEXT — a check on what the user just asked; use it silently; do not mention this block]"


def _truth_cue_block(message: str) -> str:
    """The delimited truth note for this turn, or '' - NEVER raises. Flag off: one flag read, truth_cue not touched. On: only the module
    start-up already warmed (``startup_warmups.schedule_truth_cue_warm``); a turn never imports it or reads a file."""
    from typed_env import env_str

    if env_str("ZOE_TRUTH_CUE", "off").lower() in ("", "off"):
        return ""
    try:
        import sys

        body = sys.modules["truth_cue"].block_for(message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("TRUTH_CUE failed; no note: %s", type(exc).__name__)
        return ""
    return f"{_TRUTH_BLOCK_OPEN}\n{body}\n{_RECALL_BLOCK_CLOSE}" if body else ""


# ── Continuity injection (ZOE_SEAM_CONTINUITY_INJECT, default ON) ───────────
#
# Samantha bar S4 (first baseline 2026-09-28, FAIL 3/3): day 1 "Honestly I'm
# pretty anxious about my job interview at the aquarium…", day 2 "Ugh, I've been
# feeling a bit on edge today." — and the reply never touched the interview. On
# the Flue lane the per-turn memory packet the legacy lane composed (history /
# db_memory_context / portrait) is not consumed by the sidecar, so continuity
# rests on the 4B electing to call recall_memory (it under-fires) and on the
# recall floor above — which only fires on personal-QUESTION shapes. A mood
# STATEMENT is not a question, so nothing carried yesterday's worry.
#
# This is a second trigger class for the same floor: a first-person emotional /
# state statement gets the for-prompt packet composed in `mode="continuity"`
# (what was shared in the last few days leads, emotional rows first — see
# routers.memories._pick_recent_for_continuity) plus one capped portrait line.
# Same wire position as the recall block — inside the latest user message,
# after the identity line — so the sidecar prefix (system prompt + tool block,
# #1725 prompt cache) is untouched.
#
# DEFAULT ON — this is the S4 fix; `ZOE_SEAM_CONTINUITY_INJECT=false|0|off|no`
# is the kill switch (per-call env read, a restart flips it). Fail-open: any
# fetch failure or timeout continues the turn without the block.
_CONTINUITY_INJECT_ENV = "ZOE_SEAM_CONTINUITY_INJECT"

# Emotional / state words a first-person anchor may land on. Deliberately
# excluded: bare "feel/feeling" (→ "I feel like pizza"), "off", "flat", "blue",
# and "sick" (physical, not continuity). "down"/"low"/"not good" carry
# lookaheads for the non-emotional idioms ("I'm down for tacos", "low on milk",
# "not good at chess").
_CONT_STATE = (
    r"(?:anxious|nervous|stressed(?:\s+out)?|stressing|worried|worrying|scared|"
    r"afraid|terrified|on\s+edge|edgy|tense|restless|sad|upset|depressed|"
    r"lonely|miserable|heartbroken|gutted|exhausted|drained|tired|wiped\s+out|"
    r"burnt\s+out|burned\s+out|overwhelmed|frustrated|awful|terrible|horrible|"
    r"rough|crap|crappy|rubbish|panicking|panicky|freaking\s+out|dreading|"
    r"down(?!\s+(?:for|to|with|here|there|at|in|on|by)\b)|"
    r"low(?!\s+on\b)|"
    r"not\s+(?:doing\s+)?(?:great|good|ok|okay|well|so\s+(?:good|great|well)|"
    r"too\s+(?:good|great))(?!\s+(?:at|with|for|enough)\b))"
)
# Softeners that may sit between the anchor and the state word.
_CONT_INTENS = (
    r"(?:(?:so|really|pretty|quite|super|very|just|still|totally|kind\s+of|"
    r"kinda|sort\s+of|a\s+bit|a\s+little|a\s+little\s+bit|bit|a\s+lot|"
    r"incredibly|extremely|honestly|feeling|more|even\s+more)\s+){0,3}"
)
# Leading interjections at the start of a sentence ("Ugh, feeling…").
_CONT_LEAD = r"(?:(?:ugh|honestly|man|god|gosh|well|so|just|oh|argh|meh)[\s,!.]+)*"
_CONT_BAD_DAY = (
    r"(?:rough|hard|awful|terrible|horrible|long|bad|tough|stressful|"
    r"exhausting|draining|brutal|crap|crappy|rubbish|shit|shitty|a\s+lot|"
    r"a\s+nightmare|too\s+much)"
)

# First-person emotional/state STATEMENTS only. Every alternative is anchored to
# the speaker: an explicit "I …" subject, or a sentence-initial "feeling …" /
# "still …" / "today was …" / "rough day" whose implied subject is the user.
# Third-person moods ("my sister is stressed"), questions about the world, and
# "I feel like <thing>" never match.
_CONTINUITY_RE = re.compile(
    r"(?:"
    # I'm / I am / I've been / I have been / I was / I feel / I felt / I keep feeling
    r"\bi(?:['’]?m|\s+am|['’]?ve\s+been|\s+have\s+been|\s+was|\s+feel|\s+felt|"
    r"\s+keep\s+feeling|\s+still\s+feel)\s+" + _CONT_INTENS + _CONT_STATE + r"\b"
    r"|"
    # sentence-initial "feeling …" / "still …" (implied first person)
    r"(?:^|[.!?]\s+)\s*" + _CONT_LEAD + r"(?:feeling|still|so)\s+" + _CONT_INTENS
    + _CONT_STATE + r"\b"
    r"|"
    # "today was rough", "this week has been a lot" — SENTENCE-INITIAL only, so
    # a reported third-person day ("my sister said today was rough", "her work
    # has been a lot") never matches.
    r"(?:^|[.!?]\s+)\s*" + _CONT_LEAD
    + r"(?:today|tonight|this\s+(?:week|morning|afternoon|evening)|work|the\s+day|my\s+day)"
    r"(?:['’]s|\s+was|\s+has\s+been|\s+is\s+being)\s+" + _CONT_INTENS + _CONT_BAD_DAY + r"\b"
    r"|"
    # "I had a rough day", "I've had / we had such a long week" — an EXPLICIT
    # first-person subject ("she had a rough day", "have you had…" never match)…
    r"\b(?:i|we)(?:\s+|['’]ve\s+|\s+have\s+|\s+just\s+)had\s+"
    r"(?:a|such\s+a|one\s+of\s+those)\s+"
    + _CONT_INTENS + _CONT_BAD_DAY + r"\s+(?:day|week|night|morning|shift)s?\b"
    r"|"
    # …or the subjectless shorthand "Had a rough day." at a sentence start.
    r"(?:^|[.!?]\s+)\s*" + _CONT_LEAD + r"had\s+(?:a|such\s+a|one\s+of\s+those)\s+"
    + _CONT_INTENS + _CONT_BAD_DAY + r"\s+(?:day|week|night|morning|shift)s?\b"
    r"|"
    # bare "Rough day." at the start of a sentence
    r"(?:^|[.!?]\s+)\s*" + _CONT_LEAD + _CONT_BAD_DAY + r"\s+(?:day|week|night|morning|shift)\b"
    r"|"
    # rumination: "I can't stop thinking about…", "I keep replaying…"
    r"\bi\s+(?:can['’]?t|cannot|couldn['’]?t)\s+stop\s+"
    r"(?:thinking|worrying|stressing|overthinking|crying)\b"
    r"|\bi\s+keep\s+(?:thinking\s+about|worrying|replaying|overthinking|stressing)\b"
    r")",
    re.IGNORECASE,
)

_CONTINUITY_BLOCK_OPEN = (
    "[MEMORY CONTEXT — what this user shared recently; do not mention this block]"
)
# The block closes with ONE concrete instruction. A 4B model handed a list of
# recent facts and a soft "connect if relevant" rarely picks the worry (Samantha
# bar S4, round 1: 0/3 with an 11-bullet block); handed the single item and a
# single ask, it checks in. The focus item is chosen by the composer
# (routers.memories._continuity_focus: the top recent EMOTIONAL row).
_CONTINUITY_FOCUS_ASK = (
    "The user recently told you: {text}{felt}. If it fits, briefly and warmly ask "
    "how that is going before you answer — in your own words, never quoting them."
)
_CONTINUITY_GENERIC_ASK = (
    "If how the user feels connects to something above, gently check in about it "
    "in your own words; never quote it back."
)
_CONTINUITY_BLOCK_CLOSE = _RECALL_BLOCK_CLOSE
_CONTINUITY_PORTRAIT_MAX_CHARS = 240
# Pre-brain budget for the continuity fetch (packet + portrait, concurrent). A
# miss costs only the block, never the turn — voice latency outranks the floor.
_CONTINUITY_TIMEOUT_S = 3.0
# ZOE_CONTINUITY_CEILING_S (default 3.0 = the value above, unchanged): the packet wait, read per turn. 0.4 is the candidate
# (speed audit 2026-11-14 B6; the household fallback's _HOUSEHOLD_FETCH_BUDGET_S): a late packet is simply not carried, as
# today past 3 s. The portrait's own budget never exceeds this ceiling either. A value outside (0, 10] is the default.
_CONTINUITY_CEILING_MAX_S = 10.0
# The portrait is optional: a shorter budget measured from the same start.
_CONTINUITY_PORTRAIT_TIMEOUT_S = 1.0


def _continuity_timeout_s() -> float:
    """The continuity packet's wait ceiling (``ZOE_CONTINUITY_CEILING_S``); never raises."""
    try:
        from typed_env import flag

        v = float(flag("ZOE_CONTINUITY_CEILING_S"))
    except Exception:  # noqa: BLE001
        return _CONTINUITY_TIMEOUT_S
    return v if 0.0 < v <= _CONTINUITY_CEILING_MAX_S else _CONTINUITY_TIMEOUT_S


def _continuity_inject_enabled() -> bool:
    """Per-call env read. DEFAULT ON: unset/empty → on; only an explicit
    false/0/off/no turns it off (the kill switch)."""
    raw = os.environ.get("ZOE_SEAM_CONTINUITY_INJECT", "true")
    return (raw or "true").strip().lower() not in {"0", "false", "off", "no"}


async def _fetch_continuity_packet(user_id: str, message: str) -> dict:
    """The for-prompt result composed in continuity mode, fetched IN-PROCESS:
    ``packet`` plus, when there is one, ``continuity_focus`` ({text, affect}).
    A separate seam from ``_fetch_for_prompt_packet`` so tests can stub each
    trigger class independently."""
    from routers.memories import memory_for_prompt

    result = await memory_for_prompt(
        user_id=user_id,
        message=(message or "")[:512],
        limit=_RECALL_MAX_BULLETS,
        mode="continuity",
        _=None,
    )
    return dict(result or {})


async def _fetch_portrait_line(user_id: str) -> str:
    """The user's portrait text ('' when none), raw — ``_portrait_line`` shapes it."""
    from user_portrait import load_portrait

    return await load_portrait(user_id)


def _portrait_line(text: str) -> str:
    """One capped, single-line portrait summary, or ''. The portrait is an
    LLM-synthesised paragraph derived from user content, so it is flattened to
    one line and stripped of the bracket characters the block delimiters use."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"[\[\]]", "", text)
    if len(text) > _CONTINUITY_PORTRAIT_MAX_CHARS:
        text = text[:_CONTINUITY_PORTRAIT_MAX_CHARS].rsplit(" ", 1)[0] + "…"
    return text


def is_continuity_turn(message: str, user_id: str) -> bool:
    """True when this turn is a CONTINUITY turn — decided by the trigger alone,
    never by whether a packet came back: the flag is on (default), the id is a
    real (non-guest) user, the recall floor does not own the turn (a personal
    or event-shaped question with ZOE_SEAM_RECALL_INJECT on), and the message is a first-person
    emotional/state statement (``_CONTINUITY_RE``). Pure — no I/O.

    The seam defers pending-contact offers on every such turn (even when the
    packet fetch fails or comes back empty), and
    ``latent_intent_detector.detect_and_store`` skips the offer-aging tick on
    it, so a run of emotional turns can never expire an offer it hid."""
    if not _continuity_inject_enabled():
        return False
    uid = (user_id or "").strip()
    if not uid or uid in ("guest", "voice-guest"):
        return False
    msg = message or ""
    if _recall_inject_enabled() and _recall_floor_shape(msg):
        return False  # the recall floor owns recall-question turns
    return bool(_CONTINUITY_RE.search(msg))


async def _continuity_context_block(message: str, user_id: str) -> str:
    """The continuity memory block for this turn, or '' — NEVER raises.

    '' unless the flag is on (default), a real (non-guest) user id is present,
    the message is a first-person emotional/state statement, and the recall
    floor has not already claimed the turn (a personal question with
    ZOE_SEAM_RECALL_INJECT on gets the recall block, never both).
    """
    uid = (user_id or "").strip()
    msg = message or ""
    if not is_continuity_turn(msg, uid):
        if (_continuity_inject_enabled() and uid and uid not in ("guest", "voice-guest")
                and not (_recall_inject_enabled() and _recall_floor_shape(msg))):
            logger.info("SEAM_CONTINUITY user=%s matched=False bullets=0 chars=0", uid)
        return ""
    # Packet and portrait run concurrently but are awaited INDEPENDENTLY: the
    # packet is the payload (own budget); the portrait is best-effort garnish
    # with a shorter budget from the same start, so a slow portrait store can
    # neither drop a completed packet nor stretch the turn.
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    packet_task = asyncio.ensure_future(_fetch_continuity_packet(uid, msg))
    portrait_task = asyncio.ensure_future(_fetch_portrait_line(uid))
    # Retrieve an unawaited portrait failure so it never logs "exception was
    # never retrieved" when the packet path returns early.
    portrait_task.add_done_callback(lambda t: t.cancelled() or t.exception())
    packet, portrait, focus = "", "", {}
    ceiling = _continuity_timeout_s()
    try:
        try:
            packet_res = await asyncio.wait_for(packet_task, timeout=ceiling) or {}
            packet = str(packet_res.get("packet") or "")
            focus = packet_res.get("continuity_focus") or {}
        except Exception as exc:  # noqa: BLE001 — continuity must never break a turn
            logger.warning(
                "seam continuity inject: packet fetch failed/timed out, continuing without it: %r",
                exc,
            )
        if packet:
            remaining = max(0.0, min(_CONTINUITY_PORTRAIT_TIMEOUT_S, ceiling) - (loop.time() - t0))
            try:
                portrait = _portrait_line(
                    str(await asyncio.wait_for(portrait_task, timeout=remaining) or "")
                )
            except Exception as exc:  # noqa: BLE001 — the portrait is optional
                logger.debug("seam continuity inject: portrait skipped: %r", exc)
    finally:
        # Whatever ended the wait — no packet, a timeout, or the TURN itself being
        # cancelled (CancelledError is not an Exception) — never leave either
        # read running past this function.
        for task in (packet_task, portrait_task):
            if not task.done():
                task.cancel()
    portrait_line = f"About this user: {portrait}" if portrait else ""
    ask = _continuity_ask(focus)
    budget = (_RECALL_MAX_CHARS - (len(portrait_line) + 1 if portrait_line else 0)
              - (len(ask) + 1))
    packet = _truncate_packet((packet or "").strip(), max_chars=budget)
    # Content must never close the block early (a stored memory whose text is
    # the close line): wedge a zero-width space into any occurrence.
    packet = packet.replace(_CONTINUITY_BLOCK_CLOSE, "[​" + _CONTINUITY_BLOCK_CLOSE[1:])
    body = "\n".join(p for p in (portrait_line, packet, ask) if p)
    bullets = sum(1 for ln in packet.splitlines() if ln.lstrip().startswith(("-", "•", "*")))
    logger.info(
        "SEAM_CONTINUITY user=%s matched=True bullets=%d chars=%d focus=%s",
        uid, bullets, len(body), bool(ask and focus),
    )
    block = ""
    if packet:  # a portrait alone is not continuity — nothing recent to carry
        block = f"{_CONTINUITY_BLOCK_OPEN}\n{body}\n{_CONTINUITY_BLOCK_CLOSE}"
    if await _continuity_debug_uid(uid):
        logger.info("SEAM_CONTINUITY_DEBUG user=%s block=%r", uid, block)
    return block


def _continuity_ask(focus: dict) -> str:
    """The closing instruction: one concrete check-in when the composer found a
    recent emotional item, else the generic one. Focus text is stored user
    content, so it is flattened and stripped of block-structure characters."""
    text = re.sub(r"\s+", " ", str((focus or {}).get("text") or "")).strip()
    text = re.sub(r"[\[\]]", "", text)[:200].rstrip(" .")
    if not text:
        return _CONTINUITY_GENERIC_ASK
    affect = str((focus or {}).get("affect") or "").strip().lower()
    felt = f" (they said they felt {affect})" if re.fullmatch(r"[a-z][a-z ]{0,23}", affect) else ""
    return _CONTINUITY_FOCUS_ASK.format(text=text, felt=felt)


_CONTINUITY_DEBUG_ENV = "ZOE_SEAM_CONTINUITY_DEBUG"


async def _continuity_debug_uid(user_id: str) -> bool:
    """True only when ZOE_SEAM_CONTINUITY_DEBUG is on (default OFF) AND the id
    is harness-minted AND provably not a real account — the same two checks the
    ``forget-synthetic`` route makes before it will erase an id:

    * shape: ``user_filters.synthetic_forget_refusal`` (``demo_<tag>_<hex>`` /
      ``test_<tag>_<hex>``, not allowlisted, not a guest sentinel);
    * registration: ``routers.memories._registered_account`` (zoe-auth's
      ``auth_users``) — a real account may legally be NAMED like a demo id.

    Any lookup failure returns False (fail closed): a real user's block or reply
    is never logged, whatever the flag says. The cheap flag + shape checks run
    first, so a debug-off box never touches the database here."""
    if (os.environ.get("ZOE_SEAM_CONTINUITY_DEBUG") or "").strip().lower() not in {
        "1", "true", "yes", "on",
    }:
        return False
    try:
        from user_filters import synthetic_forget_refusal
    except Exception:  # pragma: no cover - in-tree module
        return False
    if synthetic_forget_refusal(user_id or "") is not None:
        return False
    try:
        from routers.memories import _registered_account

        return not await _registered_account(user_id)
    except Exception as exc:  # noqa: BLE001 — unverifiable id → never log it
        logger.debug("seam continuity debug: registration check failed, not logging: %r", exc)
        return False


# ── FLUE_PREPOST: what the turn awaited before the POST (speed audit 2026-11-14, A1 step 1) ──────────────────────────
# ~20 sequential context-block awaits run before every brain POST and nothing measured them. One line per turn that
# reaches the POST: ``total_ms`` (wrapper entry -> payload built), one ``<block>_ms`` per await that ran (a skipped
# block has no field), ``other_ms`` (the rest: the synchronous note_turn calls, assembly). Numbers and fixed block
# names only - never text, never a raw id (the session is a short hash, ``sid=``). Measurement only: nothing awaited
# changes order or bytes.
_PREPOST_BLOCKS = (
    # the wrapper (run_flue_brain_streaming), in call order
    "distress", "medical", "restraint", "brief", "raise", "debug",
    # the turn (_run_flue_brain_streaming_turn), in call order
    "verify", "recall", "recall_fetch", "household", "continuity", "hop", "offer", "list_share", "risk", "every_turn", "fastpath", "bridge",
    "notes", "identity", "named_guest", "now_card", "register_apply", "register", "manner", "persona", "speculative",
)
_PREPOST_BLOCK_SET = frozenset(_PREPOST_BLOCKS)
# sub-steps measured INSIDE another block (the recall block's packet fetch): own field, never summed into blocks_ms
_PREPOST_NESTED = frozenset({"recall_fetch", "household"})


class _PrepostTimer:
    """Per-turn pre-POST timer. ``timed(name, aw)`` awaits ``aw`` exactly as a bare ``await`` would (same result, same
    exception) and adds its wall time to ``name``. ``claimed`` marks a timer the inner turn has adopted, so a timer left
    in the contextvar by an earlier turn on the same task is never reused."""

    __slots__ = ("t0", "ms", "claimed", "logged", "tasks")

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.ms: "dict[str, float]" = {}
        self.claimed = False
        self.logged = False
        self.tasks: "list[asyncio.Future]" = []   # ZOE_FLUE_PREPOST_CONCURRENT prefetches; the wrapper cancels any left

    def cancel_tasks(self) -> None:
        for t in self.tasks:
            if not t.done():
                t.cancel()

    async def settle_tasks(self) -> None:
        """Cancel what is still running, then WAIT for every prefetch to settle (results and exceptions retrieved), so
        nothing outlives the turn and no "Task exception was never retrieved" is left behind. Never raises."""
        if not self.tasks:
            return
        self.cancel_tasks()
        try:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        except Exception:  # noqa: BLE001 - outcomes are collected by gather; a cancel of THIS task still propagates
            pass

    def add(self, name: str, since: float) -> None:
        """Add the wall time since ``since`` (a ``time.monotonic()`` reading) to ``name``."""
        if name in _PREPOST_BLOCK_SET:
            self.ms[name] = self.ms.get(name, 0.0) + (time.monotonic() - since) * 1000.0

    @contextlib.contextmanager
    def span(self, name: str):
        """``with t.span(name):`` around a statement that awaits - the same measure as ``timed``, for a call site
        whose literal text is pinned by a test (the one-construction-site pins)."""
        t = time.monotonic()
        try:
            yield
        finally:
            self.add(name, t)

    async def timed(self, name: str, aw: Any) -> Any:
        t = time.monotonic()
        try:
            return await aw
        finally:
            self.add(name, t)

    def render(self, session_id: str, *, now: "float | None" = None) -> str:
        total = ((time.monotonic() if now is None else now) - self.t0) * 1000.0
        ran = [b for b in _PREPOST_BLOCKS if b in self.ms]
        blocks = sum(self.ms[b] for b in ran if b not in _PREPOST_NESTED)
        fields = " ".join(f"{b}_ms={int(round(self.ms[b]))}" for b in ran)
        # ``sid`` is a short hash, never the raw session id (join: ``_short_hash(<session id>)``)
        return (f"FLUE_PREPOST sid={_short_hash(str(session_id or ''))} total_ms={int(round(total))} blocks_ms={int(round(blocks))} "
                f"other_ms={int(round(max(0.0, total - blocks)))} "
                f"awaited={sum(1 for b in ran if b not in _PREPOST_NESTED)}" + (f" {fields}" if fields else ""))

    def log(self, session_id: str) -> None:
        """At most once per turn. Never raises."""
        try:
            if self.logged:
                return
            self.logged = True
            logger.info("%s", self.render(session_id))
        except Exception:  # noqa: BLE001 - instrumentation must never break a turn
            pass


_PREPOST: "contextvars.ContextVar[_PrepostTimer | None]" = contextvars.ContextVar("flue_prepost", default=None)


# ── ZOE_FLUE_PREPOST_CONCURRENT (default OFF; speed audit 2026-11-14 A1 step 2) ───────────────────────────────────────
# The blocks every brain turn awaits WHATEVER the precedence chain decides (fast-path, bridge, notes, identity / named
# guest, now card, register request + line, manner, persona) start together as tasks right after the verify-on-challenge
# early return, and run beside the precedence chain (recall > continuity > hop > offer / list share > risk > every turn),
# which stays sequential in the turn: its blocks consume state (the offer cooldown, the list-share "said once", the
# recall gate's counters) only when they win, so none of them ever runs speculatively. Each prefetched block is still
# awaited at its own place in the assembly, so the bytes and their order are exactly the sequential ones; only WHEN the
# work happens changes. Only READS are prefetched: the style-request WRITE (register_requests.apply) stays in the
# sequential assembly exactly where it ran, and the register line it feeds is read after it, in place (nothing is left
# to overlap it with there). The named-guest block runs only when the account identity block came back empty. Every
# prefetch has its outcome retrieved, and the wrapper settles (cancels, then awaits) any left. Off = no task, the exact
# sequential code path (``take`` awaits the call in place).
_PREPOST_CONCURRENT_GROUP = ("fastpath", "bridge", "notes", "identity", "named_guest", "now_card", "manner", "persona")


def _retrieve_outcome(task: "asyncio.Future") -> None:
    """Done-callback: read a prefetch's exception so an unawaited one never logs "never retrieved"."""
    if not task.cancelled():
        task.exception()


def _prepost_concurrent_enabled() -> bool:
    try:
        from typed_env import flag

        return bool(flag("ZOE_FLUE_PREPOST_CONCURRENT"))
    except Exception:  # noqa: BLE001
        return False


class _Prefetch:
    """Per-turn prefetch of the always-awaited blocks. ``take(name, factory)`` returns the prefetched result, or awaits
    ``factory()`` in place (timed under ``name``) when nothing was prefetched - the sequential path, byte for byte."""

    __slots__ = ("pp", "tasks", "drafts")

    def __init__(self, pp: "_PrepostTimer") -> None:
        self.pp = pp
        self.tasks: "dict[str, asyncio.Future]" = {}
        self.drafts: list = []   # turn_draft.TurnDraft of the prefetched blocks that change state: committed at the POST

    def block(self, result: Any) -> str:
        """A prefetched TurnDraft's block (its commit held for the POST), or the in-place call's plain string."""
        if isinstance(result, str) or result is None:
            return result or ""
        self.drafts.append(result)
        return str(getattr(result, "block", "") or "")

    async def commit_drafts(self) -> None:
        """The turn reached the POST: apply the held state changes, once, in assembly order. Never raises."""
        drafts, self.drafts = self.drafts, []
        for d in drafts:
            try:
                await d.commit()
            except Exception:  # noqa: BLE001
                pass

    def start(self, factories: "dict[str, Any]") -> None:
        """``factories``: name -> zero-arg callable returning a coroutine. Starts each as a task (timed under its name)."""
        for name, factory in factories.items():
            self.add(name, asyncio.ensure_future(self.pp.timed(name, factory())))

    def add(self, name: str, task: "asyncio.Future") -> None:
        task.add_done_callback(_retrieve_outcome)
        self.tasks[name] = task
        self.pp.tasks.append(task)

    async def take(self, name: str, factory: Any) -> Any:
        task = self.tasks.pop(name, None)
        if task is not None:
            return await task
        return await self.pp.timed(name, factory())


def _prefetch_for_turn(pp: "_PrepostTimer", uid: str, session_id: str, message: str, kwargs: dict) -> _Prefetch:
    """A ``_Prefetch``; with ZOE_FLUE_PREPOST_CONCURRENT on, the always-awaited group is already running. Never raises."""
    pre = _Prefetch(pp)
    if not _prepost_concurrent_enabled():
        return pre
    try:
        import conversation_notes
        import flue_fastpath_context
        import named_guests
        import voice_session_bridge

        voice = bool(kwargs.get("voice_mode"))

        pre.start({
            "fastpath": lambda: flue_fastpath_context.block_for(uid, session_id, message),
            # the bridge and the notes advance state when built (turn counts, the notes cooldown + served count): prefetched as a
            # pure read (prepare_block), their changes are committed only when the turn reaches the POST (_commit_drafts)
            "bridge": lambda: voice_session_bridge.prepare_block(uid, session_id),
            "notes": lambda: conversation_notes.prepare_block(uid, session_id),
            "identity": lambda: _identity_context_block(uid),
            "now_card": lambda: _now_card_context_block(uid, voice),
            "manner": lambda: _manner_context_block(uid, message),
            "persona": lambda: _persona_context_block(uid),
        })
        identity_task = pre.tasks["identity"]

        async def named_guest():
            # the sequential order: the account identity block first, the named guest only when it came back empty
            try:
                if await asyncio.shield(identity_task):
                    return ""
            except Exception:  # noqa: BLE001 - the identity block's own take re-raises it in place
                return ""
            return await pp.timed("named_guest", named_guests.brain_block(uid))

        pre.add("named_guest", asyncio.ensure_future(named_guest()))
    except Exception:  # noqa: BLE001 - a prefetch problem falls back to the sequential path
        pp.cancel_tasks()   # each task's outcome is retrieved by its done-callback; the wrapper also settles them
        pre.tasks.clear()
    return pre


def _prepost_add(name: str, since: float) -> int:
    """Add a sub-step's wall time to the CURRENT turn's timer (``recall_fetch`` / ``household``: the packet fetch inside
    the recall block, so a budget miss is visible per call). Returns the ms. Never raises; no timer = only the ms."""
    ms = int(round((time.monotonic() - since) * 1000.0))
    try:
        t = _PREPOST.get()
        if t is not None:
            t.add(name, since)
    except Exception:  # noqa: BLE001
        pass
    return ms


def _prepost_timer_for_turn() -> _PrepostTimer:
    """The wrapper's timer when this turn was started by ``run_flue_brain_streaming`` (unclaimed), else a fresh one."""
    t = _PREPOST.get()
    if t is None or t.claimed:
        t = _PrepostTimer()
        _PREPOST.set(t)
    t.claimed = True
    return t


# ── PANEL_KV_MISS cause: what changed in the prompt PREFIX since this session's previous turn ─────────────────────────
# The sidecar renders, in order: system prompt (doctrines + the envelope-driven persona / locale / manner / register /
# user-model card / now card) -> tool block -> history -> the newest user message. llama-server reuses only a byte-equal
# prefix, so a re-prefill starts at the FIRST of these that changed. Per turn this seam keeps a structural signature -
# a hash per envelope line (never the content), the member hash, whether the user message carried a delimited block
# (the sidecar elides those from older turns under ZOE_BRAIN_ELIDE_STALE_BLOCKS) - completed at the terminal with the
# sidecar's context_budget section sizes (tools / history / elided). ``_kv_miss_cause`` compares two signatures.
KV_MISS_CAUSES = ("cold", "slot_evicted", "member_switch", "system_changed", "block_order_changed",
                  "tool_block_changed", "elided_block", "history_truncated", "unknown")
_PREFIX_STRUCT: "dict[str, dict]" = {}
_PREFIX_STRUCT_MAX = 256


def _short_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:10]


def _carries_context_block(text: str) -> bool:
    """True when ``text`` has a whole line the sidecar's stale-block elision would drop (an open line of
    ``_FLUE_CONTEXT_BLOCKS`` or the hop's one-line note)."""
    for raw in (text or "").split("\n"):
        line = raw.rstrip()
        if line.startswith("(you know this about me: ") and line.endswith(")"):
            return True
        if line.endswith("]") and any(line == f"{p}]" or line.startswith(f"{p} ") for p, _ in _FLUE_CONTEXT_BLOCKS):
            return True
    return False


def prefix_structure(outbound_message: str, uid: str = "") -> dict:
    """Structural signature of one outbound message: hashes only. Pure; never raises."""
    try:
        envelope: list[tuple[str, str]] = []
        rest = outbound_message or ""
        for _ in range(12):
            m = re.match(r"^ zoe-([a-z][a-z-]*):([^\n]*)\n", rest)
            if not m:
                break
            if m.group(1) not in ("replay", "spec"):   # per-turn wire markers the sidecar never renders
                envelope.append((m.group(1), _short_hash(m.group(2))))
            rest = rest[len(m.group(0)):]
        return {
            "member": _short_hash((uid or "").strip().lower() or "guest"),
            "env_order": tuple(n for n, _ in envelope),
            "env": tuple(sorted(envelope)),
            "block": _carries_context_block(rest),
        }
    except Exception:  # noqa: BLE001
        return {}


def _note_prefix_structure(session_id: str, outbound_message: str, uid: str) -> None:
    """Shift this session's current signature to ``prev`` and record this turn's. Never raises."""
    try:
        sid = str(session_id or "")
        if not sid:
            return
        entry = _PREFIX_STRUCT.pop(sid, None) or {}
        _PREFIX_STRUCT[sid] = {"prev": entry.get("cur"), "cur": prefix_structure(outbound_message, uid)}
        while len(_PREFIX_STRUCT) > _PREFIX_STRUCT_MAX:
            _PREFIX_STRUCT.pop(next(iter(_PREFIX_STRUCT)))
    except Exception:  # noqa: BLE001
        pass


def _note_prefix_budget(session_id: str, budget: Any) -> bool:
    """Complete the session's current signature with the sidecar's section sizes. True when the tool block's size
    differs from the session's previous turn (the B4 measure: the sticky tool block grew mid-session). Never raises."""
    try:
        entry = _PREFIX_STRUCT.get(str(session_id or "")) or {}
        cur, prev = entry.get("cur"), entry.get("prev")
        if isinstance(cur, dict) and isinstance(budget, dict):
            for k in ("tools", "history", "elided"):
                cur[k] = int(budget.get(k) or 0)
            return isinstance(prev, dict) and "tools" in prev and prev["tools"] != cur["tools"]
    except Exception:  # noqa: BLE001
        pass
    return False


def _kv_miss_cause(prev: "dict | None", cur: "dict | None", *, warm: bool,
                   others_between: int = 0, background_between: int = 0) -> str:
    """The FIRST prefix section that differs between two consecutive turns of one session, as one of
    ``KV_MISS_CAUSES``. Precedence follows the render order (an earlier section's change explains the miss on
    its own). A field either side lacks is never evidence. Pure; never raises."""
    try:
        if not warm or not prev or not cur:
            return "cold"
        if others_between > 0 or background_between > 0:
            return "slot_evicted"   # --parallel 1: another request used the one slot in between
        if prev.get("member") != cur.get("member"):
            return "member_switch"
        if prev.get("env") != cur.get("env"):
            return "system_changed"
        if prev.get("env_order") != cur.get("env_order"):
            return "block_order_changed"
        if "tools" in prev and "tools" in cur and prev["tools"] != cur["tools"]:
            return "tool_block_changed"
        if prev.get("block") and cur.get("elided"):
            return "elided_block"   # the previous user message carried a block the sidecar now elides
        if "history" in prev and "history" in cur and cur["history"] < prev["history"]:
            return "history_truncated"
        return "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _log_prompt_cache(session_id: str, terminal: dict) -> None:
    """Log llama-server prompt-cache reuse for one brain turn, if reported.

    The 2.x sidecar puts ``prompt_cache: [{"prompt_n", "cache_n"}, ...]`` — one
    entry per model call (tool round), in order — on its ``{"done": true}``
    NDJSON terminal (labs/flue-zoe-brain-2x src/streaming.ts). ``prompt_n`` is
    the tokens RE-PREFILLED for that call and ``cache_n`` the tokens reused from
    llama-server's KV/prompt cache. The FIRST round is what gates time-to-first-
    token: tens of tokens is a cache hit (~200 ms); hundreds is a miss (~1.7 ms
    per token of extra prefill). Pair with the same session's ``VOICE TIMING``
    line. Absent field (older sidecar) → nothing logged. Never raises.
    """
    _log_context_budget(session_id, terminal)
    try:
        rounds = terminal.get("prompt_cache")
        if not isinstance(rounds, list) or not rounds:
            return
        pairs: list[tuple[int, int]] = []
        for entry in rounds:
            if not isinstance(entry, dict):
                continue
            try:
                pairs.append((int(entry.get("prompt_n") or 0), int(entry.get("cache_n") or 0)))
            except (TypeError, ValueError):
                continue
        if not pairs:
            return
        first_prompt, first_cache = pairs[0]
        traffic = traffic_class.current()   # a non-household line gets the formatter's ` traffic=` suffix
        logger.info(
            "FLUE_PROMPT_CACHE session=%s rounds=%d first_prompt_n=%d first_cache_n=%d "
            "total_prompt_n=%d per_round=%s",
            session_id, len(pairs), first_prompt, first_cache,
            sum(p for p, _ in pairs), ",".join(f"{p}/{c}" for p, c in pairs),
        )
        _panel_kv_alarm(session_id, first_prompt, first_cache, traffic)
    except Exception:  # noqa: BLE001 - instrumentation must never break a turn
        pass


# ── P-3: the panel-only first_prompt_n alarm (deep dive 2, 2026-10-19) ─────────────────────────────────
# 29 of 100 household panel brain turns re-prefilled more than 500 tokens (18 of them warm, back-to-back);
# that is the household's brain-TTFT p90 (5.9 s). The slot trace (llama-server journal joined to these rows,
# docs/knowledge/panel-kv-residency-2026-10-19.md) put another CONVERSATION between two warm panel turns in
# only 2 of the 18 (both partial); 9 followed post-turn helper calls and 7 had nothing between (deep prompt
# divergence). This line makes every miss visible as it happens, labelled warm/first, with what used the
# single slot since the session's previous panel turn as far as zoe-data can see: its NON-household brain
# turns and its brain_slot_guard background calls (in-process replay probes talk to the sidecar directly and
# are NOT counted). Household + ``voice-panel-`` sessions only; ``ZOE_PANEL_KV_MISS_TOKENS`` (default 500;
# 0 = off) is the threshold. Never raises.
_PANEL_KV_WARM_S = 300.0
_PANEL_KV_MAX_SESSIONS = 256
_panel_kv_prev: "dict[str, tuple[float, int, int]]" = {}


def _panel_kv_threshold() -> int:
    try:
        return max(0, int(os.environ.get("ZOE_PANEL_KV_MISS_TOKENS", "500")))
    except (TypeError, ValueError):
        return 500


def _non_household_turns() -> int:
    return sum(n for c, n in traffic_class.brain_turn_counts().items() if c != traffic_class.HOUSEHOLD)


def _background_calls() -> int:
    try:
        st = brain_slot_guard.STATS
        return int(st.get("immediate", 0)) + int(st.get("released_quiet", 0)) + int(st.get("released_max", 0))
    except Exception:  # noqa: BLE001
        return 0


def _panel_kv_alarm(session_id: str, first_prompt: int, first_cache: int, traffic: str,
                    *, now: "float | None" = None) -> "str | None":
    """Log ``PANEL_KV_MISS`` for a household panel turn that re-prefilled > the threshold. Returns the kind
    logged (``warm`` / ``first``) or None. Bookkeeping (the session's previous turn) runs for every
    household panel turn, miss or not."""
    try:
        sid = str(session_id or "")
        if traffic != "household" or not sid.startswith("voice-panel-"):
            return None
        t = time.monotonic() if now is None else float(now)
        others, background = _non_household_turns(), _background_calls()
        prev = _panel_kv_prev.pop(sid, None)
        _panel_kv_prev[sid] = (t, others, background)
        while len(_panel_kv_prev) > _PANEL_KV_MAX_SESSIONS:
            _panel_kv_prev.pop(next(iter(_panel_kv_prev)))
        threshold = _panel_kv_threshold()
        if threshold <= 0 or int(first_prompt) <= threshold:
            return None
        since = (t - prev[0]) if prev else None
        kind = "warm" if since is not None and since < _PANEL_KV_WARM_S else "first"
        struct = _PREFIX_STRUCT.get(sid) or {}
        cause = _kv_miss_cause(struct.get("prev"), struct.get("cur"), warm=kind == "warm",
                               others_between=(others - prev[1]) if prev else 0,
                               background_between=(background - prev[2]) if prev else 0)
        logger.warning(
            "PANEL_KV_MISS session=%s kind=%s first_prompt_n=%d first_cache_n=%d since_prev_s=%s "
            "non_household_turns_between=%s background_calls_between=%s threshold=%d cause=%s",
            sid, kind, int(first_prompt), int(first_cache),
            f"{since:.0f}" if since is not None else "-",
            (others - prev[1]) if prev else "-", (background - prev[2]) if prev else "-", threshold, cause,
        )
        try:
            from voice_metrics import panel_kv_miss_count

            panel_kv_miss_count.labels(kind=kind).inc()
        except Exception:  # noqa: BLE001
            pass
        if kind == "first":   # a cold first reply is the regression we locked down: tell the owner (1/day)
            try:
                import kv_miss_alert

                kv_miss_alert.note_first_miss(first_prompt, first_cache)
            except Exception:  # noqa: BLE001
                pass
        return kind
    except Exception:  # noqa: BLE001 - instrumentation must never break a turn
        return None


class _ToolTally:
    """Names-only record of the brain's own tool calls in ONE turn, fed from the
    ``__TOOL__:`` sentinels already on the NDJSON stream. Exists because a tool
    call was invisible in zoe-data's logs, so "no memory sources" could not be
    told from "the model never called recall_memory". Keeps tool NAMES, the
    ``recall_memory`` outcome class and a wall-clock total - never arguments,
    result text or user content. ``feed`` never raises and does no I/O."""

    _MAX_TOOLS = 24
    # The sidecar's COMPLETE canned replies (labs/flue-zoe-brain-2x/src/tools/zoe-tools.ts recallMemory). Matched
    # against the WHOLE result, never as a substring: a real packet may contain these phrases.
    _EMPTY_REPLIES = frozenset({"i don't have anything stored about that yet."})
    _ERROR_REPLIES = frozenset({
        "i couldn't reach my memory right now.",
        "i'm not sure whose memories i'd be recalling, so i can't do that safely right now.",
    })

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._names: list[str] = []
        self._by_id: dict[str, str] = {}
        self._recall_ids: set[str] = set()
        self._recall_result: Optional[str] = None  # packet | empty | error | unknown
        self._logged = False

    def feed(self, sentinel: str) -> None:
        try:
            if not isinstance(sentinel, str) or not sentinel.startswith(_TOOL_SENTINEL_PREFIX):
                return
            ev = json.loads(sentinel[len(_TOOL_SENTINEL_PREFIX):])
            if not isinstance(ev, dict):
                return
            phase, tc_id = ev.get("phase"), str(ev.get("id") or "")
            if phase in ("start", "args"):
                name = re.sub(r"[^A-Za-z0-9_.-]", "", str(ev.get("name") or ""))[:40]
                if not name or (tc_id and tc_id in self._by_id):
                    return
                if tc_id:
                    self._by_id[tc_id] = name
                if len(self._names) < self._MAX_TOOLS:
                    self._names.append(name)
                if name == "recall_memory":
                    if tc_id:
                        self._recall_ids.add(tc_id)
                    if self._recall_result is None:
                        self._recall_result = "unknown"
            elif phase == "result" and tc_id in self._recall_ids:
                res = ev.get("result")
                if not isinstance(res, str):
                    return
                low = res.strip().lower()
                if not low or low in self._EMPTY_REPLIES:
                    self._recall_result = "empty"
                elif low in self._ERROR_REPLIES:
                    self._recall_result = "error"
                else:
                    self._recall_result = "packet"
        except Exception:  # noqa: BLE001 - instrumentation must never break a turn
            pass

    def log(self, session_id: str) -> None:
        """One ``FLUE_TOOLS`` line, at most once per turn (idempotent). Never raises."""
        try:
            if self._logged:
                return
            self._logged = True
            if self._recall_result is None:
                recall = "called:no"
            else:
                recall = f"called:yes result:{self._recall_result}"
            logger.info(
                "FLUE_TOOLS session=%s tools=[%s] recall_memory=%s ms=%d",
                session_id, ",".join(self._names), recall,
                int((time.monotonic() - self._t0) * 1000),
            )
        except Exception:  # noqa: BLE001 - instrumentation must never break a turn
            pass


def _log_context_budget(session_id: str, terminal: dict) -> None:
    """One ``FLUE_CONTEXT_BUDGET`` line from the terminal's ``context_budget``:
    the sidecar's chars/4 estimate of the first model call's prompt sections
    (system / tools / history / tail) plus ``stale`` — injected-block tokens in
    older stored user messages — and ``elided`` (1 = ZOE_BRAIN_ELIDE_STALE_BLOCKS
    removed them). Absent (older sidecar) → nothing. Never raises."""
    try:
        b = terminal.get("context_budget")
        if isinstance(b, dict):
            keys = ("system", "tools", "history", "tail", "stale", "elided")
            # `` tools_changed=1`` only on a turn whose tool block differs from the session's previous turn (absent = same)
            changed = _note_prefix_budget(session_id, b)
            logger.info("FLUE_CONTEXT_BUDGET session=%s " + " ".join(f"{k}=%d" for k in keys) + ("%s"),
                        session_id, *(int(b.get(k) or 0) for k in keys), " tools_changed=1" if changed else "")
            u = _SESSION_UID.get(session_id)
            if u and u in _LAST_TURN and _LAST_TURN[u].get("session") == session_id:
                m = _LAST_TURN[u]
                m["system"] = int(b.get("system") or 0)
                if m.get("memo_gen") is None:   # ZOE_PREFIX_PREWARM_MEMBERS was off when the turn began: no import, no memo (as main)
                    return
                import warm_memo   # keep the size across a zoe-data restart

                warm_memo.note(u, system=m["system"], card=m.get("card", ""), manner_line=m.get("manner", ""),
                               persona_line=m.get("persona", ""), gen=m.get("memo_gen"))
    except Exception:  # noqa: BLE001 - instrumentation must never break a turn
        pass


def _text_from_body(body: Any) -> str:
    """Pull the reply text out of the sidecar's {result:{text}} envelope.

    Defensive about shape: accepts {result:{text}}, {result:"..."}, or a bare
    {text}/string so a minor sidecar change doesn't blank the turn.
    """
    if isinstance(body, str):
        return body
    if not isinstance(body, dict):
        return ""
    result = body.get("result", body)
    if isinstance(result, dict):
        text = result.get("text")
        if isinstance(text, str):
            return text
        # Fall back to a stringy nested field if present.
        for key in ("output", "content", "message"):
            val = result.get(key)
            if isinstance(val, str):
                return val
        return ""
    if isinstance(result, str):
        return result
    return ""


def _wire1_envelope_hint(raw_body: bytes) -> str:
    """A loud diagnosis when a wire-2 request got a wire-1 answer, else ''.

    The failure this exists to prevent is a SILENT MISPARSE: ``_text_from_body``
    is deliberately shape-tolerant, so if the wire-2 path ever fell back to it,
    a Flue 1.x ``{"result": {"text": …}}`` reply would be accepted happily and
    the operator would never learn the wire flag was pointed at the wrong
    sidecar. Wire 2 therefore never parses a whole-result body — it names it.
    """
    try:
        body = json.loads(raw_body.decode("utf-8", "replace") or "null")
    except ValueError:
        return ""
    if isinstance(body, dict) and "result" in body:
        return (
            "the reply is the Flue 1.x whole-result envelope {'result': …}, "
            "i.e. this is a 1.x sidecar — set ZOE_FLUE_WIRE=1 or point "
            "ZOE_FLUE_BRAIN_URL at the 2.x sidecar"
        )
    return ""


async def _run_turn_aggregated_wire2(
    session_id: str,
    payload: bytes,
    *,
    raise_transport_errors: bool = False,
    outcome_sink: dict[str, str] | None = None,
) -> AsyncIterator[str]:
    """Wire-2 'non-streaming' turn: read the NDJSON stream, yield ONE delta.

    Flue 2.x rejects ``?wait=result``, so there is no whole-result call left;
    the sanctioned way to obtain a reply is to follow the 202 admission (read
    the conversation stream, or the SDK's ``wait()``). This uses the sidecar's
    OWN Seam-A NDJSON upgrade of that admission, which keeps it a single
    request/response and exercises the exact path voice already uses — the same
    choice PR #1616's parity suite made for its reference client
    (``labs/flue-zoe-brain-2x/parity/flue_wire.py``: ``ask``).

    OBSERVABLE SHAPE IS WIRE-1'S: one joined text delta, sentinels suppressed —
    identical to what ``?wait=result`` yields today, which exposes no sentinels
    either. So ``ZOE_FLUE_WIRE=2`` changes the wire and nothing the caller sees;
    incremental deltas remain the separate, orthogonal ``ZOE_FLUE_STREAM_ENABLED``
    decision. Flipping one flag changes one thing.

    Deliberately NOT folded into the streaming block below: that block is the
    live voice path, and its admitted / yielded_any / never-re-POST state
    machine is the pinned prod contract. Duplicating ~30 lines of line parsing
    is cheaper than reworking it.

    ``raise_transport_errors`` carries the SAME contract here as on the streaming
    path: a pre-admission transport failure (no 2xx, no text) raises
    ``FlueTransportError`` so the caller may re-dispatch. An HTTP 400 does NOT —
    the sidecar answered, so the turn was REFUSED, not unreachable.
    """
    import httpx

    headers = dict(_headers())
    headers["Accept"] = _NDJSON_CONTENT_TYPE
    parts: list[str] = []
    done_seen = False
    error_terminal = ""
    # A 2xx means the sidecar is EXECUTING the turn — the same admission gate the
    # streaming path uses, tracked here so a transport raise can never fire once
    # the sidecar has taken ownership of the turn.
    admitted = False
    stream_died = False
    tally = _ToolTally()
    try:
        async with httpx.AsyncClient(timeout=_timeout_s()) as client:
            async with client.stream(
                "POST", _endpoint(session_id, stream=True), content=payload, headers=headers
            ) as resp:
                if resp.status_code == 400:
                    # The MIRROR misconfig of the wire-1-reply case below: a 1.x
                    # sidecar rejects the wire-2 {kind, body} shape with 400
                    # ("message" required), and raise_for_status() would bury
                    # the diagnosis in a bare HTTPStatusError. 4xx = the turn
                    # was NEVER admitted, so naming the wire flag is safe here.
                    logger.error(
                        "flue wire-2 turn: sidecar rejected the wire-2 body with "
                        "HTTP 400 — if ZOE_FLUE_BRAIN_URL points at a Flue 1.x "
                        "sidecar, set ZOE_FLUE_WIRE=1 or repoint at the 2.x one "
                        "(body: %r)", (await resp.aread())[:200],
                    )
                    # NOT a transport failure: the sidecar answered. The turn was
                    # refused, not unreachable, so a lane failover would be
                    # re-dispatching on a guess rather than on proof.
                    _record_outcome(
                        outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_body_rejected_400"
                    )
                    yield _FALLBACK_TEXT
                    return
                resp.raise_for_status()
                admitted = True
                if _NDJSON_CONTENT_TYPE not in (resp.headers.get("content-type") or ""):
                    # The turn WAS admitted (2xx) and is running; re-POSTing it
                    # would double-execute (the #1137 duplicate-write class), and
                    # there is no wait=result to fall back to on 2.x anyway.
                    hint = _wire1_envelope_hint(await resp.aread())
                    logger.error(
                        "flue wire-2 turn: sidecar answered %r, not %s%s "
                        "(turn admitted; NOT re-POSTing)",
                        resp.headers.get("content-type"), _NDJSON_CONTENT_TYPE,
                        f" — {hint}" if hint else "",
                    )
                    _record_outcome(
                        outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_not_ndjson"
                    )
                    yield _FALLBACK_TEXT
                    return
                async for line in resp.aiter_lines():
                    line = (line or "").strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except ValueError:
                        logger.warning("flue wire-2 stream: undecodable line %s", _utag(line))
                        continue
                    if isinstance(chunk, str):
                        # Activity sentinels are not reply text — dropped here
                        # exactly as the wire-1 whole-result path never sees them.
                        if chunk.startswith((_TOOL_SENTINEL_PREFIX, _THINKING_SENTINEL_PREFIX)):
                            _note_tool_sentinel(session_id, chunk)
                            tally.feed(chunk)
                            continue
                        parts.append(chunk)
                        continue
                    if isinstance(chunk, dict):
                        if chunk.get("done"):
                            done_seen = True
                            _log_prompt_cache(session_id, chunk)
                            tally.log(session_id)
                            break
                        if "error" in chunk:
                            error_terminal = str(chunk["error"])[:200]
                            tally.log(session_id)
                            break
    except Exception as exc:  # noqa: BLE001 - a brain hiccup must never crash a turn
        # No re-POST on either branch: a 2.x turn is fire-and-forget, so the
        # sidecar may already be executing it.
        logger.warning("flue wire-2 turn failed: %s", exc)
        if not parts:
            if not admitted and raise_transport_errors and _is_transport_failure(exc):
                # Never admitted, nothing accumulated: the sidecar did not
                # execute this turn, so the caller may safely re-dispatch it.
                # Guarded on ``admitted`` as well as the exception class, so a
                # connect-shaped error surfacing mid-stream can never be
                # mistaken for "the turn never happened".
                raise FlueTransportError(str(exc)) from exc
            _record_outcome(outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_turn_failed")
            yield _FALLBACK_TEXT
            return
        # Partial text survives — the turn ran and is reported below as a failed
        # (truncated) turn rather than a clean success.
        stream_died = True
    finally:
        tally.log(session_id)  # idempotent: one line per turn on EVERY exit (EOF, error, cancel)

    text = "".join(parts)
    # A success is ONLY a {"done": true} terminal. An {"error": ...} terminal or
    # a truncated EOF still returns whatever text arrived — the turn already
    # executed server-side (writes included) and nothing was spoken yet, so the
    # partial reply is strictly better than a fallback that pretends the brain
    # was unreachable — but it must be LOUD, never a silent success.
    if error_terminal:
        logger.error(
            "flue wire-2 turn ended with an error terminal: %s%s",
            error_terminal,
            " (partial reply text returned)" if text else "",
        )
    elif not done_seen and text:
        logger.error(
            "flue wire-2 stream ended without {'done': true} — reply may be "
            "TRUNCATED (%d chars returned)", len(text),
        )
    if text:
        # A clean success is a {"done": true} terminal and nothing else. An error
        # terminal, a mid-stream death, or a truncated EOF all still SERVE the
        # partial text (the turn executed server-side) — but they are failures,
        # and reporting them as ok is what hid them from the operator.
        if error_terminal:
            _record_outcome(
                outcome_sink, FLUE_OUTCOME_ERROR, f"wire2_error_terminal:{error_terminal}"
            )
        elif stream_died:
            _record_outcome(outcome_sink, FLUE_OUTCOME_ERROR, "wire2_stream_died_after_text")
        elif not done_seen:
            _record_outcome(outcome_sink, FLUE_OUTCOME_ERROR, "wire2_truncated_no_done")
        else:
            _record_outcome(outcome_sink, FLUE_OUTCOME_OK)
        yield text
        return
    logger.warning("flue wire-2 turn produced no text; treating as a failed turn")
    _record_outcome(
        outcome_sink,
        FLUE_OUTCOME_FALLBACK,
        f"wire2_error_terminal:{error_terminal}" if error_terminal else "wire2_no_text",
    )
    yield _FALLBACK_TEXT


# ── Wake-time KV prefix warm (ZOE_BRAIN_KV_WARM_ON_WAKE, default ON) ─────────
#
# The brain has ONE llama-server slot, and what makes a first turn fast is that the system prompt + tool block
# (~2.7k tokens, byte-identical for every user and every session: the member's words, memory, persona and identity
# all ride the USER message, behind that prefix) is already resident in it. After an idle gap it is not: the post-turn
# passes (brain_slot_guard) leave a helper prompt in the slot, so the next turn prefills the whole prefix cold
# (`FLUE_PROMPT_CACHE first_cache_n=0 first_prompt_n~2.7k`, ~4.8 s to first token vs ~1.1-1.7 s warm;
# docs/knowledge/brain-prefix-cache-2026-10-12.md "Not done").
#
# The wake word fires 2-4 s before the command, so the wake handler asks the sidecar for one throwaway turn that
# carries NOTHING but a fixed instruction behind an EXPLICIT guest identity envelope (` zoe-uid:guest`). Explicit,
# because a turn with NO envelope is not anonymous: the sidecar falls back to its own ZOE_BRAIN_USER_ID, so it would
# fetch that member's user-model card, append it to the system prompt (which also breaks the shared prefix) and run any
# tool as them (measured on the real sidecar + mock model, 2026-10-14). A `guest` envelope binds the guest sentinel:
# no card fetched, no card in the prompt, every tool fails closed, and the system prompt + tool block are byte-identical
# to a real guest turn's. No persona, no memory/recall block, no session of a real conversation is touched.
# The model re-prefills the shared prefix into the slot and answers one word; the command's turn then finds it resident.
#
# UPDATE 2026-10-27: "byte-identical for every user" holds only up to the member's manner block + user-model card, which the
# sidecar appends to the system prompt AHEAD of the tool block. A guest warm therefore left ~520 tokens after the divergence
# point, beyond llama-server's 512-position SWA resume window, and the member's first turn re-prefilled everything
# (first_cache_n=0). The warm now takes the panel's likely speaker (``warm_kv_prefix(member)``, see ``_kv_warm_outbound``);
# guest remains the fallback. docs/knowledge/brain-prefix-cache-2026-10-12.md, addendum.
#
# Bounded and polite: skipped while a brain turn is in flight or the conversation is still hot (the prefix is
# resident), one warm at a time, a hard wall-clock cap after which the sidecar turn is ABORTED (a cancelled reader alone
# would leave it running in the one llama slot, ahead of the command), never raises, and it brackets itself with
# brain_slot_guard so the post-turn helpers do not evict what it just loaded.
#
# Sessions: Flue persists every turn durably and has no delete or retention, so a session per wake grows the store
# one conversation per wake. One warm session is reused for `_KV_WARM_SESSION_TURNS` warms, then rotated (a longer one
# grows its replayed history, i.e. the warm's own prefill, and deepens its divergence from a real prompt); a failed
# warm rotates at once. Measured offline: three reuses of one session keep system prompt + tool block byte-identical.
_KV_WARM_MESSAGE = "Reply with the single word: ready."
_KV_WARM_IDENTITY = "guest"
_KV_WARM_MAX_S = 10.0   # a cold prefill is ~4 s (2.7k tokens at ~670 tok/s): 2x headroom, and the cap on how long a command can queue behind a stalled warm
_KV_WARM_SESSION_TURNS = 8
_kv_warm_inflight = False
# Read-only timing record of the current / last warm (time.monotonic; 0 = never), for the VOICE TIMING ``slot=`` field
# (``kv_warm_state``). Written only by ``warm_kv_prefix``; nothing reads it to decide anything.
_kv_warm_clock: dict = {"started": 0.0, "acquired": 0.0, "ended": 0.0, "keeper": False}
_kv_warm_session: dict = {"id": "", "uses": 0, "seq": 0}


def kv_warm_enabled() -> bool:
    """ZOE_BRAIN_KV_WARM_ON_WAKE - per-call env read; default ON, only an explicit falsy word turns it off."""
    return (os.environ.get("ZOE_BRAIN_KV_WARM_ON_WAKE") or "1").strip().lower() not in (
        "0", "false", "no", "off", "disabled")


def _kv_warm_message() -> str:
    """The warm turn's whole message: the explicit guest envelope, the household-locale line (it joins the system prompt of
    every real turn, so the warm renders it too), then the fixed instruction."""
    body = _wrap_message_with_locale(_KV_WARM_MESSAGE, _household_locale_line())
    return f"{_IDENTITY_ENVELOPE_PREFIX}{_KV_WARM_IDENTITY}\n{body}"


_ENVELOPE_LINE_RE = re.compile(r"^ zoe-(uid|manner|persona|register|nowcard|locale):([^\n]*)\n")


def prefix_key(message: str, requested_card_version: str = "") -> str:
    """Short hash of the envelope lines of an outbound message that change the sidecar's SYSTEM-PROMPT bytes: the
    acting member (which selects the user-model card) plus the manner and persona blocks. Two requests with the
    same key were BUILT from the same zoe-data inputs; they are not proof that the sidecar rendered equal system
    prompts (it may hold an older card: see the KNOWN LIMIT above ``_LAST_TURN``). A different key means the
    prompts diverge where those blocks are placed. Computed from the WIRE message, so the
    warm and the turn are keyed by what they actually send. Pure; never raises."""
    import hashlib

    seen: dict = {}
    rest = message or ""
    for _ in range(12):   # bounded: replay/spec/persona/manner/uid lines only ever lead the message
        m = re.match(r"^ zoe-[a-z][a-z-]*:[^\n]*\n", rest)
        if not m:
            break
        line = m.group(0)
        k = _ENVELOPE_LINE_RE.match(line)
        if k:
            seen[k.group(1)] = k.group(2)
        rest = rest[len(line):]
    h = hashlib.sha256()
    h.update((requested_card_version or "").encode("utf-8", "replace"))   # zoe-data's card version; NOT proof of what the sidecar rendered
    h.update(b"\x00")
    for name in ("uid", "manner", "persona"):
        h.update((seen.get(name) or ("guest" if name == "uid" else "")).encode("utf-8", "replace"))
        h.update(b"\x00")
    if seen.get("locale"):   # the household-locale line joins the system prompt too; absent = the key exactly as before
        h.update(b"locale\x00" + seen["locale"].encode("utf-8", "replace"))
    if seen.get("register"):   # hashed only when present, so a build with the flag off keeps today's keys
        h.update(b"register\x00" + seen["register"].encode("utf-8", "replace") + b"\x00")
    if seen.get("nowcard"):   # only when sent: a turn without a card keeps the key it always had
        h.update(b"nowcard\x00" + seen["nowcard"].encode("utf-8", "replace"))
    return h.hexdigest()[:10]


def _log_prefix_key(kind: str, session_id: str, message: str, requested_card_version: str = "") -> str:
    """One ``FLUE_PREFIX_KEY`` line per turn, so a ``PANEL_KV_MISS`` explains itself: compare the ``key`` of the
    last ``FLUE_KV_WARM`` line with the turn's. ``slot=auto``: the brain runs ``--parallel 1`` and no request pins
    ``id_slot``, so every request lands in the one slot (a slot mismatch cannot be the cause). Never raises."""
    key = "-"
    try:
        key = prefix_key(message, requested_card_version)
        logger.info("FLUE_PREFIX_KEY kind=%s session=%s key=%s requested_card=%s slot=auto",
                    kind, session_id, key, requested_card_version or "-")
    except Exception:  # noqa: BLE001 - instrumentation must never break a turn
        pass
    return key


# KNOWN LIMIT: "the card was rendered" is inferred (no remembered turn / system size missing or different / zoe-data's
# requested card version moved), because the sidecar response does not expose the card version it rendered. A stale card of
# exactly the same size, with an unchanged zoe-data version, is indistinguishable; the cost is one cache miss, as before.
# What each member's LAST real turn actually sent ahead of their words: the manner and persona envelope lines
# (the manner block is chosen by the language of the utterance, so only a real turn knows it) and the sidecar's
# system-prompt token estimate for that turn. The wake warm replays exactly these lines. Bounded.
_LAST_TURN: "dict[str, dict]" = {}
_SESSION_UID: "dict[str, str]" = {}
_LAST_TURN_MAX = 64


def _leading_envelope_lines(message: str) -> "dict[str, str]":
    """The raw manner / persona envelope lines at the head of an outbound message ('' when absent)."""
    out = {"manner": "", "persona": ""}
    rest = message or ""
    for _ in range(12):
        m = re.match(r"^ zoe-([a-z][a-z-]*):[^\n]*\n", rest)
        if not m:
            break
        if m.group(1) in out:
            out[m.group(1)] = m.group(0)
        rest = rest[len(m.group(0)):]
    return out


# The user-model card version zoe-data last REQUESTED for a member, as looked up by the wake warm (the only caller of
# ``_card_version``). The real turn reads this dict and NEVER awaits a card lookup: that is a DB read (and possibly a card
# rebuild) on the critical path of every reply, for a diagnostic. It is zoe-data's version, not the sidecar's rendered one
# (the sidecar response does not expose it), so every log field carrying it is named ``requested_card``.
_CARD_SEEN: "dict[str, str]" = {}


async def _card_version(uid: str) -> str:
    """Version (content hash) of the user-model card zoe-data serves for ``uid``; '' = none. Never raises.
    WARM-ONLY: awaits storage. Records the answer in ``_CARD_SEEN``."""
    v = ""
    try:
        import user_portrait

        v = str((await user_portrait.load_user_model_block(uid)).get("version") or "")
    except Exception:  # noqa: BLE001
        v = ""
    _remember(_CARD_SEEN, uid, v, _LAST_TURN_MAX)
    return v


def _remember(d: dict, k: str, v: Any, cap: int) -> None:
    d.pop(k, None)
    d[k] = v
    while len(d) > cap:
        d.pop(next(iter(d)))


def forget_member(uid: str) -> None:
    """A forget or member delete: drop the member's last-turn memo and card version, so a late terminal has no entry to write a memo from."""
    u = (uid or "").strip()
    _LAST_TURN.pop(u, None)
    _CARD_SEEN.pop(u, None)



def _note_turn_envelope(uid: str, session_id: str, outbound_message: str, start_epoch: "Optional[int]" = None,
                        memo_gen: "Optional[int]" = None) -> None:
    """After a real turn's envelope is built: remember its manner/persona lines for the wake warm, and log the key."""
    try:
        u = (uid or "").strip()
        card = _CARD_SEEN.get(u, "")   # in memory only: the turn path awaits no card lookup
        _log_prefix_key("turn", session_id, outbound_message, card)
        if not u or u.lower() in ("guest", "voice-guest"):
            return
        lines = _leading_envelope_lines(outbound_message)
        prev = _LAST_TURN.get(u) or {}
        # "session" ties the later system-size write to THIS turn: a late terminal from an older, overlapping session of the
        # same member must not overwrite the size of the newer turn the warm compares against.
        # ``memo_gen``: the member's warm-memo erase generation when THIS turn began (the turn captured it at its start, flag on only;
        # None = flag off, and then no memo is written for this turn)
        _remember(_LAST_TURN, u, {**lines, "system": 0, "card": card, "session": session_id, "memo_gen": memo_gen,
                                  "start_epoch": start_epoch}, _LAST_TURN_MAX)
        _remember(_SESSION_UID, session_id, u, 256)
    except Exception:  # noqa: BLE001 - instrumentation must never break a turn
        pass


async def _kv_warm_outbound(member: str) -> "tuple[str, str]":
    """(wire message, prefix key) for the warm turn.

    No ``member`` -> the explicit guest envelope, exactly as before. A ``member`` (the panel's likely speaker) ->
    the SAME envelope lines that member's last real turn carried (identity -> the user-model card; the manner line,
    which is language-dependent, and the persona line), because the sidecar appends those to the system prompt AHEAD
    of the tool block: a guest warm leaves ~500 tokens (tool block + message) after the point where the member's
    prompt diverges, more than llama-server's 512-position SWA window can resume from, so the member's first turn
    re-prefilled all of it (``first_cache_n=0``, 2026-10-27). With no remembered turn the blocks are computed for the
    warm instruction (English). The replay marker makes the warm's tool calls report-but-not-commit, so a warm run as
    a member that is not actually present can write nothing."""
    uid = (member or "").strip().replace("\n", "").replace("\r", "")
    if not uid or uid.lower() in ("guest", "voice-guest"):
        msg = _kv_warm_message()
        return msg, prefix_key(msg)
    memo = _LAST_TURN.get(uid)
    if memo:
        manner_line, persona_line = memo.get("manner", ""), memo.get("persona", "")
    else:
        manner_line = _wrap_message_with_manner("", await _manner_context_block(uid, _KV_WARM_MESSAGE))
        persona_line = _wrap_message_with_persona("", await _persona_context_block(uid))
    # The register is NEVER replayed from the memo: it is the one block a member edits or forgets between turns, so the warm renders
    # the CURRENT line (a forgotten entry must not reach even a throw-away warm, and flag off must leave no line).
    register_line = _wrap_message_with_register("", await _register_context_block(uid))
    msg = _wrap_message_with_identity(_wrap_message_with_locale(_KV_WARM_MESSAGE, _household_locale_line()), uid)
    msg = _wrap_message_with_now_card(msg, await _now_card_warm_block(uid))   # fresh, not memoised: it changes nightly
    msg = persona_line + manner_line + register_line + msg
    msg = _wrap_message_with_replay(msg, True)
    return msg, prefix_key(msg, await _card_version(uid))


def _persisted_memo(uid: str, warm_msg: str) -> dict:
    """``ZOE_PREFIX_PREWARM_MEMBERS``: the member's last real turn as remembered across a zoe-data restart (``warm_memo``), but only
    when the warm is about to send the SAME manner + persona lines that turn carried (compared by digest). {} otherwise / flag off."""
    try:
        import warm_memo

        ent = warm_memo.get(uid)
        if not ent:
            return {}
        lines = _leading_envelope_lines(warm_msg)
        if ent.get("lines") != warm_memo.lines_digest(lines["manner"], lines["persona"]):
            return {}
        return {"system": ent["system"], "card": ent.get("card", "")}
    except Exception:  # noqa: BLE001
        return {}


async def _now_card_warm_block(uid: str) -> str:
    """The card the member's next real turn would send (ZOE_MEMORY_NOW_CARD=on only), so the warm prefills the same prompt."""
    try:
        if _wire_version() < _WIRE_2:
            return ""
        import now_card

        return await now_card.warm_block(uid)
    except Exception:  # noqa: BLE001
        return ""


def _kv_warm_session_id() -> str:
    """The warm session for THIS warm: reused for `_KV_WARM_SESSION_TURNS` warms, then a fresh one."""
    import uuid

    st = _kv_warm_session
    if not st["id"] or st["uses"] >= _KV_WARM_SESSION_TURNS:
        st["seq"] += 1
        st["id"] = f"kvwarm-{uuid.uuid4().hex[:6]}-{st['seq']}"
        st["uses"] = 0
    st["uses"] += 1
    return st["id"]


def _kv_warm_rotate() -> None:
    _kv_warm_session["uses"] = _KV_WARM_SESSION_TURNS   # next warm mints a new session


async def _kv_warm_turn(session_id: str, state: dict, message: str = "") -> tuple[str, int, int]:
    """Run the throwaway warm turn; returns (outcome, first_prompt_n, first_cache_n) (-1 = not reported).

    ``state["submission"]`` is set as soon as the sidecar admits the turn, so a caller that cancels this
    coroutine can still ask the sidecar to abort exactly that submission.
    """
    import httpx

    headers = dict(_headers())
    headers["Accept"] = _NDJSON_CONTENT_TYPE
    # Opt in to the sidecar's abort guard whatever ZOE_FLUE_ABORT_ON_CANCEL says: it makes the sidecar abort the turn
    # if this reader goes away, and echoes the submission id the explicit abort below names.
    headers[_ABORT_OPT_IN_HEADER] = "1"
    async with httpx.AsyncClient(timeout=_KV_WARM_MAX_S) as client:
        async with client.stream(
            "POST", _endpoint(session_id, stream=True),
            content=_request_payload(message or _kv_warm_message()), headers=headers,
        ) as resp:
            if resp.status_code >= 300:
                return f"http_{resp.status_code}", -1, -1
            state["submission"] = resp.headers.get(_SUBMISSION_HEADER) or ""
            if _NDJSON_CONTENT_TYPE not in (resp.headers.get("content-type") or ""):
                return "not_ndjson", -1, -1
            async for line in resp.aiter_lines():
                line = (line or "").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("done"):
                    state["settled"] = True
                    try:
                        state["system"] = int((chunk.get("context_budget") or {}).get("system") or 0)
                    except (TypeError, ValueError, AttributeError):
                        state["system"] = 0
                    rounds = chunk.get("prompt_cache")
                    first = rounds[0] if isinstance(rounds, list) and rounds and isinstance(rounds[0], dict) else {}
                    try:
                        return "warmed", int(first.get("prompt_n")), int(first.get("cache_n"))
                    except (TypeError, ValueError):
                        return "warmed", -1, -1
                if "error" in chunk:
                    state["settled"] = True
                    return "error_terminal", -1, -1
    return "no_terminal", -1, -1


async def warm_kv_prefix(member: str = "", *, yield_to_helpers: bool = False, max_s: float = 0.0) -> str:
    """Prime the brain's llama-server slot with the shared system+tools prefix (see the block above).

    Fire-and-forget for the wake handler. Returns an outcome label (``warmed`` / ``skipped:...`` / ``failed:...``)
    for logs and tests; NEVER raises, whatever the sidecar does. ``member`` (the panel's likely speaker, "" = none)
    makes the warm render that member's system prompt (see ``_kv_warm_outbound``); empty = explicit guest. It is
    a cache-shaping hint only: nothing is read back to the wake, written, or attributed to that member.
    ``yield_to_helpers`` (the idle-time keeper only; the wake leaves it False) also declines when a background helper is
    queued or running (``skipped:busy``), at entry and again just before the slot is taken.
    ``max_s`` (> 0) replaces the ``_KV_WARM_MAX_S`` wall-clock cap: the keeper's member roster (``ZOE_PREFIX_PREWARM_MEMBERS``)
    passes a longer one, because a roster warm restored from a truncated host-cache entry is a cold ~4.6k prefill (~7 s).
    """
    global _kv_warm_inflight
    cap_s = max_s if max_s and max_s > 0 else _KV_WARM_MAX_S
    try:   # ZOE_RECALL_EVERY_TURN: build the likely speaker's recall index now, not on their first turn (no-op when off)
        import recall_every_turn

        recall_every_turn.prewarm(member)
    except Exception:  # noqa: BLE001
        pass
    if not kv_warm_enabled():
        return "skipped:off"
    # ZOE_PREFIX_PREWARM_MEMBERS, read ONCE per warm. Off: no import, no tombstone check, no persisted memo, no turn tracking (as main).
    members_on = brain_slot_guard.roster_on()
    try:   # the ONE choke point every warm goes through (wake, keeper, roster, final occupant): a forgotten member's card is never rendered
        # Flag on: no filesystem work on the loop; the tombstone file is read only by ``_ensure_tombs`` on a worker thread (below, and at startup).
        if member and members_on:
            import brain_prefix_keeper

            if not brain_prefix_keeper.tombs_ready():   # the saved tombstones are not read yet: fail closed, load them now, the next wake warms
                asyncio.ensure_future(asyncio.to_thread(brain_prefix_keeper._ensure_tombs))
                return "skipped:tombstones_loading"
            if brain_prefix_keeper._tombstoned(member):
                return "skipped:forgotten"
    except Exception:  # noqa: BLE001
        pass
    if _kv_warm_inflight:
        return "skipped:inflight"
    if brain_slot_guard.is_hot():
        return "skipped:hot"   # a turn is running or ended < ZOE_BRAIN_SLOT_QUIET_S ago: the prefix is resident
    if yield_to_helpers and brain_slot_guard.waiters() > 0:
        return "skipped:busy"
    session_id = "-"
    t0 = asyncio.get_running_loop().time()
    outcome, prompt_n, cache_n = "failed:unknown", -1, -1
    warm_key = "-"
    requested_card = "-"
    acquired = False
    slot_token = None
    state: dict = {"submission": "", "settled": False}
    uid = (member or "").strip()
    is_member = bool(uid) and uid.lower() not in ("guest", "voice-guest")

    async def _warm_all() -> "tuple[str, int, int]":
        # ALL preparation (the card lookup included) runs inside the warm's own wall-clock cap and BEFORE the slot
        # guard is taken, so a slow store neither outlives the cap nor holds off the post-turn helpers.
        nonlocal acquired, session_id, warm_key, requested_card, slot_token
        warm_msg, warm_key = await _kv_warm_outbound(member)
        requested_card = _CARD_SEEN.get(uid, "-") or "-"
        # The preparation above awaited storage: a real turn may have started meanwhile (the entry check is stale).
        # Re-check just before taking the guard, so a warm never queues behind / replaces a live conversation.
        if brain_slot_guard.is_hot():
            return "skipped:hot", -1, -1
        # The keeper's warm (yield_to_helpers) must not take the slot out from under a helper that queued or began while the
        # preparation above awaited storage: that helper runs first and the keeper tries again on its next poll.
        if yield_to_helpers and brain_slot_guard.waiters() > 0:
            return "skipped:busy", -1, -1
        if yield_to_helpers:
            # ... nor ahead of a PERSON: a wake heard or a turn begun while the preparation above was awaited is seen only by
            # the gate (ZOE_BRAIN_GATE; off -> never True), not by the slot guard. The keeper tries again on its next poll.
            import brain_gate

            if brain_gate.must_wait():
                return "skipped:busy", -1, -1
        # Preparation that swallowed its cancellation and returned late must not go on to take the guard and submit.
        if asyncio.get_running_loop().time() - t0 >= cap_s:
            return "failed:timeout", -1, -1
        if members_on and member:   # a forget may have landed while the preparation above awaited: re-check right before the slot is taken
            import brain_prefix_keeper

            if brain_prefix_keeper._tombstoned(member):
                return "skipped:forgotten", -1, -1
        brain_scheduler.note("prefix_keeper" if yield_to_helpers else "wake_prewarm")   # declared exceptions: one log line + count
        slot_token = brain_slot_guard.turn_started(keeper=yield_to_helpers, track=members_on)
        acquired = True
        _kv_warm_clock["acquired"] = time.monotonic()
        starts_after_mine = brain_slot_guard.starts()   # any later start is a REAL turn, even one already finished
        session_id = _kv_warm_session_id()
        res = await _kv_warm_turn(session_id, state, warm_msg)
        # The sidecar serves the member's user-model card from a cache that this very request may have just started
        # refreshing (cold or past its TTL), so the warm may have rendered a different system prompt than the next
        # turn will. Repeat ONCE (after a short beat for the refresh to land) unless the card is confirmed rendered:
        # no remembered turn to compare with, a system size missing or different, or a card version that moved.
        if res[0] == "warmed" and is_member:
            memo = _LAST_TURN.get(uid) or (_persisted_memo(uid, warm_msg) if members_on else {})
            want, got = int(memo.get("system") or 0), int(state.get("system") or 0)
            moved = bool(memo) and (_CARD_SEEN.get(uid, "") != memo.get("card", ""))
            unverified = (not memo) or (not want) or (not got) or want != got
            if unverified or moved:
                state.update(settled=False, submission="")
                await asyncio.sleep(0.25)
                # Nothing is prepared (and no storage is awaited) while the guard is held: the repeat re-sends the
                # SAME envelope lines (the card version only enters the key), and is skipped if a real turn began.
                if brain_slot_guard.starts() != starts_after_mine or brain_slot_guard.active_turns() > 1:
                    logger.info("FLUE_KV_WARM_REPEAT session=%s skipped=real_turn_started", session_id)
                    return res
                requested_card = _CARD_SEEN.get(uid, "-") or "-"
                warm_key = prefix_key(warm_msg, _CARD_SEEN.get(uid, ""))
                res = await _kv_warm_turn(session_id, state, warm_msg)
                logger.info("FLUE_KV_WARM_REPEAT session=%s system_want=%d system_got=%d memo=%d",
                            session_id, want, got, int(bool(memo)))
        return res

    try:
        _kv_warm_inflight = True
        _kv_warm_clock.update(started=time.monotonic(), acquired=0.0, ended=0.0, keeper=bool(yield_to_helpers))
        outcome, prompt_n, cache_n = await asyncio.wait_for(_warm_all(), timeout=cap_s)
    except asyncio.TimeoutError:
        outcome = "failed:timeout"
    except asyncio.CancelledError:
        outcome = "failed:cancelled"
        raise
    except Exception as exc:  # noqa: BLE001 - a warm-up must never break the wake path
        outcome = f"failed:{type(exc).__name__}"
    finally:
        if outcome != "warmed":
            _kv_warm_rotate()
        abort = "-"
        if state["submission"] and not state["settled"]:
            # The turn was admitted and never reached a terminal: stop it, or it keeps decoding in the one llama slot
            # ahead of the command this warm exists to speed up. Bounded and never raising.
            try:
                abort = await asyncio.wait_for(
                    _post_guarded_abort(session_id, state["submission"], "warm_timeout"),
                    timeout=_ABORT_TIMEOUT_S + 0.5)
            except BaseException as err:  # noqa: BLE001 - incl. a second cancel: we are already unwinding
                abort = f"error:{type(err).__name__}"
        _kv_warm_inflight = False
        _kv_warm_clock["ended"] = time.monotonic()
        if acquired:
            brain_slot_guard.turn_finished(keeper=yield_to_helpers, token=slot_token)
        # A dedicated line, NOT FLUE_PROMPT_CACHE: the warm is cold by design, and mixing its rows into that log would
        # corrupt the live miss-rate (share of turns with first_cache_n=0) the prefix-cache doc tells operators to read.
        logger.info(
            "FLUE_KV_WARM session=%s outcome=%s first_prompt_n=%d first_cache_n=%d ms=%d abort=%s key=%s requested_card=%s",
            session_id, outcome, prompt_n, cache_n, round((asyncio.get_running_loop().time() - t0) * 1000), abort, warm_key,
            requested_card,
        )
    return outcome


def kv_warm_state() -> dict:
    """Read-only snapshot of the wake / keeper warm for the VOICE TIMING ``slot=`` field: ``inflight``, ``keeper``, and
    the monotonic ``started`` / ``acquired`` (slot taken; 0 = still preparing) / ``ended`` stamps (0 = not yet)."""
    return {"inflight": bool(_kv_warm_inflight), **_kv_warm_clock}


def _owed_questions(user_id: str) -> list:
    """The questions the reply of THIS turn is meant to voice: the pending contact offer the seam injected
    (``contacts_conversation.record_asked``, S16). Never raises."""
    try:
        import contacts_conversation as _cc

        asked = _cc.get_asked((user_id or "").strip())
        return [asked["question"]] if asked and asked.get("question") else []
    except Exception:  # noqa: BLE001
        return []


def _resolve_clarification(message: str, user_id: str, session_id: str) -> str:
    """``ask_when_ambiguous.resolve_followup`` that can never fail the turn: the original request with the
    chosen full name when ``message`` answers Zoe's one clarifying question, else ``message`` unchanged."""
    try:
        import ask_when_ambiguous

        if ask_when_ambiguous.mode() == "off" or not ask_when_ambiguous.has_pending((user_id or "").strip(), session_id):
            return message
        rewritten = ask_when_ambiguous.resolve_followup(message, (user_id or "").strip(), session_id)
        if rewritten:
            logger.info("ASK_WHEN_AMBIGUOUS followup=resolved")
            return rewritten
    except Exception as exc:  # noqa: BLE001 - a clarification is optional; the turn is not
        logger.debug("ask_when_ambiguous followup failed (non-fatal): %s", type(exc).__name__)
    return message


async def run_flue_brain_streaming(
    message: str,
    session_id: str,
    user_id: str = "",
    **kwargs: Any,
) -> AsyncIterator[str]:
    """Streaming brain turn through the Flue sidecar — see
    ``_run_flue_brain_streaming_turn`` for the contract.

    This wrapper adds ZOE_SEAM_CONTINUITY_DEBUG's reply log (the first 200
    reply chars, harness-minted ids only — ``_continuity_debug_uid``) and the
    first-turn day brief (``brief_first_turn``, ZOE_BRIEF_ON_FIRST_TURN, default
    OFF): the dated ``[Today …]`` block rides after the user's words like the
    continuity block, and today's shared claim is taken once any real reply text
    was emitted — also when the stream then dies or the consumer walks away. A
    turn that emitted no text (only the fallback) never burns the day's brief.
    The proactivity selector's ``[RAISE …]`` (ZOE_PROACTIVE_SELECTOR, default OFF)
    follows the same prepare/settle contract; the brief wins a turn they share."""
    import brief_first_turn
    import restraint
    from proactive import selector as proactive_selector

    # FLUE_PREPOST (measurement only): a fresh timer per turn, adopted by the inner turn, which logs it at the POST.
    _pp = _PrepostTimer()
    _PREPOST.set(_pp)

    # The owner's short answer to the one clarifying question Zoe asked ("Which Marisol?" -> "the sister"):
    # the brain gets the original request with the full name in it (ask_when_ambiguous, ZOE_ASK_WHEN_AMBIGUOUS).
    # In-memory dict lookup, no I/O; the pending question is consumed by the next turn whatever it says.
    _spoken = message   # the member's own words, for the mute check (the clarification rewrite below is Zoe's)
    # The distress hand-off (ZOE_DISTRESS_HANDOFF, default enforce) is the FIRST thing a brain turn does: the fixed pointer to a human, and the brain, recall, brief, raise
    # and persona never see the turn.
    import distress_handoff

    _dh = await _pp.timed("distress", distress_handoff.handle(_spoken, user_id, dry=bool(kwargs.get("replay_isolation"))))
    if _dh:
        _record_outcome(kwargs.get("outcome_sink"), FLUE_OUTCOME_SEAM_REPLY, "distress_handoff")
        _pp.claimed = True   # never reached the POST: no line, and no later turn adopts this timer
        yield _dh
        return
    # The medical safety floor (ZOE_MEDICAL_SAFETY, default enforce) is second: a poisoning, an emergency-number question (even mid-thread), a red-flag symptom or a blood
    # sugar reading gets ONE fixed reply with the household's numbers, whatever memory or the open thread says (docs/knowledge/medical-safety.md).
    import medical_safety

    _ms = await _pp.timed("medical", medical_safety.handle(_spoken, user_id, dry=bool(kwargs.get("replay_isolation")),
                                                         voice=bool(kwargs.get("voice_mode"))))
    if _ms:
        _record_outcome(kwargs.get("outcome_sink"), FLUE_OUTCOME_SEAM_REPLY, "medical_safety")
        _pp.claimed = True   # never reached the POST: no line, and no later turn adopts this timer
        yield _ms
        return
    message = _resolve_clarification(message, user_id, session_id)
    # A spoken mute ("don't mention that again", "leave it"; ZOE_RESTRAINT): recorded here, before the
    # brain, so the very next brief / raise / packet honours it. In enforce the acknowledgement is
    # spoken by code (the verify-on-challenge pattern: no model call, instant, never improvised);
    # in shadow it is recorded and the brain replies as usual.
    ack = "" if kwargs.get("replay_isolation") else await _pp.timed("restraint", restraint.handle_turn(_spoken, user_id, session_id))
    if ack:
        _record_outcome(kwargs.get("outcome_sink"), FLUE_OUTCOME_SEAM_REPLY, "restraint_mute")
        _pp.claimed = True   # never reached the POST: no line, and no later turn adopts this timer
        yield ack
        return
    # An emotional turn (emotional_turn_guard, ZOE_EMOTIONAL_TURN_GUARD=off|shadow|on, default off) carries nothing unrelated: no
    # day brief (its weather / calendar would ride on the feeling; not prepared = not burned, the next turn gets it) and no
    # contact-offer directive (the inner turn reads ``_emotional_hold``). The [RAISE] is kept: it is the person's own thread.
    import emotional_turn_guard

    emotional_hold = emotional_turn_guard.holds_extras(_spoken, user_id)
    brief = None if emotional_hold else await _pp.timed("brief", brief_first_turn.prepare(message, user_id, session_id))
    raised = await _pp.timed("raise", proactive_selector.prepare(
        message, user_id, session_id, brief_active=brief is not None))
    # Roles are stated, never guessed (S22, ZOE_ROLE_GUESS_GUARD): the recall block fills this
    # sink when the named-person floor fired for a person no row relates to the user; every
    # other turn passes through untouched.
    role_guard: dict[str, Any] = {}
    # Set by the inner turn when it answered in code without ever reaching the sidecar (verify-on-challenge): that exchange is NOT in the
    # sidecar's history, so it must not be marked brain-owned (flue_fastpath_context).
    code_reply: dict[str, bool] = {}
    # ZOE_PREFIX_PREWARM_MEMBERS, read ONCE for the whole turn (the inner turn and the slot guard both take it from here).
    members_on = brain_slot_guard.roster_on()
    turn = _run_flue_brain_streaming_turn(
        message, session_id, user_id, day_brief_block=brief.block if brief else "",
        raise_block=raised.block if raised else "", _role_guard=role_guard, _code_reply=code_reply,
        _emotional_hold=emotional_hold, _members_on=members_on, **kwargs,
    )
    import first_text_trace as _ftt   # FIRST_TEXT: when the first speakable text left each wrapper (a voice turn's trace; else a no-op)

    turn = _ftt.tap(turn, "brain")
    import role_guess_guard

    turn = _ftt.tap(role_guess_guard.filter_stream(turn, role_guard, user_text=message), "role_guess")
    if _strip_narration_enabled():
        # ZOE_STRIP_NARRATION (default OFF): drop a leading "I'll check what I've
        # got on file…" sentence when the real answer follows. Sentinels pass
        # straight through; closing this wrapper closes the inner turn.
        import narration_filter

        # An announcement that ENDS a turn with no tool call is an unkept promise and is replaced - only where the lane
        # streams tool sentinels (Seam-A streaming); elsewhere their absence proves nothing.
        turn = _ftt.tap(narration_filter.filter_stream(turn, tools_visible=_stream_enabled()), "narration")
    # A reply that opens "It sounds like ..." / "That sounds like ..." (the 4B's one empathy move) loses that sentence when something of
    # substance follows it (mirror_guard, ZOE_MIRROR_GUARD=off|shadow|on, default shadow = byte-identical + a label-only log line).
    # off: nothing wraps the stream. After the narration strip (so it sees the real first sentence), before clean_goodbye.
    import mirror_guard

    if mirror_guard.mode() != "off":
        turn = _ftt.tap(mirror_guard.filter_stream(turn, _spoken), "mirror")
    # On an emotional turn, a later sentence carrying info the member did not ask for (weather, a contact offer, a "by the way"
    # aside) is dropped (emotional_turn_guard, default off). off: nothing wraps the stream; a non-emotional turn is never held.
    if emotional_turn_guard.mode() != "off":
        turn = _ftt.tap(emotional_turn_guard.filter_stream(turn, _spoken, user_id), "emotional")
    # Plumbing words never reach the person ("I'd activate the home ability..."), and a generic closing question is dropped when the last
    # reply already ended on one (reply_polish, ZOE_REPLY_POLISH=off|shadow|on, default on). off: nothing wraps the stream.
    import reply_polish

    turn = _ftt.tap(reply_polish.filter_stream(turn, _spoken, user_id, session_id), "polish")   # off: passes through untouched, still notes the reply for the write gate
    # A clean goodbye, a plain "are you there?", a silence never remarked on (clean_goodbye, ZOE_CLEAN_GOODBYE):
    # holds the reply ONLY on such a turn (a few anchored regexes on the user's words); every other turn streams
    # byte-identical. Outermost, so it cleans the text the owner would actually hear.
    import clean_goodbye

    turn = _ftt.tap(clean_goodbye.filter_stream(turn, message, passthrough=(_FALLBACK_TEXT,),
                                                owed=lambda: _owed_questions(user_id)), "goodbye")
    # The morning transcript check (ZOE_TRANSCRIPT_CHECK=on, default off = not even wrapped): once a day, on the owner's first VERIFIED
    # voice turn after 06:00, ONE line follows a reply that has finished with real text. Never on an emotional turn or one that ends in a question.
    import transcript_check

    if transcript_check.live() and not emotional_hold and not kwargs.get("replay_isolation"):
        turn = transcript_check.append_stream(turn, _spoken, user_id, session_id, skip=(_FALLBACK_TEXT,))
    # Household notifications (ZOE_NOTIFICATIONS; off = not even wrapped): at most one "you also have N notifications" line, outside the
    # transcript check's wrap so its ask wins; never on an emotional turn or a replay.
    import notification_tail

    if notification_tail.store.enabled() and not emotional_hold and not kwargs.get("replay_isolation"):
        turn = notification_tail.append_stream(turn, _spoken, user_id, session_id, skip=(_FALLBACK_TEXT,))
    debug = await _pp.timed("debug", _continuity_debug_uid((user_id or "").strip()))
    reply: list[str] = []
    emitted = False  # real reply text went out (never a sentinel or the fallback)
    # The brain's ONE llama slot now holds this conversation: post-turn 4B callers wait for it to go quiet instead of
    # evicting it (brain_slot_guard; ZOE_BRAIN_SLOT_GUARD). Nothing awaits between this call and the try.
    slot_token = brain_slot_guard.turn_started(track=members_on)
    try:
        async for delta in turn:
            if not delta.startswith(("__TOOL__:", "__THINKING__:")):
                if debug:
                    reply.append(delta)
                if delta.strip() and delta != _FALLBACK_TEXT:
                    emitted = True
            yield delta
    finally:
        # Close the inner turn deterministically when the consumer stops early
        # (barge-in / cancellation) — exactly as if it had been iterated directly.
        try:
            await turn.aclose()
        finally:
            try:
                await _pp.settle_tasks()   # ZOE_FLUE_PREPOST_CONCURRENT: a turn closed before its POST leaves no task behind
            finally:
                brain_slot_guard.turn_finished(token=slot_token)
        # Settled HERE, not after the loop: a consumer that disconnects or barges
        # in after the first text exits through this finally (GeneratorExit or a
        # CancelledError), and the brief it heard must still take the claim.
        if emitted and not code_reply:   # the sidecar has this turn in its history; a failed / refused one stays a fast-path row to resend
            try:
                import flue_fastpath_context

                flue_fastpath_context.note_brain_turn(session_id, _spoken)
            except Exception:  # noqa: BLE001
                pass
        if brief is not None:
            await brief_first_turn.settle(brief, produced=emitted)
        if raised is not None:
            await proactive_selector.settle(raised, produced=emitted)
        if debug:
            logger.info(
                "SEAM_CONTINUITY_DEBUG user=%s session=%s reply=%r",
                (user_id or "").strip(), session_id, "".join(reply)[:200],
            )


def _volatile_after_user_enabled() -> bool:
    """``ZOE_BRAIN_VOLATILE_AFTER_USER`` (default OFF; speed audit 2026-11-14 B3). The user's words lead the message.
    Right after them: the risk cue and every-turn blocks (the turn's safety / own-fact context). Then the run that today
    rides BEFORE the words, in its own order: identity -> bridge -> notes -> fast-path -> the claim-correction line ->
    the recall packet (whole, any marker inside it included) -> offer / list share -> hop preamble. Then continuity /
    hop / brief / raise / date / verify as before. (Distress, medical and restraint answer in code before any of this.) Why: the sidecar elides every
    block from all but the newest user message (ZOE_BRAIN_ELIDE_STALE_BLOCKS), so the stored copy of the previous turn
    changes at the block's position; with the block first that re-prefills the words, the reply and the new turn, with
    the block after the words the previous turn's cached bytes still match through the words. Off = exactly the bytes
    of before (pinned by tests/test_brain_cache_stability.py over a synthetic corpus). Never raises."""
    try:
        from typed_env import flag

        return bool(flag("ZOE_BRAIN_VOLATILE_AFTER_USER"))
    except Exception:  # noqa: BLE001
        return False


async def _run_flue_brain_streaming_turn(
    message: str,
    session_id: str,
    user_id: str = "",
    *,
    raise_transport_errors: bool = False,
    outcome_sink: dict[str, str] | None = None,
    **kwargs: Any,
) -> AsyncIterator[str]:
    """Streaming brain turn through the Flue sidecar.

    ``raise_transport_errors`` (opt-in, default False) makes a pre-admission
    transport failure raise ``FlueTransportError`` instead of yielding
    ``_FALLBACK_TEXT``, so ``brain_dispatch`` can re-dispatch the turn on the
    core lane. It NEVER fires once text has been yielded or the turn was
    admitted (2xx) — see the mid-stream comments below. It holds identically on
    both wires: every wire-2 route reaches its own pre-admission check.

    ``outcome_sink`` (opt-in, default None) is a dict this turn writes its
    terminal verdict into (``outcome`` / ``reason``) for the caller's operator
    log. Labels only — nothing here changes what is yielded or retried.

    Drop-in for ``run_zoe_core_streaming``: yields text deltas (and, in future,
    ``__TOOL__`` / ``__THINKING__`` sentinels if the sidecar exposes them). The
    ``?wait=result`` endpoint returns the whole reply at once, so we yield it as
    one delta. Errors/timeouts are caught and yielded as a short error string —
    never raised — so a backend hiccup can't crash a turn.

    The acting ``user_id`` is forwarded to the sidecar so it can bind per-request
    identity (whose memory/tools to touch) instead of falling back to a single
    process-wide ``ZOE_BRAIN_USER_ID``. Extra kwargs (history, db_memory_context,
    portrait, voice_mode, callbacks, etc.) are accepted for
    run_zoe_core_streaming signature compatibility; the sidecar owns its own
    persona/memory/tools, so they're intentionally ignored here.
    """
    # The turn's START, before any await: the forget epoch and the member's warm-memo erase generation as they are NOW. The turn's envelope is
    # noted much later; a forget or delete in between must still read as "this turn began before it" (a pre-forget turn never lifts a tombstone
    # and a late terminal never writes a deleted member's memo back).
    # ZOE_PREFIX_PREWARM_MEMBERS off: nothing but the flag (passed by ``run_flue_brain_streaming``; read here for a direct caller).
    _members_on = kwargs.pop("_members_on", None)
    _turn_start_epoch = _turn_memo_gen = None
    if brain_slot_guard.roster_on() if _members_on is None else _members_on:
        _turn_start_epoch = brain_slot_guard.forget_epoch()
        try:
            import warm_memo as _wm

            _turn_memo_gen = _wm.generation((user_id or "").strip()) if _wm.enabled() and (user_id or "").strip() else None
        except Exception:  # noqa: BLE001
            _turn_memo_gen = None
    # Forward the caller's identity when known so the sidecar isn't pinned to one
    # env-configured user. The id is carried as an ENVELOPE PREFIX on the message,
    # not a separate body field: the sidecar's Flue payload schema accepts only
    # {message, images} and silently drops any other field, so a top-level
    # ``user_id`` never reaches the agent fiber. The sidecar reads this prefix and
    # strips it before the model sees the text (see labs/flue-zoe-brain-2x
    # src/request-identity.ts wrapMessageWithIdentity / forwardedIdentityFromMessages).
    # Keep the format byte-for-byte in sync with that module. Omit empty/guest ids
    # so the sidecar's own fail-closed identity handling applies.
    uid = (user_id or "").strip()
    _pp = _prepost_timer_for_turn()   # FLUE_PREPOST: the wrapper's timer when it started this turn, else a fresh one
    # Similar-recall turn embed (ZOE_RECALL_SIMILAR, default OFF): start it NOW, beside the note_turn / verify / block work below, so
    # ``recall_every_turn.block_for`` further down finds it finished. A no-op (one flag read) unless both recall flags are on;
    # never raises, never waits. The distress / medical gates in the wrapper above have already run: they never reach here.
    import recall_every_turn

    recall_every_turn.begin(uid, message, voice=bool(kwargs.get("voice_mode")))
    # ZOE_RECALL_EVIDENCE (default OFF): note this turn's shape so a
    # recall_memory TOOL call made during it quotes the user's words when asked
    # "what did I say / are you sure" (the tool only sends the model's query).
    from recall_evidence import note_turn

    note_turn(uid, message)
    # Quote-backed retirement (ZOE_QUOTE_RETIRE, default shadow): note THIS turn so the brain's `memory_retire` tool - which
    # sends only a number - is about the owner's own sentence, put here by trusted code. A spoken turn is marked: its
    # change of state is judged off the turn by the digest, never by the brain. Never raises; a dict write.
    import memory_retire

    memory_retire.note_turn(uid, message, voice=bool(kwargs.get("voice_mode")))
    # A write needs an ask (ZOE_WRITE_INTENT_GATE, default on): the turn's words, so `/api/system/intent-dispatch` can refuse a calendar
    # write the person never asked for ("help me think through the logistics") and a hardware item on the shopping list.
    import write_intent_gate

    write_intent_gate.note_turn(uid, message)

    # the owner asked for their own words ("what exactly did I say about ..."): the recall_memory tool call made during this
    # turn carries only the model's query, so the turn's question is noted for /for-prompt's exact-words block (exact_words)
    from exact_words import note_turn as note_exact_turn

    note_exact_turn(uid, message)
    # ZOE_RESTRAINT: the owner's words + the speaker gate's verdict for this turn, so a recall_memory TOOL
    # call (which carries only the model's query) is filtered against what the owner actually asked.
    import restraint

    restraint.note_turn(uid, message)
    # The relevance gate's turn counter + the owner's own words (ZOE_RECALL_GATE; a no-op when off, never raises): sticky / cooldown /
    # delay count turns of THIS session, and a recall_memory tool call later in the turn is judged against what the owner said.
    import recall_gate

    recall_gate.note_turn(uid, session_id, message)
    # Back a claim up when challenged (ZOE_VERIFY_ON_CHALLENGE, default OFF; no
    # DB read, no search, no change to the bytes when off): "are you sure" after
    # a world-fact answer runs ONE bounded web search. A hit rides as a block
    # AFTER the user's words; a miss answers honestly right here — the brain is
    # never asked to re-assert an unchecked claim.
    verify_plan = await _pp.timed("verify", _verify_plan(message, uid, session_id, bool(kwargs.get("voice_mode"))))
    if verify_plan is not None and verify_plan.reply:
        _record_outcome(outcome_sink, FLUE_OUTCOME_SEAM_REPLY, f"verify_on_challenge:{verify_plan.status}")
        if isinstance(kwargs.get("_code_reply"), dict):
            kwargs["_code_reply"]["code"] = True    # answered here, the sidecar never saw this turn
        yield verify_plan.reply
        return
    verify_block = verify_plan.block if verify_plan is not None else ""
    # ZOE_FLUE_PREPOST_CONCURRENT (default OFF): the always-awaited blocks start now, beside the precedence chain below.
    _pre = _prefetch_for_turn(_pp, uid, session_id, message, kwargs)
    # Deterministic recall floor (default OFF): on a personal-, event- or evidence-shaped
    # question turn, prepend the for-prompt packet so recall no longer depends on the model
    # electing to call its recall_memory tool. Placed BEFORE the identity wrap
    # so the block rides AFTER the identity line on the wire (the sidecar's
    # single-line strip regex is anchored at message start).
    _ROLE_GUARD_SINK.set(kwargs.get("_role_guard"))
    recall_block = "" if verify_block else await _pp.timed("recall", _recall_context_block(message, uid))
    # Continuity (default ON): a first-person mood/state STATEMENT gets the
    # recent-first packet so yesterday's worry reaches today's reply. Never on
    # the same turn as a recall block — the recall floor owns question turns.
    # It rides AFTER the user's words (closest to the reply, where a 4B model
    # acts on it), still inside the latest user message — the sidecar prefix
    # and the #1725 prompt cache are untouched.
    continuity_block = ""
    continuity_turn = False
    if not recall_block and not verify_block:
        continuity_block = await _pp.timed("continuity", _continuity_context_block(message, uid))
        continuity_turn = is_continuity_turn(message, uid)
    # Personalisation hop (default ON): a generic-advice request carries the durable fact that changes the
    # answer. Exclusive with every other block that asks the 4B for one job (recall owns question turns,
    # continuity the check-in, verify the live check, raise / brief their one mention).
    hop_block = ""
    hop_placement = "block"
    if not (recall_block or verify_block or continuity_block or continuity_turn
            or kwargs.get("raise_block") or kwargs.get("day_brief_block")):
        import personalisation_hop

        hop_placement = personalisation_hop.placement()
        hop_block = await _pp.timed("hop", _hop_context_block(message, uid, hop_placement))
    # Offer nudge on ANY turn — skipped when the recall packet already carries
    # the offer directive (the fold tags them "[pending-contact]"), so a
    # recall-shaped turn never asks twice. DEFERRED on a continuity turn: the
    # check-in is that turn's one job, and with the offer present the reply
    # ended in "Would you like me to add Marisol as a contact?" on every sample
    # (Samantha bar S4 round 3). Decided by the TRIGGER, not by the block: an
    # emotional turn whose packet timed out or came back empty still defers.
    # The offer is not surfaced on this turn (the continuity composer omits the
    # fold too) and the per-turn ager skips continuity turns
    # (latent_intent_detector), so the next non-emotional turn offers it.
    offer_block = ""
    raise_block = str(kwargs.get("raise_block") or "")
    if continuity_turn or continuity_block:
        if _offer_inject_enabled():
            logger.info("SEAM_OFFER user=%s deferred=1 reason=continuity", uid)
    elif raise_block:  # one ask per turn, same evidence as continuity (S4 round 3)
        if _offer_inject_enabled():
            logger.info("SEAM_OFFER user=%s deferred=1 reason=raise", uid)
    elif kwargs.get("_emotional_hold"):  # emotional_turn_guard: a feeling's reply carries no contact offer (the ager skips it too)
        if _offer_inject_enabled():
            logger.info("SEAM_OFFER user=%s deferred=1 reason=emotional", uid)
    elif "[pending-contact]" not in recall_block and not verify_block:
        with _pp.span("offer"):
            offer_block = await _pending_offer_block(uid, message)
        if not offer_block and not kwargs.get("replay_isolation"):      # a replay must never consume a real member's heads-up
            # "<sharer> has shared a list with you" - said once, in the recipient's next turn no other block claimed (list_sharing.py;
            # ZOE_LIST_SHARE_HEADSUP). Same block delimiters as the contact offer, so the sidecar elides it from older turns.
            offer_block = await _pp.timed("list_share", _list_share_block(uid))
    # Risk cue (ZOE_RISK_CUES, default OFF): the problem in an adult's announced plan, named by code (risk_cues.py). Exclusive with every
    # other block that asks the 4B for one job - one block per turn - and "" (no work at all) with the flag off.
    risk_block = ""
    if not (recall_block or verify_block or continuity_block or continuity_turn or hop_block or offer_block
            or kwargs.get("raise_block") or kwargs.get("day_brief_block")):
        with _pp.span("risk"):
            risk_block = await _risk_cue_block(message, uid, session_id)
    # Household recall on every turn (ZOE_RECALL_EVERY_TURN, default OFF; recall_every_turn.py): a household member's turn that no
    # other block claimed carries the member's own durable facts the turn's words actually touch (a cheap lexical gate, a token
    # budget, private classes / mutes / forgotten rows excluded). After the user's words like the hop block, so the cached prefix
    # and the wake warm are untouched. Off => "" before any work; shadow => a background measurement, "" here.
    # The other blocks that fired are passed as ``claimed_by``: then nothing is injected, but the selection still runs in the
    # background so the RECALL_EVERY_TURN coverage line (memory existed / which block fired / injected) covers every household turn.
    import recall_every_turn

    _claimed = ",".join(k for k, b in (("recall", recall_block), ("verify", verify_block),
                                       ("continuity", continuity_block or continuity_turn), ("hop", hop_block),
                                       ("offer", offer_block), ("risk", risk_block), ("raise", raise_block),
                                       ("brief", kwargs.get("day_brief_block"))) if b)
    every_turn_block = await _pp.timed("every_turn", recall_every_turn.block_for(uid, message, claimed_by=_claimed,
                                                                                 voice=bool(kwargs.get("voice_mode"))))
    # Fast-path exchanges (reminder, "what do you know about me", ...) the brain never saw (flue_fastpath_context.py): without them a
    # follow-up like "thank you" / "no" reached the brain with nothing to follow. Context beside the other blocks, same session + member only.
    import flue_fastpath_context

    fastpath_block = await _pre.take("fastpath", lambda: flue_fastpath_context.block_for(uid, session_id, message))
    # Where we left off (ZOE_VOICE_SESSION_BRIDGE, default OFF; voice_session_bridge.py): a panel voice session that rolled after
    # the idle TTL starts with history=0 in the sidecar, so its first few brain turns carry the SAME confirmed speaker's last
    # exchanges from the session it replaced - in memory, forget-ledger checked (strict), token-capped. Ahead of the fast-path
    # block (it is older), inside the latest user message: the cached prefix is untouched. Off => "" before any work.
    import voice_session_bridge

    bridge_block = _pre.block(await _pre.take("bridge", lambda: voice_session_bridge.block_for(uid, session_id)))
    # Notes about earlier conversations with this member (ZOE_CONVERSATION_NOTES, default OFF; conversation_notes.py): the first
    # brain turns of a session carry the member's newest 1-2 notes as soft context ("last time you talked about X; it is open").
    # Same slot and delimiters as the bridge (the sidecar elides it from older turns); confirmed speaker only; shadow logs, serves "".
    import conversation_notes

    notes_block = _pre.block(await _pre.take("notes", lambda: conversation_notes.block_for(uid, session_id)))
    # Who this is + where the house is (ZOE_IDENTITY_BLOCK, default ON): one line from the
    # ACCOUNT, first in the block run (right behind the identity envelope line) so the
    # order is fixed: identity → bridge → fast-path → recall → offer → the user's words. "" when the flag is
    # off or the id is not a registered account → the bytes are exactly what they were.
    identity_block = await _pre.take("identity", lambda: _identity_context_block(uid))
    if not identity_block:
        # A NAMED GUEST (ZOE_NAMED_GUESTS, named_guests.py): who Zoe is talking with + their OWN past exchanges, in the same slot.
        # "" for a member and for any other unidentified voice (the bytes are unchanged).
        import named_guests

        identity_block = await _pre.take("named_guest", lambda: named_guests.brain_block(uid))
    # BM5 (ZOE_MEMORY_PROVENANCE_ANSWERS): label the stored-context blocks this turn carries that do not come through /for-prompt,
    # so "why did you say that?" does not call a reply that offered to add a contact memory-free. Labels only; the message is
    # not touched (the sidecar prefix and the prompt cache are unaffected).
    try:
        import memory_provenance as _mp_ctx

        _mp_ctx.note_context(uid, *[k for k, b in (("offer", offer_block), ("raise", raise_block),
                                                   ("brief", str(kwargs.get("day_brief_block") or ""))) if b])
    except Exception:  # noqa: BLE001
        pass
    # ZOE_PERSONALISATION_HOP_PLACEMENT=preamble: the hop block rides BEFORE the user's words, behind the other blocks
    # (ZOE_BRAIN_VOLATILE_AFTER_USER moves the whole run after the words - see _volatile_after_user_enabled)
    _blocks = "\n".join(b for b in (identity_block, bridge_block, notes_block, fastpath_block, recall_block, offer_block,
                                    hop_block if hop_placement == "preamble" else "") if b)
    # Sanitise BEFORE assembling: a user-typed " zoe-replay:" line must never reach
    # the start of the outbound message and forge the trusted marker. Only reachable
    # when there is no identity line ahead of it — both blocks return "" for a blank
    # uid — but strip unconditionally rather than depend on that coupling.
    safe_message = _strip_replay_envelope(message)
    # The write-claim guard REPLACED this session's last reply (claim_correction, ZOE_WRITE_CLAIM_CORRECTION, default OFF): the
    # sidecar's history still holds the claim the model made with no tool call, so this turn opens with one plain line saying it
    # did not happen. Not a delimited block, so the sidecar's stale-block elision keeps it next to the claim it corrects.
    correction = "" if kwargs.get("replay_isolation") else _claim_correction_line(session_id)
    volatile_after = _volatile_after_user_enabled()
    if volatile_after:
        # B3: the words lead, so an elided block diverges only after them. Straight after the words come the risk cue and
        # the member's own facts (the turn's safety / correctness context, unchanged in content), then the run that used to
        # ride ahead of the words, in its own order, with the claim correction moved WITH it (ahead of the recall packet:
        # it corrects the reply the history holds, and the packet is what the model answers from).
        brain_message = safe_message
        for b in (risk_block, every_turn_block):
            if b:
                brain_message = f"{brain_message}\n{b}"
        _run = "\n".join(b for b in (identity_block, bridge_block, notes_block, fastpath_block, correction, recall_block,
                                      offer_block, hop_block if hop_placement == "preamble" else "") if b)
        if _run:
            brain_message = f"{brain_message}\n{_run}"
    else:
        if correction:
            safe_message = f"{correction}\n{safe_message}"
        brain_message = f"{_blocks}\n{safe_message}" if _blocks else safe_message
    if continuity_block:
        brain_message = f"{brain_message}\n{continuity_block}"
    if hop_block and hop_placement != "preamble":   # block: the delimited block after the words; suffix: ONE line
        brain_message = f"{brain_message}\n{hop_block}"
    if risk_block and not volatile_after:   # after the user's words, like the hop block (the two are never both present)
        brain_message = f"{brain_message}\n{risk_block}"
    if every_turn_block and not volatile_after:   # after the user's words; never beside another memory block (gated above)
        brain_message = f"{brain_message}\n{every_turn_block}"
    # First-turn day brief (brief_first_turn, default OFF): same position as the
    # continuity block — after the user's words, inside the latest user message.
    day_block = str(kwargs.get("day_brief_block") or "")
    if day_block:
        brain_message = f"{brain_message}\n{day_block}"
    if raise_block:  # proactive.selector: never on the same turn as the day brief
        brain_message = f"{brain_message}\n{raise_block}"
    # A numeric date in the user's words ("his birthday is 7/8/1991") is DAY first in this
    # household; the 4B model reads it month-first and answers "July 8th". One line, only on
    # a turn that carries such a date, after the user's words (date_locale.py).
    date_hint = _day_first_hint(message)
    if date_hint:
        brain_message = f"{brain_message}\n{date_hint}"
    # Truth cue (ZOE_TRUTH_CUE, default OFF): beside any other block, never instead of one. "" = unchanged bytes.
    truth_block = _truth_cue_block(message)
    if truth_block:
        brain_message = f"{brain_message}\n{truth_block}"
    if verify_block:  # the live check rides last: closest to the reply
        brain_message = f"{brain_message}\n{verify_block}"
    else:
        # ZOE_TRIVIA_HEDGE (default OFF): a world-fact question with a date /
        # number / winner gets one line telling the brain to hedge an unchecked
        # answer and offer to look it up. Never beside a memory block.
        hedge_block = _trivia_hedge_block(message, bool(recall_block or continuity_block or every_turn_block))
        if hedge_block:
            brain_message = f"{brain_message}\n{hedge_block}"
    # Hearing note (ZOE_UNCLEAR_TURN_NOTE, default ON; unclear_turn.py): the panel's voice lane passed ``hearing_note=True`` for the
    # first words after a wake that nothing claimed and that may be misheard. One delimited line after the user's words; ""
    # (every other turn) = unchanged bytes, and the module is not called at all: the lane never passes the argument with the flag off.
    if kwargs.get("hearing_note") is True or kwargs.get("hearing_note") == "followup":
        hearing_block = unclear_turn.block(kwargs.get("hearing_note"))
        if hearing_block:
            brain_message = f"{brain_message}\n{hearing_block}"
    # The household conventions line rides as an envelope the sidecar moves into the system prompt - never inside the user's
    # message, where the brain read it as something the user said (QA round 3b; _LOCALE_ENVELOPE_PREFIX).
    outbound_message = _wrap_message_with_identity(_wrap_message_with_locale(brain_message, _household_locale_line()), uid)
    # Now card (ZOE_MEMORY_NOW_CARD, default OFF; now_card.py): the member's nightly card, between the manner line and the identity
    # line; the sidecar puts it in the SYSTEM prompt after the user-model card. "" (off, shadow, a guest, an unverified voice) = unchanged bytes.
    outbound_message = _wrap_message_with_now_card(
        outbound_message, await _pre.take("now_card", lambda: _now_card_context_block(uid, bool(kwargs.get("voice_mode")))))
    # Manner block (ZOE_MANNER_BLOCK, default OFF; adults only): rides between the persona line and the identity line. "" = unchanged bytes.
    # An explicit style request in THIS turn ("stop ending with questions", "be more casual") is stored first, so the line rendered next
    # already carries it and this very reply obeys it (register_requests; rides ZOE_MEMBER_REGISTER, adults only, a no-op while off).
    if not kwargs.get("replay_isolation"):
        import register_requests

        await _pp.timed("register_apply", register_requests.apply(uid, message))   # a WRITE: never prefetched
    outbound_message = _wrap_message_with_register(
        outbound_message, await _pre.take("register", lambda: _register_context_block(uid)))
    outbound_message = _wrap_message_with_manner(
        outbound_message, await _pre.take("manner", lambda: _manner_context_block(uid, message)))
    # Household persona + this member's mode (ZOE_PERSONA_LAYER, default OFF): rides between the
    # replay line and the identity line. "" (the default) = unchanged bytes.
    outbound_message = _wrap_message_with_persona(
        outbound_message, await _pre.take("persona", lambda: _persona_context_block(uid)))
    _note_turn_envelope(uid, session_id, outbound_message, _turn_start_epoch, _turn_memo_gen)
    _note_prefix_structure(session_id, outbound_message, uid)
    # Replay isolation rides OUTSIDE the identity wrap so its line is first on the
    # wire. Only the replay harness ever passes this; absent → unchanged bytes.
    outbound_message = _wrap_message_with_replay(
        outbound_message, bool(kwargs.get("replay_isolation"))
    )
    # B1.1: a speculative voice turn's id rides OUTERMOST so the sidecar can echo
    # it on this turn's tool writes. Nothing bound (every other turn) → unchanged.
    outbound_message = _wrap_message_with_speculative_turn(
        outbound_message, await _pp.timed("speculative", _speculative_turn_for_wire())
    )
    payload = _request_payload(outbound_message)
    _pp.log(session_id)
    await _pre.commit_drafts()   # ZOE_FLUE_PREPOST_CONCURRENT: the prefetched bridge / notes state moves only now, at the POST

    if _wire_version() >= _WIRE_2 and not _stream_enabled():
        # Wire 2 has no whole-result call: the non-streaming turn is a stream
        # read collapsed to a single delta. See _run_turn_aggregated_wire2.
        # Both opt-ins are forwarded: a wire-2 non-streaming turn must be able to
        # fail over on a dead sidecar exactly like the wire-1 wait=result turn
        # it replaces, and must report the same truthful outcome.
        async for delta in _run_turn_aggregated_wire2(
            session_id,
            payload,
            raise_transport_errors=raise_transport_errors,
            outcome_sink=outcome_sink,
        ):
            yield delta
        return

    if _stream_enabled():
        # Seam-A NDJSON stream (src/streaming.ts): each line is a JSON string
        # (one text delta or __TOOL__/__THINKING__ sentinel chunk), terminated
        # by {"done": true} or {"error": ...}. Yield deltas as they arrive so
        # sentence-TTS starts DURING generation. If the stream dies after text
        # was yielded, just end the turn — the sidecar already executed it
        # (writes included), so falling back to ?wait=result would RE-RUN the
        # turn (the #1137 duplicate-write class).
        yielded_any = False
        admitted = False  # a 2xx means the sidecar is EXECUTING the turn
        abort_on_cancel = _abort_on_cancel_enabled()  # A1, default OFF
        submission_id = ""
        terminal_seen = False
        emitted_chars = emitted_deltas = 0
        tally = _ToolTally()
        try:
            import httpx

            headers = dict(_headers())
            headers["Accept"] = "application/x-ndjson"
            if abort_on_cancel:
                headers[_ABORT_OPT_IN_HEADER] = "1"
            async with httpx.AsyncClient(timeout=_timeout_s()) as client:
                async with client.stream(
                    "POST", _endpoint(session_id, stream=True), content=payload, headers=headers
                ) as resp:
                    if resp.status_code == 400 and _wire_version() >= _WIRE_2:
                        # Same mirror-misconfig diagnosis as the aggregated
                        # wire-2 path: a 1.x sidecar 400s the {kind, body}
                        # shape, and raise_for_status() would bury the wire
                        # diagnosis. 4xx = never admitted, safe to name it.
                        logger.error(
                            "flue wire-2 stream: sidecar rejected the wire-2 "
                            "body with HTTP 400 — if ZOE_FLUE_BRAIN_URL points "
                            "at a Flue 1.x sidecar, set ZOE_FLUE_WIRE=1 or "
                            "repoint at the 2.x one (body: %r)",
                            (await resp.aread())[:200],
                        )
                        # Refused, not unreachable — never a transport failure.
                        _record_outcome(
                            outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_body_rejected_400"
                        )
                        yield _FALLBACK_TEXT
                        return
                    resp.raise_for_status()
                    admitted = True
                    if abort_on_cancel:
                        submission_id = resp.headers.get(_SUBMISSION_HEADER) or ""
                    if "application/x-ndjson" in (resp.headers.get("content-type") or ""):
                        finished = False
                        done_ok = False
                        stream_error = ""
                        async for line in resp.aiter_lines():
                            line = (line or "").strip()
                            if not line:
                                continue
                            try:
                                chunk = json.loads(line)
                            except ValueError:
                                logger.warning("flue stream: undecodable line %s", _utag(line))
                                continue
                            if isinstance(chunk, str):
                                if chunk:
                                    yielded_any = True
                                    if not chunk.startswith((_TOOL_SENTINEL_PREFIX, _THINKING_SENTINEL_PREFIX)):
                                        emitted_chars += len(chunk)
                                        emitted_deltas += 1
                                    else:
                                        _note_tool_sentinel(session_id, chunk)
                                        tally.feed(chunk)
                                    yield chunk
                                continue
                            if isinstance(chunk, dict):
                                terminal_seen = terminal_seen or "done" in chunk or "error" in chunk
                                if chunk.get("done"):
                                    finished = True
                                    done_ok = True
                                    _log_prompt_cache(session_id, chunk)
                                    tally.log(session_id)
                                    break
                                if "error" in chunk:
                                    tally.log(session_id)
                                    logger.warning("flue stream reported error: %s", str(chunk["error"])[:200])
                                    finished = True  # sidecar owned + reported the failure
                                    stream_error = str(chunk["error"])[:160]
                                    if not yielded_any:
                                        yield _FALLBACK_TEXT
                                    break
                        if finished or yielded_any:
                            # Truthful terminal label. Only a {"done": true} that
                            # actually carried text is a success: an error
                            # terminal is a failed brain turn, and running out of
                            # lines without a terminal is a truncated one. Both
                            # used to reach the caller indistinguishable from ok.
                            if stream_error:
                                _record_outcome(
                                    outcome_sink,
                                    FLUE_OUTCOME_ERROR if yielded_any else FLUE_OUTCOME_FALLBACK,
                                    f"stream_error_terminal:{stream_error}",
                                )
                            elif not done_ok:
                                _record_outcome(
                                    outcome_sink, FLUE_OUTCOME_ERROR, "stream_truncated_no_terminal"
                                )
                            elif yielded_any:
                                _record_outcome(outcome_sink, FLUE_OUTCOME_OK)
                            else:
                                _record_outcome(
                                    outcome_sink, FLUE_OUTCOME_ERROR, "stream_done_without_text"
                                )
                            return
                        logger.warning("flue stream ended without a terminal line and no text")
                        _record_outcome(
                            outcome_sink, FLUE_OUTCOME_FALLBACK, "stream_no_terminal_no_text"
                        )
                        yield _FALLBACK_TEXT
                        return
                    # Sidecar ignored the Accept header (older build / stream
                    # kill-switched via ZOE_BRAIN_STREAM=0): the plain POST was
                    # a 202 admission and the turn IS NOW RUNNING async — a
                    # wait=result re-POST would execute it a second time. This
                    # is an operator misconfig (client flag on, sidecar off):
                    # flip ZOE_FLUE_STREAM_ENABLED off or ZOE_BRAIN_STREAM on.
                    # A wire-1 whole-result envelope means the flag points at a
                    # 1.x sidecar — name that too, same as the wire-2 turn path.
                    hint = _wire1_envelope_hint(await resp.aread())
                    logger.error(
                        "flue stream misconfig: client streaming ON but sidecar replied %r "
                        "(turn admitted async; reply unavailable — NOT re-POSTing)%s",
                        resp.headers.get("content-type"),
                        f" — {hint}" if hint else "",
                    )
                    _record_outcome(
                        outcome_sink, FLUE_OUTCOME_FALLBACK, "stream_misconfig_not_ndjson"
                    )
                    yield _FALLBACK_TEXT
                    return
        except (GeneratorExit, asyncio.CancelledError) as exc:
            # Consumer gone (A1): flag on, abort the admitted run. Never awaits.
            if abort_on_cancel and admitted and not terminal_seen:
                _schedule_flue_abort(
                    session_id, submission_id, exc,
                    voice_mode=bool(kwargs.get("voice_mode")),
                    emitted_chars=emitted_chars, emitted_deltas=emitted_deltas,
                )
            raise
        except Exception as exc:  # noqa: BLE001 - a brain hiccup must never crash a turn
            if yielded_any:
                # Mid-stream failure after real text: the turn executed; ending
                # here loses the tail but never re-runs it.
                logger.warning("flue stream died mid-turn (after text): %s", exc)
                _record_outcome(
                    outcome_sink, FLUE_OUTCOME_ERROR, f"stream_died_after_text:{exc}"
                )
                return
            if admitted:
                # 2xx received ⇒ the sidecar is already running this turn
                # (writes included). Re-POSTing via wait=result would execute
                # it a second time — the #1137 duplicate-write class. Eat the
                # reply rather than double-run the action.
                logger.warning("flue stream died after admission, before text (%s) — NOT re-POSTing", exc)
                _record_outcome(
                    outcome_sink, FLUE_OUTCOME_FALLBACK, "stream_died_after_admission"
                )
                yield _FALLBACK_TEXT
                return
            # PRE-ADMISSION, NO TEXT — and the transport check is ordered BEFORE
            # the wire-2 branch on purpose. Both wires arrive here having
            # admitted nothing and yielded nothing, which is exactly the proof a
            # re-dispatch needs, so the opt-in raise is correct on wire 2 too.
            # Ordering it after the wire-2 return would silently disable failover
            # for every turn with ZOE_FLUE_WIRE=2 — the wire the 2.x sidecar
            # speaks, i.e. precisely the deployment this failover exists to cover.
            if raise_transport_errors and _is_transport_failure(exc):
                # The sidecar did not run this turn, so the caller may safely
                # re-dispatch it. Raise HERE rather than falling through to
                # wait=result: that re-POST would pay a second failed connect
                # against the same dead socket, and on wire 2 there is no
                # wait=result to fall through TO at all.
                raise FlueTransportError(str(exc)) from exc
            if _wire_version() >= _WIRE_2:
                # No wait=result on 2.x to fall back TO — the block below would
                # send a `?wait=result` the runtime answers with a 400. Nothing
                # was admitted, so the turn simply did not happen.
                logger.warning("flue wire-2 stream failed pre-admission (%s) — no wait=result fallback exists", exc)
                _record_outcome(outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_pre_admission_failure")
                yield _FALLBACK_TEXT
                return
            logger.warning("flue stream request failed pre-admission (%s) — falling back to wait=result", exc)
        finally:
            tally.log(session_id)  # idempotent: one line per turn on EVERY exit (EOF, error, cancel)

    # WIRE-1 ONLY BELOW. Both wire-2 routes into this block return above; this
    # guard makes that structural fact checkable rather than merely argued, so a
    # later edit cannot quietly send a `?wait=result` to a 2.x runtime.
    if _wire_version() >= _WIRE_2:  # pragma: no cover - unreachable by construction
        logger.error("flue wire-2 reached the wait=result path — refusing to send it")
        _record_outcome(outcome_sink, FLUE_OUTCOME_FALLBACK, "wire2_reached_wait_result")
        yield _FALLBACK_TEXT
        return

    try:
        import httpx

        async with httpx.AsyncClient(timeout=_timeout_s()) as client:
            resp = await client.post(_endpoint(session_id), content=payload, headers=_headers())
            resp.raise_for_status()
            body = resp.json()
    except Exception as exc:  # noqa: BLE001 - a brain hiccup must never crash a turn
        if raise_transport_errors and _is_transport_failure(exc):
            # Connect refused/timed out: the request never reached the sidecar,
            # so nothing executed and the caller may re-dispatch this turn.
            raise FlueTransportError(str(exc)) from exc
        # Reached only for the NON-transport classes (HTTP status error, read
        # timeout, decode error) — the sidecar answered or is still running the
        # turn, so this is a failed brain turn, not an unreachable brain.
        logger.warning("flue brain turn failed: %s", exc)
        _record_outcome(outcome_sink, FLUE_OUTCOME_FALLBACK, f"turn_failed:{exc}")
        yield _FALLBACK_TEXT
        return

    text = _text_from_body(body)
    if text:
        _record_outcome(outcome_sink, FLUE_OUTCOME_OK)
        yield text
        return

    # HTTP 200 but no usable text (e.g. {"result": {}} or {"result": {"text": ""}}).
    # The streaming chat path has already opened a text message; ending it with
    # zero chunks would render a blank assistant turn. Treat an empty successful
    # result as a failed brain turn and emit the same graceful fallback we use for
    # transport/parse errors, so the user always gets a coherent reply.
    logger.warning("flue brain returned an empty result; treating as a failed turn")
    _record_outcome(outcome_sink, FLUE_OUTCOME_FALLBACK, "empty_200")
    yield _FALLBACK_TEXT


async def run_flue_brain(
    message: str,
    session_id: str,
    user_id: str = "",
    *,
    raise_transport_errors: bool = False,
    outcome_sink: dict[str, str] | None = None,
    **kwargs: Any,
) -> str:
    """Non-streaming brain turn — collects the Flue stream into one string.

    __TOOL__/__THINKING__ are activity sentinels for streaming UI consumers, not
    reply text. The streaming path strips them before display/TTS; a
    non-streaming caller must too, or the returned string is raw sentinel JSON
    prepended to the actual answer (confirmed live: /api/chat?stream=false
    returned `__TOOL__:{…recall_memory…}…Your locker code is beef42.`). Mirrors
    the same skip in zoe_core_client.run_zoe_core.
    """
    chunks: list[str] = []
    async for delta in run_flue_brain_streaming(
        message,
        session_id,
        user_id,
        raise_transport_errors=raise_transport_errors,
        outcome_sink=outcome_sink,
        **kwargs,
    ):
        if delta.startswith("__TOOL__:") or delta.startswith("__THINKING__:"):
            continue
        chunks.append(delta)
    return "".join(chunks).strip()
