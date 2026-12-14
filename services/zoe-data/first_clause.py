"""The reply's FIRST clause may leave the stream filters before its sentence ends - flag ``ZOE_FIRST_CLAUSE_RELEASE`` (default off).

Deep dive 2026-12-05 (first sound, fix 3): every sentence-level stream filter (narration stripper, reply polish, write-claim guard)
waits for the reply's whole first sentence, so the voice loop can only start speaking once that sentence is decoded (p50 ~550 ms
of decode on a cache hit). The voice loop's clause cut (``ZOE_FIRST_SOUND_CLAUSE``) was worth ~70 ms because nothing upstream
ever handed it half a sentence. With this flag the three filters release the reply's first CLAUSE as soon as it is complete;
every later unit stays sentence-level.

A first clause (``clause_end``) is the text up to the first comma, semicolon or dash that is FOLLOWED BY WHITESPACE, inside the
reply's first sentence, with at least ``MIN_CHARS`` characters and ``MIN_WORDS`` words, never right after a word with a digit in
it ("on the 3rd, 4th"), an abbreviation or an initial, never inside an open quote or bracket, never carrying markup characters
(tool syntax, markdown), and never holding a word the write-claim guard's lexicon treats as a claim verb, promise verb or claim
phrase (``write_claim_guard.has_claim_token``). The same rule is used by every filter, so they agree on the cut.

Each filter keeps its own whole-sentence judgement: the clause is released as a HEAD and the sentence is still judged whole when
it ends; only the part after the head is changed if anything is. The joined text is identical to the flag-off text for every
reply the filters would not have rewritten (tests/test_first_clause_release.py). Stdlib only.
"""
from __future__ import annotations

import re

from typed_env import env_bool

FLAG = "ZOE_FIRST_CLAUSE_RELEASE"
MIN_CHARS = 24
MIN_WORDS = 4

_MARK_RE = re.compile(r"([,;—–]|(?<=\s)-{1,2})(\s)")
_MARKUP_RE = re.compile(r"[<>{}\[\]`*#|_\\]|__TOOL__|__THINKING__|__UI__|https?:|\(\s*\)")
_SENT_END_RE = re.compile(r"[.!?…]+[\"')\]]*(?=\s)|\n")
_ABBREVIATIONS = frozenset({"mr", "mrs", "ms", "mx", "dr", "prof", "sr", "jr", "st", "mt", "ft", "vs", "etc", "e.g", "i.e",
                            "approx", "inc", "ltd", "dept", "a.m", "p.m", "no"})


def enabled() -> bool:
    """``ZOE_FIRST_CLAUSE_RELEASE`` - default OFF. Per-call env read."""
    return env_bool("ZOE_FIRST_CLAUSE_RELEASE", default=False)


def _word_before(text: str, idx: int) -> str:
    j = idx
    while j > 0 and not text[j - 1].isspace():
        j -= 1
    return text[j:idx].strip("\"'“”‘’()")


def _is_abbreviation(word: str) -> bool:
    w = word.lower().rstrip(".")
    return bool(w) and (w in _ABBREVIATIONS or (len(w) == 1 and w.isalpha()) or ("." in w and len(w) <= 5))


def _balanced(prefix: str) -> bool:
    return (prefix.count('"') % 2 == 0 and prefix.count("“") == prefix.count("”")
            and prefix.count("(") <= prefix.count(")"))


def clause_end(text: str) -> int:
    """Index just past the whitespace that follows the first qualifying clause mark of ``text`` (the reply so far, from its very
    start), or -1 when there is none YET (or the first sentence ends first). Pure; never raises."""
    try:
        if not text or not text.strip():
            return -1
        lead = len(text) - len(text.lstrip())
        for m in _MARK_RE.finditer(text, lead):
            prefix = text[lead:m.start(2)]
            body = prefix.strip()
            if _SENT_END_RE.search(text, lead, m.start(1)):
                return -1                    # the first sentence ended before any clause: sentence-level as before
            if len(body) < MIN_CHARS or len(body.split()) < MIN_WORDS:
                continue
            word = _word_before(text, m.start(1))
            if any(ch.isdigit() for ch in word) or _is_abbreviation(word) or not _balanced(body):
                continue
            if _MARKUP_RE.search(body):
                return -1                    # markup in the opening: never released early
            if _has_claim_token(body):
                return -1                    # a claim may be starting: the claim guard must see the whole unit
            return m.end(2)
        return -1
    except Exception:  # noqa: BLE001 - a helper must never break a stream: no early release
        return -1


def _has_claim_token(text: str) -> bool:
    try:
        import write_claim_guard

        return write_claim_guard.has_claim_token(text)
    except Exception:  # noqa: BLE001 - unknown = assume a claim (no early release)
        return True
