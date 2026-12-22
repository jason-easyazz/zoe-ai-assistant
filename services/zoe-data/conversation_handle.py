"""A VERIFIED conversation handle: the only thing a turn's history reader or turn writer accepts.

A conversation is reached by id. An id a client sent proves nothing, so every function that reads a conversation's history into a
turn or writes a turn into it takes a :class:`ConversationHandle`, never a bare id. A handle comes from exactly three places:

* ``routers.chat._ensure_user_and_chat_session`` - get or create, then verify (owner, and sitting for a caller without an
  account) - for every chat route, the append route, the A2A stream and a voice turn's client-supplied id;
* :func:`room` - the voice lane's own server-held room conversation for a panel (``routers.voice_tts``), never a client's id;
* :func:`system` - a server job with no caller that addresses a conversation by an id it holds itself (named reason; route code
  never calls it).

A handle is a ``str`` (the id itself, so SQL parameters and logs are unchanged) that also says who it was verified for and how.
:func:`require` is the guard every accessor runs first; a bare ``str`` is refused with :class:`UnverifiedConversation`.
:data:`ACCESSORS` lists every guarded accessor (``@accessor``), so a test can drive each one with a bare id.
"""
from __future__ import annotations

from typing import Callable, Optional

ACCESSORS: list[tuple[str, str]] = []   # (module, qualified name) of every guarded history reader / turn writer


class UnverifiedConversation(TypeError):
    """A conversation was addressed by a bare id, not a verified handle."""


#: Called with the accessor's name whenever a guard meets a bare id, before it refuses. ``None`` in production (the guard just
#: refuses); a test sets it to raise, so a bare id reaching ANY guard on a driven path fails the test even where the accessor
#: swallows its own errors.
ON_BARE: Optional[Callable[[str], None]] = None


def _bare(where: str) -> None:
    hook = ON_BARE
    if hook is not None:
        hook(where)


class ConversationHandle(str):
    """The conversation id, verified: ``owner`` (who it was verified for, or None for a room / system handle) and ``how``."""

    __slots__ = ("owner", "how")

    def __new__(cls, session_id: str, owner: Optional[str], how: str):
        obj = super().__new__(cls, session_id)
        obj.owner = owner
        obj.how = how
        return obj

    def __reduce__(self):   # a copy or a pickle stays a handle
        return (ConversationHandle, (str(self), self.owner, self.how))


def verified(session_id: str, owner: str, how: str) -> ConversationHandle:
    """For ``routers.chat._ensure_user_and_chat_session`` ONLY, after its verdict passed."""
    return ConversationHandle(session_id, owner, how)


def room(session_id: str) -> ConversationHandle:
    """The voice lane's server-held room conversation for a panel (minted by the server, never taken from a client)."""
    return ConversationHandle(session_id, None, "room")


def system(session_id: str, why: str) -> ConversationHandle:
    """A server job with no caller that addresses a conversation by an id it holds itself. Route code never calls this."""
    return ConversationHandle(session_id, None, "system:" + str(why))


def require(session_id, where: str = "") -> ConversationHandle:
    """The guard: the handle itself, or :class:`UnverifiedConversation` for anything else (a bare id included)."""
    if isinstance(session_id, ConversationHandle):
        return session_id
    _bare(where)
    raise UnverifiedConversation("a conversation must be addressed by a verified handle")


def is_verified(session_id, where: str = "") -> bool:
    """The soft guard of an accessor that answers "nothing" instead of raising: True only for a handle."""
    if isinstance(session_id, ConversationHandle):
        return True
    _bare(where)
    return False


def accessor(fn: Callable) -> Callable:
    """Register ``fn`` as a guarded accessor (it must call :func:`require` on its conversation argument first)."""
    ACCESSORS.append((fn.__module__, fn.__qualname__))
    return fn
