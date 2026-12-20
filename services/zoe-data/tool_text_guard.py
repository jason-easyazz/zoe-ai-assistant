"""A reply that is tool-call SYNTAX is never shown or spoken (``ZOE_TOOL_TEXT_GUARD``, default on; ``off`` is the kill switch).

THE MISS (QA round 3b, 2026-11-07, demo user): the 4B brain answered "chuck swim goggles for asha on my to-do list" with the reply
text ``add_to_list(item="chuck swim goggles for asha", list_type="tasks/to-do")`` - no tool call, nothing written, code on the
screen. The Flue sidecar now turns an unambiguous printed call of a disclosed tool into a real one (labs/flue-zoe-brain-2x
``src/text-tool-calls.ts``); this is the net for everything it leaves as text (a tool that was not offered, a positional argument,
two calls, a call followed by prose).

The rule, at the ONE place every brain turn ends (``brain_dispatch``, in front of the write-claim guard, with the same replay
harness exemption): when a reply OPENS with
call syntax - ``name(`` right at the start, optionally behind a backtick or a code fence - every line that is just a call (or
a fence) is dropped, and a reply left with nothing becomes one honest line. A reply that opens with anything else is passed
through untouched, and streaming releases it at its first non-identifier character (about one token of delay), so streaming and
one-shot output are identical. Tool sentinels (``__TOOL__:`` / ``__THINKING__:`` chunks) are never held or changed.

A second net, same place (2026-12-20): a reply that only READS BACK a device command ("Turn on the Bedroom Air Conditioner.",
"Make it cooler.") to someone who just gave one. The brain did nothing (no tool ran) and answered with an instruction; the
person heard their own request as if it were the answer. Such a reply becomes ``ECHO_LINE`` only when BOTH hold, and no tool ran:
  1. the person's turn was a DEVICE command: it opens with a command verb and, after the verb, names a device / climate unit
     ("turn off the AC", "set the air con to 23"), or says "it"/"them" while "it" is a device this person really controlled in
     this conversation (``conversation_context.recall_device``; looked up only for a verb-led "it" turn);
  2. the reply reads it back: ONE short imperative sentence with a command verb that names a device after the verb, or says
     "it"/"them" with an on/off / warmer / cooler / degrees change ("Turn it off.", "Make it cooler.").
Anything else passes untouched: "Make it rhyme." after "turn it into a poem", a question back ("Turn it on?"), a device named
in a reply to a turn that was not about one. When in doubt nothing is replaced (the write-claim guard still stops a false "I did
it"). An ordinary chat turn pays one anchored regex match on the person's words and is never held.

Stdlib only; never raises into a turn.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from typed_env import env_str

logger = logging.getLogger(__name__)

ENV_FLAG = "ZOE_TOOL_TEXT_GUARD"
#: what the user hears instead of code - the write did not happen, and it says so (no claim, no promise)
HONEST_LINE = "Sorry, that didn't go through on my end. Could you ask me that again?"

_LEAD_UNDECIDED_RE = re.compile(r"^\s*(?:`{1,3}[A-Za-z]*\s*)?(?:[A-Za-z_][\w.]*)?$")
_LEAD_CALL_RE = re.compile(r"^\s*(?:```[A-Za-z]*\s*|`)?[A-Za-z_][\w.]*\(")
# One whole line that is a call: `name(...)` (a namespace prefix allowed), optionally in backticks, optionally ending with `;`.
_CALL_LINE_RE = re.compile(r"^\s*`*\s*(?:[A-Za-z_]\w*\.)?[A-Za-z_]\w*\(.*\)\s*;?\s*`*\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*```[A-Za-z]*\s*$")


#: what the person hears instead of their own command read back: nothing was done (no tool ran), and it says so
ECHO_LINE = "I couldn't do that, so nothing has changed."
_ECHO_VERBS = ("turn", "switch", "set", "make", "put", "dim", "brighten")
_ECHO_VERB = r"(?:turn|switch|set|make|put|dim|brighten)"
#: a device / climate unit named (after the command verb, so the verb "switch" is never its own device)
_ECHO_DEVICE_RE = re.compile(
    r"\b(?:lights?|lamps?|switch(?:es)?|plugs?|fans?|heaters?|heating|cooling|air[\s-]?con\w*|thermostat|temperature)\b"
    r"|(?<![a-z0-9])a[./]?c(?![a-z0-9])", re.IGNORECASE)
_ECHO_PRONOUN_RE = re.compile(r"\b(?:it|them)\b", re.IGNORECASE)
#: what a device command read back with "it" changes ("Turn it off.", "Make it cooler.")
_ECHO_CHANGE_RE = re.compile(r"\b(?:on|off|warmer|cooler|hotter|colder|degrees?)\b", re.IGNORECASE)
_ECHO_USER_RE = re.compile(
    r"^\s*(?:(?:please|zoe|hey|ok|okay|can you|could you|would you|will you)[,\s]+)*" + _ECHO_VERB + r"\b", re.IGNORECASE)
#: one short imperative sentence: a command verb, no other sentence, no question mark
_ECHO_REPLY_RE = re.compile(r"^\s*(?:please\s+)?" + _ECHO_VERB + r"\b[^.!?\n]{0,80}[.!]?\s*$", re.IGNORECASE)
_ECHO_LEAD_RE = re.compile(r"^\s*(?:please\s*)?([a-z]*)$", re.IGNORECASE)


def _remembered_device() -> bool:
    """Is "it" a device this turn's person really controlled in this conversation (``conversation_context``)? Never raises."""
    try:
        import conversation_context     # already loaded by the chat route / intent router; asked only on a verb-led "it" turn

        return bool(conversation_context.recall_device()[0])
    except Exception:  # noqa: BLE001
        return False


def user_gave_device_command(user_text: str) -> bool:
    """Were the person's words a device command ("turn off the AC"; "make it cooler" while "it" is a device)? Pure but for the
    one "it" lookup, which only a verb-led turn saying "it"/"them" and naming no device makes."""
    m = _ECHO_USER_RE.match(user_text or "")
    if not m:
        return False
    rest = user_text[m.end():]
    if _ECHO_DEVICE_RE.search(rest):
        return True
    return bool(_ECHO_PRONOUN_RE.search(rest)) and _remembered_device()


def _reply_reads_back(reply: str) -> bool:
    """Is ``reply`` one short imperative naming a device ("Turn on the Study Air Conditioner.") or "it" with an on/off /
    temperature change ("Turn it off.", "Make it cooler.")? Pure."""
    m = _ECHO_REPLY_RE.match(reply or "")
    if not m:
        return False
    rest = re.sub(r"^\s*(?:please\s+)?[a-z]+", "", reply, count=1, flags=re.IGNORECASE)
    return bool(_ECHO_DEVICE_RE.search(rest) or (_ECHO_PRONOUN_RE.search(rest) and _ECHO_CHANGE_RE.search(rest)))


def is_command_echo(reply: str, user_text: str) -> bool:
    """Is ``reply`` only a device command read back to someone who gave one?"""
    return bool(_reply_reads_back(reply) and user_gave_device_command(user_text))


def _could_still_echo(text: str) -> bool:
    """Could this reply LEAD still turn out to be a command read back (so it is held)? Pure."""
    lead = _ECHO_LEAD_RE.match(text or "")
    if lead and (not lead.group(1) or any(v.startswith(lead.group(1).lower()) for v in _ECHO_VERBS + ("please",))):
        return True
    return bool(_ECHO_REPLY_RE.match(text or ""))


def guard_echo_text(reply: str, user_text: str, *, acted: bool = False) -> str:
    """The one-shot echo net (``acted``: a tool / write ran this turn, so nothing is replaced). Never raises."""
    try:
        if acted or not enabled() or not is_command_echo(reply, user_text):
            return reply
        logger.warning("COMMAND_ECHO_BLOCKED replaced=True")
        return ECHO_LINE
    except Exception:  # noqa: BLE001
        return reply


async def _echo_stream(inner: AsyncIterator[str]) -> AsyncIterator[str]:
    """Hold the reply only while it could still be a command read back; a tool sentinel (a tool ran) releases everything."""
    held: list[str] = []
    passing = False
    try:
        async for delta in inner:
            if passing:
                yield delta
                continue
            if delta.startswith("__TOOL__:"):
                passing = True              # a tool ran this turn: the reply is about what it did, never replaced here
                for d in held:
                    yield d
                held.clear()
                yield delta
                continue
            if delta.startswith("__THINKING__:"):
                yield delta
                continue
            held.append(delta)
            if not _could_still_echo("".join(held)):
                passing = True
                for d in held:
                    yield d
                held.clear()
        if held:
            text = "".join(held)
            if _reply_reads_back(text):
                logger.warning("COMMAND_ECHO_BLOCKED replaced=True")
                yield ECHO_LINE
            else:
                for d in held:
                    yield d
    except Exception:
        for d in held:                       # the brain failed mid-stream: what was held is released as it came
            yield d
        raise
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()


def enabled() -> bool:
    """``ZOE_TOOL_TEXT_GUARD`` - default ON; ``0|false|no|off`` disables. Read per call."""
    return (env_str("ZOE_TOOL_TEXT_GUARD", "") or "").strip().lower() not in {"0", "false", "no", "off"}


def classify_lead(text: str) -> str:
    """``call`` (the reply opens ``name(``), ``undecided`` (it still could) or ``prose``. Pure."""
    if _LEAD_CALL_RE.match(text):
        return "call"
    if _LEAD_UNDECIDED_RE.match(text):
        return "undecided"
    return "prose"


def clean_reply(text: str) -> str:
    """``text`` with its call lines and fences dropped when it OPENS with call syntax; the honest line when nothing is left;
    ``text`` unchanged otherwise. Pure."""
    if classify_lead(text) != "call":
        return text
    kept = [ln for ln in text.split("\n") if not (_CALL_LINE_RE.match(ln) or _FENCE_LINE_RE.match(ln))]
    rest = "\n".join(kept).strip()
    if rest and classify_lead(rest) == "call":   # an unclosed or multi-line call: still code, never shown
        rest = ""
    return rest or HONEST_LINE


def _log(text: str, out: str) -> None:
    name = re.match(r"^\s*`*\s*(?:```[A-Za-z]*\s*)?(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)", text)
    logger.warning("TOOL_TEXT_BLOCKED tool=%s replaced=%s", name.group(1) if name else "-", out == HONEST_LINE)


def guard_text(reply: str) -> str:
    """The one-shot form. Never raises."""
    try:
        if not reply or not enabled():
            return reply
        out = clean_reply(reply)
        if out != reply:
            _log(reply, out)
        return out
    except Exception:  # noqa: BLE001
        return reply


async def guard_stream(inner: AsyncIterator[str], user_text: str = "") -> AsyncIterator[str]:
    """The streaming form: hold the reply's lead only while it could still be a call (see the module doc). ``user_text``: the
    person's words; a device command among them also holds the reply while it could still be that command read back."""
    if not enabled():
        async for delta in inner:
            yield delta
        return
    if user_gave_device_command(user_text):
        inner = _echo_stream(inner)
    mode = "lead"
    held: list[str] = []
    try:
        async for delta in inner:
            if mode == "pass" or delta.startswith(("__TOOL__:", "__THINKING__:")):
                yield delta
                continue
            held.append(delta)
            if mode == "lead":
                verdict = classify_lead("".join(held))
                if verdict == "prose":
                    mode = "pass"
                    for d in held:      # the deltas exactly as they came
                        yield d
                    held.clear()
                elif verdict == "call":
                    mode = "call"
        if held and mode != "call":
            for d in held:
                yield d
        elif held:
            text = "".join(held)
            out = clean_reply(text)
            if out != text:
                _log(text, out)
            yield out
    except Exception:
        # The brain failed MID-stream: what the guard still holds is text the person was owed before the error (the failover /
        # error handling above decides what happens next, not this filter). A lead not (yet) proven to be a call is released as
        # it came; a proven call is cleaned like any end of stream. Then the error goes on, unchanged.
        if held:
            if mode == "call":
                yield clean_reply("".join(held))
            else:
                for d in held:
                    yield d
            held.clear()
        raise
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()
