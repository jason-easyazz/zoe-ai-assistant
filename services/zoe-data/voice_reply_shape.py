"""Reply shape for speech: a spoken length limit (``ZOE_SPOKEN_MAX_SENTENCES``, default off) and a numbers-only shape log line
(``ZOE_REPLY_SHAPE_LOG``, default on). Owner-approved 2026-12-05 (deep dive: turn taking, section 4).

Spoken length. People answer in about one breath and hand the turn back; Zoe's median brain reply ran 6.6 s on the panel and a
quarter ran past 8 s. With the limit on, a VOICE reply is SPOKEN up to about N sentences (``on`` = 2, or a number); the rest of the
reply still reaches the panel card, the ``done`` line and the saved transcript. A sentence is never cut: the limit counts only
units that end a sentence, so a clause or a long run-on keeps going until its sentence ends. A turn that asks for everything
("read me the whole list", "all the steps", "tell me more") is never limited. Typed chat is never touched (this is the voice
stream loop only).

Shape log. One line per voice reply, integers and yes/no only, never words:
``REPLY_SHAPE sentences=3 questions=1 list=0 markdown=0 chars=212 spoken_chars=140 card_chars=212 spoken_sentences=2 capped=1``.
Stdlib only; never raises.
"""
from __future__ import annotations

import logging
import re

from typed_env import env_bool, env_str

logger = logging.getLogger(__name__)

DEFAULT_ON_SENTENCES = 2

#: the person asked for the whole thing: never limit what is spoken
_WANTS_ALL_RX = re.compile(
    r"\b(?:read\s+(?:me\s+|out\s+|it\s+|them\s+)*(?:the\s+)?(?:whole|all|everything|full|entire|list|recipe|steps?|them|it)|"
    r"tell\s+me\s+(?:all|everything|more|the\s+whole)|all\s+of\s+(?:it|them|the)|everything|the\s+whole|in\s+full|full\s+(?:list|story|recipe|details?)|"
    r"every\s+(?:step|item|one)|step\s+by\s+step|all\s+the\s+(?:steps|items|details|ingredients)|go\s+on|keep\s+going|continue|more\s+detail|in\s+detail|"
    r"explain)\b",
    re.IGNORECASE)
_SENT_END_RX = re.compile(r"[.!?…][\"')\]”’]*$")
_SENT_SPLIT_RX = re.compile(r"[.!?…]+[\"')\]”’]*(?=\s|$)")
_LIST_RX = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+")
_MARKDOWN_RX = re.compile(r"\*\*|__|`|^#{1,6}\s|\[[^\]]+\]\([^)]+\)", re.MULTILINE)


def spoken_limit(user_text: str) -> int:
    """How many sentences to SPEAK on this voice turn; 0 = no limit (flag off, or the person asked for everything)."""
    try:
        raw = (env_str("ZOE_SPOKEN_MAX_SENTENCES", "") or "").strip().lower()
        if raw in ("", "0", "off", "false", "no"):
            return 0
        if raw in ("on", "true", "yes"):
            n = DEFAULT_ON_SENTENCES
        else:
            n = int(raw)
        if n <= 0 or _WANTS_ALL_RX.search(user_text or ""):
            return 0
        return n
    except Exception:  # noqa: BLE001 - an unreadable setting means no limit
        return 0


_FINAL_STOP_RX = re.compile(r"[.!?…]+(?=[\"')\]”’]*$)")


def ends_sentence(unit: str) -> bool:
    """Does this spoken unit end a sentence (so it counts toward the limit)? A unit that ends in an abbreviation ("You'll see Dr.",
    "e.g.", "St.", an initial, "No." before a number) is a FRAGMENT, not a sentence: the voice loop's splitter can cut there, and
    counting it would stop the spoken reply halfway through its sentence. Uses the repo's one abbreviation list (narration_filter)."""
    t = (unit or "").rstrip()
    if not _SENT_END_RX.search(t):
        return False
    try:
        from narration_filter import _is_abbreviation_dot

        m = _FINAL_STOP_RX.search(t)
        if m and _is_abbreviation_dot(t, m):
            return False
    except Exception:  # noqa: BLE001 - no abbreviation check: count it as before
        pass
    return True


def count_sentences(text: str) -> int:
    t = (text or "").strip()
    if not t:
        return 0
    n = len(_SENT_SPLIT_RX.findall(t))
    return n + (0 if _SENT_END_RX.search(t) else 1)


def shape(card: str, spoken: str, spoken_sentences: int, capped: bool) -> dict:
    card = card or ""
    return {
        "sentences": count_sentences(card),
        "questions": card.count("?"),
        "list": int(bool(_LIST_RX.search(card))),
        "markdown": int(bool(_MARKDOWN_RX.search(card))),
        "chars": len(card.strip()),
        "spoken_chars": len((spoken or "").strip()),
        "card_chars": len(card.strip()),
        "spoken_sentences": int(spoken_sentences),
        "capped": int(bool(capped)),
    }


def log_shape(card: str, spoken: str, spoken_sentences: int, capped: bool, *, lane: str = "voice", turn: str = "") -> None:
    """The ``REPLY_SHAPE`` line (``ZOE_REPLY_SHAPE_LOG``, default on). Numbers only."""
    try:
        if not env_bool("ZOE_REPLY_SHAPE_LOG", default=True) or not (card or "").strip():
            return
        s = shape(card, spoken, spoken_sentences, capped)
        logger.info("REPLY_SHAPE lane=%s turn=%s %s", lane, turn or "-", " ".join(f"{k}={v}" for k, v in s.items()))
    except Exception:  # noqa: BLE001
        pass
