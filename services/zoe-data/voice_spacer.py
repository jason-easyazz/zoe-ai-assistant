"""Spacers: the short spoken lines that fill a wait ("Let me check.", "One sec."). One policy for every mechanism that speaks one.

Three mechanisms speak a spacer on the voice path, each from a different layer:

* the TIMER filler  (``routers/voice_tts.py`` ``voice_turn_stream``, ``ZOE_VOICE_FILLER_ENABLED``): the first audio is late.
* the TOOL ACK      (``voice_first_sound.dispatch_ack``, ``ZOE_FIRST_SOUND_TOOL_ACK``): a tool-class turn is dispatched to the brain.
* the TOOL FILLER   (``routers/voice_tts.py`` ``_voice_tool_filler``, ``ZOE_VOICE_TOOL_FILLER``): the brain announced a tool call.

Live 2026-10-12 they fired on 12 of 18 brain turns: sometimes two on one turn, the same line three times running, "Hmm, let me look"
right after a person shared something worrying, "Let me check" on a philosophical question, "Let me think" on a stored-name lookup.
What this module decides, once, for all three:

* ONE per turn. ``SpacerTurn`` is shared between the layers (the outer stream and ``voice_command`` run as two tasks); a mechanism
  ``claim``s the turn before it synthesizes, so the second one finds it taken.
* NEVER the same line twice in a row on a panel (``pick`` keeps the last lines per panel, across mechanisms).
* A WIDE pool in the lexicon (``lexicons_data/<lang>.json`` "spacer"), and a family that fits what the turn is doing: "let me check"
  only for a lookup; a recall turn says "let me think"; an action says "one sec".
* A DOMAIN line only for a domain the words name (``SpacerTurn.corroborated``, ``ZOE_SPACER_REQUIRE_CLAIM``, default on): the router
  head's guess alone ("lists" for a misheard "turn on the light") gets the neutral generic family, never "Let me check your lists."
  or "On it." in front of a brain reply about something else (live 2026-11-06/07).
* SILENCE when a spacer would be wrong: a router ``chat`` turn gets no TIMER filler (it is a conversation, not a lookup); a turn
  that discloses something emotional or personal gets none from any mechanism (the existing restraint classes + the continuity
  shape, no word list here); a recall/identity question the seam answers from the packet or the account gets no TOOL ACK; and no
  TIMER filler when the first token is expected inside ``ZOE_VOICE_FILLER_EXPECT_MIN_S`` (1.0 s).

``SpacerTurn.expect_first_token(seconds)`` is the hook for a measured time-to-first-token or a cache hit at dispatch; today only
the fast-lane heuristic (``fast_lane``) sets it. No word of any language lives here. NEVER raises into a turn.
"""
from __future__ import annotations

import logging
import os
import random
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

import lexicons
from typed_env import env_float

logger = logging.getLogger(__name__)

#: the router domain -> the family of line that fits it. ``chat`` is absent on purpose (no spacer is chosen for a conversation).
#: A domain with no entry (the router is off, an unknown label) takes the ``generic`` family.
DOMAIN_FAMILY: dict[str, str] = {
    "calendar": "lookup", "lists": "lookup", "reminders": "lookup", "weather": "lookup", "time": "lookup",
    "people": "lookup", "notes": "lookup", "journal": "lookup",
    "memory": "recall",
    "music": "action", "smart_home": "action", "timers": "action",
}
#: the domains whose DISPATCH-time acknowledgement exists at all (the blueprint's control: a chat turn gets none).
TOOL_ACK_DOMAINS: tuple[str, ...] = tuple(DOMAIN_FAMILY)
#: domains where a fast lane (an identity question, a recall-floor question) answers from the account / the packet.
FAST_LANE_DOMAINS = frozenset({"memory", "people"})
#: restraint classes that mark a turn as an emotional or personal disclosure (``restraint.classify``).
DISCLOSURE_CLASSES = frozenset({"affect", "health", "grief", "family_conflict"})
#: the first-token estimate the fast-lane heuristic hands the timer filler (seconds); only its being under the minimum matters.
FAST_LANE_TTFT_S = 0.5
#: how many of a panel's last lines ``pick`` avoids (it falls back to fewer when the pool is too small to avoid them all).
RECENT_PER_PANEL = 2
#: the early acknowledgement avoids the panel's last THREE lines (deep dive 2026-12-05: a repeat within three reads as a tic)
ACK_RECENT = 3
_KEEP_RECENT = max(RECENT_PER_PANEL, ACK_RECENT)
_MAX_PANELS = 128

_recent: "OrderedDict[str, list[str]]" = OrderedDict()
_rng = random.Random()


def expect_min_s() -> float:
    """``ZOE_VOICE_FILLER_EXPECT_MIN_S`` (default 1.0): a first token expected sooner than this needs no timer filler."""
    return max(0.0, env_float("ZOE_VOICE_FILLER_EXPECT_MIN_S", 1.0))


# ── lexicon pools ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _section(lang: str) -> dict:
    sec = lexicons.load(lang).get("spacer")
    if sec:
        return sec
    return lexicons.load("en").get("spacer") or {}   # a language with no pool speaks the default one rather than nothing


def family_of(domain: str) -> str:
    return DOMAIN_FAMILY.get((domain or "").strip().lower(), "generic")


def _env_override() -> list[str]:
    """``ZOE_VOICE_FILLER_PHRASES`` (``a|b|c``): an operator pin for the TIMER pool. Empty/unset = the lexicon's."""
    return [p.strip() for p in os.environ.get("ZOE_VOICE_FILLER_PHRASES", "").split("|") if p.strip()]


def timer_pool(domain: str, lang: str = "en") -> list[str]:
    """The lines the timer filler may say for ``domain``: the env pin when set, else the family's lines plus the domain's own
    acknowledgement lines (a calendar wait may say "Checking your calendar.")."""
    pinned = _env_override()
    if pinned:
        return pinned
    sec = _section(lang)
    pool = list((sec.get("families") or {}).get(family_of(domain)) or [])
    pool += [p for p in (sec.get("tool_ack") or {}).get((domain or "").strip().lower()) or [] if p not in pool]
    return pool or list((sec.get("families") or {}).get("generic") or [])


def generic_pool(lang: str = "en") -> list[str]:
    """The neutral lines ("One moment.", "Just a moment."): what a turn gets when the router's domain is only a guess."""
    return list((_section(lang).get("families") or {}).get("generic") or [])


#: families whose lines promise nothing about a domain ("Let me think." is a thinking cue, not "Let me check your lists.")
NEUTRAL_FAMILIES = frozenset({"recall", "generic"})
_WORD_RE = re.compile(r"[\w']+")


def require_claim() -> bool:
    """``ZOE_SPACER_REQUIRE_CLAIM`` (default ON): a domain's own spacer needs the words to back the router's domain."""
    try:
        from typed_env import flag

        return bool(flag("ZOE_SPACER_REQUIRE_CLAIM"))
    except Exception:  # noqa: BLE001 - unreadable = the declared default
        return True


def words_name_domain(text: str, domain: str, lang: str = "en") -> bool:
    """True when the WORDS of ``text`` name ``domain`` (a ``command_shapes.named_domains`` noun, or one of the lexicon's
    ``spacer.domain_words`` for it): the deterministic evidence that a domain acknowledgement is about what was said."""
    dom = (domain or "").strip().lower()
    try:
        import command_shapes

        if dom in command_shapes.named_domains(text) or (dom == "timers" and "alarms" in command_shapes.named_domains(text)):
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_spacer: named_domains unavailable: %s", type(exc).__name__)
    words = (_section(lang).get("domain_words") or {}).get(dom) or []
    toks = set(_WORD_RE.findall((text or "").lower().replace("’", "'")))
    return any(str(w).lower() in toks for w in words)


def tool_ack_pool(domain: str, lang: str = "en") -> list[str]:
    """The lines the dispatch-time acknowledgement may say for ``domain``: its own pool, else its family's. Empty for ``chat``
    and for a domain the router does not name (no acknowledgement)."""
    dom = (domain or "").strip().lower()
    if dom not in DOMAIN_FAMILY:
        return []
    sec = _section(lang)
    return list((sec.get("tool_ack") or {}).get(dom) or (sec.get("families") or {}).get(family_of(dom)) or [])


# ── no repeats ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def pick(pool: list[str], panel_key: str, *, rng: Optional[random.Random] = None,
         avoid_last: int = RECENT_PER_PANEL) -> Optional[str]:
    """One line from ``pool`` that is not one of the panel's last ``avoid_last`` lines (fewer when the pool is too small to
    avoid them all; never the very last one unless it is the only line there is). Remembers the choice. ``None`` for an empty pool."""
    lines = [p for p in pool if p and p.strip()]
    if not lines:
        return None
    key = (panel_key or "-")[:80]
    recent = _recent.get(key, [])
    chosen: Optional[str] = None
    for avoid in range(min(max(0, int(avoid_last)), len(recent)), -1, -1):
        banned = set(recent[len(recent) - avoid:]) if avoid else set()
        options = [p for p in lines if p not in banned]
        if options:
            chosen = (rng or _rng).choice(options)
            break
    chosen = chosen or lines[0]
    _recent[key] = (recent + [chosen])[-_KEEP_RECENT:]
    _recent.move_to_end(key)
    while len(_recent) > _MAX_PANELS:
        _recent.popitem(last=False)
    return chosen


def last_line(panel_key: str) -> Optional[str]:
    recent = _recent.get((panel_key or "-")[:80]) or []
    return recent[-1] if recent else None


def reset() -> None:
    _recent.clear()
    _last_brain.clear()
    _last_warm.clear()
    _acked_last.clear()


# ── the predicted wait (ZOE_ACK_CACHED / ZOE_ACK_CHAT) ───────────────────────────────────────────────────────────────────────
# Asked at the start of a brain turn, before the context is built: how long until the first CONTENT audio? Signals known then:
#   * cache warmth: a brain dispatch on this panel within WARM_GAP_S, or a wake prewarm within WARM_PREWARM_S, keeps the
#     brain's prompt prefix hot (deep dive 2026-12-05, 72 brain turns: TTFT p50 1.76 s with a turn <30 s before, 2.61 s first in
#     a session);
#   * a tool is needed: a tool-class router domain (people / lists / music / memory ... measured p50 4.1-6.4 s);
#   * prompt size: the words' length (>= 40 characters: a little slower);
#   * a fast lane (identity / recall-floor question answered from the account or the packet: ~0.5 s).
# Plus first-sentence synthesis + transport (~0.6 s p50, the deep dive's residual). Measured against the 72 live brain turns
# (scripts/perf/ack_wait_predictor_eval.py): at the 2.0 s chat threshold 88 % agree with the real first-content time (63 true
# slow, 9 acks on turns whose content came 1.5-2 s after the slot, 0 slow turns missed); at the 1.2 s tool threshold 100 % (72 of 72).
PRED_WARM_TTFT_S = 1.8
PRED_COLD_TTFT_S = 2.6
PRED_TOOL_EXTRA_S = 1.0
PRED_LONG_TEXT_EXTRA_S = 0.2
PRED_LONG_TEXT_CHARS = 40
PRED_SYNTH_S = 0.6
WARM_GAP_S = 30.0
WARM_PREWARM_S = 15.0
#: an acknowledgement on the previous brain turn is forgotten after this long (a new conversation may ack again at once)
ACK_IN_A_ROW_S = 120.0

_last_brain: "OrderedDict[str, float]" = OrderedDict()
_last_warm: "OrderedDict[str, float]" = OrderedDict()
_acked_last: "OrderedDict[str, float]" = OrderedDict()


def _stamp(d: "OrderedDict[str, float]", panel_key: str, at: Optional[float] = None) -> None:
    import time as _t

    key = (panel_key or "-")[:80]
    d[key] = _t.monotonic() if at is None else at
    d.move_to_end(key)
    while len(d) > _MAX_PANELS:
        d.popitem(last=False)


def note_brain_dispatch(panel_key: str, at: Optional[float] = None) -> None:
    """A brain call left for ``panel_key`` (its prompt prefix is now warm)."""
    _stamp(_last_brain, panel_key, at)


def note_prewarm(panel_key: str, at: Optional[float] = None) -> None:
    """The wake prewarm warmed the brain for ``panel_key``."""
    _stamp(_last_warm, panel_key, at)


def predict_wait_s(domain: str, text: str, panel_key: str, *, fast: bool = False, now: Optional[float] = None) -> float:
    """Predicted seconds from the start of a brain turn to its first content audio (see the block comment above)."""
    import time as _t

    if fast:
        return FAST_LANE_TTFT_S + PRED_SYNTH_S
    now = _t.monotonic() if now is None else now
    key = (panel_key or "-")[:80]
    last_b, last_w = _last_brain.get(key), _last_warm.get(key)
    warm = (last_b is not None and now - last_b < WARM_GAP_S) or (last_w is not None and now - last_w < WARM_PREWARM_S)
    t = PRED_WARM_TTFT_S if warm else PRED_COLD_TTFT_S
    if (domain or "").strip().lower() in DOMAIN_FAMILY:
        t += PRED_TOOL_EXTRA_S
    if len((text or "").strip()) >= PRED_LONG_TEXT_CHARS:
        t += PRED_LONG_TEXT_EXTRA_S
    return t + PRED_SYNTH_S


def ack_min_wait_s() -> float:
    try:
        from typed_env import flag

        return max(0.0, float(flag("ZOE_ACK_MIN_WAIT_S")))
    except Exception:  # noqa: BLE001
        return 1.2


def ack_chat_min_wait_s() -> float:
    try:
        from typed_env import flag

        return max(0.0, float(flag("ZOE_ACK_CHAT_MIN_WAIT_S")))
    except Exception:  # noqa: BLE001
        return 2.0


def ack_chat_enabled() -> bool:
    try:
        from typed_env import flag

        return bool(flag("ZOE_ACK_CHAT"))
    except Exception:  # noqa: BLE001
        return False


def asks_something(text: str, lang: str = "en") -> bool:
    """The words ask a question: a trailing "?" or a first word in the lexicon's ``spacer.question_starts``."""
    raw = (text or "").strip()
    if raw.endswith(("?", "？")):
        return True
    toks = _WORD_RE.findall(raw.lower().replace("’", "'"))
    starts = {str(w).lower() for w in (_section(lang).get("question_starts") or [])}
    return bool(toks) and toks[0] in starts


def chat_pool(text: str, lang: str = "en") -> list[str]:
    """The soft chat starters: the question family when the words ask something, else the neutral one (never "Good question."
    after a statement)."""
    fam = (_section(lang).get("families") or {})
    return list(fam.get("chat_question" if asks_something(text, lang) else "chat") or [])


def repair_line(panel_key: str, lang: str = "en") -> Optional[str]:
    """A short "Sorry?" line (``spacer.repair``) that is not one of the panel's last three. ``None`` when the pool is empty."""
    return pick(list(_section(lang).get("repair") or []), panel_key, avoid_last=ACK_RECENT)


# ── the turn ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _count(kind: str, outcome: str) -> None:
    try:
        from voice_metrics import voice_ack_count

        voice_ack_count.labels(kind=kind, outcome=outcome).inc()
    except Exception:  # noqa: BLE001
        pass


def is_disclosure(text: str, user_id: str = "") -> bool:
    """True when the turn discloses something emotional or personal: a restraint class (affect / health / grief / family
    conflict, ``restraint.classify``) or the continuity shape of a first-person feeling (``zoe_flue_client.is_continuity_turn``).
    Existing signals only; fails to False."""
    if not (text or "").strip():
        return False
    try:
        import restraint

        if DISCLOSURE_CLASSES.intersection(restraint.classify(text)):
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_spacer: restraint signal unavailable: %s", type(exc).__name__)
    try:
        import zoe_flue_client

        # the shape of a first-person feeling does not depend on WHO says it; a non-guest placeholder keeps the helper's
        # guest short-circuit from hiding it
        return bool(zoe_flue_client.is_continuity_turn(text, user_id if user_id and user_id not in ("guest", "voice-guest") else "household"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_spacer: continuity signal unavailable: %s", type(exc).__name__)
    return False


def fast_lane(text: str, domain: str) -> bool:
    """True when this is a memory/people-domain turn the stack answers from the ACCOUNT or the recall packet (an own-identity
    question, a recall-floor question): its first token comes quickly, so a spacer in front of it is noise."""
    if (domain or "").strip().lower() not in FAST_LANE_DOMAINS:
        return False
    try:
        import identity_facts

        if identity_facts.identity_question_kind(text):
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_spacer: identity signal unavailable: %s", type(exc).__name__)
    try:
        import zoe_flue_client

        return bool(zoe_flue_client._recall_floor_shape(text))
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_spacer: recall-floor signal unavailable: %s", type(exc).__name__)
    return False


@dataclass
class SpacerTurn:
    """The spacer state of ONE voice turn, shared by the layers that may speak one (the outer stream and ``voice_command``)."""

    panel_key: str = "-"
    text: str = ""
    user_id: str = ""
    domain: str = ""
    tool: str = ""
    spoken: Optional[str] = None            # which mechanism holds the turn's one spacer ("timer" | "tool_ack" | "tool_filler")
    fast: bool = False
    expected_ttft_s: Optional[float] = None
    _disclosure: Optional[bool] = None
    # ZOE_VOICE_SAVE_HEARD: greeting / filler clips the outer stream played, as (monotonic time sent, wav bytes) - a bare append; voice_command
    # parses them only with the flag on, to count them in the heard estimate
    lead_audio: list = field(default_factory=list, repr=False, compare=False)

    # ── what the router said ──
    def note_router(self, decision: Optional[dict]) -> None:
        """Record the router's domain/tool for this turn (``semantic_router.route`` shape) and the fast-lane verdict."""
        try:
            if not isinstance(decision, dict):
                return
            self.domain = str(decision.get("routed") or "").strip().lower()
            self.tool = str((decision.get("two_stage") or {}).get("tool") or "")
            self.fast = fast_lane(self.text, self.domain)
            if self.fast:
                self.expect_first_token(FAST_LANE_TTFT_S)
        except Exception as exc:  # noqa: BLE001
            logger.debug("voice_spacer: note_router failed: %s", type(exc).__name__)

    def expect_first_token(self, seconds: float) -> None:
        """The hook for a measured TTFT or a cache hit known at dispatch: a turn whose first token is expected sooner than
        ``ZOE_VOICE_FILLER_EXPECT_MIN_S`` gets no timer filler."""
        self.expected_ttft_s = float(seconds) if self.expected_ttft_s is None else min(self.expected_ttft_s, float(seconds))

    @property
    def disclosure(self) -> bool:
        if self._disclosure is None:
            self._disclosure = is_disclosure(self.text, self.user_id)
        return self._disclosure

    @property
    def corroborated(self) -> bool:
        """May this turn's spacer speak for the router's DOMAIN? Live 2026-11-06/07: a misheard "turn on the light" routed to
        lists / music by a guess got "Let me check your lists." / "On it." at brain dispatch, and the brain then answered
        something else - the line promised a lookup or an action nobody had claimed. A domain line needs the words to name the
        domain (``words_name_domain``); otherwise the turn gets a neutral line. A neutral family needs nothing."""
        if family_of(self.domain) in NEUTRAL_FAMILIES or self.domain not in DOMAIN_FAMILY or not require_claim():
            return True
        try:
            return words_name_domain(self.text, self.domain, self.lang)
        except Exception:  # noqa: BLE001
            return False

    def _domain_pool(self, pool_fn) -> list[str]:
        if self.corroborated:
            return pool_fn(self.domain, self.lang)
        logger.info("SPACER neutral reason=unclaimed_domain domain=%s", self.domain or "-")
        return generic_pool(self.lang)

    @property
    def lang(self) -> str:
        try:
            return lexicons.detect(self.text)
        except Exception:  # noqa: BLE001
            return "en"

    # ── the one-per-turn rule ──
    def veto(self, source: str) -> Optional[str]:
        """Why ``source`` ("timer" | "tool_ack" | "tool_filler") must stay silent this turn, or ``None`` when it may speak."""
        if self.spoken:
            return f"already_spoken:{self.spoken}"
        if self.disclosure:
            return "disclosure"
        if source == "timer":
            if self.domain == "chat":
                return "chat_domain"
            if self.expected_ttft_s is not None and self.expected_ttft_s < expect_min_s():
                return "fast_first_token"
        if source == "tool_ack" and self.fast:
            return "fast_lane"
        return None

    def claim(self, source: str) -> bool:
        """Take the turn's one spacer for ``source`` (synchronous, so the two layers cannot both pass the check). False = taken."""
        if self.spoken:
            return False
        self.spoken = source
        return True

    def release(self, source: str) -> None:
        """Give the spacer back when nothing was actually spoken (the synthesis failed)."""
        if self.spoken == source:
            self.spoken = None

    # ── the lines ──
    def timer_line(self) -> Optional[str]:
        """The timer filler's line for this turn, or ``None`` when it must stay silent. Claims the turn."""
        reason = self.veto("timer")
        if reason:
            logger.info("SPACER skip source=timer reason=%s domain=%s", reason, self.domain or "-")
            return None
        return self._claim_and_pick("timer", lambda: timer_pool(self.domain, self.lang) if _env_override() else self._domain_pool(timer_pool))

    def tool_ack_line(self) -> Optional[str]:
        """The dispatch-time acknowledgement for this turn, or ``None``. Claims the turn."""
        reason = self.veto("tool_ack")
        if reason:
            if self.domain in DOMAIN_FAMILY:
                logger.info("SPACER skip source=tool_ack reason=%s domain=%s", reason, self.domain)
            return None
        return self._claim_and_pick("tool_ack", lambda: self._domain_pool(tool_ack_pool))

    def _claim_and_pick(self, source: str, pool) -> Optional[str]:
        # claim BEFORE picking: the claim is synchronous, so of two layers racing for the turn exactly one gets a line, and a
        # line is only remembered (against repeats) once it is going to be spoken
        if not self.claim(source):
            return None
        line = pick(pool(), self.panel_key)
        if line is None:
            self.release(source)
        return line

    def early_ack(self, *, now: Optional[float] = None) -> "Optional[tuple[str, str, float]]":
        """The early acknowledgement for this brain turn (``ZOE_ACK_CACHED``): ``(line, kind, predicted_wait_s)`` or None.

        Asked right after routing, before the brain context is built, so the line can be played from the pre-rendered bank
        while the brain works. ``kind`` is ``tool_ack`` (a tool-class domain, with ``ZOE_FIRST_SOUND_TOOL_ACK`` on: the same
        pools and corroboration rule as the dispatch-time ack) or ``chat`` (``ZOE_ACK_CHAT``: a soft, non-committal starter).
        Silence when: another spacer holds the turn, the turn is a disclosure (the emotional / personal detector the other
        spacers use), the previous brain turn on this panel was acknowledged (never two in a row), a fast lane answers, or the
        predicted wait is under the threshold (``ZOE_ACK_MIN_WAIT_S`` for tools, ``ZOE_ACK_CHAT_MIN_WAIT_S`` for chat).
        Claims the turn when it returns a line; records whether this turn was acknowledged. Never raises."""
        import time as _t

        try:
            now = _t.monotonic() if now is None else now
            key = (self.panel_key or "-")[:80]
            domain = (self.domain or "").strip().lower()
            if domain in DOMAIN_FAMILY:
                from voice_first_sound import tool_ack_enabled

                kind = "tool_ack" if tool_ack_enabled() else ""
            elif domain == "chat":
                kind = "chat" if ack_chat_enabled() else ""
            else:
                kind = ""            # router off / unknown domain: nothing is known about the wait
            if not kind:
                return None
            wait = predict_wait_s(domain, self.text, self.panel_key, fast=self.fast, now=now)
            reason = None
            if self.spoken:
                reason = f"already_spoken:{self.spoken}"
            elif self.disclosure:
                reason = "disclosure"
            elif self.fast:
                reason = "fast_lane"
            elif (prev := _acked_last.get(key)) is not None and now - prev < ACK_IN_A_ROW_S:
                reason = "previous_turn_acked"
            elif wait < (ack_min_wait_s() if kind == "tool_ack" else ack_chat_min_wait_s()):
                reason = "fast_predicted"
            if reason:
                _acked_last.pop(key, None)    # this turn stays silent: the next one may acknowledge again
                logger.info("ACK skip kind=%s reason=%s domain=%s predicted_wait_ms=%d", kind, reason, domain or "-",
                            int(wait * 1000))
                _count(kind, f"skip:{reason.split(':')[0]}")
                return None
            if not self.claim("early_ack"):
                return None
            pool = self._domain_pool(tool_ack_pool) if kind == "tool_ack" else chat_pool(self.text, self.lang)
            line = pick(pool, self.panel_key, avoid_last=ACK_RECENT)
            if line is None:
                self.release("early_ack")
                return None
            _stamp(_acked_last, self.panel_key, now)
            return line, kind, wait
        except Exception as exc:  # noqa: BLE001
            logger.debug("voice_spacer: early_ack failed: %s", type(exc).__name__)
            return None

    def ack_not_spoken(self) -> None:
        """The early acknowledgement could not be played (no pre-rendered audio yet): give the turn's spacer back and do not
        count this turn as acknowledged."""
        self.release("early_ack")
        _acked_last.pop((self.panel_key or "-")[:80], None)

    def tool_filler_line(self, templated: str) -> Optional[str]:
        """The line for a brain tool-call sentinel: ``templated`` (the tool-specific line) unless it repeats the panel's last
        line, then a family line. Claims the turn; ``None`` when another spacer holds it or the turn is a disclosure."""
        reason = self.veto("tool_filler")
        if reason:
            logger.info("SPACER skip source=tool_filler reason=%s domain=%s", reason, self.domain or "-")
            return None
        if not self.claim("tool_filler"):
            return None
        if templated and templated != last_line(self.panel_key):
            return pick([templated], self.panel_key)           # remembers it
        line = pick(timer_pool(self.domain, self.lang), self.panel_key) or templated
        if not line:
            self.release("tool_filler")
        return line or None
