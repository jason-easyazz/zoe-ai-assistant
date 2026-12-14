"""A retry-stable request id for the reminder a turn creates (issue #2819; ``ZOE_REMINDER_REQUEST_ID``).

``reminder_service`` replays the first reminder for a repeated ``(member, request_id)``; this module makes the id. It must be the
SAME when the same request is retried and DIFFERENT for a different request, so it is a hash of facts that survive a retry and
nothing else: never the wall clock, never a per-process counter (``write_receipts`` turn ids are one, so they are not retry-stable).

  * voice: the panel daemon makes ONE ``utt_id`` (uuid4) per utterance, before the POST, and ``_api_post``'s retry loop resends the
    same payload dict, so every retry of the utterance carries the same ``utt_id`` (``scripts/setup/zoe_voice_daemon.py``).
  * chat: an optional ``client_msg_id`` the client mints once per sent message and resends on a retry.
  * two requests in one utterance (``ZOE_TWO_REQUESTS``): the same turn identity plus the part's number, so part 1 and part 2 differ.
  * brain tool: ``intent_dispatch`` hashes the speculative turn id the sidecar echoes with the tool's arguments.

A turn with no such identity (an older daemon, no ``client_msg_id``, a non-speculative brain turn) gets no id: a create is then main's.
The flag is read only once an identity exists, so every ordinary turn reads nothing.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
from typing import Mapping, Optional

_TURN_IDENTITY: contextvars.ContextVar = contextvars.ContextVar("zoe_reminder_turn_identity", default=None)
_TURN_PART: contextvars.ContextVar = contextvars.ContextVar("zoe_reminder_turn_part", default=0)

# what a daemon's uuid hex or a client's message id looks like; anything else is not trusted as an identity
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")


def _digest(*parts: object) -> str:
    return "rt-" + hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:48]


def bind_turn(source: str, *ident: object) -> None:
    """Name the turn this task is running (``source`` + the parts that make it unique), or clear it when any part is unusable."""
    clean = [str(p).strip() for p in ident]
    if not clean or not all(clean) or not _SAFE_ID.match(clean[-1]):
        _TURN_IDENTITY.set(None)                # no usable id (older daemon/client): the flag is never read
        return
    from typed_env import flag
    if not flag("ZOE_REMINDER_REQUEST_ID"):     # an id but the flag off: one flag read, nothing hashed
        _TURN_IDENTITY.set(None)
        return
    _TURN_IDENTITY.set(_digest(source, *clean))


def bind_part(n: Optional[int]) -> contextvars.Token:
    """Which part (1-based) of a two-request utterance runs now; None / 0 = an ordinary turn. Returns the reset token."""
    return _TURN_PART.set(int(n or 0))


def reset_part(token: contextvars.Token) -> None:
    _TURN_PART.reset(token)


def turn_request_id() -> Optional[str]:
    """The id for the reminder this turn creates now, or None (no identity bound, or ``ZOE_REMINDER_REQUEST_ID`` off)."""
    ident = _TURN_IDENTITY.get()
    if not ident:
        return None
    from typed_env import flag
    if not flag("ZOE_REMINDER_REQUEST_ID"):
        return None
    return _digest(ident, _TURN_PART.get(), "reminder")


def dispatch_request_id(turn_id: str, slots: Mapping[str, object]) -> Optional[str]:
    """The id for a brain tool's reminder: the echoed turn id plus the tool's arguments, so a retried call (same arguments) shares
    its id and a second, different reminder in the same turn does not. None when the turn has no id or the flag is off."""
    turn = (turn_id or "").strip()
    if not turn:
        return None
    from typed_env import flag
    if not flag("ZOE_REMINDER_REQUEST_ID"):
        return None
    args = json.dumps({str(k): str(v).strip() for k, v in sorted(slots.items()) if k != "request_id" and v is not None},
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return _digest("dispatch", turn, args, "reminder")
