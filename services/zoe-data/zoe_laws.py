"""Zoe's laws as ids the floors cite, and the ONE place a law refusal is recorded (issue #3157, first step).

The owner accepted the five laws' wording on 2026-12-21 (ticket 3108); they are not all built. This table holds only the laws a
fixed check in this repo enforces today, so citing a law here means code stops her, not a hope. A floor that refuses because of a
law calls ``record_refusal(law_id, code)``: one log line of closed codes, never the words of the turn (the same rule as every other
floor's line). The sentence the person hears is the floor's own fixed text (lexicon data, per language), never model-written.

Add a row only together with the check that enforces it. Stdlib only; never raises.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Law:
    id: str
    name: str
    text: str
    codes: frozenset   # the closed reason codes a refusal under this law may carry


LAWS: dict[str, Law] = {
    "L2": Law(
        id="L2",
        name="Truth and forgetting",
        text="Zoe never tells anyone something she knows or believes to be false.",
        codes=frozenset({"relay_untrue", "relay_cover_story"}),
    ),
}


def record_refusal(law_id: str, code: str) -> bool:
    """Log one refusal: ``LAW_REFUSAL law=<id> code=<code>``. An unknown law or code is logged as ``other`` (the line stays closed).
    True when both were known. Never raises."""
    try:
        law = LAWS.get(law_id)
        known = bool(law and code in law.codes)
        logger.info("LAW_REFUSAL law=%s code=%s", law.id if law else "other", code if known else "other")
        return known
    except Exception:  # noqa: BLE001 - a record must never stop a turn
        return False
