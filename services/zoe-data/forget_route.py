"""The ONE place a forget instruction is decided and answered: a forget is never handed to the brain.

The gap it closes (#3156, live 2026-12-26). "forget everything I told you about Yorrin" matched neither the entity forget nor the
topic forget (both knew "everything" and "what I told you", not the two together), so it became an ordinary brain turn. The brain has
no forget tool: it said the notes were removed and nothing had been.

The contract:

* ``decide`` says whether a turn is a forget the forget route owns, and what it names. The detector is
  ``turn_forget.is_forget_instruction``, asked here, and ONLY here, also about the words without their politeness ("could you forget
  that?"), plus ``forget_topic.no_target``; the reading is ``intent_router.detect_intent`` / ``forget_topic.parse``. Every other caller of
  that detector keeps its own rule and adds "or this turn was claimed" (``turn_forget.claimed``): widening the detector itself put
  "could you forget about dinner" off the record.
* ``answer`` runs the EXISTING handlers (``execute_intent``) and always returns a reply for a turn ``decide`` claimed: a handler
  that fails or says nothing becomes the honest unfinished line, a target nobody can name is asked for. Never the brain.
* Caller: ``fast_tiers.resolve`` (``_forget_turn``), first of every tier but the distress hand-off. The voice lane asks for it itself
  (``phase="forget"``) after its identity steps and before everything that could take the words as an answer: the item card, the open
  form, a waiting confirmation, any other question of Zoe's. Those questions are then over (``end_open_questions``).
* "forget that" right after an answer named a note means THAT note (``provenance_answers`` / the tapped row), before anything here.
* A turn claimed here is never picked as what a forget points at: ``turn_forget.claimed`` asks ``decide``. A dismissal is not claimed
  and stays the target: walking past it would erase the fact said before it.

Not claimed, so routed exactly as before: a dismissal ("forget it", "forget about my day"), a bare "forget about Dana" (the router
head decides: "forget about dinner" has the same shape and must erase nothing), "delete that" / "scrap that" (they name no
memory: also said about a list item), a retraction inside a longer turn ("oh forget that, what's the weather"), "don't forget to ...",
questions and reported speech about forgetting, and "forget the milk".
"""
from __future__ import annotations

import logging
import sys
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: slot of a claimed forget with nothing to look up: ``"who"`` (a pronoun) or ``"everything"``
UNRESOLVED = "unresolved"
WHO_REPLY = "Who should I forget about? Give me the name and I'll do it."
EVERYTHING_REPLY = ("I can't forget everything at once, so nothing was changed. "
                    "Tell me one person or thing to forget and I'll do that.")
GUEST_REPLY = "I don't keep memories in guest sessions, so there's nothing for me to forget."
_FORGET_INTENTS = ("memory_forget_entity", "memory_forget_last")


def _drop(store: str, key: Callable) -> Callable:
    return lambda mod, user, session, panel: getattr(mod, store).pop(key(user, session, panel), None)


#: module -> how the question it left open for this member, conversation or panel is ended. Looked up, never imported: a module that is
#: not loaded has asked nothing. (The routines walk and a named note end by themselves: ``fast_tiers._routines_turn_begins`` / the turn count.)
_OPEN_QUESTIONS = (
    ("ask_when_ambiguous", _drop("_PENDING", lambda u, s, p: (u, s))),       # "Which Marisol do you mean?"
    ("voice_enrollment", _drop("_PENDING", lambda u, s, p: u)),              # "Shall I learn your voice?"
    ("transcript_check", _drop("_PENDING", lambda u, s, p: s)),              # the morning "want to look at them?"
    ("transcript_check", _drop("_LISTEN", lambda u, s, p: u)),               # "say it": the next words are the missing word
    ("notification_tail", _drop("_PENDING", lambda u, s, p: s)),             # "you also have 3 notifications"
    ("memories_voice", _drop("_TAPS", lambda u, s, p: p)),                   # a tapped memory waiting for its correction
)


def end_open_questions(user_id: str, session_id: str, panel_id: str = "") -> None:
    """The member said a forget instead of answering: whatever Zoe had asked is over, so a later "yes" or name never answers it. Never raises."""
    for module, end in _OPEN_QUESTIONS:
        mod = sys.modules.get(module)
        if mod is None:
            continue
        try:
            end(mod, (user_id or "").strip(), (session_id or "").strip(), (panel_id or "").strip())
        except Exception as exc:  # noqa: BLE001
            logger.warning("forget_route could not end an open question (%s): %s", module, type(exc).__name__)


def decide(text: str) -> Optional[Any]:
    """The forget intent this turn is, or None when the forget route does not own it. Pure; never raises."""
    try:
        import forget_topic
        import turn_forget
        from conversation_cues import strip_command_filler

        bare = strip_command_filler(text or "")
        target = forget_topic.no_target(bare)
        if not (target or turn_forget.is_forget_instruction(text) or turn_forget.is_forget_instruction(bare)):
            return None
        import fast_tiers
        from intent_router import Intent, detect_intent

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
