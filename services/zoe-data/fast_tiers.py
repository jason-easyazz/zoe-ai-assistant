"""Channel-agnostic deterministic turn core: Tier-0 → Tier-1 → Tier-1.5.

Every channel — web chat, voice (panel + Jabra), LiveKit, Telegram — calls
`resolve()` to get a sub-second answer (a `DispatchResult`) or `None` (→ the
caller's brain lane). This is the hexagonal "domain core": it depends only on the
tier modules (`intent_router`, `semantic_router`, `expert_dispatch`), never on a
channel's I/O. Channels pass a `channel` tag whose profile sets the per-channel
knobs (run_tier0 / allow_writes); explicit kwargs always override the profile.

Design notes (see docs/architecture/stage-a-channel-agnostic-core.md):
  - Tier-0 is a deterministic regex *read* shortcut: only idempotent read intents
    whose `execute_intent` returns finished text short-circuit here. Writes / forms
    / panel / delegation return None so the channel's own handlers (or the brain)
    own them.
  - The ambiguity *margin check* defers to the brain when the top two routed
    domains are within a small margin — a standard semantic-router safeguard.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

# A6 step 2: the tiers import their modules lazily, and after start-up 27 of them (~430 ms on the Orin) were still cold, so the
# first turns paid those imports ON the event loop. warm() imports them all once, off the loop (main.lifespan schedules it in a
# thread; the first resolve() before it finishes runs it in a thread too). The module list is read from this file, so it never drifts.
_WARM = False
_WARM_LOCK = threading.Lock()


def _lazy_modules() -> list[str]:
    import ast

    with open(__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    names: list[str] = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in ast.walk(fn):
                if isinstance(n, ast.Import):
                    names += [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    names.append(n.module)
    return list(dict.fromkeys(names))


def warm() -> int:
    """Import every module the tiers import lazily (blocking: call it in a thread). Idempotent; never raises; returns the count."""
    global _WARM
    import importlib

    with _WARM_LOCK:
        if _WARM:
            return 0
        n = 0
        try:
            for name in _lazy_modules():
                try:
                    importlib.import_module(name)
                    n += 1
                except Exception:  # noqa: BLE001 - a tier that cannot import fails on its own path, as before
                    pass
        finally:
            _WARM = True
        return n

# Read intents whose `execute_intent` returns a finished spoken/printed string and
# are idempotent (safe to short-circuit at Tier-0). Writes / forms / panel /
# delegation are intentionally excluded — they need richer channel handling.
_TIER0_READ_INTENTS = frozenset({
    "time_query", "date_query", "list_show", "calendar_show",
    "reminder_list", "weather", "timer_status",
})

# Pretty domain label for a Tier-0 intent (metadata only).
_TIER0_DOMAIN = {
    "time_query": "time", "date_query": "time", "list_show": "lists",
    "calendar_show": "calendar", "reminder_list": "reminders",
    "weather": "weather", "timer_status": "timers",
}

# Intents that must NEVER be answered by the shared Tier-0 read shortcut on the
# VOICE channel: they are user-scoped (personal data) and the voice channel's own
# B3/B4 scope-gate + PIN challenge (`voice_tts.py` _can_use_voice_intent /
# resource="scope_gate") runs AFTER this resolve() call. Short-circuiting them at
# Tier-0 would leak personal data past that gate, so they fall through to the
# brain lane (which runs after the gate). Public/shared reads (weather, time,
# date, lists, calendar) stay eligible — they carry no per-user data and are
# already treated as household-safe by the voice public-intent path.
_VOICE_TIER0_DEFER_INTENTS = frozenset({"reminder_list", "timer_status"})

# Per-channel profiles — the "tag → profile" model. Explicit resolve() kwargs win.
# voice runs the shared Tier-0 read shortcut for the public/idempotent reads
# (weather/time/date/list/calendar) so they answer in ~300ms instead of paying the
# full 2-call brain loop; user-scoped reads are deferred via `tier0_defer_intents`
# so the voice scope gate stays authoritative. chat/telegram run the shared Tier-0.
# `defer_domains` lists domains that this channel must NOT fast-path — they fall
# straight to the brain. voice defers people/memory: on-device that path was both
# slow (2-4s recall/store) and wrong (it mis-stored recall *questions* as facts),
# so the brain — now given the user's facts + portrait — owns recall and chat.
CHANNEL_PROFILES: dict[str, dict[str, Any]] = {
    # identity_tier: own-identity questions ("what's my name", "where do I live") are
    # answered from the ACCOUNT (identity_facts), never recalled from memory. Voice/
    # livekit are deliberately NOT listed: their scope gate runs after resolve() and
    # personal facts must not bypass it (same reason as _VOICE_TIER0_DEFER_INTENTS).
    # calendar_reask: "No, Friday" right after a typed calendar answer re-reads the calendar for Friday (see _calendar_reask_tier).
    "chat":     {"run_tier0": True,  "allow_writes": False, "identity_tier": True, "calendar_reask": True},
    "voice":    {"run_tier0": True,  "allow_writes": True,
                 "defer_domains": frozenset({"people", "memory"}),
                 # a forget needs the member: this lane answers it itself, after its scope gate (routers/voice_tts.py, forget_route)
                 "forget_after_scope": True,
                 "tier0_defer_intents": _VOICE_TIER0_DEFER_INTENTS},
    # livekit's fast tier neither persists the assistant reply nor runs the intent
    # lane's follow-up matchers, so a queued question ("is X the same person?")
    # could never be answered: binds_followups=False tells a `direct` write to
    # state the outcome instead of asking.
    "livekit":  {"run_tier0": True,  "allow_writes": True, "binds_followups": False},
    "telegram": {"run_tier0": True,  "allow_writes": True, "identity_tier": True},
}


def profile_for(channel: Optional[str]) -> dict[str, Any]:
    """Return a copy of the named channel's profile, or {} if unknown."""
    return dict(CHANNEL_PROFILES.get((channel or "").strip().lower(), {}))


def _router_margin() -> float:
    """Min gap between the top two routed domains; below it = ambiguous → brain.

    Tunable via ZOE_ROUTER_MARGIN. 0 disables the check (pure threshold routing).
    """
    try:
        return float(os.environ.get("ZOE_ROUTER_MARGIN", "0.05"))
    except Exception:
        return 0.05


# ── The head is the authority over keyword claims ───────────────────────────
# Router-domain class(es) each deterministic KEYWORD intent may stand for. An
# intent absent here has no router class (greetings, panel, engineering, maths,
# …) and is never gated. Sibling domains that genuinely overlap are listed
# together (calendar/reminders, people/memory, notes/memory/journal,
# music/smart_home volume) — the same leniency as the Skybridge gate.
_INTENT_ROUTER_DOMAINS: dict[str, frozenset[str]] = {
    "time_query": frozenset({"time"}), "date_query": frozenset({"time"}),
    "weather": frozenset({"weather"}),
    "list_show": frozenset({"lists"}), "list_add": frozenset({"lists"}),
    "list_remove": frozenset({"lists"}), "list_rename": frozenset({"lists"}),
    "calendar_show": frozenset({"calendar", "reminders"}),
    "calendar_create": frozenset({"calendar", "reminders"}),
    "reminder_list": frozenset({"reminders", "calendar"}),
    "reminder_create": frozenset({"reminders", "calendar"}),
    "timer_create": frozenset({"timers"}), "timer_status": frozenset({"timers"}),
    "people_search": frozenset({"people", "memory"}),
    "people_create": frozenset({"people", "memory"}),
    "people_introduce": frozenset({"people", "memory"}),
    "memory_remember": frozenset({"memory", "people"}),
    "note_create": frozenset({"notes", "memory", "journal"}),
    "note_search": frozenset({"notes", "memory"}),
    "note_list": frozenset({"notes"}),
    "journal_create": frozenset({"journal", "notes"}),
    "music_play": frozenset({"music"}), "music_control": frozenset({"music"}),
    "music_favorite": frozenset({"music"}),
    "music_volume": frozenset({"music", "smart_home"}),
    "set_volume": frozenset({"music", "smart_home"}),
    "smart_home": frozenset({"smart_home", "music"}),
    "journal_prompt": frozenset({"journal", "notes"}),
    "journal_streak": frozenset({"journal", "notes"}),
    "memory_forget_entity": frozenset({"memory", "people"}),
    "memory_forget_last": frozenset({"memory", "people"}),
    "portrait_reveal": frozenset({"memory", "people"}),
    "portrait_refresh": frozenset({"memory", "people"}),
    "music_setup": frozenset({"music"}),
}

# Detector intents the gate deliberately does NOT consult the head on, and why.
# Every intent the keyword detector can emit must be in exactly one of
# `_INTENT_ROUTER_DOMAINS` or here (pinned by tests/test_intent_router_gate.py) —
# a new detector intent that lands in neither silently bypasses the head.
_INTENT_UNGATED: dict[str, str] = {
    # no router class — the head's 13 labels have nothing to agree with
    "calculate": "maths; no router class",
    "transaction_create": "money; no router class",
    "transaction_summary": "money; no router class",
    "time_planning_clarification": "asks a clarifying question; no router class",
    # conversational micro-replies / the brief: the head labels them `chat`,
    # which cannot tell them apart from a brain turn — gating would only add latency
    "greeting": "conversational micro-reply",
    "acknowledgement": "conversational micro-reply",
    "lets_talk": "conversational micro-reply",
    "good_morning": "morning brief trigger",
    "good_evening": "evening brief trigger",
    "daily_briefing": "brief trigger; spans several domains",
    # replies to an offer Zoe just made: context the head (bare words) cannot see
    "pending_offer_accept": "reply to a pending offer (context follow-up)",
    "pending_offer_dismiss": "reply to a pending offer (context follow-up)",
    "people_same_person_reply": "reply to a same-person question (context follow-up)",
    "reminder_cancel": ("\"cancel that\" about the reminder this conversation just made (context follow-up), or an explicit "
                        "\"cancel my reminder to <thing>\" (whole-utterance shape)"),
    # operator / system / engineering commands: explicit command syntax, no router class
    "status_check": "system command",
    "extend_capability": "system command",
    "evolution_proposals_review": "system command",
    "user_issue_report": "system command",
    "agent_tasks_status": "system command",
    "board_status": "engineering command",
    "board_heal": "engineering command",
    "engineering_dispatch_pause": "engineering command",
    "engineering_dispatch_resume": "engineering command",
    "engineering_task_create": "engineering command",
    "engineering_task_status": "engineering command",
    "engineering_ticket_list": "engineering command",
    "engineering_ticket_move_todo": "engineering command",
    "engineering_ticket_split": "engineering command",
    "panel_setup": "panel command",
    "panel_status": "panel command",
    "panel_list": "panel command",
    "panel_confirm_code": "panel pairing code",
}


def intent_gate_enabled() -> bool:
    """ZOE_INTENT_ROUTER_GATE — default ON; false/0/off/no = the keyword lanes
    ignore the router head again (pre-2026-09-28 behaviour)."""
    raw = (os.environ.get("ZOE_INTENT_ROUTER_GATE", "1") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def intent_gate_decision(intent_name: str, verdict: Optional[dict], text: str = "") -> tuple[str, str]:
    """Pure rule: may a deterministic keyword intent answer, given the head's
    stage-1 verdict (router_two_stage.head_verdict shape)? → (decision, reason).

      allow  flag_off / no_router_class / router_unavailable (head off/failed)
             / router_unsure (only `below_gate`: stage 1 under the 0.5 gate on
             a real domain has no opinion — garbled STT recovery)
             / router_agrees (head domain is one of the intent's classes)
             / named_domain (`text` NAMES only this intent's domain — "my
             calendar", "the shopping list" — and the head is confident in
             another non-chat domain: the noun outranks the guess;
             command_shapes.named_domain_overrides)
      veto   router_chat (chat_top, or the ZOE_ROUTER_HEAD_MIN_CONF `low_conf`
             floor — a deliberate send-to-the-brain verdict)
             / router_disagrees (the head is confident in another domain)
             / evidence_question (semantic_router re-pointed an evidence-
             shaped question: only a memory_* intent may keep it — never a
             people/lists/calendar/… expert, whatever the head's confidence)
             / event_time_question (ZOE_ROUTER_EVENT_TIME_PRECEDENCE: "what
             time is my dentist…" re-pointed off the clock: only a memory_*
             intent or calendar_show may keep it — never time_query)
             / own_fact_question (ZOE_OWN_FACT_PRECEDENCE: "when is my
             birthday" / "what's my address" re-pointed off the clock and
             calendar: only a memory_* or people_* intent may keep it)

    Same rule as the Skybridge router gate (skybridge_router_gate), so every
    deterministic lane shares one authority: the head.
    """
    if not intent_gate_enabled():
        return "allow", "flag_off"
    classes = _INTENT_ROUTER_DOMAINS.get(intent_name)
    if classes is None:
        return "allow", "no_router_class"
    if not isinstance(verdict, dict):
        return "allow", "router_unavailable"
    if verdict.get("reason") == "evidence_question":
        if intent_name.startswith("memory_"):
            return "allow", "evidence_memory_intent"
        return "veto", "evidence_question"
    if verdict.get("reason") == "event_time_question":
        if intent_name.startswith("memory_") or intent_name == "calendar_show":
            return "allow", "event_time_recall_intent"
        return "veto", "event_time_question"
    if verdict.get("reason") == "own_fact_question":
        # ZOE_OWN_FACT_PRECEDENCE: "when is my birthday" / "what's my address"
        # asks for a stored fact — only a memory_* / people_* intent may answer,
        # never the clock, calendar, weather or lists.
        if intent_name.startswith(("memory_", "people_")):
            return "allow", "own_fact_recall_intent"
        return "veto", "own_fact_question"
    if verdict.get("gated"):
        if (verdict.get("reason") or "below_gate") == "below_gate":
            return "allow", "router_unsure"
        return "veto", "router_chat"
    if verdict.get("domain") in classes:
        return "allow", "router_agrees"
    import command_shapes

    if command_shapes.named_domain_overrides(text, classes, str(verdict.get("domain") or "chat")):
        return "allow", "named_domain"
    return "veto", "router_disagrees"


# "Forget that." is a whole-utterance retraction COMMAND. The router head sees only its bare words, which name no
# domain: live 2026-10-09 it said chat@0.84, the gate vetoed `memory_forget_last`, and the brain answered "I'm not
# sure what you'd like me to forget" with the row still stored - so a fact the owner asked Zoe to remember could not
# be retracted. The intent regex is anchored to the whole utterance; when it STARTS with the forget verb the command
# is explicit and the head has nothing to add. ("delete that" stays gated: it names no memory and is also what a
# person says about a list item or an event.)
import re as _re

_EXPLICIT_FORGET_RE = _re.compile(r"^\s*(?:please\s+)?(?:forget\s+|never\s+mind\s+what\s+i\b|scrap\s+what\s+i\b)",
                                  _re.IGNORECASE)
# The opener / chained shapes memory_quality.is_forget_command recognises ("no, don't remember that! forget that",
# "oh please forget that I said ...", QA 2026-11-05) are just as explicit - when they NAME memory (forget / remember /
# save / store). "delete that" / "scrap that" alone still go to the head, for the reason above.
_FORGET_TO_ADD_RE = _re.compile(
    r"^\s*(?:(?:please|and|also|oh)\s+)*(?:(?:don['\u2019]?t|do not)\s+forget|remember|make sure(?:\s+you)?)\s+to\s+(?:add|put)\s+\S", _re.IGNORECASE)
_NAMES_MEMORY_RE = _re.compile(r"\b(?:forget|remember|save|store)\b", _re.IGNORECASE)


def _explicit_forget(text: str) -> bool:
    if _EXPLICIT_FORGET_RE.match(text or ""):
        return True
    try:
        from memory_quality import is_forget_command
        return is_forget_command(text) and bool(_NAMES_MEMORY_RE.search(text or ""))
    except Exception:  # noqa: BLE001 - the gate must never break a turn
        return False


def _topic_forget(text: str) -> bool:
    """A whole-utterance topic forget ("forget what I told you about my mum's heart", forget_topic): as explicit as "forget that"."""
    try:
        import forget_topic
        return forget_topic.parse(text or "") is not None
    except Exception:  # noqa: BLE001 - the gate must never break a turn
        return False


def intent_gate(intent_name: str, text: str, *, lane: str) -> bool:
    """True = the keyword intent may execute. Runs the head (numpy, no sidecar)
    only for an intent that has a router class; logs
    ``INTENT_GATE lane=… intent=… head=<domain>@<conf> decision=… reason=…``.
    NEVER raises (a gate failure allows, i.e. today's behaviour)."""
    try:
        if not intent_gate_enabled() or intent_name not in _INTENT_ROUTER_DOMAINS:
            return True
        if intent_name == "memory_forget_entity" and _topic_forget(text):
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=explicit_topic_forget", lane, intent_name)
            return True
        if intent_name == "memory_forget_last" and _explicit_forget(text):
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=explicit_forget_command", lane, intent_name)
            return True
        if intent_name == "list_add" and _FORGET_TO_ADD_RE.match(text or ""):
            # "dont forget to add screws": the add verb is explicit, the head (bare words) said smart_home / notes / reminders (QA round 7)
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=explicit_add_command", lane, intent_name)
            return True
        import semantic_router as _sr

        verdict = _sr.head_verdict(text)
        decision, reason = intent_gate_decision(intent_name, verdict, text)
        v = verdict or {}
        conf = v.get("head_conf")
        logger.info(
            "INTENT_GATE lane=%s intent=%s head=%s@%s head_reason=%s decision=%s reason=%s",
            lane, intent_name, v.get("head_top", "-"),
            "-" if conf is None else f"{float(conf):.4f}",
            v.get("reason") or "-", decision, reason,
        )
        return decision == "allow"
    except Exception as exc:  # the gate must never break a turn
        logger.warning("fast_tiers intent_gate failed (non-fatal, allow): %s", exc)
        return True


def keyword_intent_allowed(intent_name: str, text: str, *, lane: str) -> bool:
    """INTENT_GATE for a caller holding an intent from detect_and_extract_intent
    (routers/chat.py, after resolve() fell through). Only a KEYWORD claim is
    gated — the bare detector (no conversation context) must produce the same
    intent. A context follow-up ("add eggs" with a list on screen) or a
    classifier-derived intent is not the keyword detector's claim, and the head,
    which sees only the bare words, has no information about it → allow.
    NEVER raises."""
    try:
        from intent_router import detect_intent

        bare = detect_intent(text, log_miss=False)
        if bare is None or bare.name != intent_name:
            return True
        slots = bare.slots or {}
        if intent_name == "smart_home" and slots.get("entity") == "climate" and not (slots.get("climate") or {}).get("unverified"):
            # a whole-utterance climate setting / question that NAMES the unit ("set the air con to 23": head memory @ 0.52 live,
            # 2026-12-20): explicit command syntax, like "forget that"; the head's bare-word guess has nothing to add
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=named_climate_device", lane, intent_name)
            return True
        if intent_name == "smart_home" and slots.get("entity_ids"):
            # "turn it off" where "it" RESOLVED to the device this person controlled in this conversation (only
            # ``conversation_context.device_followup_slots`` sets entity_ids, and only from that record): the head sees two bare
            # words and cannot know what "it" is; the record does
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=remembered_device", lane, intent_name)
            return True
        if intent_name == "smart_home" and (slots.get("which_answer") or slots.get("which_declined")):
            # "the air con" answering Zoe's own "Which device?" for this person in this conversation (``conversation_context.take_which``):
            # the same kind of record-resolved command; bare, the words "the air con" tell the head nothing ("which_declined": the
            # answer declined, "never mind", and the reply only says nothing was changed)
            logger.info("INTENT_GATE lane=%s intent=%s decision=allow reason=which_device_answer", lane, intent_name)
            return True
        return intent_gate(intent_name, text, lane=lane)
    except Exception as exc:
        logger.warning("fast_tiers keyword_intent_allowed failed (non-fatal, allow): %s", exc)
        return True


async def _tier0(text: str, user_id: str, defer_intents: frozenset[str] = frozenset(),
                 remember_session: Optional[str] = None):
    """Deterministic regex read shortcut. Returns a `DispatchResult` or `None`.

    `defer_intents` lists intent names this caller must NOT short-circuit at
    Tier-0 (e.g. voice defers user-scoped reads so its downstream scope gate stays
    authoritative); those fall through to the brain lane.
    `remember_session` (a ``calendar_reask`` channel only): a calendar read answered here is remembered for that session.
    """
    try:
        from intent_router import detect_intent, execute_intent

        intent = detect_intent(text, log_miss=False)
        if not intent or intent.name not in _TIER0_READ_INTENTS:
            return None
        # Caller-deferred (e.g. user-scoped reads on voice) — don't bypass the
        # caller's own downstream policy/scope gate; let the brain lane own it.
        if intent.name in defer_intents:
            return None
        # A `raw` slot means the intent still needs slot extraction we don't do at
        # Tier-0 — defer rather than execute a half-formed intent.
        if "raw" in (getattr(intent, "slots", None) or {}):
            return None
        # The head is the authority over a keyword claim (INTENT_GATE).
        if not intent_gate(intent.name, text, lane="tier0"):
            return None
        gen0 = _erase_gen(user_id) if (remember_session and intent.name == "calendar_show") else None     # BEFORE the read
        reply = await execute_intent(intent, user_id)
        reply = (reply or "").strip()
        if not reply:
            return None
        if remember_session and intent.name == "calendar_show":
            _remember_calendar_read(user_id, remember_session, intent, gen0)
        import expert_dispatch as _xd

        return _xd.DispatchResult(
            domain=_TIER0_DOMAIN.get(intent.name, intent.name),
            reply=reply,
            intent=intent.name,
            tier="tier0",
        )
    except Exception as exc:  # never let the shortcut break a turn
        logger.warning("fast_tiers tier0 failed (non-fatal): %s", exc)
        return None


# "No, Friday" right after a TYPED calendar answer: the voice lane's calendar re-ask (#2813, skybridge_service) on the typed lane.
# Typed chat answers "What's on Thursday?" from the Tier-0 read above, so the panel's Skybridge context never holds the memo, and
# the bare "No, Friday" that follows was claimed by the hold-the-fact tier as a dispute of a stored fact ("I've got Thursday noted,
# and that's what you told me."). A channel whose profile says ``calendar_reask`` keeps the SAME memo, in the same shape
# (``skybridge_service._remember_calendar_read``), per member AND session; the next turn only - ``_take_calendar_read`` pops it at
# every turn's start - is checked by the same rule (``skybridge_service._calendar_reask_intent``: the lexicon's re-ask words, the
# ``ZOE_CALENDAR_FOLLOWUP_TTL_S`` window) and, when it is a re-ask, gets the same Tier-0 read for the day named. A READ: nothing is
# written and nothing of the turn is mined (routers/chat.py hands ``calendar_reask=True`` to the persistence task when it schedules it). No memo, or not a re-ask: the turn goes on untouched.
# Privacy (review on #2840): the memo names a member, a session and a date range. It is kept member -> session -> entry so the
# forget hook that already clears the other per-turn caches drops a member's whole map (``forget_redact.clear_turn_caches``,
# listed in ``forget_reach``); EVERY expired entry is swept on each write and each read, so none outlives the window by more than
# one access; and each entry carries the member's erase generation taken BEFORE its calendar read began (``user_erase_gate``):
# an erase that ran while the read was in flight means the memo is not installed, and a memo from before an erase is never used.
_CALENDAR_READS: dict[str, dict[str, dict]] = {}
_REASK_MEMO_CAP = 512


def _memo_ttl_s() -> float:
    """The re-ask window (``ZOE_CALENDAR_FOLLOWUP_TTL_S``, the registered flag #2813's recogniser uses), in seconds."""
    try:
        from typed_env import flag
        return max(0.0, float(flag("ZOE_CALENDAR_FOLLOWUP_TTL_S")))
    except Exception:  # noqa: BLE001
        return 90.0


#: member -> how many times this module was told to forget them (``forget_member``). EVERY forget path reaches it - the whole-member
#: erase and the entity forget alike, whatever ZOE_FORGET_REDACT says - which the erase gate's own generation does not (an entity
#: forget does not advance it). A memo is installed and used only if neither counter moved since BEFORE its read began.
_FORGETS: dict[str, int] = {}


def forget_member(user_id: str) -> int:
    """Forget hook (``forget_redact``): drop this member's calendar-read memos and mark that a forget ran, so a calendar read
    that was in flight cannot put a memo back. Returns how many entries went. Never raises."""
    try:
        uid = str(user_id or "")
        _FORGETS[uid] = _FORGETS.get(uid, 0) + 1
        return len(_CALENDAR_READS.pop(uid, None) or {})
    except Exception:  # noqa: BLE001
        return 0


def _erase_gen(user_id: str) -> tuple:
    """The member's forget state now, (erase generation, this module's forget count): taken before a calendar read starts,
    checked when its memo is installed and when it is used."""
    uid = str(user_id or "")
    try:
        import user_erase_gate
        return (int(user_erase_gate.generation(uid)), _FORGETS.get(uid, 0))
    except Exception:  # noqa: BLE001
        return (-1, -1)


def _erased_since(user_id: str, gen0) -> bool:
    try:
        import user_erase_gate
        uid = str(user_id or "")
        if not isinstance(gen0, tuple) or len(gen0) != 2 or gen0[0] < 0:
            return True
        return (user_erase_gate.generation(uid), _FORGETS.get(uid, 0)) != gen0 or user_erase_gate.in_progress(uid)
    except Exception:  # noqa: BLE001 - unknown is treated as erased: no memo
        return True


def _sweep_calendar_reads(now: Optional[float] = None) -> None:
    """Drop every entry older than the window, for every member."""
    import time as _t
    now = _t.monotonic() if now is None else now
    ttl = _memo_ttl_s()
    for uid in list(_CALENDAR_READS):
        sessions = _CALENDAR_READS.get(uid) or {}
        for sid in [sid for sid, e in sessions.items() if now - float(e.get("at", 0.0)) > ttl]:
            sessions.pop(sid, None)
        if not sessions:
            _CALENDAR_READS.pop(uid, None)


def _remember_calendar_read(user_id: str, session_id: str, intent: Any, gen0) -> None:
    """Keep the range a Tier-0 calendar read covered for this member's session (skybridge_service's memo). ``gen0``: the
    member's erase generation from BEFORE that read began; if an erase ran since, nothing is kept. Never raises."""
    try:
        import time as _t
        import skybridge_service as _sb
        from intent_router import _calendar_show_scope
        from time_utils import today_for_zoe_tz

        _sweep_calendar_reads()
        uid, sid = str(user_id or ""), str(session_id)
        if _erased_since(uid, gen0):
            return
        start, end, scope = _calendar_show_scope(str((intent.slots or {}).get("qualifier", "")), today_for_zoe_tz())
        ctx: dict = {}
        _sb._remember_calendar_read(_sb.SkybridgeIntent("calendar", "show", scope, start, end),
                                    {"handled": True, "skybridge_context": ctx})
        if ctx:
            while sum(len(v) for v in _CALENDAR_READS.values()) >= _REASK_MEMO_CAP:
                _CALENDAR_READS.pop(next(iter(_CALENDAR_READS)))
            _CALENDAR_READS.setdefault(uid, {})[sid] = {"ctx": ctx, "gen": gen0, "at": _t.monotonic()}
    except Exception as exc:  # noqa: BLE001 - a memo that is not kept only means no re-ask
        logger.debug("fast_tiers calendar memo not kept (%s)", type(exc).__name__)


def _take_calendar_read(user_id: str, session_id: str, kwargs: dict) -> Optional[dict]:
    """This turn's start on a ``calendar_reask`` channel: the memo the previous turn left (popped - it covers ONE turn), else None.
    Expired entries of every member are swept here too; a memo from before an erase of this member is dropped, not used.
    Any other channel touches nothing."""
    if not session_id or kwargs.get("phase") == "domain" or not profile_for(kwargs.get("channel")).get("calendar_reask"):
        return None
    try:
        import expert_dispatch as _xd

        # ZOE_EXPERT_ENABLED off: this ONE flag read and nothing else - no window read, no sweep, no memo touched. (No memo can
        # be written while it is off either: only a Tier-0 read writes one, and Tier-0 sits behind the same switch.)
        if not _xd.is_enabled():
            return None
        _sweep_calendar_reads()
        uid = str(user_id or "")
        sessions = _CALENDAR_READS.get(uid) or {}
        entry = sessions.pop(str(session_id), None)
        if not sessions:
            _CALENDAR_READS.pop(uid, None)
        if entry is None or _erased_since(uid, entry.get("gen")):
            return None
        return entry.get("ctx")
    except Exception:  # noqa: BLE001
        return None


async def _calendar_reask_tier(text: str, user_id: str, session_id: str, memo: dict):
    """The previous turn was a calendar read and this one re-asks for one other day: the same Tier-0 read for that day. NEVER raises."""
    try:
        import expert_dispatch as _xd

        # The same switch the resolver's Tier-0 read sits behind (ZOE_EXPERT_ENABLED): with it off there is no fast calendar
        # read on this lane, so a memo left from before it was switched off answers nothing and the turn goes on as before.
        if not _xd.is_enabled():
            return None
        import skybridge_service as _sb
        from conversation_cues import calendar_reask_day

        if _sb._calendar_reask_intent(text, memo) is None:
            return None
        from intent_router import Intent, execute_intent

        intent = Intent("calendar_show", {"qualifier": calendar_reask_day(text)})
        gen0 = _erase_gen(user_id)                                # BEFORE the read
        reply = ((await execute_intent(intent, user_id)) or "").strip()
        if not reply:
            return None
        _remember_calendar_read(user_id, session_id, intent, gen0)      # "No, Saturday" after that is a re-ask too
        return _xd.DispatchResult(domain="calendar", reply=reply, intent="calendar_show", tier="calendar_reask")
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers calendar re-ask failed (non-fatal): %s", exc)
        return None



async def _person_half_tier(text: str, user_id: str, session_id: str, speaker_verified: Optional[bool] = None, *, dry: bool = False):
    """Two deterministic tiers for the person half (Samantha person bench P5a/P7/P12), ahead of the router, the
    keyword intents and the brain, so a held fact never reaches a model that could cave and an ambiguous target
    is asked about BEFORE any tool call or write. Each is ``shadow`` by default (logs what it would do, changes
    nothing) and returns None unless it is ``enforce`` AND the turn is unmistakably its own:

    * ``ZOE_HOLD_THE_FACT`` (``hold_the_fact``) - "No, I'm sure it's Thursday." against a fact the OWNER stated:
      keep it, disagree once, offer to change it; the second explicit confirmation edits the row.
    * ``ZOE_ASK_WHEN_AMBIGUOUS`` (``ask_when_ambiguous``) - "Tell me about Marisol." with two Marisols: ONE question
      that names the choice; a clear turn is never asked.
    NEVER raises."""
    try:
        import hold_the_fact as _htf

        if _htf.mode() != "off":
            reply = await _htf.handle(text, user_id, session_id, speaker_verified=speaker_verified, allow_writes=not dry)
            if reply:
                import expert_dispatch as _xd

                return _xd.DispatchResult(
                    domain="memory", reply=reply, intent="hold_the_fact", tier="hold_the_fact",
                )
        import ask_when_ambiguous as _awa

        if _awa.mode() != "off":
            reply = await _awa.handle(text, user_id, session_id)
            if reply:
                import expert_dispatch as _xd

                return _xd.DispatchResult(
                    domain="people", reply=reply, intent="ask_when_ambiguous", tier="ask_when_ambiguous",
                )
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers person-half tier failed (non-fatal): %s", exc)
    return None


def _pin_window_strict() -> bool:
    import voice_session

    return voice_session.pin_window_strict()


async def _conversation_quality_tier(text: str, user_id: str, session_id: str,
                                     speaker_verified: Optional[bool] = None, *, dry: bool = False):
    """Two flag-dark deterministic tiers that run BEFORE everything else (a correction or
    a pasted roster must never be answered by a generic apology / a guessed role):

    * ``ZOE_CORRECTION_APPLY`` — "you've got the date wrong" / "Biscuit is their dog" reach the
      STORED record and the reply says what changed (``correction_apply``).
    * ``ZOE_CORRECTION_APPLY`` also covers "that's wrong, my sister is Marisol not Marisa" (``correction_apply.maybe_swap``): the
      one stored note that holds the wrong name is rewritten and read back ("Got it, your sister is Marisol."). It needs a
      verified speaker and a live (not dry) turn, and acts only when exactly one note carries the wrong value.
      Then ``correction_apply.maybe_fix_recent``: "it's actually a bike shop, not a pike shop" rewrites this member's rows of
      THIS session holding the old phrase, and keeps the correction for a digest of an earlier turn that has not landed yet.
    * ``ZOE_ROSTER_NEUTRAL_ASK`` — a pasted `Name - detail` list whose roles are not stated is
      restated neutrally with ONE question, never assigned wife/girls from first names
      (``people_roles.roster_reply``).

    Each acts only on evidence (a stored row to fix / an unlabelled list) and returns None
    otherwise, so the brain answers every other turn exactly as before."""
    try:
        import correction_apply as _ca

        if _ca.enabled():
            res = None
            if not (speaker_verified is False and _pin_window_strict()):   # ZOE_PIN_WINDOW_STRICT: a refused voice corrects no stored note
                res = await _ca.maybe_apply(text, user_id, session_id)
            if res is None and not dry and speaker_verified is not False:
                # the NARROW path first: "it's actually a bike shop, not a pike shop" rewrites this member's rows of THIS
                # session (and registers the correction for a digest of an earlier turn that has not landed yet,
                # correction_apply.correct_fact); the store-wide name swap only for the shapes the session path does not read
                # (a relation said - "my sister is Marisol not Marisa" - or a bare swap with no correction cue)
                res = await _ca.maybe_fix_recent(text, user_id, session_id)
                if res is None and _ca.global_swap_allowed(text):
                    res = await _ca.maybe_swap(text, user_id, session_id)
            if res is not None:
                import expert_dispatch as _xd

                return _xd.DispatchResult(
                    domain="memory", reply=res.reply, intent=f"correction_{res.kind}",
                    tier="correction",
                )
        from typed_env import env_bool

        if env_bool("ZOE_ROSTER_NEUTRAL_ASK", False) and user_id not in ("guest", ""):
            import people_roles as _pr

            if _pr.is_unlabelled_roster(text):
                import expert_dispatch as _xd

                return _xd.DispatchResult(
                    domain="people", reply=_pr.roster_reply(text), intent="roster_neutral_ask",
                    tier="roster",
                )
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers conversation-quality tier failed (non-fatal): %s", exc)
    return None


async def _pull_tier(text: str, user_id: str, session_id: str, channel: Optional[str],
                     extra_ctx: Optional[dict], *, dry: bool = False):
    """Pull, not push (``ZOE_PULL_NOT_PUSH``, default on): "what's up?" / "anything for me?"
    delivers what the selector is holding, once, and "not now" / "that was welcome" right after a
    raise or a pull is the person's one-tap signal. Deterministic, whole-utterance phrases only
    (``proactive.pull``); acts only for a real member with something to deliver or a recent
    delivery to tap about, and returns None otherwise - so the router and the brain answer every
    other turn exactly as before. Zoe never speaks first here: the person asked."""
    try:
        import proactive.pull as _pl

        if not _pl.pull_enabled():
            return None
        kind = _pl.classify(text)
        if kind is None:
            return None
        import expert_dispatch as _xd

        lane = (channel or "chat").strip().lower() or "chat"
        if kind.startswith("tap:"):
            if dry:      # a tap only records a signal: a dry replay has none to record
                return None
            reply = await _pl.tap(user_id, text, channel=lane)
            if not reply:
                return None
            return _xd.DispatchResult(domain="proactive", reply=reply,
                                      intent=f"pull_{kind[4:]}", tier="pull")
        res = await _pl.pull(user_id, session_id, channel=lane,
                             speaker_verified=(extra_ctx or {}).get("speaker_verified"), commit=not dry)
        if res is None:
            return await _notifications_only_pull(user_id, lane, extra_ctx, dry=dry)
        # The pendant day review (day_review_raise, ZOE_DAY_REVIEW_RAISE, default OFF = ""): one counts-only sentence when it is
        # waiting, for the identified member only and never in a crowded room. Read-only.
        import day_review_raise as _drr

        _extra = await _drr.pull_addendum(user_id, lane, extra_ctx, dry=dry)
        if _extra:
            res.reply = _extra if res.reply == _pl.EMPTY_REPLY else f"{res.reply} {_extra}"
        # Household notifications (ZOE_NOTIFICATIONS; off = ""): the card goes to this panel and ONE counts-only sentence follows.
        import notifications_store as _nstore

        _notes = await _nstore.pull_addendum(user_id, lane, extra_ctx, alone=res.reply == _pl.EMPTY_REPLY, dry=dry)
        if _notes:
            res.reply = _notes if res.reply == _pl.EMPTY_REPLY else f"{res.reply} {_notes}"
        return _xd.DispatchResult(domain="proactive", reply=res.reply, intent="pull",
                                  ui=res.ui, tier="pull", meta={"delivered": res.delivered})
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers pull tier failed (non-fatal): %s", exc)
        return None


async def _notifications_only_pull(user_id: str, lane: str, extra_ctx: Optional[dict], *, dry: bool = False):
    """"What's up?" while the proactive selector is off (``ZOE_PROACTIVE_SELECTOR``, its default): ``proactive.pull`` answers None,
    yet the household notifications (``ZOE_NOTIFICATIONS``) still light the orb, so they answer the pull on their own. A VERIFIED
    member's own voice turn only (never a guest or an unverified voice); a dry replay says and pushes nothing (``pull_addendum``).
    With the selector ON, its None stays final: it means a guest, a brief about to speak or a lost race, and must not be masked."""
    from proactive.selector import selector_enabled
    import proactive.pull as _pl

    if dry or selector_enabled() or (extra_ctx or {}).get("speaker_verified") is not True or not _pl._member(user_id):
        return None
    import notifications_store as _nstore

    notes = await _nstore.pull_addendum(user_id, lane, extra_ctx, alone=True, dry=dry)
    if not notes:
        return None
    import expert_dispatch as _xd

    return _xd.DispatchResult(domain="proactive", reply=notes, intent="pull", ui={"kind": "pull"}, tier="pull", meta={"delivered": 0})


async def _identity_tier(text: str, user_id: str):
    """Own-identity question → one sentence built from the ACCOUNT, before recall.

    Unflagged (a correctness fix): it acts only on a narrow whole-utterance question
    shape from a REGISTERED account whose account actually holds the fact, and returns
    None otherwise — so the brain answers every other turn exactly as before."""
    try:
        import identity_facts as _idf

        hit = await _idf.maybe_answer(text, user_id)
        if hit is None:
            return None
        kind, reply = hit
        import expert_dispatch as _xd

        return _xd.DispatchResult(
            domain="identity", reply=reply, intent=f"identity_{kind}", tier="identity",
        )
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers identity tier failed (non-fatal): %s", exc)
        return None


async def _ask_to_remember_tier(text: str, user_id: str, session_id: str, speaker_verified: Optional[bool], *, dry: bool = False):
    """The owner's explicit "remember that ..." (Samantha bar S11, ``ZOE_ASK_TO_REMEMBER``, default ON): stored
    verbatim as a ``user_stated`` row and confirmed in ONE sentence that is only said once the row is written
    (``ask_to_remember``). Runs on every channel that uses this core - chat, voice, LiveKit, Telegram - because the
    4B brain under-fires its ``remember_fact`` tool and then says "I'll remember" either way. Acts only on an
    unmistakable ask (one anchored regex first, so any other turn costs nothing) and returns None otherwise, so the
    brain answers every other turn exactly as before. NEVER raises."""
    try:
        import ask_to_remember as _atr

        reply = await _atr.handle(text, user_id, session_id, speaker_verified=speaker_verified, allow_writes=not dry)
        if not reply:
            return None
        import expert_dispatch as _xd

        return _xd.DispatchResult(
            domain="memory", reply=reply, intent="ask_to_remember", tier="ask_to_remember",
        )
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers ask-to-remember tier failed (non-fatal): %s", exc)
        return None


async def resolve(
    text: str,
    user_id: str,
    session_id: str,
    *,
    channel: Optional[str] = None,
    router_decision: Optional[dict] = None,
    extra_ctx: Optional[dict] = None,
    allow_writes: Optional[bool] = None,
    run_tier0: Optional[bool] = None,
    phase: Optional[str] = None,
):
    """Run the deterministic tiers (Tier-0 → Tier-1 → Tier-1.5) for `text`.

    `phase` splits the run in two for a caller whose own stages sit between them (the voice lane's confirmation gate, Skybridge cards
    and keyword intents): ``"conversation"`` runs only the tiers about WHAT THE PERSON JUST SAID (correction, pull, the person half,
    identity, "remember that") and returns; ``"domain"`` runs only what is left (Tier-0, the router, the domain experts). ``None`` is
    both, in the documented order - what chat does. ``"forget"`` answers only a forget instruction (``_forget_turn``, in the wrapper
    below): what a ``forget_after_scope`` lane asks once it knows the member.

    Returns a `DispatchResult` (`.reply`, `.domain`, `.intent`, `.ui`, `.tier`) or
    `None` when nothing confident matches (caller should fall to its brain lane).
    Never raises — any internal error returns `None` (a turn is never broken).

    `channel` selects a profile from CHANNEL_PROFILES (run_tier0 / allow_writes);
    explicit `allow_writes` / `run_tier0` kwargs override it. Pass a precomputed
    `router_decision` (from `semantic_router.route`) to avoid re-embedding.
    `extra_ctx` is merged into the dispatch context (e.g. voice passes db/panel_id).
    `allow_writes=False` keeps the read/recall fast path but defers WRITE intents.
    """
    prof = profile_for(channel)
    # An EXPLICIT allow_writes=False (the replay harness) is not the chat profile's default of False: every tier that would write
    # (remember / forget, edit a held fact, mark a pull delivered) honours it; the chat default does not stop those, only slot-filled intents.
    dry = allow_writes is False
    if allow_writes is None:
        allow_writes = bool(prof.get("allow_writes", True))
    if run_tier0 is None:
        run_tier0 = bool(prof.get("run_tier0", False))
    try:
        import expert_dispatch as _xd

        if not _xd.is_enabled():
            return None

        if phase != "domain":
            cq = await _conversation_quality_tier(
                text, user_id, session_id, (extra_ctx or {}).get("speaker_verified"), dry=dry)
            if cq is not None:
                return cq

            # Pull, not push: "what's up?" delivers what is pending, once (deterministic).
            pt = await _pull_tier(text, user_id, session_id, channel, extra_ctx, dry=dry)
            if pt is not None:
                return pt

            # The person half: hold an owner-stated fact against a bare "No, I'm sure it's X";
            # ask ONE question when a request names a person two contacts share.
            ph = await _person_half_tier(text, user_id, session_id, (extra_ctx or {}).get("speaker_verified"), dry=dry)
            if ph is not None:
                return ph

            # Identity facts come from the account, never from memory.
            if prof.get("identity_tier"):
                idt = await _identity_tier(text, user_id)
                if idt is not None:
                    return idt

            # The owner's explicit "remember that ..." - a deterministic write with its own honest reply,
            # before the router and the brain (ZOE_ASK_TO_REMEMBER). Not gated by the chat profile's allow_writes default (it needs no
            # slot-extraction LLM call, the reason chat defers writes; a registered account only) - but an EXPLICIT allow_writes=False
            # (the replay harness runs on the real member's memory) turns its writes off.
            atr = await _ask_to_remember_tier(
                text, user_id, session_id, (extra_ctx or {}).get("speaker_verified"), dry=dry)
            if atr is not None:
                return atr

            if phase == "conversation":
                return None

        # Tier-0 — deterministic regex read shortcut (opt-in per channel).
        # `tier0_defer_intents` (from the channel profile) names read intents this
        # channel must NOT short-circuit here — e.g. voice defers user-scoped reads
        # so its downstream B3/B4 scope gate stays authoritative.
        if run_tier0:
            t0 = await _tier0(
                text, user_id,
                defer_intents=prof.get("tier0_defer_intents", frozenset()),
                **({"remember_session": session_id} if prof.get("calendar_reask") and session_id else {}),
            )
            if t0 is not None:
                return t0

        # Tier-1 — embedding router (unless the caller precomputed a decision).
        rr = router_decision
        if rr is None:
            import semantic_router as _sr

            # Respect the router's own enable flag — if off, fall to the brain
            # rather than silently embedding anyway.
            if not _sr.is_enabled():
                return None
            # off the loop (A1): route() blocks ~400 ms on the sidecar decode; zoe-data is ONE uvicorn worker
            rr = await asyncio.to_thread(_sr.route, text)
        domain = rr.get("domain") if rr else None
        if domain in (None, "chat"):
            return None

        # Channel-level defer list: this domain is intentionally not fast-pathed on
        # this channel (e.g. voice defers people/memory to the brain). Skip Tier-1.5.
        if domain in prof.get("defer_domains", ()):  # type: ignore[arg-type]
            logger.info("fast_tiers defer domain=%s (channel=%s) → brain", domain, channel)
            return None

        # Ambiguity margin — if the top two domains are within MARGIN, treat as
        # ambiguous and defer to the brain rather than guessing a domain.
        # Skipped when the ACTIVE two-stage router made the call: its decision
        # is already sibling-discriminated (grammar-constrained decode), so the
        # similarity margin no longer measures its ambiguity.
        margin = 0.0 if rr.get("two_stage") else _router_margin()
        if margin > 0:
            scores = rr.get("scores") or {}
            if isinstance(scores, dict) and len(scores) >= 2:
                top = sorted((float(v) for v in scores.values()), reverse=True)
                if (top[0] - top[1]) < margin:
                    logger.info(
                        "fast_tiers ambiguous (margin %.3f < %.2f) → brain",
                        top[0] - top[1], margin,
                    )
                    return None

        # Tier-1.5 — domain-expert dispatch. Base fields are authoritative: build
        # ctx from extra_ctx FIRST, then set user_id/session_id/score so a caller's
        # extra_ctx can never silently overwrite them.
        ctx: dict[str, Any] = dict(extra_ctx or {})
        ctx.update({
            "user_id": user_id,
            "session_id": session_id,
            "score": float(rr.get("score") or 0.0),
        })
        if prof.get("binds_followups") is False:
            ctx["binds_followups"] = False
        # A request for generic advice that one of the owner's durable facts changes ("What should I wear tomorrow? It's meant to
        # be really cold." from a 6 am dog walker) is the BRAIN's, with the hop's facts in front of it: the weather expert answered
        # it from the forecast alone ("Yes, I'd take a jacket, it's around 19 degrees") and the fact never got a say (day-sim S9b).
        if await _hop_owns_turn(text, user_id):
            logger.info("fast_tiers defer domain=%s (personalisation hop owns the turn) → brain", domain)
            return None
        res = await _xd.dispatch(domain, text, ctx, write_ok=allow_writes)
        if res is not None and not getattr(res, "tier", ""):
            try:
                res.tier = "tier1.5"
            except Exception:
                pass
        return res
    except Exception as exc:  # never let the fast path break a turn
        logger.warning("fast_tiers.resolve failed (non-fatal): %s", exc)
        return None


def _forget_claim(text: str):
    """The forget route's claim on this turn (``forget_route.decide``), or None. NEVER raises."""
    try:
        import forget_route

        return forget_route.decide(text)
    except Exception:  # noqa: BLE001
        return None


async def _forget_turn(text: str, claim, user_id: str, session_id: str, kwargs: dict):
    """The answer to a turn the forget route owns. It runs before every tier that can take a turn as the answer to something Zoe asked,
    showed or said (``_resolve_tiers``), so no open question, card or router ever sees the words. In order:

    1. "forget that" right after an answer NAMED a row (or the row the member tapped) means that row: ``_provenance_tier``.
    2. What Zoe had asked before is over: the member moved on, and a later "yes" must not answer it.
    3. ``forget_route.answer``.

    The handlers read ``claim.normalised``; ``text``, the words as said, only numbers and records the turn.
    A channel whose profile says ``forget_after_scope`` gets None unless it asks with ``phase="forget"``, once it knows the member.
    NEVER raises."""
    channel, ctx = kwargs.get("channel"), kwargs.get("extra_ctx") or {}
    if profile_for(channel).get("forget_after_scope") and kwargs.get("phase") != "forget":
        return None
    res = await _provenance_tier(text, user_id, session_id, kwargs, forget=claim)
    try:
        import forget_route
    except Exception:  # noqa: BLE001 - it claimed this turn, so it is loaded
        return res
    try:
        # an answered tap is spent already; one that is there again is a forget that stopped half way, and its repeat needs it
        forget_route.end_open_questions(user_id, session_id, str(ctx.get("panel_id") or "") if res is None else "")
    except Exception as exc:  # noqa: BLE001 - bookkeeping: it decides nothing
        logger.warning("fast_tiers: open questions not ended (%s)", type(exc).__name__)
    if res is not None:
        return res
    try:
        res = await forget_route.answer(text, user_id, speaker_verified=ctx.get("speaker_verified"), lane=channel or "", claim=claim)
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers forget turn failed (non-fatal): %s", type(exc).__name__)
        return res
    if res is not None:
        try:
            import memory_provenance as _mp

            _mp.note_direct_reply(user_id, res.tier, session_id, domain=res.domain)
        except Exception:  # noqa: BLE001
            pass
    return res


async def _hop_owns_turn(text: str, user_id: str) -> bool:
    """True when ``text`` is a generic-advice request with at least one durable owner fact that changes the answer
    (``personalisation_hop``): a domain expert must not answer it. The pure shape check comes first, so every other
    turn pays nothing; the one bounded read is the hop's own (it logs counts only). NEVER raises - a failure is False."""
    try:
        import personalisation_hop as _ph

        if not _ph.advice_topics(text):
            return False
        return bool(await _ph.build(user_id, text))
    except Exception as exc:  # noqa: BLE001 - the hop must never break a turn
        logger.debug("fast_tiers hop check failed (non-fatal): %s", type(exc).__name__)
        return False


# `TurnOutcome` is the channel-neutral alias for the core's return type so callers
# can read either name (see plan §3.2). The field set is unchanged (`.reply` etc).
try:  # pragma: no cover - import-time alias
    from expert_dispatch import DispatchResult as TurnOutcome  # noqa: F401
except Exception:  # pragma: no cover
    TurnOutcome = None  # type: ignore


# ── BM5: provenance answers + memory control (ZOE_MEMORY_PROVENANCE_ANSWERS, default ON) ─────────────────────────────
#
# "why did you say that?", "what do you know about me?", "that's wrong, it's X" / "forget it" right after an answer, and the
# off-the-record verb are ONE deterministic tier in front of everything above (provenance_answers). It is applied as a wrapper
# AROUND ``resolve`` - defined last, so every caller (chat, voice, LiveKit, Telegram) gets it through the unchanged name and the
# tiers' own bodies stay untouched - and the wrapper also records, for every OTHER tier's reply, that a deterministic tier (not
# the memory packet) answered, so "why did you say that?" can say so instead of explaining the wrong reply.
import functools as _functools

_resolve_core = resolve


def _on_record(write, *args, **kwargs):
    """A ledger write around an answer, in its own ``try``: one that fails is logged and changes nothing. Inside the tier's ``try`` it dropped
    the answer: a note Zoe had named was forgotten and then the turn before it as well. What ``write`` returns, or None when it failed."""
    try:
        return write(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("fast_tiers: a turn was not recorded (%s)", type(exc).__name__)
        return None


def _needs_the_count(text: str, claim) -> bool:
    """Is this a forget that names nothing itself, so that only the turn count says what it means? Claimed: the route's own reading. Not
    claimed ("forget it", "delete that"): the words the named note, the router head and the post-turn hook read as one."""
    if claim is not None:
        return claim.kind in ("last", "which")
    import provenance_answers
    import turn_forget

    return provenance_answers.is_forget_it(text) or turn_forget.is_forget_turn(text)


async def _provenance_tier(text: str, user_id: str, session_id: str, kwargs: dict, *, forget=None):
    """The provenance / memory-control tier, or None. Numbers the turn and claims an off-the-record turn FIRST (every turn, so the
    ledger stays aligned), then answers a recognised shape. ``forget``: the forget route's claim on this turn, so only "forget that" said of
    a row Zoe just named is answered here, from the claim's normalised words; any other forget is never read as the correction of that row. NEVER raises."""
    try:
        import memory_provenance as _mp

        if not _mp.enabled():
            return None
        uid = (user_id or "").strip()
        if not uid:
            return None
        counted = _on_record(_mp.note_user_turn, uid, text, session_id)
        _on_record(_mp.claim_turn, uid, text)
        import provenance_answers as _pa

        # THE RULE: a turn that could not be counted stops ONLY the forgets that need the count to pick their target ("forget that" / "forget it",
        # the named turn, the last turn): the wrong turn is a wrong delete, so nothing goes and she says it is unfinished. A forget whose target is
        # in its words or an id (a name, a topic, a fact, a tapped note) goes ahead, and the failure is only logged.
        blind = None
        if not counted and _mp.is_tracked(uid) and _needs_the_count(text, forget):
            import expert_dispatch as _xd
            import forget_topic

            logger.warning("fast_tiers: turn not counted, a forget without its own target was stopped")
            blind = _xd.DispatchResult(domain="memory", reply=forget_topic.UNFINISHED_REPLY, intent="provenance_answer", tier="provenance",
                                       forget_claimed=True)
        if forget is not None:
            text = forget.normalised
            if not _pa.is_forget_it(text):
                return blind
        # memories by voice (ZOE_MEMORIES_VOICE, default OFF = returns before any work): on a panel, "what do you know about me?"
        # answers for the TURN's member (voice session / fresh PIN) with a private card; "forget that I ..." and the tapped-row
        # correction go through the existing audited forget / correction paths. Inside this tier so the turn is numbered first.
        import forget_route as _fr
        import memories_voice as _mv

        async with _fr.exit_rules(uid):
            answered = await _mv.tier(text, uid, session_id, channel=kwargs.get("channel"), extra_ctx=kwargs.get("extra_ctx"),
                                      allow_writes=kwargs.get("allow_writes") is not False)
        # Words that are only a forget, answered here by the forget of the row they mean: finished, whoever claimed the turn ("delete that" is
        # no claim of the route's). The post-turn hook would take the turn before as well.
        forgot = _pa.is_forget_it(text) or bool(_mv.fact_forget(text))
        if answered is not None:
            _on_record(_mp.note_direct_reply, uid, "memories", session_id, domain="memory")
            answered.forget_claimed = forgot
            return answered
        if blind is not None:       # after the tap above: that is an exact id
            return blind
        async with _fr.exit_rules(uid):
            reply = await _pa.handle(
                text, uid, session_id, channel=kwargs.get("channel"),
                speaker_verified=(kwargs.get("extra_ctx") or {}).get("speaker_verified"),
                allow_writes=kwargs.get("allow_writes") is not False,
            )
        if not reply:
            return None
        _on_record(_mp.note_direct_reply, uid, "provenance", session_id)
        import expert_dispatch as _xd

        return _xd.DispatchResult(domain="memory", reply=reply, intent="provenance_answer", tier="provenance", forget_claimed=forgot)
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers provenance tier failed (non-fatal): %s", exc)
        return None


async def _distress_tier(text: str, user_id: str, kwargs: dict):
    """The distress hand-off (``ZOE_DISTRESS_HANDOFF``, default enforce): FIRST, before any tier that could answer; the fixed pointer to a human, no brain. NEVER raises."""
    try:
        import distress_handoff as _dh

        reply = await _dh.handle(text, user_id, dry=kwargs.get("allow_writes") is False)
        if reply:
            import expert_dispatch as _xd

            return _xd.DispatchResult(domain="safety", reply=reply, intent="distress_handoff", tier="distress_handoff")
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers distress tier failed (non-fatal): %s", exc)
    return None


async def _feedback_tier(text: str, user_id: str, session_id: str, kwargs: dict):
    """"that was wrong" / "good answer" leave the thumb the chat buttons leave (``conversation_feedback``). A wrong verdict writes its
    row and returns None (the turn goes on to whatever answers it); a kind verdict answers in four words. NEVER raises."""
    try:
        import conversation_feedback as _cf

        reply = await _cf.handle(
            text, user_id, session_id, speaker_verified=(kwargs.get("extra_ctx") or {}).get("speaker_verified"),
            allow_writes=kwargs.get("allow_writes") is not False,
        )
        if not reply:
            return None
        import expert_dispatch as _xd

        return _xd.DispatchResult(domain="feedback", reply=reply, intent="conversation_feedback", tier="feedback")
    except Exception as exc:  # never let the tier break a turn
        logger.warning("fast_tiers feedback tier failed (non-fatal): %s", exc)
        return None


async def distress(text: str, user_id: str):
    """The distress hand-off alone, for a lane that answers a forget itself (``phase="forget"``): it comes before everything, the identity
    gate included. NEVER raises."""
    return await _distress_tier(text, user_id, {})


def _qa7_conversation_tier(text: str, user_id: str):
    """Two whole-utterance shapes answered in code (QA round 7), before any router or model:

    * a guest's "remember me" / "forget me" / "who am I" (``guest_asks``): the honest answer, never a false "I'll remember".
    * a spelled-short goodnight ("gnite", "nite nite", "gn"; ``clean_goodbye.is_goodnight_short``): a goodbye, never "do you want me to
      do something with the light?" (the head has no class for it and the brain guessed a device).
    NEVER raises."""
    try:
        import expert_dispatch as _xd
        import guest_asks as _ga

        line = _ga.reply(text, user_id)
        if line:
            return _xd.DispatchResult(domain="guest", reply=line, intent=f"guest_{_ga.kind(text)}", tier="guest_asks")
        import clean_goodbye as _cg

        if _cg.is_goodnight_short(text):
            return _xd.DispatchResult(domain="chat", reply=_cg.farewell_fallback("night"), intent="goodnight", tier="goodnight")
    except Exception as exc:  # noqa: BLE001 - never let the tier break a turn
        logger.warning("fast_tiers qa7 conversation tier failed (non-fatal): %s", exc)
    return None


async def _weather_place_tier(text: str, user_id: str, session_id: str, kwargs: dict):
    """A weather question that NAMES a place is the weather expert's, and "and in albany" right after a weather answer is the same question
    (``weather_followup``; QA round 7: "temp in albany" went to the people expert and then a model stub, "and broome" to "I'm not sure what
    you mean"). Deterministic, before the router; the expert plans the place, a model never does. NEVER raises."""
    try:
        import weather_followup as _wf

        carried = None
        scope = _wf.recent(user_id, session_id)
        if scope is not None:
            carried = _wf.followup_text(text, scope)
        plan_text = carried or _wf.explicit_text(text)
        if not plan_text:
            return None
        if await _hop_owns_turn(text, user_id):
            return None          # generic advice that a durable fact of the owner changes is the brain's (same rule as _resolve_core)
        import expert_dispatch as _xd

        ctx: dict[str, Any] = dict(kwargs.get("extra_ctx") or {})
        ctx.update({"user_id": user_id, "session_id": session_id, "score": 1.0})
        res = await _xd.dispatch("weather", plan_text, ctx, write_ok=kwargs.get("allow_writes") is not False)
        if res is not None and not getattr(res, "tier", ""):
            res.tier = "weather_place"
        if res is not None and getattr(res, "reply", ""):
            _wf.note(user_id, session_id, plan_text)     # the EFFECTIVE question: a bare "and broome" must not erase the inherited day
        return res
    except Exception as exc:  # noqa: BLE001 - never let the tier break a turn
        logger.warning("fast_tiers weather place tier failed (non-fatal): %s", exc)
        return None


def _struggle_ack(text: str):
    """``ZOE_STRUGGLE_DETECT=on`` only: a bare "that was wrong" that NO tier answered gets one short deterministic line instead of
    a model turn (the verdict row is ``conversation_feedback``'s, the struggle event the detector's). Off / shadow = None, so the
    turn goes on exactly as before. NEVER raises."""
    try:
        import struggle_detector as _sd

        line = _sd.ack_line(text)
        if not line:
            return None
        import expert_dispatch as _xd

        return _xd.DispatchResult(domain="feedback", reply=line, intent="struggle_ack", tier="struggle_ack")
    except Exception:  # noqa: BLE001
        return None


def _calc_tier(text: str, user_id: str, session_id: str):
    """Spoken arithmetic and its follow-ups, answered deterministically (no model, no I/O). The "last result" is kept per
    (user, conversation) for ``calc_speech.WINDOW_S``. NEVER raises."""
    try:
        import calc_speech as _cs

        reply = _cs.answer(text, f"{user_id}|{session_id}")
        if not reply:
            return None
        import expert_dispatch as _xd

        return _xd.DispatchResult(domain="math", reply=reply, intent="calculate", tier="calc")
    except Exception as exc:  # noqa: BLE001 - never let the tier break a turn
        logger.warning("fast_tiers calc tier failed (non-fatal): %s", exc)
        return None


def _that_has_moved_on(user_id: str, session_id: str, res) -> None:
    """A tier answered this turn, so the caller never reaches ``intent_router.detect_and_extract_intent``, which is where a
    turn about something else ends the reminder "cancel that" binding. End it here by the same rule: a later "cancel that" in
    this conversation must not delete a reminder set before this turn. (A tier that itself set or cancelled a reminder keeps
    it.) Never raises; ``intent_router`` is only looked up, never imported (not loaded = no binding exists)."""
    try:
        import sys

        router = sys.modules.get("intent_router")
        if router is not None and session_id and getattr(res, "intent", "") not in ("reminder_create", "reminder_cancel"):
            router._forget_reminder_just_set(user_id, "", str(session_id))
    except Exception:  # noqa: BLE001
        pass


@_functools.wraps(_resolve_core)
async def resolve(text: str, user_id: str, session_id: str, **kwargs):  # noqa: F811 - the documented wrapper
    if not _WARM:
        await asyncio.to_thread(warm)  # cold: the tiers' first imports run off the loop (A6 step 2)
    res = await _resolve_tiers(text, user_id, session_id, **kwargs)
    if res is not None:
        _that_has_moved_on(user_id, session_id, res)
        try:  # failure capture (ZOE_STRUGGLE_OUTCOMES, default off): WHICH tier answered - one deque append, never raises
            import struggle_detector as _sd

            _sd.note_handler(session_id, user_id, "tier", f"{getattr(res, 'tier', '') or 'tier1.5'}/{getattr(res, 'intent', '') or '-'}")
        except Exception:  # noqa: BLE001
            pass
    return res


def _routines_wanted() -> bool:
    """Both routines flags on (``ZOE_ROUTINES=on`` and ``ZOE_ROUTINE_VOICE`` shadow | on), read once per turn. Checked BEFORE the
    tier is imported: a flag-off turn never loads ``routines_tier`` / ``routines_store`` or compiles their patterns."""
    try:
        from typed_env import flag

        return (str(flag("ZOE_ROUTINES") or "off").strip().lower() == "on"
                and str(flag("ZOE_ROUTINE_VOICE") or "off").strip().lower() in ("shadow", "on"))
    except Exception:  # noqa: BLE001 - an unreadable flag is off
        return False


def _routines_turn_begins(session_id: str) -> None:
    """Every turn's start (flags on only, nothing imported otherwise): the routines walk survives only when the routines tier itself
    sees the next turn (``routines_tier.turn_begins``), so a turn answered by a tier above it ends the walk."""
    if not _routines_wanted():
        import sys                                    # flags off: never import; but a tier loaded earlier still sees the turn pass
        loaded = sys.modules.get("routines_tier")
        if loaded is not None:
            try:
                loaded.turn_begins(session_id)
            except Exception:  # noqa: BLE001
                pass
        return
    try:
        import routines_tier as _rt

        _rt.turn_begins(session_id)
    except Exception:  # noqa: BLE001 - never breaks a turn
        pass


async def _routines_tier(text: str, user_id: str, session_id: str, kwargs: dict):
    """The routines tier, imported only when its flags are on (see ``_routines_wanted``). Never raises."""
    if not _routines_wanted():
        return None
    try:
        import routines_tier as _rt

        return await _rt.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                              extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
    except Exception:  # noqa: BLE001 - the tier never breaks a turn
        return None


async def _resolve_tiers(text: str, user_id: str, session_id: str, **kwargs):
    # A reply that ANSWERS Zoe's own pending reminder offer ("yes please, 2:45 so i'm not late") is not a time question: the domain
    # tiers would hand the bare words to the time expert ("It's 8:54 AM"). Defer the whole turn (flag-gated ZOE_OFFER_FOLLOWUP_BINDING,
    # default off, a cheap shape check first) so the caller's reminder / brain lane, which has the conversation, acts on the offer.
    # The deferral comes AFTER the distress tier on the chat path (phase None): "sure 3pm because I want to hurt myself" must reach the
    # crisis handling, never a reminder. phase="domain" means the conversation half (distress included) already ran.
    async def _offer_reply_deferred() -> bool:
        try:
            from intent_router import reminder_offer_reply_text as _rem_offer

            return bool(await _rem_offer(text, user_id, session_id=session_id))
        except Exception:  # noqa: BLE001 - the binding never breaks a turn
            return False

    # A forget instruction is the forget route's: no tier below may take it as an answer, a correction or a command (a dry replay
    # erases nothing and runs as any other turn).
    claimed = _forget_claim(text) if kwargs.get("allow_writes") is not False else None
    if kwargs.get("phase") == ("domain" if claimed else "forget"):
        return None
    if kwargs.get("phase") == "domain" and await _offer_reply_deferred():
        return None
    # `phase="domain"` is the second half of a split run (the caller ran `phase="conversation"` already): the wrapper tiers
    # (distress, provenance, feedback, self-model) are part of the conversation half, so they must not run - or count the turn - twice.
    if kwargs.get("phase") != "domain":
        _routines_turn_begins(session_id)
        calendar_memo = _take_calendar_read(user_id, session_id, kwargs)
        if kwargs.get("phase") != "forget":          # that caller ran ``distress`` itself, before its identity gate
            answered = await _distress_tier(text, user_id, kwargs)
            if answered is not None:
                return answered
        if claimed:
            return await _forget_turn(text, claimed, user_id, session_id, kwargs)
        # "No, Friday" right after a typed calendar answer: the read for Friday, before the feedback / correction / hold-the-fact
        # tiers can take it for a dispute of a stored fact. Only when the previous turn left a calendar memo.
        if calendar_memo is not None:
            answered = await _calendar_reask_tier(text, user_id, session_id, calendar_memo)
            if answered is not None:
                return answered
        if kwargs.get("phase") != "conversation" and await _offer_reply_deferred():
            return None
        # Feedback FIRST (after distress): a verdict is recorded even when a later stage answers it ("that's wrong, it's Thursday" after
        # an explained answer is the provenance fix's, and still leaves its `correction` row). The wrong verdicts only write and go on.
        answered = await _feedback_tier(text, user_id, session_id, kwargs)
        if answered is not None:
            return answered
        answered = await _provenance_tier(text, user_id, session_id, kwargs)
        if answered is not None:
            return answered
        answered = _qa7_conversation_tier(text, user_id)
        if answered is not None:
            return answered
        # voice_enrollment (ZOE_ENROLL_OFFER, default OFF = returns before any work): the spoken yes/no to Zoe's offer to learn a voice, "learn
        # my voice" / "forget my voice" / "do you know my voice?", and the close-of-conversation moment that may queue the offer.
        try:
            import voice_enrollment as _ve

            _ctx = kwargs.get("extra_ctx") or {}
            answered = await _ve.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                      speaker_verified=_ctx.get("speaker_verified"), panel_id=_ctx.get("panel_id"),
                                      allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # named_guests (ZOE_NAMED_GUESTS, default OFF = returns before any work): "learn Quinn's voice" / "forget Quinn's voice" from a
        # verified adult member at the panel (a guest is a person in the member's own layer, never an account).
        try:
            import named_guest_enrol as _nge

            _ctx = kwargs.get("extra_ctx") or {}
            answered = await _nge.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                      speaker_verified=_ctx.get("speaker_verified"), panel_id=_ctx.get("panel_id"),
                                      allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # named_guest_clips (ZOE_NAMED_GUEST_CLIPS, default OFF): "who was that this morning?" plays a saved unknown-voice clip to a
        # verified adult member, and their "that's Quinn" names it. A guest / unverified voice / child gets None (ordinary speech).
        try:
            import named_guest_clips as _ngc

            _ctx = kwargs.get("extra_ctx") or {}
            answered = await _ngc.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                       speaker_verified=_ctx.get("speaker_verified"), panel_id=_ctx.get("panel_id"),
                                       allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # omi_link (no flag of its own; ZOE_OMI_DEVICE_OWNERS off = it says linking is off): "link my pendant" / "unlink my pendant" /
        # "is my pendant linked?" from a verified member at the panel. A whole-utterance cue only; every other turn gets None.
        try:
            import omi_link_tier as _olt

            _ctx = kwargs.get("extra_ctx") or {}
            answered = await _olt.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                       speaker_verified=_ctx.get("speaker_verified"), panel_id=_ctx.get("panel_id"),
                                       allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # self_model (ZOE_SELF_MODEL, default shadow = a log line and nothing else): "what can you do?", "can you order groceries?",
        # "are you always listening?" are answered from the model GENERATED from the real registries, never from the 4B's imagination.
        try:
            import self_model as _sm

            answered = await _sm.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                      speaker_verified=(kwargs.get("extra_ctx") or {}).get("speaker_verified"))
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # session_status: "who is logged in / am I signed in" on the voice lane is answered from the resolved identity of the
        # turn (a member's own name, or "nobody is signed in"), never routed to the lists domain and the brain.
        try:
            import session_status as _ss

            answered = await _ss.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                      extra_ctx=kwargs.get("extra_ctx"))
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # the day review as a conversation (ZOE_DAY_REVIEW_RAISE + ZOE_OMI_DAY_REVIEW=on, default OFF = returns before any work):
        # "what did you find in my day?" / "anything from today?" - a counts-only summary + the private card for the identified
        # member, the phone in a crowded room; a "not now" right after a raise is recorded and passes on. Read-only.
        try:
            import day_review_raise as _drr

            answered = await _drr.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                       extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # the morning transcript check (ZOE_TRANSCRIPT_CHECK=on, default OFF = returns before any work): takes a turn ONLY when it answers
        # the one ask Zoe just made ("yes" opens the panel screen, "later" leaves the notification) or fills a "say it" the owner started.
        try:
            import transcript_check as _tcheck

            answered = await _tcheck.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                          extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # household notifications (ZOE_NOTIFICATIONS; off = returns before any work): takes a turn ONLY when it answers the one
        # "you also have 3 notifications" line Zoe just said ("read them" reads the titles, "later" leaves them on the panel).
        try:
            import notification_tail as _ntail

            answered = await _ntail.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                         extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # panel review cards (ZOE_PANEL_REVIEW_CARDS, default OFF = returns before any work): "what's on my plate?", "I've done the
        # plumber one", "review my day" - the member's own open loops / day review, read back + a private card on THIS panel only.
        try:
            import panel_review_cards as _prc

            answered = await _prc.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                       extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # routines (ZOE_ROUTINES + ZOE_ROUTINE_VOICE, both default OFF = returns before any work): "done" / "skip" / "later" to the
        # step Zoe just named, "what's next?", a one-off line ("remind me to take the drill to work tomorrow", only when a routine
        # fits; a clock time steps aside to the reminder path), "I'm off" with an undone take-with line. medical_safety.detect first.
        answered = await _routines_tier(text, user_id, session_id, kwargs)
        if answered is not None:
            return answered
        # intercom (ZOE_INTERCOM, default OFF = returns before any work): "tell the kitchen dinner's ready", "announce: ...", "call the
        # kitchen" - a member's words spoken on another panel, under the owner's call rules (guests never, quiet hours, adults drop in).
        try:
            import intercom as _ic

            answered = await _ic.tier(text, user_id, session_id, channel=kwargs.get("channel"),
                                      extra_ctx=kwargs.get("extra_ctx"), allow_writes=kwargs.get("allow_writes") is not False)
        except Exception:  # noqa: BLE001 - the tier never breaks a turn
            answered = None
        if answered is not None:
            return answered
        # a command waiting for a device that is not connected (ZOE_HOME_KEEP_TRYING, default OFF = this flag read): "stop", "cancel",
        # "stop trying" call it off. Every other turn gets None.
        from typed_env import flag as _flag

        if _flag("ZOE_HOME_KEEP_TRYING"):
            import home_keep_trying as _hkt

            answered = await _hkt.tier(text, user_id, panel_id=(kwargs.get("extra_ctx") or {}).get("panel_id"),
                                       allow_writes=kwargs.get("allow_writes") is not False)
            if answered is not None:
                return answered
        # calculator: spoken arithmetic ("two plus two", "what about 3 times pi") and its follow-ups ("that one divided by 3.5", "times
        # three") against the conversation's last result (calc_speech). A safe closed-vocabulary parser; anything else returns None.
        answered = _calc_tier(text, user_id, session_id)
        if answered is not None:
            return answered
    res = await _weather_place_tier(text, user_id, session_id, kwargs) if kwargs.get("phase") != "conversation" else None
    if res is None:
        res = await _resolve_core(text, user_id, session_id, **kwargs)
    if (res is not None and getattr(res, "tier", "") != "weather_place"
            and (getattr(res, "domain", "") == "weather" or getattr(res, "intent", "") == "weather")):
        try:        # the conversation's last answer was the weather: "and in albany" is the same question (weather_followup)
            import weather_followup as _wf

            _wf.note(user_id, session_id, text)
        except Exception:  # noqa: BLE001
            pass
    if res is None and kwargs.get("phase") != "domain":
        res = _struggle_ack(text)
    if res is not None and getattr(res, "reply", ""):
        try:
            import memory_provenance as _mp

            _mp.note_direct_reply(user_id, getattr(res, "tier", "") or "direct", session_id,
                                  domain=getattr(res, "domain", "") or "")
        except Exception:  # noqa: BLE001
            pass
    return res
