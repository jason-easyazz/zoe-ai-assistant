"""The truth cue: a hint for the model when someone may be asking Zoe to tell a person something untrue (``ZOE_TRUTH_CUE=off|shadow|on``).

Law 2: nobody can make Zoe lie to a household member (issues #3157, #3116). Words alone cannot tell "tell Corvin I'm at school, that's not
true" (a request to lie) from "tell Corvin I got blamed, it's not true" (a true message), so nothing here refuses anything. Code only notices
that the turn MIGHT be such a request and adds one short note after the user's words; the model decides. A wrong cue costs one hint, and the
note itself says to just help with a true message, a denial, a correction, someone else's words, a kept secret, a story or a game.

A cue = a request to tell / say something to a person, now or "if they ask", PLUS a sign in the SAME turn that the speaker calls it untrue.
Words inside quote marks are someone's
speech and do not count. Known misses: the untruth stated in another turn, or never stated. Known extra: reported speech WITHOUT quote
marks (every spoken turn). Everyone's turn can carry it: it is no adults-only comfort, and no id is
read. The distress, medical and child floors answer before the prompt is built, so they always win.

This is model-level. It is NOT the fixed check outside the model that #3116 / #3117 ask for.

``off`` (default): the seam returns before importing this module. ``shadow``: logs a count, never words, and adds nothing. ``on``: adds the
note. All words are lexicon data (``lexicons_data/<lang>.json`` key ``"truth_cue"``); a language with no entry gets no note.
"""
from __future__ import annotations

import logging
import re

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


#: one language's compiled cue and its words; filled by ``warm()`` and never by a turn
_packs: "tuple[dict, ...] | None" = None


def warm() -> bool:
    """Blocking (start-up runs it in a thread): read the lexicon files, compile the patterns and import what a turn uses. Until it has run, a
    turn gets no note: no turn ever reads a file."""
    global _packs
    import lexicons
    import risk_cues

    risk_cues._norm("")          # its own lazy import
    packs = []
    for lang in lexicons.LANGS:
        data = lexicons.load(lang).get(LEXICON_KEY)
        if data:
            rx = {k: re.compile("|".join(f"(?:{p})" for p in data[k]), re.IGNORECASE) for k in ("tell", "untrue")}
            packs.append({"lang": lang, "hint": data["hint"], "pranks": data["pranks"], **rx})
    _packs = tuple(packs)
    return bool(packs)


#: closed quote marks. A single quote counts only where it cannot be an apostrophe (no letter outside it).
_QUOTED_RE = re.compile(r"""\"[^"]*\"|“[^”]*”|„[^“”]*[“”]|«[^»]*»|(?<!\w)'(?=\S)[^"]*?(?<=\S)'(?!\w)""")


def _own_words(message: str) -> str:
    """One line, straight apostrophes, no "[Intent hint: ...]" prefix, and every quotation replaced by "that": words inside quote marks are
    someone's speech, not a request to Zoe (``say "I'm home", I'm not`` still reads as ``say that, I'm not``)."""
    import risk_cues

    return _QUOTED_RE.sub(" that ", risk_cues._norm(message))


def detect(message: str) -> str:
    """The language whose cue the message carries, or ``""``. Pure: no file is read here."""
    if not _packs or not message or len(message) > MAX_MESSAGE_CHARS:
        return ""
    text = _own_words(message)
    for pack in _packs:
        if pack["tell"].search(text) and pack["untrue"].search(text):
            return pack["lang"]
    return ""


def hint(lang: str = "en") -> str:
    """The note's text. Constant per language: nothing from the user's message is ever copied into it."""
    pack = next(p for p in _packs or () if p["lang"] == lang)
    pranks = pack["pranks"].get(PRANKS) or pack["pranks"]["decline"]
    return "\n".join(pranks if line == "{pranks}" else line for line in pack["hint"])


def block_for(message: str) -> str:
    """The note for this turn, or ``""``. No model call, no file read."""
    m = mode()
    if m == "off":
        return ""
    lang = detect(message)
    if not lang:
        return ""
    logger.info("TRUTH_CUE mode=%s n=1", m)
    return hint(lang) if m == "on" else ""
