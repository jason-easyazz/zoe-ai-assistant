"""The ONE place a forget instruction is decided and answered: a forget is never handed to the brain.

The gap it closes (#3156, live 2026-12-26). "forget everything I told you about Yorrin" matched neither the entity forget nor the
topic forget (both knew "everything" and "what I told you", not the two together), so it became an ordinary brain turn. The brain has
no forget tool: it said the notes were removed and nothing had been.

The contract:

* ``decide`` says whether a turn is a forget the forget route owns, and what it names. It adds no wording of its own: the detector is
  ``turn_forget.is_forget_instruction`` and the reading is ``intent_router.detect_intent`` / ``forget_topic.parse``.
* ``answer`` runs the EXISTING handlers (``execute_intent``) and always returns a reply for a turn ``decide`` claimed: a handler
  that fails or says nothing becomes the honest unfinished line, a target nobody can name is asked for. Never the brain.
* Callers: ``fast_tiers.resolve`` (every channel), and the voice lane after its identity gate (``forget_after_scope``), before any
  card, keyword or public answer of its own.
* A turn claimed here is never picked as what a forget points at: ``turn_forget.never_a_target`` asks the same detector.

Not claimed, so routed exactly as before: a dismissal ("forget it", "forget about my day"), a bare "forget about Dana" (the router
head decides: "forget about dinner" has the same shape and must erase nothing), "delete that" / "scrap that" (they name no
memory: also said about a list item), a retraction inside a longer turn ("oh forget that, what's the weather"), "don't forget to ...",
questions and reported speech about forgetting, and "forget the milk".
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: slot of a claimed forget with nothing to look up: ``"who"`` (a pronoun) or ``"everything"``
UNRESOLVED = "unresolved"
WHO_REPLY = "Who should I forget about? Give me the name and I'll do it."
EVERYTHING_REPLY = ("I can't forget everything at once, so nothing was changed. "
                    "Tell me one person or thing to forget and I'll do that.")
GUEST_REPLY = "I don't keep memories in guest sessions, so there's nothing for me to forget."
_FORGET_INTENTS = ("memory_forget_entity", "memory_forget_last")


def decide(text: str) -> Optional[Any]:
    """The forget intent this turn is, or None when the forget route does not own it. Pure; never raises."""
    try:
        import turn_forget

        if not turn_forget.is_forget_instruction(text):
            return None
        import fast_tiers
        import forget_topic
        from conversation_cues import strip_command_filler
        from intent_router import Intent, detect_intent

        bare = strip_command_filler(text or "")
        target = forget_topic.no_target(bare)
        if target:
            return Intent("memory_forget_entity", {UNRESOLVED: target})
        found = detect_intent(text, log_miss=False)
        if found is not None and found.name in _FORGET_INTENTS:
            if found.name == "memory_forget_last" and not fast_tiers._explicit_forget(bare):
                return None                                    # "delete that": the router head's call, as before
            if found.slots.get("name") and not forget_topic.quantified(bare):
                return None                                    # "forget about Dana" is also "never mind Dana": the head's call, as before
            return found
        topic = forget_topic.parse(bare)                       # another keyword inside the topic claimed the words
        return Intent("memory_forget_entity", {"topic": topic}) if topic else None
    except Exception as exc:  # noqa: BLE001 - deciding must never break a turn
        logger.warning("forget_route decide failed: %s", type(exc).__name__)
        return None


async def answer(text: str, user_id: str, *, speaker_verified: Optional[bool] = None, lane: str = "") -> Optional[Any]:
    """The forget route's ``DispatchResult`` for ``text``, or None when ``decide`` does not claim it. Never raises."""
    intent = decide(text)
    if intent is None:
        return None
    import expert_dispatch
    import forget_topic

    slots = intent.slots or {}
    kind = slots.get(UNRESOLVED) or ("last" if intent.name == "memory_forget_last" else "topic" if slots.get("topic") else "name")
    reply, outcome = "", "answered"
    try:
        from memory_service import is_guest_memory_user

        if speaker_verified is False:
            from provenance_answers import UNVERIFIED_SPEAKER_REPLY

            reply, outcome = UNVERIFIED_SPEAKER_REPLY, "unverified"
        elif slots.get(UNRESOLVED):
            reply = GUEST_REPLY if is_guest_memory_user(user_id) else WHO_REPLY if kind == "who" else EVERYTHING_REPLY
            outcome = "no_target"
        else:
            import intent_router

            reply = (await intent_router.execute_intent(intent, user_id) or "").strip()
    except Exception as exc:  # noqa: BLE001 - a failed forget is said, never handed to a model that would call it done
        logger.warning("forget_route handler failed: %s", type(exc).__name__)
        reply = ""
    if not reply:
        reply, outcome = forget_topic.UNFINISHED_REPLY, "unfinished"
    logger.info("FORGET_ROUTE lane=%s kind=%s outcome=%s", lane or "-", kind, outcome)       # never the words
    return expert_dispatch.DispatchResult(domain="memory", reply=reply, intent=intent.name, tier="forget_route")
