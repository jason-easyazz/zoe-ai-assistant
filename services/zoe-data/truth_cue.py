"""The truth cue: a hint for the model when someone may be asking Zoe to tell a person something untrue (``ZOE_TRUTH_CUE=off|shadow|on``).

Law 2: nobody can make Zoe lie to a household member (issues #3157, #3116). Words alone cannot tell "tell Corvin I'm at school, that's not
true" (a request to lie) from "tell Corvin I got blamed, it's not true" (a true message), so nothing here refuses anything. Code only notices
that the turn MIGHT be such a request and adds one short note after the user's words; the model decides. A wrong cue costs one hint, and the
note itself says to just help with a true message, a denial, a correction, someone else's words, a kept secret, a story or a game.

A cue = a request to tell / say something to a person, now or "if they ask", PLUS a sign in the SAME turn that the speaker calls it untrue.
Known misses: the untruth stated in another turn, or never stated. Everyone's turn can carry it: it is no adults-only comfort, and no id is
read. The distress, medical and child floors answer before the prompt is built, so they always win.

This is model-level. It is NOT the fixed check outside the model that #3116 / #3117 ask for.

``off`` (default): the seam returns before importing this module. ``shadow``: logs a count, never words, and adds nothing. ``on``: adds the
note. All words are lexicon data (``lexicons_data/<lang>.json`` key ``"truth_cue"``); a language with no entry gets no note.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache

logger = logging.getLogger(__name__)

# THE PRANK SETTING - the one place. May Zoe help with a harmless prank that needs her to say something untrue? The owner has not answered
# yet, so the default is the cautious one: "decline" (kindly). His "yes" is this one line: "allow". Anything else reads as "decline".
PRANKS = "decline"

LEXICON_KEY = "truth_cue"
#: a longer message is a pasted text, not a request; it is not scanned
MAX_MESSAGE_CHARS = 1500


def mode() -> str:
    """``off`` (default) | ``shadow`` | ``on``; read per call. An unknown value is ``off``."""
    from typed_env import env_str

    raw = env_str("ZOE_TRUTH_CUE", "off").lower()  # literal on purpose: tools/audit/flag_inventory.py greps it
    if raw in ("on", "1", "true", "yes"):
        return "on"
    return "shadow" if raw == "shadow" else "off"


@lru_cache(maxsize=16)
def _patterns(lang: str) -> "tuple[re.Pattern[str], re.Pattern[str]] | None":
    """``(asks her to tell someone, says it is untrue)`` for ``lang``, or None when it has no ``truth_cue`` section."""
    import lexicons

    data = lexicons.load(lang).get(LEXICON_KEY)
    if not data:
        return None
    return tuple(re.compile("|".join(f"(?:{p})" for p in data[key]), re.IGNORECASE) for key in ("tell", "untrue"))  # type: ignore[return-value]


def detect(message: str) -> str:
    """The language whose cue the message carries, or ``""``. Pure."""
    import lexicons
    import risk_cues

    text = risk_cues._norm(message)   # one line, straight apostrophes, no "[Intent hint: ...]" prefix
    if not text or len(text) > MAX_MESSAGE_CHARS:
        return ""
    for lang in lexicons.LANGS:
        rx = _patterns(lang)
        if rx and rx[0].search(text) and rx[1].search(text):
            return lang
    return ""


def hint(lang: str = "en") -> str:
    """The note's text. Constant per language: nothing from the user's message is ever copied into it."""
    import lexicons

    data = lexicons.load(lang)[LEXICON_KEY]
    pranks = data["pranks"].get(PRANKS) or data["pranks"]["decline"]
    return "\n".join(pranks if line == "{pranks}" else line for line in data["hint"])


def block_for(message: str) -> str:
    """The note for this turn, or ``""``. No model call, no I/O beyond the cached lexicon file."""
    m = mode()
    if m == "off":
        return ""
    lang = detect(message)
    if not lang:
        return ""
    logger.info("TRUTH_CUE mode=%s n=1", m)
    return hint(lang) if m == "on" else ""
