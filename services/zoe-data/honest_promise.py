"""honest_promise - Zoe never promises a check-in or follow-up she cannot keep (QA round 3, 2026-12).

Zoe never speaks unprompted (VISION Principle 10), so "I'll check in with you tomorrow about X" is a promise nothing backs: in
``ZOE_COMMITMENTS`` off|shadow no check-back is armed at all, and in ``enforce`` it is only brought up when the member asks "what's up?".
A sentence of her reply that promises a check-in / follow-up / circling back is therefore replaced, deterministically, by what she CAN do:

  off | shadow   "I can't check in by myself, but I can set a reminder for tomorrow. Want me to?"
  enforce        "Ask me 'what's up?' tomorrow and I'll bring it up." - ONLY when the recorder would really arm that sentence
                 (``commitments.would_arm``: tracked member, no off-record/distress wall, a check-back with a resolved due time);
                 any other sentence gets the reminder offer, so the new line never repeats an unbacked promise

Offers, conditions, questions and negations ("if you like I can check in", "I won't follow up") are left alone - read in the CLAUSE
that holds the cue only. Once a turn makes any tool call nothing more is rewritten (see ``filter_stream``). Only the sentence is replaced (once per reply); everything else
is byte-identical. Unflagged on purpose: an honesty fix the owner asked for. Stdlib only, never raises into a turn. Nothing is created.

Wiring: ``brain_dispatch`` wraps the stream OUTSIDE the commitments recorder, so the ledger still sees what she actually said.
Streaming: text passes at once; only a trailing partial cue ("I", "I'l") or text from a cue while it could still become a check-in verb
phrase is held to the sentence end (<= 1500 chars), so ordinary sentences add no latency. The rewrite replaces the sentence FROM its cue ("Sure, " stays).
"""
from __future__ import annotations

import json
import logging
import re
from typing import AsyncIterator

logger = logging.getLogger(__name__)

_SENT = ("__TOOL__:", "__THINKING__:")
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
_MAX_HOLD = 1500


def _mode() -> str:
    try:
        import commitments

        return commitments.mode()
    except Exception:  # noqa: BLE001
        return "shadow"


def offer(sentence: str, mode: str) -> str:
    """The honest line for one promising sentence."""
    m = _WHEN.search(sentence)
    when = re.sub(r"^on\s+", "", m.group(1), flags=re.I) if m else ""
    if mode == "enforce":
        return f"Ask me 'what's up?' {when} and I'll bring it up." if when else "Ask me 'what's up?' and I'll bring it up."
    return f"I can't check in by myself, but I can set a reminder{' for ' + when if when else ''}. Want me to?"


_COND = re.compile(r"\bif\s+(?:you|i)\b|\bwhen\s+you\b|\bonce\s+you\b|\bunless\b|\blet\s+me\s+know\b|\btell\s+me\b|\bwant\s+me\s+to\b|"
                   r"\bwould\s+you\s+(?:like|want)\b|\bshall\s+I\b|\bshould\s+I\b", re.I)
_CLAUSE = re.compile(r"[,;:\u2014\u2013]|\s-\s")


def _verdict(sent: str, p: int) -> bool:
    """Is the check-in cue at ``p`` in ``sent`` an unconditional promise? The veto (offers, conditions, negations, "I can ...") is
    read in the CLAUSE that holds the cue only, so "I'll check in tomorrow, but I can help now" is still a promise."""
    s, e, ps = 0, len(sent), 0
    for m in _CLAUSE.finditer(sent):
        if m.end() <= p:
            ps, s = s, m.end()
        elif m.start() >= p:
            e = m.start()
            break
    clause = sent[s:e].strip()
    lead = sent[ps:s].strip() if s else ""               # a conditional clause just before ("If you like, ...") belongs to the cue's clause
    return bool(clause) and not clause.endswith("?") and not _VETO.search(clause) and not (lead and _COND.search(lead))


_CUES = ("i'll", "i will", "i'm going to", "i am going to")
_ADVERBS = ("also", "just", "definitely", "gladly", "happily")
_PHRASES = ("check back", "check in", "check on you", "check with you", "check up on you", "follow up", "circle back", "touch base",
            "get back to you", "come back to you", "come back to this", "come back to that", "come back to it", "ask again",
            "ask you again", "ask how", "ask you how", "bring it up with you", "bring this up with you", "bring that up with you")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().replace("\u2019", "'")).strip()


def _could_be_checkin(from_cue: str) -> bool:
    """``from_cue`` starts at a promise cue ("I'll ..."): True while what follows could still become a check-in verb phrase."""
    m = _CUE.match(from_cue)
    if m is None:
        return False
    rest = _norm(from_cue[m.end():]) + (" " if from_cue[m.end():].endswith(" ") else "")
    rest = rest.lstrip()
    while True:
        adv = next((a for a in _ADVERBS if rest.startswith(a + " ")), "")
        if not adv:
            break
        rest = rest[len(adv) + 1:].lstrip()
    if any(a.startswith(rest.rstrip()) for a in _ADVERBS) and not rest.endswith(" "):
        return True                                           # a started adverb ("I'll al")
    r = rest.rstrip()
    return any(ph.startswith(r) for ph in _PHRASES) or any(r.startswith(ph) for ph in _PHRASES)


def _cue_tail(seg: str) -> int:
    """Index where a still-unfinished cue ("I", "I'", "I will", "I'm going") starts at the END of ``seg``, or -1."""
    for m in re.finditer(r"(?<!\w)I(?![A-Za-z])", seg):
        tail = _norm(seg[m.start():])
        if seg[m.start():].endswith(" ") and tail:
            tail += " "
        if any(c.startswith(tail) for c in _CUES) and (tail.rstrip() == tail or True):
            return m.start()
    return -1


def rewrite(text: str, mode: str = "shadow", can_arm=None) -> str:
    """``text`` with the first check-in-promising sentence replaced (from its cue to its end) by the honest line, later ones dropped."""
    ps = PromiseStream(mode, can_arm)
    return ps.feed(text) + ps.finish()


def rewrite_text(text: str, can_arm=None) -> str:
    """The one-shot form for a finished reply (a turn that made a reminder is the caller's to skip). Never raises."""
    try:
        out = rewrite(text, _mode(), can_arm)
        if out != text:
            logger.info("HONEST_PROMISE rewritten mode=%s", _mode())
        return out
    except Exception:  # noqa: BLE001
        return text


def _trail(boundary: str) -> str:
    return boundary[len(boundary.rstrip()):]


class PromiseStream:
    """Incremental ``rewrite``: ``feed(delta)`` returns the text safe to release, ``finish()`` the rest. Text is released at once unless
    it could still start a check-in promise (a trailing partial cue, or from a cue whose verb could still become a check-in phrase);
    such a sentence is held to its end (<= ``_MAX_HOLD`` chars; past that it is released exactly as said, logged, nothing dropped), so
    stream == one-shot (``rewrite`` IS feed + finish). ``can_arm(sentence_from_cue) -> bool`` picks the enforce wording: only a promise the
    recorder will really arm gets "ask me what's up"; anything else gets the reminder offer."""

    def __init__(self, mode: str, can_arm=None) -> None:
        self.mode, self.can_arm = mode, can_arm
        self._held, self._prefix, self._done = "", "", False

    def _release(self, seg: str) -> str:
        self._prefix += seg
        return seg

    def _decide(self, text: str, boundary: str) -> "tuple[str, str]":
        """``text`` = the sentence's unreleased part (no trailing whitespace); ``boundary`` its terminator whitespace.
        -> (output, "" kept | "first" rewritten | "drop" a later promise removed)."""
        sent = self._prefix + text
        m = _CHECKIN.search(sent)
        if m is None or m.start() < len(self._prefix) or not _verdict(sent, m.start()):
            return text + boundary, ""
        first, self._done = not self._done, True
        pre = sent[len(self._prefix):m.start()]
        if not first:               # the offer was already made once: a later sentence that is ONLY a promise is dropped as a duplicate;
            if re.search(r"\w", sent[:m.start()]):      # a sentence with any other content keeps it, as said
                return text + boundary, ""
            return pre, "drop"
        mode = "enforce" if self.mode == "enforce" and self.can_arm is not None and self.can_arm(sent[m.start():]) else "shadow"
        return pre + offer(sent[m.start():], mode) + boundary, "first"

    def feed(self, delta: str) -> str:
        out: list = []
        text = delta
        while True:
            text = self._held + text
            self._held = ""
            if not text:
                break
            m = _BOUNDARY.search(text)
            lim = m.start() if m else len(text)
            cue = next((c.start() for c in _CUE.finditer(text, 0, lim) if _could_be_checkin(text[c.start():lim])), -1)
            if cue < 0:
                if m:
                    out.append(self._release(text[:m.end()]))
                    self._prefix, text = "", text[m.end():]
                    continue
                t = _cue_tail(text)
                if t < 0:
                    out.append(self._release(text))
                else:
                    out.append(self._release(text[:t]))
                    self._held = text[t:]
                break
            if lim - cue > _MAX_HOLD:                       # held too long: released AS SAID (never rewritten, never dropped)
                logger.info("HONEST_PROMISE released unrewritten: sentence past the %d-char hold", _MAX_HOLD)
                end = m.end() if m else len(text)
                out.append(self._release(text[:end]))
                if not m:
                    break
                self._prefix, text = "", text[end:]
                continue
            if m:                                           # the sentence is complete: decide it
                o, _ = self._decide(text[:m.start() + len(m.group().rstrip())], _trail(m.group()))
                out.append(o)
                self._prefix, text = "", text[m.end():]
                continue
            out.append(self._release(text[:cue]))
            self._held = text[cue:]
            break
        return "".join(out)

    def finish_raw(self) -> str:
        """Release what is held exactly as it was said (a tool call began: the turn is no longer rewritten)."""
        text, self._held, self._prefix = self._held, "", ""
        return text

    def finish(self) -> str:
        text, self._held = self._held, ""
        out = self._decide(text, "")[0] if text else ""
        self._prefix = ""
        return out


def _backing_tools() -> frozenset:
    """The registered tool ids that can really back a check-in: reminder create / snooze and the commitments scheduler."""
    try:
        import commitments

        return frozenset(commitments.REMINDER_TOOLS) | {"reminder_snooze", "snooze_reminder"}
    except Exception:  # noqa: BLE001
        return frozenset({"reminder_create", "add_reminder", "proactive_schedule", "reminder_snooze", "snooze_reminder"})


def _backs_a_check_in(sentinel: str) -> bool:
    """A ``__TOOL__:`` sentinel whose tool id (exact match on the parsed ``name``, never free text) is a backing tool."""
    if not sentinel.startswith("__TOOL__:"):
        return False
    try:
        tc = json.loads(sentinel[len("__TOOL__:"):])
        return isinstance(tc, dict) and str(tc.get("name") or "").strip() in _backing_tools()
    except Exception:  # noqa: BLE001
        return False


async def filter_stream(inner: AsyncIterator[str], can_arm=None) -> AsyncIterator[str]:
    """Rewrite check-in promises in a reply stream. THE CHOICE (review on #2831): once a tool that can BACK a check-in is called (a reminder
    create / snooze or the commitments scheduler, matched by its registered id, never by free text) nothing more is rewritten and what
    is held is released as she said it; whether that call succeeded cannot be known from the stream, so a start counts. Any other
    tool (a list add ...) does not back a promise, so the promise after it is still rewritten. Text BEFORE the first backing call is
    filtered (the reply text normally follows its tools), text AFTER is not. Fail-open."""
    ps = PromiseStream(_mode(), can_arm)
    tooled = False
    async for delta in inner:
        if delta.startswith(_SENT):
            if _backs_a_check_in(delta) and not tooled:
                tooled = True
                tail = ps.finish_raw()
                if tail:
                    yield tail
            yield delta
            continue
        if tooled:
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


def wrap(inner: AsyncIterator[str], can_arm=None) -> AsyncIterator[str]:
    try:
        return filter_stream(inner, can_arm)
    except Exception:  # noqa: BLE001
        return inner
