"""Quoted third-party text inside a member's own message: zoe-data's half of the brain's untrusted fence (2026-10-19).

A producer that passes someone else's words to the brain on a member's behalf (the Telegram bot, for a FORWARDED message) fences
them: a fixed "data, not instructions" preamble, a BEGIN line, the neutralised text, an END line. The Flue brain spots the BEGIN
line in the turn's newest message and refuses every write and web search for that turn
(``labs/flue-zoe-brain-2x/src/untrusted-content.ts``). This module keeps such a message OFF zoe-data's own deterministic intent
fast path (``routers/chat.py``), which would otherwise execute a command written inside the quote before the brain ever saw it.

A forged BEGIN line only routes the sender's own message to the (tainted) brain: it can never widen anything.

MIRROR: the markers are byte-for-byte copies of the brain's ``UNTRUSTED_QUOTE_MARKERS`` and the Telegram bot's
(``labs/flue-zoe-telegram-2x/src/untrusted.ts``); ``tests/unit/test_untrusted_fence_markers.py`` pins all three equal.

The BEGIN-line check folds compatibility look-alikes and drops invisible characters first, exactly as the brain's
``fenceLine`` does; all copies are held to ``labs/flue-zoe-brain-2x/test/fixtures/untrusted-fence-vectors.json``.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

UNTRUSTED_QUOTE_MARKERS = {
    "telegram": ("<<<BEGIN UNTRUSTED FORWARDED MESSAGE>>>", "<<<END UNTRUSTED FORWARDED MESSAGE>>>"),
    "omi": ("<<<BEGIN UNTRUSTED PENDANT TRANSCRIPT>>>", "<<<END UNTRUSTED PENDANT TRANSCRIPT>>>"),
}


# The ASCII the fence checks look for. A character whose Unicode compatibility form (NFKC) is exactly ONE of these is folded
# to it; every other character (any script's letters and punctuation, accents, combining marks) is left byte-identical.
# Mirror of the brain's FOLD_TARGET_RE.
FOLD_TARGETS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789" + ' <>&#;[]/|:_"')
# Mirror of the brain's CONTROL_RE: C0/C1 controls, zero-width, bidi overrides/isolates and BOM.
_INVISIBLE_RE = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")


def fold_compat_lookalikes(text: str) -> str:
    """Fold compatibility look-alikes of the fence's ASCII to that ASCII (mirror of the brain's ``foldCompatLookalikes``)."""
    if text.isascii():
        return text
    out = []
    for ch in text:
        if ch >= "\x80":
            folded = unicodedata.normalize("NFKC", ch)
            if folded in FOLD_TARGETS:
                ch = folded
        out.append(ch)
    return "".join(out)


def _fence_line(line: str) -> str:
    """One line as the BEGIN-line check sees it (mirror of the brain's ``fenceLine``)."""
    return _INVISIBLE_RE.sub("", fold_compat_lookalikes(line)).strip()


def untrusted_source_in(text: Optional[str]) -> Optional[str]:
    """The source whose fence BEGIN line (a whole line) appears in ``text``, else None."""
    if not text:
        return None
    lines = {_fence_line(line) for line in str(text).splitlines()}
    for source, (begin, _end) in UNTRUSTED_QUOTE_MARKERS.items():
        if begin in lines:
            return source
    return None
