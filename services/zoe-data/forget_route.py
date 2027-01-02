"""The ONE place a forget instruction is decided and answered: a forget is never handed to the brain.

The gap it closes (#3156, live 2026-12-26). "forget everything I told you about Yorrin" matched neither the entity forget nor the
topic forget (both knew "everything" and "what I told you", not the two together), so it became an ordinary brain turn. The brain has
no forget tool: it said the notes were removed and nothing had been.

The contract:

* ``decide`` says whether a turn is a forget the forget route owns, and makes its ``Claim``. The words are normalised ONCE (``_normalise``:
  no politeness, no opener, no closing "?"), and the claim, the intent's slots and every handler read that one value. The detector is
  ``turn_forget.is_forget_instruction``, asked here, and ONLY here, also about the normalised words, plus ``forget_topic.no_target``; the
  reading is ``intent_router.detect_intent`` / ``forget_topic.parse``. Every other caller of that detector keeps its own rule and adds "or this
  turn was claimed" (``turn_forget.claimed``): widening the detector itself put "could you forget about dinner" off the record.
* ``answer`` runs the EXISTING handlers (``execute_intent``) and always returns a reply for a turn ``decide`` claimed: a handler
  that fails or says nothing becomes the honest unfinished line, a target nobody can name is asked for. Never the brain.
  The narrower handler comes first: "forget that I ... / my ..." in ``memories_voice``'s own wording (its flag on) is ONE note's forget
  (``forget_fact``: the opposite, or two notes, is asked about, never erased); the topic forget is for wording it does not accept.
* Caller: ``fast_tiers.resolve`` (``_forget_turn``), first of every tier but the distress hand-off. The voice lane asks for it itself
  (``phase="forget"``) after its identity steps and before everything that could take the words as an answer: the item card, the open
  form, a waiting confirmation, any other question of Zoe's. Those questions are then over (``end_open_questions``).
* "forget that" right after an answer named a note means THAT note (``provenance_answers`` / the tapped row), before anything here.
* A forget whose words matched nothing may ask about what it found (``offers_on``, ``forget_offer``). The lanes that let it
  (``routers/chat._forget_first``, ``voice_command``) give it their next turn before they ask ``decide``.
* A turn claimed here is never picked as what a forget points at: ``turn_forget.claimed`` asks ``decide``. A dismissal is not claimed
  and stays the target: walking past it would erase the fact said before it.

Not claimed, so routed exactly as before: a dismissal ("forget it", "forget about my day"), a bare "forget about Dana" (the router
head decides: "forget about dinner" has the same shape and must erase nothing), "delete that" / "scrap that" (they name no
memory: also said about a list item), a retraction inside a longer turn ("oh forget that, what's the weather"), "don't forget to ...",
questions and reported speech about forgetting, and "forget the milk".
"""
from __future__ import annotations

import contextlib
import logging
import re
import sys
from typing import Any, Callable, NamedTuple, Optional

logger = logging.getLogger(__name__)

#: slot of a claimed forget with nothing to look up: ``"who"`` (a pronoun), ``"everything"`` or ``"which"`` ("that note", and none was named)
UNRESOLVED = "unresolved"
WHO_REPLY = "Who should I forget about? Give me the name and I'll do it."
EVERYTHING_REPLY = ("I can't forget everything at once, so nothing was changed. "
                    "Tell me one person or thing to forget and I'll do that.")
GUEST_REPLY = "I don't keep memories in guest sessions, so there's nothing for me to forget."
WHICH_REPLY = "Which one should I forget? Tell me what it's about and I'll do it."
_NO_TARGET_REPLIES = {"who": WHO_REPLY, "everything": EVERYTHING_REPLY, "which": WHICH_REPLY}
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


class Claim(NamedTuple):
    """A turn the forget route owns. Every handler it is sent to reads ``normalised``, never the words as said: a matcher given
    "could you forget that?" did not know it, and an unrelated turn was forgotten instead of the note Zoe had just named."""
    intent: Any             # intent_router.Intent, read from ``normalised``
    normalised: str         # the request without its politeness, openers and closing "?" (``_normalise``); the only copy
    kind: str               # last | name | topic | who | everything | which
    claimed: bool = True

    @property
    def name(self) -> str:
        return self.intent.name


#: a closing "Zoe" straight after a word: whom the forget is ABOUT ("... about my friend Zoe, please"), unless that word only points ("forget
#: that zoe"): then, as after a comma, it is whom the words are said to. Taken for politeness, "my friend Zoe" became "my friend"
_CLOSING_ZOE_RE = re.compile(r"(?P<word>[\w'’]+)(?P<gap>\s+)(?P<zoe>zoe)\b(?=(?:[\s,.!?;:-]*\b(?:please|for\s+me|thanks|thank\s+you|zoe)\b)*\W*$)",
                             re.IGNORECASE)
_POINTS = frozenset({"that", "this", "it", "one", "note", "fact", "memory", "said", "you", "me", "him", "her", "them", "please", "thanks"})
#: a retraction of what was SAID keeps its words; one that only points ("no, don't remember that! forget that") is "forget that"
_OF_WHAT_WAS_SAID_RE = re.compile(r"\b(?:said|told|tell|mentioned|asked|last\s+thing)\b", re.IGNORECASE)
#: "forget that note" names a kind of thing and no thing: the note Zoe just named, or a question
_WHICH_RE = re.compile(r"^\s*forget\s+(?:that|this)\s+(?:note|fact|memory)\s*$", re.IGNORECASE)


def _normalise(text: str) -> str:
    """``text`` without what only makes it polite ("could you please", "for me"), its openers ("no,", "sorry,", "ok") and its closing marks. The
    ONE strip of the route."""
    from conversation_cues import strip_command_filler
    from memory_quality import _FORGET_OPENER

    out = (text or "").strip()
    out = _CLOSING_ZOE_RE.sub(lambda m: m.group(0) if m.group("word").lower() in _POINTS else m.group(0) + "_", out)      # "Zoe_": no politeness
    for _ in range(8):
        before = out
        out = strip_command_filler(re.sub(r"^[\s,.!?;:-]*" + _FORGET_OPENER, "", out, flags=re.IGNORECASE)).strip()
        if out == before:
            break
    return re.sub(r"(?i)\b(zoe)_", r"\1", out).rstrip(" \t\n.,!?;:")


def offers_on() -> bool:
    """May a forget that matched nothing ask about what it found (``forget_offer``)? ``ZOE_FORGET_ALIAS_SWEEP=offer``: all that flag's ``on``
    does, plus that question. A value of the flag that decides what a forget may ask back, because #3043 allows no new forget flag."""
    from typed_env import env_str

    return env_str("ZOE_FORGET_ALIAS_SWEEP").lower() == "offer"


def decide(text: str) -> Optional[Claim]:
    """The ``Claim`` this turn is, or None when the forget route does not own it. Pure; never raises."""
    try:
        import forget_topic
        import turn_forget

        bare = _normalise(text)
        target = forget_topic.no_target(bare) or ("which" if _WHICH_RE.match(bare) else None)
        if not (target or turn_forget.is_forget_instruction(text) or turn_forget.is_forget_instruction(bare)):
            return None
        import fast_tiers
        from intent_router import Intent, detect_intent

        if target:
            return Claim(Intent("memory_forget_entity", {UNRESOLVED: target}), bare, target)
        found = detect_intent(bare, log_miss=False)
        if found is None or found.name not in _FORGET_INTENTS:
            topic = forget_topic.parse(bare)                   # another keyword inside the topic claimed the words
            return Claim(Intent("memory_forget_entity", forget_topic.slots(bare, topic)), bare, "topic") if topic else None
        if found.name == "memory_forget_last":
            if not fast_tiers._explicit_forget(bare):
                return None                                    # "delete that": the router head's call, as before
            return Claim(found, bare if _OF_WHAT_WAS_SAID_RE.search(bare) else "forget that", "last")
        if found.slots.get("name") and not forget_topic.quantified(bare):
            return None                                        # "forget about Dana" is also "never mind Dana": the head's call, as before
        return Claim(found, bare, "topic" if found.slots.get("topic") else "name")
    except Exception as exc:  # noqa: BLE001 - deciding must never break a turn
        logger.warning("forget_route decide failed: %s", type(exc).__name__)
        return None


@contextlib.asynccontextmanager
async def exit_rules(user_id: str):
    """THE way out of every forget of a turn, whichever handler did it (the topic, the fact, the tapped or named note, the last thing said):
    what they say they FINISHED forgetting (``turn_forget.finished``) is cleaned off the surfaces here, in one place. Nothing finished (a
    refusal, "couldn't find it", stopped half way) = nothing runs.

    * an open just-added item card that names it closes, any other stays (``panel_item_card.close_naming``, ``forget_topic.names_it``), and
      one whose save is still running never opens (``panel_item_card.stamp``: hashes, not words);
    * the per-turn caches holding the member's words go (``forget_redact.clear_words``) and the brain's warm prefix is purged. Both are cache
      drops, not redactions: they run whatever ZOE_FORGET_REDACT says. That kill switch is the transcript's alone.

    The forget of a NAME comes out here too; ``forget_redact.on_forget`` keeps its own part for the forgets that never come this way (the
    router head, the API). Never raises on its own account."""
    import turn_forget

    done: list = []
    token = turn_forget._FINISHED.set(done)
    try:
        yield
    finally:
        turn_forget._FINISHED.reset(token)
        if done:
            await _clean_surfaces(user_id, done)


async def _clean_surfaces(user_id: str, done: list) -> None:
    import forget_topic

    card = sys.modules.get("panel_item_card")      # looked up, never imported: not loaded = no card
    try:
        if card is not None:
            for words in done:
                card.stamp(user_id, words)      # first: a save still running when this lands opens no card with them
            card.close_naming(user_id, lambda text: any(forget_topic.names_it(words, text) for words in done))
    except Exception as exc:  # noqa: BLE001 - a card is a view of a saved item: it never undoes the forget
        logger.warning("forget_route: item cards not checked (%s)", type(exc).__name__)
    try:
        import forget_redact

        forget_redact.clear_words(user_id)
        await forget_redact.roster_forget(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_route: caches not cleared (%s)", type(exc).__name__)


async def answer(text: str, user_id: str, *, speaker_verified: Optional[bool] = None, lane: str = "", claim: Optional[Claim] = None) -> Optional[Any]:
    """The forget route's ``DispatchResult`` for ``text`` (or for the ``claim`` its caller already has), or None when ``decide`` does not claim
    it. Never raises."""
    claim = claim or decide(text)
    if claim is None:
        return None
    import expert_dispatch
    import forget_topic

    intent, kind = claim.intent, claim.kind
    reply, outcome, tier = "", "answered", "forget_route"
    try:
        from memory_service import is_guest_memory_user

        if speaker_verified is False:
            from provenance_answers import UNVERIFIED_SPEAKER_REPLY

            reply, outcome = UNVERIFIED_SPEAKER_REPLY, "unverified"
        elif kind in _NO_TARGET_REPLIES:
            reply = GUEST_REPLY if is_guest_memory_user(user_id) else _NO_TARGET_REPLIES[kind]
            outcome = "no_target"
        else:
            import intent_router
            import memories_voice

            fact = "" if is_guest_memory_user(user_id) else memories_voice.fact_forget(claim.normalised)
            async with exit_rules(user_id):
                if fact:      # "forget that my cat likes jazz": the ONE note that says it. The topic forget takes every note with those words
                    outcome = "fact"
                    if offers_on():
                        import forget_offer

                        forget_offer.pause()
                    try:
                        await intent_router._note_forget_session(user_id)      # as the other forgets: the brain's next turn starts without the old one
                    except Exception as exc:  # noqa: BLE001 - never what stops the forget
                        logger.warning("forget_route: session not rotated (%s)", type(exc).__name__)
                    reply = (await memories_voice.forget_fact(user_id, fact) or "").strip()
                else:
                    reply = (await intent_router.execute_intent(intent, user_id) or "").strip()
    except Exception as exc:  # noqa: BLE001 - a failed forget is said, never handed to a model that would call it done
        logger.warning("forget_route handler failed: %s", type(exc).__name__)
        reply = ""
    if not reply:
        reply, outcome = forget_topic.UNFINISHED_REPLY, "unfinished"
    elif offers_on():
        import forget_offer

        if forget_offer.asked():
            outcome, tier = "asked", forget_offer.TIER
    logger.info("FORGET_ROUTE lane=%s kind=%s outcome=%s", lane or "-", kind, outcome)       # never the words
    return expert_dispatch.DispatchResult(domain="memory", reply=reply, intent=intent.name, tier=tier, forget_claimed=True)
