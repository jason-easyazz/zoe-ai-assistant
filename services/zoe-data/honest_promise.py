"""honest_promise - Zoe never promises a check-in or follow-up she cannot keep (QA round 3, 2026-12).

Zoe never speaks unprompted (VISION Principle 10), so "I'll check in with you tomorrow about X" is a promise nothing backs: in
``ZOE_COMMITMENTS`` off|shadow no check-back is armed at all, and in ``enforce`` it is only brought up when the member asks "what's up?".
A sentence of her reply that promises a check-in / follow-up / circling back is therefore replaced, deterministically, by what she CAN do:

  off            nothing at all: the reply passes through untouched, byte for byte (ZOE_COMMITMENTS=off is main exactly)
  shadow         "I can't check in by myself, but I can set a reminder for tomorrow. Want me to?"
  enforce        "Ask me 'what's up?' tomorrow and I'll bring it up." - ONLY when a non-expired check-back for that very promise is
                 ALREADY armed in the pull queue (``commitments.armed_now``: the recorder runs after the reply, so a promise made in this
                 reply is never claimed armed ahead of it); every other sentence gets the reminder offer

Offers, conditions, questions and negations ("if you like I can check in", "I won't follow up") are left alone - read in the CLAUSE
that holds the cue only. A turn that really made a reminder (a "reminder" write receipt of THIS turn, as the write-claim guard reads them) is left alone. Only the sentence is replaced (once per reply); everything else
is byte-identical. Unflagged on purpose: an honesty fix the owner asked for. Stdlib only, never raises into a turn. Nothing is created.

Wiring: ``brain_dispatch`` wraps the stream OUTSIDE the commitments recorder, so the ledger still sees what she actually said.
Streaming: text passes at once; only a trailing partial cue ("I", "I'l") or text from a cue while it could still become a check-in verb
phrase is held to the sentence end (<= 1500 chars), so ordinary sentences add no latency. The rewrite replaces the sentence FROM its cue ("Sure, " stays).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
from functools import lru_cache
from typing import AsyncIterator

logger = logging.getLogger(__name__)

_SENT = ("__TOOL__:", "__THINKING__:")
_CUE = re.compile(r"\bI(?:['’]ll|\s+will|['’]m\s+going\s+to|\s+am\s+going\s+to)\b", re.I)
_CHECKIN = re.compile(
    r"\bI(?:['’]ll|\s+will|['’]m\s+going\s+to|\s+am\s+going\s+to)\s+(?:also\s+|just\s+|definitely\s+|gladly\s+|happily\s+)?"
    r"(?:check\s+(?:back|in|on\s+you|with\s+you|up\s+on\s+you)|follow\s+up|circle\s+back|touch\s+base|get\s+back\s+to\s+you|"
    r"come\s+back\s+to\s+(?:you|this|that|it)|ask\s+(?:you\s+)?(?:again|how)|bring\s+(?:it|this|that)\s+up\s+with\s+you)\b", re.I)
_WHEN = re.compile(
    r"\b(tomorrow(?:\s+(?:morning|afternoon|evening|night))?|tonight|this\s+(?:morning|afternoon|evening)|"
    r"(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|next\s+week|in\s+(?:an?|\d+|a\s+couple\s+of|two|three)\s+"
    r"(?:minutes?|hours?|days?))\b", re.I)
#: a promise points to a LATER time: without one of these in the cue's clause ("I'll ask you how you'd like it done", "I'll check in
#: with you about the format") it is an ordinary reply, never a check-in promise
_FUTURE = re.compile(
    r"\b(?:tomorrow|tonight|later|next\s+(?:week|month|weekend|time)|this\s+(?:morning|afternoon|evening|weekend|week)|"
    r"(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"in\s+(?:an?|\d+|a\s+couple\s+of|a\s+few|two|three|four|five|ten|half\s+an?)\s+(?:minutes?|hours?|days?|weeks?|months?|bit|while)|"
    r"in\s+a\s+(?:bit|while)|when\s+you(?:['\u2019]re|\s+are)?\s+(?:back|home)|when\s+you\s+get\s+(?:back|home)|"
    r"end\s+of\s+the\s+(?:day|week)|the\s+(?:day|week)\s+after)\b", re.I)
#: what follows a joiner when it starts a sentence of its own: a pronoun / name-like word / determiner and then something to say
_OWN_SUBJECT = re.compile(
    r"(?:I|you|we|they|he|she|it|there|this|that|these|those|the|a|an|my|your|our|their|his|her|its|"
    r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b\s*(?!$)", 0)
_JOINER = re.compile(r"\s+(?:and|but|so)\s+|;", re.I)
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


_WARM = False


def warm() -> bool:
    """Blocking (run it in a thread - ``main.py`` start-up, or ``asyncio.to_thread`` on a turn that beats it): load the commitments
    lexicons and the extractor's caches, so the first promise a turn decides does no file read on the event loop. Never raises."""
    global _WARM
    try:
        _rules()
        import commitments

        commitments.extract("I'll check in tomorrow.")
        _WARM = True
    except Exception as exc:  # noqa: BLE001
        logger.info("honest_promise warm-up skipped (%s)", type(exc).__name__)
    return _WARM


async def _ensure_warm(text: str) -> None:
    """Before a sentence that may be a promise is decided on the event loop: load the rules off-loop if start-up has not."""
    if not _WARM and _CUE.search(text):
        await asyncio.to_thread(warm)


@lru_cache(maxsize=1)
def _rules() -> tuple:
    """``(guards, negators, conditions)`` - the commitments extractor's OWN veto lists (``commitments.promise_rules``): one list, so a
    word the recorder treats as an offer / condition / negation is one here too."""
    try:
        import commitments

        return commitments.promise_rules()
    except Exception:  # noqa: BLE001
        return (), (), ()


_CLAUSE = re.compile(r"[,;\u2014\u2013]|:(?!\d)|(?<!\d):|\s-\s")           # (a colon BETWEEN digits is a clock time, not a break)


def _verdict(sent: str, p: int) -> int:
    """Is the check-in cue at ``p`` in ``sent`` an unconditional promise? Returns the index where the cue's clause ENDS, or -1 when it is
    not a promise. The veto (offers, conditions, negations, "I can ...") is read in the CLAUSE that holds the cue only, so "I'll check in
    tomorrow, but I can help now" is still a promise; a conditional clause just BEFORE ("If you like, ...") or just AFTER ("..., if you
    like") belongs to it and keeps the offer exemption."""
    s, e, ps, dm = 0, len(sent), 0, None
    for m in _CLAUSE.finditer(sent):
        if m.end() <= p:
            ps, s = s, m.end()
        elif m.start() >= p:
            e, dm = m.start(), m
            break
    clause = sent[s:e].strip()
    lead = sent[ps:s].strip() if s else ""
    nxt = ""
    if dm is not None:
        n = _CLAUSE.search(sent, dm.end())
        nxt = sent[dm.end():n.start() if n else len(sent)]
    guards, negators, conds = _rules()
    bad = (not clause or not _FUTURE.search(clause + " " + lead) or clause.endswith("?") or any(g.search(clause) for g in guards) or any(n.search(clause) for n in negators)
           or (lead and any(c.search(lead) for c in conds)) or (nxt and any(c.search(nxt) for c in conds)))
    return -1 if bad else e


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


def _cannot_be_promise(sent: str, pos: int) -> bool:
    """The sentence so far (``sent``, cue at ``pos``) can no longer become a promise, so what is held may go out NOW: the cue's clause
    (and the one before it) has no future anchor and a comma-like break has already ended that clause - exactly the clause the one-shot
    reads, so streaming and one-shot agree. Without that break the cue is held to the sentence end ("... and how you feel tomorrow" still
    anchors the clause), and a clause that already HAS an anchor is kept to the sentence end too (the veto reads the clauses around it)."""
    s, ps = 0, 0
    for m in _CLAUSE.finditer(sent):
        if m.end() <= pos:
            ps, s = s, m.end()
    nxt = _CLAUSE.search(sent, pos)
    clause = sent[s:nxt.start() if nxt else len(sent)]
    if _FUTURE.search(clause + " " + (sent[ps:s] if s else "")):
        return False
    return bool(nxt)


def _cue_tail(seg: str) -> int:
    """Index where a still-unfinished cue ("I", "I'", "I will", "I'm going") starts at the END of ``seg``, or -1."""
    for m in re.finditer(r"(?<!\w)I(?![A-Za-z])", seg, re.I):
        tail = _norm(seg[m.start():])
        if seg[m.start():].endswith(" ") and tail:
            tail += " "
        if any(c.startswith(tail) for c in _CUES) and (tail.rstrip() == tail or True):
            return m.start()
    return -1


def rewrite(text: str, mode: str = "shadow", can_arm=None) -> str:
    """``text`` with the first check-in-promising sentence replaced (from its cue to its end) by the honest line, later ones dropped."""
    ps = PromiseStream(mode, None if inspect.iscoroutinefunction(can_arm) else can_arm)      # (an async can_arm: ``rewrite_text_async``)
    return ps.feed(text) + ps.finish()


def rewrite_text(text: str, can_arm=None) -> str:
    """The one-shot form for a finished reply (a turn that made a reminder is the caller's to skip). Never raises."""
    try:
        if _mode() == "off":
            return text
        out = rewrite(text, _mode(), can_arm)
        if out != text:
            logger.info("HONEST_PROMISE rewritten mode=%s", _mode())
        return out
    except Exception:  # noqa: BLE001
        return text


def _phrase(kind: str, sentence: str, armed: bool) -> str:
    if kind == "first":
        return offer(sentence, "enforce" if armed else "shadow")
    return "ask me about that too" if armed else "I can't do that by myself either"


async def rewrite_text_async(text: str, can_arm=None) -> str:
    """``rewrite_text`` for an async ``can_arm`` (the recorder's forgotten-subject check is a ledger read). Never raises."""
    try:
        if _mode() == "off":
            return text
        ps = PromiseStream(_mode(), can_arm)
        await _ensure_warm(text)
        out = await ps.resolve(ps.feed(text) + ps.finish())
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
    such a sentence is held to its end (a cue whose clause ENDED at a comma-like break with no future anchor is let go at once - the one-shot reads that same clause; <= ``_MAX_HOLD`` chars; past that it is released exactly as said, logged, nothing dropped), so
    stream == one-shot (``rewrite`` IS feed + finish). ``can_arm(before, through) -> bool`` picks the enforce wording: only a promise whose check-back is
    ALREADY armed gets "ask me what's up"; anything else gets the reminder offer."""

    def __init__(self, mode: str, can_arm=None, backed=None) -> None:
        self.mode, self.can_arm, self.backed = mode, can_arm, backed
        self._defer, self._pending = inspect.iscoroutinefunction(can_arm), []
        self._held, self._prefix, self._done, self._orig = "", "", False, ""

    def _release(self, seg: str) -> str:
        self._prefix += seg
        return seg

    def _is_backed(self) -> bool:
        try:
            return bool(self.backed())
        except Exception:  # noqa: BLE001
            return False

    def _wording(self, kind: str, sentence: str, before: str, through: str) -> str:
        """The honest words for ``sentence`` (from its cue). With an async ``can_arm`` the choice is a placeholder resolved by ``resolve``."""
        if self._defer:
            self._pending.append((kind, sentence, before, through))
            return f"\x00{len(self._pending) - 1}\x00"
        return _phrase(kind, sentence, self.mode == "enforce" and self.can_arm is not None and bool(self.can_arm(before, through)))

    async def resolve(self, text: str) -> str:
        """Fill the placeholders of an async ``can_arm`` (enforce only asks it; every other mode never does)."""
        pending, self._pending = self._pending, []
        for n, (kind, sentence, before, through) in enumerate(pending):
            armed = False
            if self.mode == "enforce":
                try:
                    armed = bool(await self.can_arm(before, through))
                except Exception:  # noqa: BLE001
                    armed = False
            text = text.replace(f"\x00{n}\x00", _phrase(kind, sentence, armed))
        return text

    def _decide(self, text: str, boundary: str, abs0: int) -> "tuple[str, str]":
        """``text`` = the sentence's unreleased part (no trailing whitespace) that starts at ``abs0`` in the reply so far; ``boundary`` its
        terminator whitespace. Only the cue's CLAUSE is rewritten; the rest of the sentence stays as said.
        -> (output, "" kept | "first" | "later" | "drop" a later sentence that was ONLY a duplicate promise)."""
        sent = self._prefix + text
        m = _CHECKIN.search(sent)
        if m is not None and self.backed is not None and self._is_backed():
            return text + boundary, ""                      # a reminder / armed check-back exists in this turn: the promise is true
        end = _verdict(sent, m.start()) if m is not None and m.start() >= len(self._prefix) else -1
        if end < 0:
            return text + boundary, ""
        first, self._done = not self._done, True
        pre = sent[len(self._prefix):m.start()]
        start = abs0 - len(self._prefix)                    # where this sentence begins in the reply: what the recorder will have seen
        before, through = self._orig[:start], self._orig[:start + len(sent)]
        if end == len(sent):                                # the clause runs to the sentence end: keep its closing punctuation
            end = len(sent) - len(re.search(r"[.!?\"')\]]*$", sent).group())
        # the replaced span ends where the promise ends: at a clause joiner AFTER its future anchor ("... tomorrow and your appointment is
        # at 3"), so what follows the joiner is kept word for word; with no joiner the clause is the promise ("tomorrow about the dentist")
        anchor = _FUTURE.search(sent, m.start(), end)
        if anchor is not None:
            for joiner in _JOINER.finditer(sent, anchor.end(), end):
                if _OWN_SUBJECT.match(sent, joiner.end()):      # "... and your appointment is at 3": its own sentence; "... and follow up
                    end = joiner.start()                        # on Friday" is more of the promise, so the whole clause goes
                    break
        rest = sent[end:]
        tail_words = bool(re.search(r"\w", rest))
        if first:
            if not tail_words:
                return pre + self._wording("first", sent[m.start():], before, through) + boundary, "first"
            # the offer is its own sentence; what else the sentence said follows it as a sentence of its own
            more = re.sub(r"^(?:and|but|so|then)\s+", "", re.sub(r"^[\s,;:\u2014\u2013-]+", "", rest), flags=re.I)
            return pre + self._wording("first", sent[m.start():end], before, through) + " " + more[:1].upper() + more[1:] + boundary, "first"
        if not re.search(r"\w", sent[:m.start()]) and not tail_words:
            return pre, "drop"                              # ONLY a duplicate promise: the offer was already made once
        return pre + self._wording("later", sent[m.start():end], before, through) + rest + boundary, "later"

    def feed(self, delta: str) -> str:
        out: list = []
        text = delta
        self._orig += delta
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
                o, _ = self._decide(text[:m.start() + len(m.group().rstrip())], _trail(m.group()), len(self._orig) - len(text))
                out.append(o)
                self._prefix, text = "", text[m.end():]
                continue
            if _cannot_be_promise(self._prefix + text, len(self._prefix) + cue):    # clear it is no promise: out at once, no waiting for the full stop
                out.append(self._release(text))
                break
            out.append(self._release(text[:cue]))
            self._held = text[cue:]
            break
        return "".join(out)

    def has_held(self) -> bool:
        return bool(self._held)

    def finish_raw(self) -> str:
        """Release what is held exactly as it was said (a tool call began: the turn is no longer rewritten)."""
        text, self._held, self._prefix = self._held, "", ""
        return text

    def finish(self) -> str:
        text, self._held = self._held, ""
        out = self._decide(text, "", len(self._orig) - len(text))[0] if text else ""
        self._prefix = ""
        return out


async def filter_stream(inner: AsyncIterator[str], can_arm=None, backed=None) -> AsyncIterator[str]:
    """Rewrite check-in promises in a reply stream. What BACKS a promise is a write receipt, read the way the write-claim guard reads it
    (``backed()`` -> ``write_receipts.has(user, turn_start, "reminder" | "promise")``, asked when the sentence is decided): a reminder
    really made, or a check-back really armed, in this turn. A tool's start or result sentinel proves nothing (a read-only tool, a failed
    call), so sentinels just pass through. ``can_arm`` may be a coroutine function (the wording is then resolved once the sentence is
    complete). Fail-open."""
    try:
        if _mode() == "off":                    # (also when called directly) zero hold, byte-identical
            async for delta in inner:
                yield delta
            return
        ps = PromiseStream(_mode(), can_arm, backed)
        async for delta in inner:
            if delta.startswith(_SENT):
                if ps.has_held():                       # a tool event never overtakes text she already said: decide what is held first
                    try:
                        tail = await ps.resolve(ps.finish())
                    except Exception:  # noqa: BLE001
                        tail = ps.finish_raw()
                    if tail:
                        yield tail
                yield delta
                continue
            try:
                await _ensure_warm(ps._held + delta)
                out = await ps.resolve(ps.feed(delta))
            except Exception:  # noqa: BLE001
                out = delta
            if out:
                yield out
        try:
            tail = await ps.resolve(ps.finish())
        except Exception:  # noqa: BLE001
            tail = ps.finish_raw()
        if tail:
            yield tail
    finally:                                # a closed / cancelled consumer closes the inner stream too (its own finally - lane log, breaker - must run)
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()


def wrap(inner: AsyncIterator[str], can_arm=None, backed=None) -> AsyncIterator[str]:
    try:
        if _mode() == "off":            # ZOE_COMMITMENTS=off is main exactly: the stream object itself, nothing held, nothing read
            return inner
        return filter_stream(inner, can_arm, backed)
    except Exception:  # noqa: BLE001
        return inner
