"""honest_promise - Zoe never promises a check-in or follow-up she cannot keep (QA round 3, 2026-12).

Zoe never speaks unprompted (VISION Principle 10), so "I'll check in with you tomorrow about X" is a promise nothing backs: in
``ZOE_COMMITMENTS`` off|shadow no check-back is armed at all, and in ``enforce`` it is only brought up when the member asks "what's up?".
A sentence of her reply that promises a check-in / follow-up / circling back is therefore replaced, deterministically, by what she CAN do:

  off | shadow   "I can't check in by myself, but I can set a reminder for tomorrow. Want me to?"
  enforce        "Ask me 'what's up?' tomorrow and I'll bring it up."

Offers, conditions, questions and negations ("if you like I can check in", "I won't follow up") are left alone, as is the whole reply of
a turn that made a reminder (a reminder tool ran: the promise is backed). Only the sentence is replaced (once per reply); everything else
is byte-identical. Unflagged on purpose: an honesty fix the owner asked for. Stdlib only, never raises into a turn. Nothing is created.

Wiring: ``brain_dispatch`` wraps the stream OUTSIDE the commitments recorder, so the ledger still sees what she actually said.
Streaming: a sentence is held only while it can still turn into a promise (<= 5 leading words, or from the cue to the sentence end,
<= 300 chars); every other delta passes at once. A promise cue that starts after the 5th word of a sentence is not caught.
"""
from __future__ import annotations

import json
import logging
import re
from typing import AsyncIterator

logger = logging.getLogger(__name__)

_SENT = ("__TOOL__:", "__THINKING__:")
_REMINDER_TOOLS = ("reminder_create", "add_reminder", "proactive_schedule")
_CUE = re.compile(r"\bI(?:['’]ll|\s+will|['’]m\s+going\s+to|\s+am\s+going\s+to)\b", re.I)
_CHECKIN = re.compile(
    r"\bI(?:['’]ll|\s+will|['’]m\s+going\s+to|\s+am\s+going\s+to)\s+(?:also\s+|just\s+|definitely\s+|gladly\s+|happily\s+)?"
    r"(?:check\s+(?:back|in|on\s+you|with\s+you|up\s+on\s+you)|follow\s+up|circle\s+back|touch\s+base|get\s+back\s+to\s+you|"
    r"come\s+back\s+to\s+(?:you|this|that|it)|ask\s+(?:you\s+)?(?:again|how)|bring\s+(?:it|this|that)\s+up\s+with\s+you)\b", re.I)
_VETO = re.compile(
    r"\bif\s+(?:you|i)\b|\bwhen\s+you\b|\bonce\s+you\b|\bunless\b|\blet\s+me\s+know\b|\btell\s+me\b|\bwant\s+me\s+to\b|"
    r"\bwould\s+you\s+(?:like|want)\b|\bshall\s+I\b|\bshould\s+I\b|\bI\s+(?:can|could|might|may)\b|\bhappy\s+to\b|\bnot\b|n['’]t\b|\bnever\b|\bno\s+longer\b", re.I)
_WHEN = re.compile(
    r"\b(tomorrow(?:\s+(?:morning|afternoon|evening|night))?|tonight|this\s+(?:morning|afternoon|evening)|"
    r"(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|next\s+week|in\s+(?:an?|\d+|a\s+couple\s+of|two|three)\s+"
    r"(?:minutes?|hours?|days?))\b", re.I)
_BOUNDARY = re.compile(r"[.!?]+[\"')\]]*\s|\n")
_MAX_HOLD = 300
_LEAD_WORDS = 5


def _mode() -> str:
    try:
        import commitments

        return commitments.mode()
    except Exception:  # noqa: BLE001
        return "shadow"


def offer(sentence: str, mode: str) -> str:
    """The honest line for one promising sentence."""
    m = _WHEN.search(sentence)
    when = m.group(1) if m else ""
    if mode == "enforce":
        return f"Ask me 'what's up?' {when} and I'll bring it up." if when else "Ask me 'what's up?' and I'll bring it up."
    return f"I can't check in by myself, but I can set a reminder{' for ' + when if when else ''}. Want me to?"


def promises_checkin(sentence: str) -> bool:
    s = (sentence or "").strip()
    return bool(s) and not s.rstrip().endswith("?") and bool(_CHECKIN.search(s)) and not _VETO.search(s)


def rewrite(text: str, mode: str = "shadow") -> str:
    """``text`` with the first check-in-promising sentence replaced by the honest line (later ones dropped). Pure."""
    if not text or not _CUE.search(text):
        return text
    out, last, done = [], 0, False
    for m in list(_BOUNDARY.finditer(text)) + [re.compile(r"$").search(text)]:
        sent, end = text[last:m.end()], m.end()
        body = sent.rstrip()
        if promises_checkin(body):
            trail = sent[len(body):]
            out.append((offer(body, mode) + trail) if not done else "")
            done = True
        else:
            out.append(sent)
        last = end
    return "".join(out)


def rewrite_text(text: str) -> str:
    """The one-shot form for a finished reply (a turn that made a reminder is the caller's to skip). Never raises."""
    try:
        out = rewrite(text, _mode())
        if out != text:
            logger.info("HONEST_PROMISE rewritten mode=%s", _mode())
        return out
    except Exception:  # noqa: BLE001
        return text


class PromiseStream:
    """Incremental ``rewrite``: ``feed(delta)`` returns the text safe to release, ``finish()`` the rest."""

    def __init__(self, mode: str) -> None:
        self.mode, self._held, self._passing, self._prev = mode, "", False, ""
        self.done = False

    def _sentence(self, sent: str) -> str:
        body = sent.rstrip()
        if promises_checkin(body):
            first, self.done = not self.done, True
            return (offer(body, self.mode) + sent[len(body):]) if first else ""
        return sent

    def feed(self, delta: str) -> str:
        out = []
        text = delta
        if self._passing:                               # this sentence was already released: pass to its end
            probe = self._prev[-1:] + text
            m = _BOUNDARY.search(probe)
            self._prev = (self._prev + text)[-1:]
            if not m:
                return text
            cut = max(0, m.end() - len(probe) + len(text))
            out.append(text[:cut]); text = text[cut:]; self._passing = False
            if not text:
                return "".join(out)
        text = self._held + text
        self._held = ""
        while text:
            m = _BOUNDARY.search(text)
            if m:
                out.append(self._sentence(text[:m.end()])); text = text[m.end():]
                continue
            if _CUE.search(text) and len(text) <= _MAX_HOLD or len(text.split()) <= _LEAD_WORDS and not text.endswith((".", "!", "?")) \
                    and len(text) <= _MAX_HOLD:
                self._held = text                        # could still be a promise: wait for more
            else:
                out.append(text); self._passing = True; self._prev = text[-1:]
            break
        return "".join(out)

    def finish(self) -> str:
        text, self._held = self._held, ""
        return self._sentence(text) if text else ""


async def filter_stream(inner: AsyncIterator[str]) -> AsyncIterator[str]:
    """Rewrite check-in promises in a reply stream. A turn that ran a reminder tool passes untouched. Fail-open."""
    ps = PromiseStream(_mode())
    backed = False
    async for delta in inner:
        if delta.startswith(_SENT):
            tail = ps.finish()
            if tail:
                yield tail
            if delta.startswith("__TOOL__:"):
                try:
                    backed = backed or any(t in delta for t in _REMINDER_TOOLS)
                except Exception:  # noqa: BLE001
                    pass
            yield delta
            continue
        if backed:
            yield delta
            continue
        try:
            out = ps.feed(delta)
        except Exception:  # noqa: BLE001
            out = delta
        if out:
            yield out
    tail = ps.finish()
    if tail:
        yield tail


def wrap(inner: AsyncIterator[str]) -> AsyncIterator[str]:
    try:
        return filter_stream(inner)
    except Exception:  # noqa: BLE001
        return inner
