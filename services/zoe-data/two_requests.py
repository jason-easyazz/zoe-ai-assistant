"""Two requests in one sentence: "add milk to the shopping list and what's on tomorrow".

The voice fast paths each take a whole utterance as ONE request. A command with a second, separate request riding on it lost the
second half without a word: the list add made "what's on tomorrow" an item and the item check threw it away; a reminder took it
into its title; "turn off the light and turn on the porch light" turned one light off; a timer with a question said "You have no
timers running."; a light with a question was refused as a schedule. ``split`` finds where a FAST-PATH COMMAND (a list add, a
reminder, a timer, a home command) ends and a separate request (a question, or another command addressed to Zoe) begins, so the
voice turn can run each part as its own turn and answer both, in order (``routers.voice_tts._two_requests_turn``).

What is NOT a second request (one turn, today's behaviour, byte for byte):
  * more of the same command: "add milk and eggs", "turn off the kitchen and lounge lights", "remind me to call mum and dad";
  * a reminder's or timer's own words: "remind me to turn off the oven and lock the door" is one reminder with two tasks (a home
    verb after a reminder is the reminder's body, never a command now); only a question or a command that can only be meant for
    Zoe ("remind me", "set a timer", "add ... to the ... list") ends a reminder;
  * a part that points back at the first ("turn off the lights and do it tomorrow", "... then show me what's on it"): it is
    about the same thing, and cut off on its own its "it" would mean nothing;
  * "put the kettle on and set a timer": "put" is a list add only when a list is named;
  * an utterance that does not START with one of the four commands (a question first goes to whoever answers questions: the
    brain holds every tool and answers a compound itself).

Pure: no I/O, no flags (the caller reads ``ZOE_TWO_REQUESTS``).
"""
from __future__ import annotations

import re

MAX_PARTS = 3

_LEAD = r"(?:(?:hey\s+)?zoe[,\s]+)?(?:(?:please|ok(?:ay)?|so|also|and|now)[,\s]+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"

# What the utterance's FIRST request is. Each is a fast path today (Skybridge / the intent router / the smart-home resolver).
_FIRST = {
    "list_add": re.compile(_LEAD + r"(?:add|put|pop|stick|chuck)\s+(?!(?:a|an|me\s+a)\s+reminder\b)\S"),
    "reminder": re.compile(_LEAD + r"(?:remind\s+(?:me|us)\b|(?:set|create|make|add)\s+(?:a|an|me\s+a)\s+reminder\b)"),
    "timer": re.compile(_LEAD + r"(?:set|start)\s+(?:(?:a|an|the|me\s+a)\s+)?(?:[\w-]+\s+){0,3}?timer\b"),
    "home": re.compile(_LEAD + r"(?:turn|switch|dim|brighten|lock|unlock)\b"),
}

# Where one request may end and the next begin: "and", "and then", "also", "then", a comma, or a sentence break.
_JOINER = re.compile(r"(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s+(?=(?:then|also|plus)\s))(?:(?:then|also|plus)\s+)?|[.?!;]+\s+")

# A question: a wh-word, or an auxiliary straight before its subject ("is it", "do i", "can you"). An item never opens this way
# ("can of beans" is not "can you"; "what" is never a shopping item).
_QUESTION = re.compile(
    r"(?:what|whats|what's|how|hows|how's|when|whens|when's|where|wheres|where's|who|whos|who's|whose|why|which)\b"
    r"|(?:do|does|did|don't|dont)\s+(?:you|i|we|they|he|she)\b"              # never "do it tomorrow": an order about the command
    r"|(?:is|isn't|isnt|are|aren't|was|were)\s+(?:you|i|we|it|there|they|he|she|my|our|the|any|anything|anyone)\b"
    r"|(?:can|could|will|would|should|shall)\s+(?:you|i|we|it|there|they)\b|am\s+i\b")

# The second part points BACK at the first ("... and do it tomorrow", "... then show me what's on it", "... and remind me about
# it"): one request about the same thing, never a separate one (cut off, "it" would mean nothing).
_BACK_REFERENCE = re.compile(
    r"\b(?:on|in|to|of|from|with|about|for|do|does|did|show|read|check|cancel|delete|remove|change|move|make|undo|keep)\s+"
    r"(?:it|them|that|those|this|these)\b")

# A timing / modifier clause with no verb of its own ("wait until tomorrow", "can you wait until tomorrow", "in an hour", "at 5",
# "after dinner", "do it at six"): it changes WHEN the first request happens, so it is never a separate request.
_MODIFIER = re.compile(
    r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:(?:wait|hold\s+off|delay|postpone|leave\s+it|do\s+(?:it|that|this))\b"
    r"|(?:in|at|after|before|until|till|by|for|within|around|tomorrow|tonight|later|today|this|next|every|once|when)\s+(?!you\b)\S)")

# A command that can only be meant for Zoe, whatever came before it.
_ZOE_COMMAND = re.compile(
    _LEAD + r"(?:remind\s+(?:me|us)\s+(?:to|about|at|in|on|tomorrow|tonight|next|this|every)\s+\S|set\s+(?:(?:a|an|the|me\s+a)\s+)?(?:[\w-]+\s+){0,2}?(?:timer|alarm|reminder)\b"
    r"|start\s+(?:a|an|the)\s+(?:[\w-]+\s+){0,2}?timer\b"
    r"|(?:add|put)\s+.+\s(?:to|on|onto)\s+(?:the|my|our|a)\s+(?:[\w'-]+\s+){0,3}?list\b)")

# A home command ("turn on the porch light", "switch the fan off", "lock the front door", "dim the lounge lamp").
_HOME_COMMAND = re.compile(_LEAD + r"(?:turn|switch)\s+(?:on|off|up|down|the|my|all|every)\b|" + _LEAD
                           + r"(?:dim|brighten|lock|unlock)\s+(?:the|my|all)\b")

# Any other command verb, counted only once a list add has named its list ("... to the shopping list and play some jazz"):
# before the list is named, "add bread and play dough" is two items.
_ANY_COMMAND = re.compile(
    _LEAD + r"(?:turn|switch|set|start|stop|pause|resume|play|cancel|show|tell|read|lock|unlock|dim|brighten|open|close|"
    r"remind|add|put|remove|delete|clear|create|make|send|text|message|call|email|book|schedule|find|search|look)\b")

# A list add has named its list: "... to the shopping list", "... on my to do list", "... to shopping".
_LIST_NAMED = re.compile(r"\b(?:to|on|onto|in)\s+(?:the|my|our|a)?\s*(?:[\w'-]+\s+){0,3}?list$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("’", "'")).strip()


_LIST_WORD = re.compile(r"\blist\b")
_ADD_VERB = re.compile(_LEAD + r"add\b")


def first_command(text: str) -> str:
    """The fast-path command the utterance opens with ("list_add" / "reminder" / "timer" / "home"), or "" for none. "put / pop
    / stick" is a list add only when a list is named ("put the kettle on" is not)."""
    low = _norm(text).lower()
    for kind, rx in _FIRST.items():
        if rx.match(low):
            if kind == "list_add" and not _ADD_VERB.match(low) and not _LIST_WORD.search(low):
                return ""
            return kind
    return ""


def _starts_new_request(kind: str, head: str, tail: str) -> bool:
    """Whether ``tail`` (lower-cased, after a joiner) is a separate request after a ``kind`` command whose words so far are ``head``."""
    if _BACK_REFERENCE.search(tail) or _MODIFIER.match(tail):
        return False
    if kind == "reminder" and _ZOE_COMMAND.match(tail) and not _QUESTION.match(tail) and re.search(r"\bto\s+\S", head):
        return False                       # "remind me tomorrow to turn off the oven and set a timer ...": inside the reminder's task
    if _QUESTION.match(tail) or _ZOE_COMMAND.match(tail):
        return True
    if kind == "reminder":
        return False                       # anything else is the reminder's own words ("... and lock the door")
    if _HOME_COMMAND.match(tail):
        return True
    return kind == "list_add" and bool(_LIST_NAMED.search(head)) and bool(_ANY_COMMAND.match(tail))


def split(text: str) -> list[str]:
    """``text`` cut into its separate requests (at most ``MAX_PARTS``), or ``[]`` when it is one request (the usual case).

    >>> split("add milk to the shopping list and what's on tomorrow")
    ['add milk to the shopping list', "what's on tomorrow"]
    >>> split("add milk and eggs")
    []
    """
    clean = _norm(text)
    kind = first_command(clean)
    if not kind:
        return []
    low = clean.lower()
    for m in _JOINER.finditer(low):
        head, tail = clean[:m.start()].strip(" ,"), clean[m.end():].strip()
        if not head or not tail or first_command(head) != kind:
            continue
        if not _starts_new_request(kind, low[:m.start()].strip(" ,"), low[m.end():].strip()):
            continue
        if len(head.split()) < 2:
            continue
        rest = split(tail) if first_command(tail) else []
        parts = [head] + (rest or [tail])
        return parts[:MAX_PARTS - 1] + [" ".join(parts[MAX_PARTS - 1:])] if len(parts) > MAX_PARTS else parts
    return []
