import asyncio
import contextlib
import random
import base64
import contextvars
import importlib.util
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from types import SimpleNamespace
from urllib.parse import quote_plus

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from auth import get_current_user
import panel_principal
from database import get_db
# Every per-turn UI push goes to the ORIGINATING panel's channel only (A11, 2026-10-18), never "all".
from push import panel_channel as _panel_channel
from stt_wake_strip import _strip_wake_word
from log_redaction import utterance_tag as _utt_tag
from typed_env import env_bool, env_float, env_int, env_list, env_str
import conversation_handle as _conv
from user_filters import is_unidentified as _is_unidentified
import voice_first_sound as _first_sound
import voice_speaker_sessions as _speaker_sessions
import first_text_trace as _first_text_trace
import voice_reply_shape as _reply_shape
import voice_speculation as _speculation
import voice_phrases as _vp
import panel_compose as _panel_compose
import panel_event_card as _pec
import panel_item_card as _pic
import voice_stt_stream as _stt_stream
import voice_utterance_shape as _utterance_shape
import voice_turn_timing as _voice_turn_timing
from moonshine_vad_state import reset_silero_state, transcriber_lib
import speaker_adaptation
import speaker_models
import traffic_class
import unclear_turn
import user_erase_gate as _erase_gate
from voice_speaker_id import _cosine_similarity
# Waterfall engine mechanics live in tts_waterfall; they are re-exported here so
# existing importers (main.py health detail, tests that monkeypatch this module,
# tests/replay_samples.py, scripts/perf/measure_tts.py) keep working unchanged.
from tts_waterfall import (
    _clean_for_speech,
    _has_espeak_ng,
    _kokoro_http_client,
    _synthesize_espeak,
    _synthesize_kokoro_sidecar,
    _synthesize_local_service,
    TTS_MODE_KOKORO,
    tts_mode,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/voice", tags=["voice"])
# Set while one PART of a two-request utterance runs (_two_requests_turn): the part's words are kept, its audio is not made.
_TEXT_ONLY_TURN: contextvars.ContextVar[bool] = contextvars.ContextVar("zoe_voice_text_only_turn", default=False)
# ...and the speaker-forget epoch the whole utterance read before its first await (warm_speaker), so no part reads a later one.
_SPLIT_FORGET_EPOCH: contextvars.ContextVar = contextvars.ContextVar("zoe_voice_split_forget_epoch", default=None)
# ...and WHICH part (1-based) of a two-request utterance runs now; None = an ordinary turn. Set only by _two_requests_turn, never read
# from the request payload (a caller's own ``_split_part`` field must not change what a turn does, least of all with the flag off).
_SPLIT_PART_N: contextvars.ContextVar = contextvars.ContextVar("zoe_voice_split_part_n", default=None)
# ZOE_SPEAKER_LATE_CLAIM: True only inside the voice_command task voice_turn_stream starts after it really waited for a late
# speaker claim. Never read from a request payload: a caller's own ``_speaker_late`` / ``speaker_late`` key changes nothing.
_SPEAKER_LATE_TURN: contextvars.ContextVar[bool] = contextvars.ContextVar("zoe_voice_speaker_late_turn", default=False)

# Strong references to fire-and-forget background tasks. asyncio only keeps a
# WEAK reference to tasks created by ensure_future, so a GC mid-flight could
# cancel a DB-writing coroutine partway through — that's what corrupted the
# asyncpg connection ("another operation is in progress") and silently dropped
# chat_messages saves. Holding the task here until it finishes prevents that.
_BG_TASKS: set = set()


def _warn_if_panel_deaf(panel_id) -> None:
    """One rate-limited WARNING when a voice turn targets a panel with zero push subscribers.

    Every voice:* event and answer card reaches the wall panel ONLY over its /ws/push socket,
    and ``broadcast``'s delivered count used to be ignored, so a deaf panel looked healthy
    server-side (2026-10-12). Lives in its own try so it can never skip the broadcast it
    precedes (tests swap ``push`` for a namespace with no such method)."""
    try:
        from push import broadcaster
        broadcaster.warn_if_panel_deaf(panel_id)
    except Exception:
        pass


def _panel_can_see(panel_id) -> bool:
    """Is the target panel able to show a pushed form/card right now? (push.panel_live)

    Gates every "check the panel / tap Done" line: while the wall panel was deaf
    (2026-10-12) the voice path kept sending the owner to a form that never showed.
    Fails CLOSED — if liveness cannot be read, say the result aloud."""
    try:
        from push import panel_live
        return bool(panel_live(panel_id))
    except Exception:
        return False


def _list_add_reply_text(item_text: str, items: list, panel_live: bool) -> str:
    """Spoken reply for the list_add panel-form flow. Only points at the panel when it can
    be seen. Otherwise NOTHING is claimed as written: this flow only queues a form and the
    insert happens when someone taps Done, so with a dead panel the item is NOT on the list.
    The honest line says so; a plain "show my list" is a read and is just said aloud."""
    if panel_live:
        # NOT "I've added ...": nothing is saved until Done is tapped, so the sentence must not say it was.
        return f"Tap Done on the panel to save {item_text} to your list." if item_text else "Here's your shopping list."
    existing = [str(i) for i in (items or []) if str(i).strip() and str(i).strip() != item_text]
    shown = existing[:8]
    more = "" if len(existing) <= 8 else f", and {len(existing) - 8} more"
    if len(shown) > 1:
        spoken = f"{', '.join(shown[:-1])} and {shown[-1]}{more}"
    else:
        spoken = shown[0] if shown else ""
    if item_text:
        lead = f"I can't show the panel right now, so I haven't added {item_text} to your list yet. Ask me again in a moment."
        return lead + (f" What's on it now: {spoken}." if spoken else "")
    return f"Here's your shopping list: {spoken}." if spoken else "Your shopping list is empty."


def _calendar_form_reply_text(title: str, date: str, time_: str, panel_live: bool) -> str:
    """Spoken reply for the calendar_create panel-form flow (same rule as _list_add_reply_text)."""
    if panel_live:
        return "Here's your calendar event — check the details and tap Confirm to save."
    what = f"{title} on {date}" + (f" at {time_}" if time_ else "") if title else f"an event on {date}"
    return (
        f"I drafted {what}, but I can't show it on the panel right now, so I haven't saved it. "
        "Try again in a moment."
    )


def _spawn_bg(coro) -> None:
    """Schedule a background coroutine with a strong reference (see _BG_TASKS).

    Inside a SPECULATIVE turn (B1.1, verdict pending) every background side
    effect — history rows, memory passes, escalations — is queued until the
    verdict and dropped on cancel (``voice_speculation.defer_until_commit``);
    otherwise ``coro`` is scheduled unchanged."""
    try:
        coro = _speculation.defer_until_commit(coro, "background")
        t = asyncio.ensure_future(coro)
    except Exception as exc:  # no running loop — run inline best-effort
        logger.warning("_spawn_bg could not schedule task: %s", exc)
        return
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)

def _stream_in_turn_context(agen):
    """``agen`` (a voice turn's lazy stream body) driven in a COPY of the CURRENT context, wherever it is iterated.

    ``voice_command`` binds per-turn ContextVars before its chat tier returns the lazy StreamingResponse - the speaker
    gate's verdict (``restraint.bind_verdict``: the restraint rule, the spoken-mute refusal, the risk-cue silence), the
    arrival row (``_USER_TURN_SAVED``), a speculative turn's gate. The brain runs INSIDE the body, and on
    ``/voice/turn_stream`` the body is pulled by the OUTER request task (and a ``_first_task`` copy of it for the filler
    race), not by the ``sub_task`` that ran ``voice_command`` - so none of those bindings were visible to the brain
    (2026-10-19: every panel stream turn read ``restraint.current_verdict() is None``, an unconfirmed voice read as a typed
    turn). Call it where the body is CREATED, inside ``voice_command``: the copy is taken there."""
    return _drive_in_context(agen, contextvars.copy_context())


async def _drive_in_context(agen, ctx: contextvars.Context):
    """Yield ``agen``'s items one at a time, every step of ``agen`` running in ONE task whose context is a copy of ``ctx``
    (Python 3.10 has no ``create_task(context=)``). Lockstep, no read-ahead: a step starts only when the consumer asks for
    the next item, so a filler / speculation race sees the same timing as pulling ``agen`` directly. Consumer cancelled
    mid-step -> that step is cancelled; consumer closed between steps -> ``agen.aclose()`` runs (its ``finally`` sees
    GeneratorExit at its ``yield``, as before); an exception from ``agen`` (a CancelledError included) re-raises here."""
    want: asyncio.Queue = asyncio.Queue()
    got: asyncio.Queue = asyncio.Queue()
    busy = False

    async def _pump() -> None:
        nonlocal busy
        while True:
            try:
                more = await want.get()
            except asyncio.CancelledError:
                # cancelled between steps (a consumer cancel that raced the step's end): the body still gets its close
                await agen.aclose()
                raise
            if not more:
                await agen.aclose()
                return
            busy = True
            try:
                item = await agen.__anext__()
            except StopAsyncIteration:
                got.put_nowait((False, None))
                return
            except BaseException as exc:  # noqa: BLE001 - forwarded to the consumer, re-raised there
                got.put_nowait((False, exc))
                if isinstance(exc, Exception):
                    return
                raise
            finally:
                busy = False
            got.put_nowait((True, item))

    pump = ctx.run(asyncio.get_running_loop().create_task, _pump())
    _BG_TASKS.add(pump)   # a strong reference: a cancelled consumer does not wait for the body's finally (below)
    pump.add_done_callback(_BG_TASKS.discard)
    try:
        while True:
            want.put_nowait(True)
            ok, val = await got.get()
            if not ok:
                if val is not None:
                    raise val
                return
            yield val
    finally:
        if not pump.done():
            if busy:
                pump.cancel()
                want.put_nowait(False)   # a body that swallows the cancel and yields again is still closed, not left waiting
            else:
                want.put_nowait(False)
                try:
                    await pump
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a failing finally of the body must not mask the close
                    logger.warning("voice stream body close failed: %s", exc)


# ── Voice session continuity ───────────────────────────────────────────────
# Persist one session_id per panel so follow-up voice commands have context.
# Pass 3 B3: also stores bound_user_id (resolved via daemon VID or PIN) with
# the same 5-min TTL so mid-conversation turns don't re-challenge.
# Dict: panel_id → {"session_id": str, "last_at": float,
#                   "bound_user_id": str|None, "context": ConversationContext}
_VOICE_SESSIONS: dict[str, dict] = {}
_VOICE_SESSION_TTL_S = 5 * 60  # Reset after 5 min silence

# Pass 3 B4: stash of voice turns awaiting PIN confirmation.
# Dict: panel_id → {pending_id, transcript, session_id, expire_at}
_PENDING_VOICE_IDENT: dict[str, dict] = {}

# Introduction flow state: panel_id → {person_id, person_name, step, expires}
# step 0 = greeted, awaiting job/interest answer
# step 1 = collected first answer, asking follow-up
_INTRO_STATE: dict[str, dict] = {}

# Identity sentinels that are not real user accounts. Chat persistence must
# never attribute a turn to one of them: "voice-guest" has no `users` row, so
# the chat_messages save dies on the FK — and that failure used to be swallowed
# silently, which is why NO panel voice conversation ever persisted (P-F6,
# live-diagnosed 2026-07-07). A panel actually bound to a real user in
# ui_panel_sessions always takes precedence over these sentinels.
_GUEST_SENTINEL_USERS = frozenset({"", "guest", "voice-guest", "voice-daemon", "anonymous"})  # = user_filters.GUEST_USERS


def _real_user_or_none(value) -> Optional[str]:
    """Normalise a guest sentinel to None so it can never pose as an identity.

    A sentinel string like "guest" is TRUTHY, so storing one in a slot that is
    later consumed by an `or`-chain silently out-ranks the real logged-in user
    and can never be refreshed. That is not hypothetical: it is the
    panel-login-invisible-to-voice bug (live 2026-08-10). `bound_user_id` was
    stamped with "guest" while nobody was signed in, survived every session
    rollover, and then shadowed `panel_recent`/`panel_default` — so after a
    successful PIN login the voice lane still resolved scope identity to
    "guest" and kept forcing re-authentication.

    Use this at every boundary where an identity is STORED or READ, so a
    sentinel is normalised once rather than special-cased at each consumer.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned in _GUEST_SENTINEL_USERS:
        return None
    return cleaned


def _compose_viewer_verified(speaker_verified: Optional[bool], voice_member, scope_user) -> bool:
    """For ``panel_compose``'s private-answer gate: a member whose VOICE passed the speaker gate this turn
    (``_speaker_verdict`` is True) and who IS the turn's scope member (the same id, not merely both set). A fresh
    panel PIN session alone does not count: the voice at the panel may be someone else, so a private answer stays
    text. A guest sentinel or an empty id never matches."""
    if speaker_verified is not True:
        return False
    voice = _real_user_or_none(voice_member)
    return voice is not None and voice == _real_user_or_none(scope_user)


class VoicePrincipal:
    """Who THIS turn's own voice proves is speaking - the only identity that may open a conversation on the voice path.

    ``member``: an accepted voice claim (the speaker gate verified it this turn), the replay after a correct PIN this turn, or the
    caller's own signed-in member session; ``None`` otherwise. Never the panel's PIN sign-in, its binding or last member: those say
    who is signed in at the panel, not who is speaking. A voice the gate REJECTED, and a named guest, are ``None`` whatever the
    panel session says. ``how``: ``voice_claim`` | ``pin_replay`` | ``own_session`` | ``none`` | ``pin_session`` (only from
    ``_settle_voice_principal``: a refused voice whose own fresh PIN sign-in at this panel is the proof)."""

    __slots__ = ("member", "how")

    def __init__(self, member: Optional[str], how: str):
        self.member, self.how = member, how

    @classmethod
    def of(cls, caller: Optional[dict], identified_user_id, verdict: Optional[bool], *, named_guest: bool,
           by_claim: bool) -> "VoicePrincipal":
        if named_guest or verdict is False:
            return cls(None, "none")
        own = _turn_own_identity(caller, identified_user_id)
        if not own or _is_unidentified(own):
            return cls(None, "none")
        source = (caller or {}).get("source")
        how = "voice_claim" if by_claim else ("pin_replay" if source == "pin_resume" else "own_session")
        return cls(own, how)


    @property
    def proven(self) -> bool:
        """The turn's own voice / replay / session names this member (not a member reached only through a PIN sign-in)."""
        return bool(self.member) and self.how in ("voice_claim", "pin_replay", "own_session")


def _settle_voice_principal(principal: "VoicePrincipal", decision: Any, *, model_ok: bool,
                            own_pin: Optional[str]) -> "VoicePrincipal":
    """THE one place the voice session may NARROW the turn's principal; the result is used by scope AND attribution alike.

    The voice session's model gate is what makes a voice count as a password. A recognised speaker whose voice the session
    REFUSED (its model gate unmet - ``model_ok`` False - or ``decision.scope_user`` not them) is not recognised this turn: the turn then follows the speaker's OWN fresh PIN
    sign-in at this panel (``own_pin``: read keyed by them, so it is they or None - their PIN is their proof, exactly as for a
    voice Zoe cannot place), else it is a guest turn - never the panel's PIN holder (Zoe has a signal that the voice is not
    theirs) and never the speaker. No principal, no decision (flag off / not a panel device) or a lock phrase (answered and
    stopped): unchanged."""
    if not principal.member or decision is None or getattr(decision, "lock", False):
        return principal
    if model_ok and getattr(decision, "scope_user", None) == principal.member:
        return principal
    if own_pin and own_pin == principal.member:
        return VoicePrincipal(own_pin, "pin_session")
    return VoicePrincipal(None, "none")


def _voice_mailbox(deliver_to: Optional[str]) -> str:
    """Whose ``ui_actions`` mailbox a voice turn's panel delivery is filed under: the turn's OWN settled identity (``deliver_to``,
    the member scope and attribution share - ``voice_command`` passes it to every delivery), else ``guest`` (the panel as a device,
    nobody's). Never looked up from the panel's sign-in: a recognised child at a parent's signed-in panel must not have their
    words and results filed under the parent. The panel's poll serves a voice delivery to that panel's screen whoever it is
    filed under (``ui_orchestrator.enqueue_ui_action(voice_panel_delivery=True)``)."""
    return _real_user_or_none(deliver_to) or "guest"


async def _voice_turn_conversation(session_id: str, explicit: str, principal: "VoicePrincipal", panel_id: str):
    """The voice turn's verified conversation handle (see the call site). Never raises: a refusal falls back to the room. A
    client-supplied id is considered only for a speaker THIS turn's voice proves (``principal``), never for an identity the turn
    borrowed from the panel's sign-in."""
    if explicit and session_id == explicit:
        if principal.proven:
            try:
                from routers.chat import _ensure_user_and_chat_session

                conv = await _ensure_user_and_chat_session(explicit, principal.member)
                # the verified handle; a test double of that function returns nothing and leaves the bare id, which every guarded
                # reader and writer refuses
                return conv if isinstance(conv, _conv.ConversationHandle) else explicit
            except Exception:  # noqa: BLE001 - not this member's: the room's own conversation
                logger.info("VOICE_CLIENT_SESSION refused (not the speaker's) - room conversation used")
        else:
            logger.info("VOICE_CLIENT_SESSION ignored (speaker without an account) - room conversation used")
        session_id = _get_or_create_voice_session(panel_id)
    return session_id if isinstance(session_id, _conv.ConversationHandle) else _conv.room(session_id)


def _get_or_create_voice_session(panel_id: str) -> str:
    """Return the existing session_id for this panel, or create a new one."""
    import uuid as _uuid
    now = time.monotonic()
    entry = _VOICE_SESSIONS.get(panel_id)
    if entry and (now - entry["last_at"]) < _VOICE_SESSION_TTL_S:
        entry["last_at"] = now
        return entry["session_id"]
    session_id = f"voice-panel-{panel_id}-{_uuid.uuid4().hex[:8]}"
    # Preserve bound identity across idle TTL rollovers so authenticated
    # panels do not get unnecessary repeat auth challenges. A guest sentinel is
    # NOT an identity, so it must not be carried forward — doing so made an
    # "unbound" panel look permanently bound to "guest" across every rollover.
    _next = {"session_id": session_id, "last_at": now}
    _carried = _real_user_or_none(entry.get("bound_user_id")) if entry else None
    if _carried:
        _next["bound_user_id"] = _carried
    if entry and entry.get("context") and entry["context"].is_fresh():
        _next["context"] = entry["context"]
    _VOICE_SESSIONS[panel_id] = _next
    if entry and entry.get("session_id"):
        # ZOE_VOICE_SESSION_BRIDGE (default OFF): the new session remembers the one it replaced on THIS panel, so the
        # same confirmed speaker's next brain turns carry "where we left off" (voice_session_bridge.py). Never raises.
        try:
            import voice_session_bridge

            voice_session_bridge.note_rollover(entry["session_id"], session_id)
        except Exception:  # noqa: BLE001 - a bridge must never cost a turn its session
            pass
    return session_id


@_conv.accessor
async def _load_voice_history(session_id, limit: int = 3) -> list[dict]:
    """Load last N chat turns for voice LLM context window (mirrors chat.py pattern). ``session_id``: a verified
    ``conversation_handle`` (the room's own, or a client id that verified); a bare id loads nothing."""
    try:
        session_id = _conv.require(session_id)
        # get_db_ctx, not `async for db in get_db()`: returning from inside the
        # generator leaks the pooled connection (#953 / the 2026-07-03 pool
        # drain) — and this runs on EVERY voice turn.
        from db_pool import get_db_ctx
        async with get_db_ctx() as db:
            rows = await db.execute(
                "SELECT role, content FROM chat_messages "
                "WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                (session_id, limit),
            )
            rows = await rows.fetchall()
            return [{"role": r[0], "content": r[1]} for r in reversed(rows)]
    except Exception:
        pass
    return []


# Query-relevant recall packet sizing. A handful of the most relevant facts is
# enough for the brain to answer a recall question; sending the whole metadata
# dump (~1264 chars) is both slow and noisy. Keep this lean — it sits on the
# brain-turn critical path.
_VOICE_RECALL_SEARCH_LIMIT = 8   # one semantic search; re-ranked by hotness
_VOICE_RECALL_MAX_FACTS = 6      # vector-recall facts that make it into the block
_VOICE_RECALL_FACT_CHARS = 160   # per-fact truncation so one long memory can't bloat it
# Overall line budget for the whole "[What you remember]" block (vector recall +
# the 2c relational lines combined). The compose module can return up to ~25
# relational lines; without a combined cap a fully-populated relational query
# would balloon the packet to 30+ lines and blow the "COMPACT" contract this
# block exists to keep. A little larger than _VOICE_RECALL_MAX_FACTS so a
# relational turn can carry a few cited people/date facts on top of vector recall.
_VOICE_RECALL_MAX_LINES = 10


async def _voice_recall_packet(text: str, user_id: str) -> Optional[str]:
    """Build a COMPACT, QUERY-RELEVANT "[What you remember]" block for a voice
    brain turn from the turn TEXT.

    Replaces the query-blind metadata dump on the read path: one
    `MemoryService.search` call (semantic + hotness re-ranking), deduped and
    truncated to a few hundred chars of only the facts relevant to what was asked.
    Falls back to the full for-prompt dump when search returns nothing (e.g. a
    chit-chat turn with no recall intent, or an embedder hiccup) so recall never
    silently degrades. Best-effort: guest-safe and never raises.

    PRIVACY WALL (person-centred memory D6, ``restraint.VOICE_SURFACE``): every row -
    the searched facts, the relational lines and the fallback dump - passes the SAME
    ``restraint.apply_to_packet`` the chat packet uses, on the voice surface: a private
    class (health, money, grief, family trouble, feelings; a curated health / medication
    / money note) reaches the brain only when the speaker gate verified THIS voice and the
    words name it. It bites in every ``ZOE_RESTRAINT`` mode and fails closed."""
    query = (text or "").strip()
    if not query:
        # No turn text (e.g. prewarm) — warm/return the fallback dump instead so
        # the underlying facts cache stays primed.
        return await _voice_recall_fallback(user_id, query)
    try:
        from memory_service import get_memory_service, is_guest_memory_user
        if is_guest_memory_user(user_id):
            return None
        svc = get_memory_service()
        refs = await svc.search(query, user_id=user_id, limit=_VOICE_RECALL_SEARCH_LIMIT)
    except Exception as exc:
        logger.debug("voice recall search failed (non-fatal): %s", exc)
        refs = None

    # Increment 2c: mirror chat — when ZOE_MEMORY_COMPOSE_ENABLED is ON and the
    # turn is a person/relationship/date query, fold the SAME cited relational
    # block chat's /for-prompt packet uses (people/relationships/dates + portrait,
    # from Postgres) into voice recall. Reuses the shared zoe_memory_compose
    # builder (same flag + router gate + per-user/approved-only scoping) — no
    # duplicated compose/gate logic. Flag OFF is a true no-op: compose_packet
    # cheap-gates and returns None before any DB read, so refs alone drive the
    # output exactly as pre-2c. (The guest early-return above means this only runs
    # for non-guest users.) Best-effort — never raises.
    relational_lines = await _voice_relational_lines(query, user_id)

    if not refs and not relational_lines:
        # Search found nothing relevant — fall back to the for-prompt dump so a
        # recall question still has facts to draw on.
        return await _voice_recall_fallback(user_id, query)
    refs, relational_lines = await _voice_private_wall(user_id, query, list(refs or []), relational_lines)

    seen: set[str] = set()
    lines: list[str] = []
    try:   # one current age per person, as chat's packet (person_extractor.stale_age_ids)
        from person_extractor import stale_age_ids

        stale_ages = stale_age_ids(refs or [])
    except Exception:  # noqa: BLE001
        stale_ages = set()
    for ref in refs or []:
        if str(getattr(ref, "id", "")) in stale_ages:
            continue
        fact = (getattr(ref, "text", "") or "").strip()
        if not fact:
            continue
        line = fact[:_VOICE_RECALL_FACT_CHARS].strip()
        # Dedup on the TRUNCATED line that actually gets emitted — two long facts
        # identical in their first _VOICE_RECALL_FACT_CHARS chars would otherwise
        # produce duplicate output lines.
        key = re.sub(r"\s+", " ", line.lower())
        if key in seen:
            continue
        seen.add(key)
        lines.append("- " + line)
        if len(lines) >= _VOICE_RECALL_MAX_FACTS:
            break
    for line in relational_lines:
        if len(lines) >= _VOICE_RECALL_MAX_LINES:
            break
        key = re.sub(r"\s+", " ", line.lower())
        if key in seen:
            continue
        seen.add(key)
        lines.append("- " + line)
    if not lines:
        return await _voice_recall_fallback(user_id, query)
    return "[What you remember]\n" + "\n".join(lines)


async def _voice_private_wall(user_id: str, query: str, refs: list, relational_lines: list[str]) -> tuple[list, list[str]]:
    """``(refs, relational_lines)`` with what the voice privacy wall withholds removed: one
    ``restraint.apply_to_packet`` call on ``restraint.VOICE_SURFACE`` (the relational lines ride
    as id-less rows, judged by their text). Fails closed (nothing)."""
    try:
        import restraint

        rel_rows = [SimpleNamespace(id="", text=line, metadata={}) for line in relational_lines]
        kept_rel, kept_refs, _ = await restraint.apply_to_packet(
            user_id, query, rel_rows, refs, surface=restraint.VOICE_SURFACE)
        return list(kept_refs), [r.text for r in kept_rel]
    except Exception as exc:  # noqa: BLE001 - the wall cannot judge: nothing private may pass, so nothing passes
        logger.warning("voice recall privacy wall failed (no recall this turn): %r", exc)
        return [], []


async def _voice_relational_lines(query: str, user_id: str) -> list[str]:
    """The cited relational lines chat folds into /for-prompt (2c mirror), or [].

    Delegates the gate + DB read + block build to the shared
    ``zoe_memory_compose.compose_packet`` so voice and chat share ONE composed
    memory source. Returns the plain (already-cited) fact strings — the caller
    prefixes each with ``- `` and dedups against the vector recall lines. When the
    flag is OFF or the query is non-relational, ``compose_packet`` returns None and
    this is ``[]`` (a true no-op). Best-effort: never raises.
    """
    try:
        from zoe_memory_compose import compose_enabled, compose_packet

        # Named-person floor (ZOE_PERSON_RECALL_FLOOR, S21): a question that names a person this
        # user knows gets the relational block whatever words it uses, led by that person.
        # Only looked up when the composed block can be built at all (the flag is read first,
        # so flag-off pays nothing). The vector half of this packet always searches already.
        named: list = []
        if compose_enabled():
            import person_recall_floor

            named = await person_recall_floor.resolve_named_people(query, user_id, lane="voice")
        if named:
            block = await compose_packet(
                user_id, query, focus_ids=person_recall_floor.focus_ids(named) or None)
        else:
            block = await compose_packet(user_id, query)
    except Exception as exc:  # compose_packet already swallows; belt-and-braces
        logger.debug("voice relational compose failed (non-fatal): %s", exc)
        return []
    if not block:
        return []
    out: list[str] = []
    for raw in block.get("lines") or []:
        # The block lines already start with "- " (see zoe_memory_compose
        # ._build_lines); strip it so the caller's uniform "- " prefix applies.
        line = raw.lstrip()
        if line.startswith("- "):
            line = line[2:]
        line = line.strip()
        if line:
            out.append(line)
    return out


async def _voice_recall_fallback(user_id: str, query: str = "") -> Optional[str]:
    """Full for-prompt metadata dump (the previous behaviour), built from the
    ROWS (``zoe_agent._mempalace_user_fact_refs``, the same cached read) so each
    passes the voice privacy wall (``_voice_private_wall``) before it is formatted.
    Used when the query-relevant search yields nothing, and to warm the facts cache
    on prewarm (no ``query``: nothing private is pulled). Best-effort / never raises."""
    try:
        from zoe_agent import _format_user_facts, _mempalace_user_fact_refs
        refs = await _mempalace_user_fact_refs(user_id)
        if not refs:
            return None
        kept, _ = await _voice_private_wall(user_id, query, refs, [])
        return (_format_user_facts(kept) if kept else "") or None
    except Exception as exc:
        logger.debug("voice recall fallback load failed (non-fatal): %s", exc)
        return None


async def _voice_brain_memory(
    user_id: str, text: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Load (db_memory_context, portrait) for a voice brain turn.

    Voice no longer fast-paths people/memory recall (it was slow and mis-stored
    questions as facts), so the brain must answer recall itself. Unlike chat —
    where the memory.ts extension injects the for-prompt packet — the voice path
    calls the brain directly, so we inject the user's facts + portrait here or the
    brain would have no memory to recall from.

    When `text` (the turn transcript) is given, db_memory is a COMPACT
    query-relevant recall packet built from that text (token-efficient; only the
    facts relevant to what was asked). When `text` is None — the wake prewarm
    path — it falls back to the full for-prompt dump, which also warms the shared
    facts cache for the real turn. Best-effort (guest-safe / never raises)."""
    db_memory: Optional[str] = None
    portrait: Optional[str] = None
    try:
        db_memory = await _voice_recall_packet(text or "", user_id)
    except Exception as exc:
        logger.debug("voice brain memory load failed (non-fatal): %s", exc)
    try:
        from user_portrait import load_portrait
        portrait = (await load_portrait(user_id)) or None
    except Exception as exc:
        logger.debug("voice brain portrait load failed (non-fatal): %s", exc)
    # The user's NAME is identity (who they authenticated as), NOT a memory fact —
    # so "what's my name" is answered from auth, never from recall. Ground every
    # brain turn in who's speaking by prepending it to the [About you] block.
    identity = await _voice_user_identity(user_id)
    if identity:
        line = f"You are speaking with {identity} (the signed-in user)."
        portrait = f"{line}\n{portrait}" if portrait else line
    else:
        # A named guest (ZOE_NAMED_GUESTS): who they are + their OWN past exchanges; "" for any other unidentified voice.
        import named_guests as _ng_brain

        guest_block = await _ng_brain.brain_block(user_id)
        if guest_block:
            portrait = guest_block
    return db_memory, portrait


async def _voice_user_identity(user_id: str) -> Optional[str]:
    """The signed-in user's display name from the identity (users) table — NOT a
    memory fact. Memory is per-user and the user authenticates as themselves, so
    their name is known from auth. Skips guest/daemon/admin. Best-effort/never raises."""
    if not user_id or user_id in ("guest", "voice-daemon", "family-admin", ""):
        return None
    try:
        from db_pool import get_db_ctx
        async with get_db_ctx() as db:
            # db_pool is asyncpg → $1 placeholder + fetchrow (the aiosqlite '?'
            # cursor style fails silently here).
            row = await db.fetchrow("SELECT name FROM users WHERE id = $1", user_id)
        name = ((row["name"] if row else "") or "").strip()
        if name and name.islower():   # "jason" -> "Jason" for natural read-back
            name = name.title()
        return name or None
    except Exception as exc:
        logger.debug("voice identity load failed (non-fatal): %s", exc)
        return None


_VOICE_BRAIN_DOMAIN_CONTEXT = {
    "calendar": ("calendar_show", {"qualifier": "this week"}, "Your calendar this week"),
    "lists": ("list_show", {}, "Your lists"),
    "reminders": ("reminder_list", {}, "Your reminders"),
}


async def _voice_domain_context(router_decision: Optional[dict], user_id: str) -> Optional[str]:
    """When a calendar/lists/reminders turn DEFERS to the brain (ambiguous fragment,
    follow-up), hand the brain that domain's current data so it answers instead of
    saying 'I don't have access to your calendar'. Scoped to those domains only —
    chat/people brain turns (the common case) pay nothing, preserving the fast path.
    Reuses the same read intents the fast path uses. Best-effort / never raises."""
    domain = (router_decision or {}).get("domain")
    spec = _VOICE_BRAIN_DOMAIN_CONTEXT.get(domain or "")
    if not spec:
        return None
    intent_name, slots, label = spec
    try:
        from intent_router import Intent, execute_intent
        summary = (await execute_intent(Intent(intent_name, dict(slots)), user_id) or "").strip()
        return f"[{label}]\n{summary}" if summary else None
    except Exception as exc:
        logger.debug("voice domain context (%s) failed (non-fatal): %s", domain, exc)
        return None


def _merge_brain_context(db_memory: Optional[str], domain_ctx: Optional[str]) -> Optional[str]:
    parts = [p for p in (db_memory, domain_ctx) if p]
    return "\n\n".join(parts) if parts else None


async def _voice_brain_context(
    session_id: str,
    user_id: str,
    text: str,
    router_decision: Optional[dict],
) -> tuple[list[dict], Optional[str], Optional[str], Optional[str], dict[str, float]]:
    """Load a brain turn's context — history, memory packet, domain context —
    CONCURRENTLY, so the pre-brain wait is the slowest of the three rather than
    their sum (they are independent reads; each opens its own pooled DB
    connection).

    Returns ``(history, db_memory, portrait, domain_ctx, timings)``. Error
    semantics match the old serial awaits: each loader is best-effort and
    already swallows its own failures, and anything that still escapes one
    degrades to the same empty value that loader returns on failure (``[]`` /
    ``(None, None)`` / ``None``) — one failing loader never fails the turn or
    the other two. ``timings`` holds seconds for ``history`` / ``memory`` /
    ``domain`` and the gather's wall time as ``memory_packet``.
    """
    timings: dict[str, float] = {}

    async def _timed(name: str, coro):
        t = time.monotonic()
        try:
            return await coro
        finally:
            timings[name] = time.monotonic() - t

    t0 = time.monotonic()
    results = await asyncio.gather(
        _timed("history", _load_voice_history(session_id, limit=3)),
        _timed("memory", _voice_brain_memory(user_id, text)),
        _timed("domain", _voice_domain_context(router_decision, user_id)),
        return_exceptions=True,
    )
    timings["memory_packet"] = time.monotonic() - t0
    fallbacks = ([], (None, None), None)
    names = ("history", "memory", "domain")
    resolved = []
    for name, result, fallback in zip(names, results, fallbacks):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result  # cancellation / interpreter exit — never swallowed
            logger.warning("voice brain context: %s load failed (non-fatal): %s", name, result)
            result = fallback
        resolved.append(result)
    history, (db_memory, portrait), domain_ctx = resolved
    return history or [], db_memory, portrait, domain_ctx, timings


def _voice_memory_packet_lazy() -> bool:
    """True when this turn's memory packet is built LAZILY (not before dispatch).

    The live Flue lane (``ZOE_BRAIN_BACKEND=flue``) never reads ``history`` /
    ``db_memory_context`` / ``portrait`` — the sidecar owns its own memory and
    history — so awaiting ``_voice_brain_context`` before the brain call was
    ~500 ms of dead work on every voice turn. On that lane the packet is handed
    to dispatch as a ``context_loader`` that only a lane which reads it (a
    core/legacy failover hop) ever calls. Other lanes consume it, so they keep
    the eager build unchanged. ``ZOE_VOICE_MEMORY_PACKET_LAZY=false`` is the
    kill switch back to always-eager. Read per turn.
    """
    if (os.environ.get("ZOE_VOICE_MEMORY_PACKET_LAZY", "true") or "").strip().lower() in {
        "0", "false", "no", "off",
    }:
        return False
    try:
        from brain_dispatch import use_flue_brain

        return use_flue_brain()
    except Exception:  # unknown lane → the safe (eager) side
        return False


class _VoicePacket:
    """One voice turn's memory-packet build: mode, timings and progress.

    ``mode`` is ``eager`` (built before dispatch) or ``lazy`` (handed to
    dispatch as a ``context_loader``). ``started_at`` / ``finished_at`` bracket
    the build whichever way it ends, so an interrupted lazy build is visible and
    its cost can be excluded from the brain's answer budget.
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.timings: dict[str, float] = {}
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.completed = False

    def state(self) -> str:
        """``eager`` / ``lazy`` (built on a failover hop) / ``interrupted`` (a
        lazy build started but was cancelled or timed out) / ``skipped`` (never
        started — the Flue lane served the turn)."""
        if self.mode == "eager":
            return "eager"
        if self.completed:
            return "lazy"
        return "interrupted" if self.started_at is not None else "skipped"

    def lazy_spent_s(self, now: Optional[float] = None) -> float:
        """Seconds spent on a LAZY build so far (in progress counts up to
        ``now``). An eager build happened before the brain window opened, so it
        never counts against — or extends — that window."""
        if self.mode != "lazy" or self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else (
            now if now is not None else time.monotonic()
        )
        return max(0.0, end - self.started_at)

    def log_timings(self) -> dict[str, float]:
        """Timings for the VOICE TIMING line. An interrupted build has no gather
        timings, so it reports the time it consumed as ``memory_packet``."""
        if self.state() == "interrupted":
            return {"memory_packet": self.lazy_spent_s()}
        return self.timings


async def _voice_brain_kwargs(
    session_id: str,
    user_id: str,
    text: str,
    router_decision: Optional[dict],
) -> tuple[dict[str, Any], _VoicePacket]:
    """The lane-context kwargs for a voice brain turn, plus its packet record.

    * ``eager`` — the packet (history + memory + domain, gathered concurrently
      by ``_voice_brain_context``) is built now and passed as
      ``history`` / ``db_memory_context`` / ``portrait``.
    * ``lazy`` — the live Flue lane: nothing is built now; ``brain_kwargs`` is
      ``{"context_loader": ...}`` and ``brain_dispatch`` calls it only if the
      turn is dispatched to a lane that reads it. The packet record's timings
      are filled in (and ``memory_packet`` observed) if and when that happens.
    """
    packet = _VoicePacket("lazy" if _voice_memory_packet_lazy() else "eager")

    async def _load() -> dict[str, Any]:
        packet.started_at = time.monotonic()
        try:
            history, db_memory, portrait, domain_ctx, t = await _voice_brain_context(
                session_id, user_id, text, router_decision
            )
            packet.completed = True
        finally:
            packet.finished_at = time.monotonic()
        packet.timings.update(t)
        _observe_memory_packet_stage(t)
        return {
            "history": history or None,
            "db_memory_context": _merge_brain_context(db_memory, domain_ctx),
            "portrait": portrait,
        }

    if packet.mode == "lazy":
        return {"context_loader": _load}, packet
    return await _load(), packet


async def _await_brain_with_packet_budget(coro, budget_s: float, packet: _VoicePacket) -> None:
    """``asyncio.wait_for(coro, budget_s)`` whose deadline EXCLUDES a lazy packet build.

    On the Flue lane the packet is built only on a failover hop — i.e. INSIDE
    the brain call. Before it was lazy it was built before the brain window
    opened, so the fallback brain had the whole ``budget_s`` to answer; this
    keeps that true by pushing the deadline out by whatever the lazy build
    spent (in progress or finished). The brain's own time is still capped at
    ``budget_s``. Raises ``asyncio.TimeoutError`` like ``wait_for``.
    """
    task = asyncio.ensure_future(coro)
    start = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            remaining = budget_s + packet.lazy_spent_s(now) - (now - start)
            if remaining <= 0:
                break
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if done:
                task.result()
                return
    except BaseException:
        task.cancel()
        raise
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    raise asyncio.TimeoutError()


def _observe_pre_brain_stages(pre_brain_s: float) -> None:
    """Record ``pre_brain`` on ``zoe_voice_stage_seconds``: command start -> the
    brain branch (router, identity, fast tiers, scope gate). Best-effort:
    metrics must never fail a turn."""
    try:
        from voice_metrics import voice_stage_seconds

        voice_stage_seconds.labels(stage="pre_brain").observe(max(0.0, pre_brain_s))
    except Exception:
        pass


def _observe_memory_packet_stage(ctx_timings: dict[str, float]) -> None:
    """Record ``memory_packet`` (the concurrent context gather) — only when it
    actually ran. Eager: before dispatch, so ``llm_first_token`` INCLUDES it.
    Lazy: only on a failover hop, inside the brain call. A skipped packet
    records nothing. Best-effort: metrics must never fail a turn."""
    try:
        from voice_metrics import voice_stage_seconds

        voice_stage_seconds.labels(stage="memory_packet").observe(
            max(0.0, ctx_timings.get("memory_packet", 0.0))
        )
    except Exception:
        pass


def _log_voice_timing(
    *,
    turn: str,
    session_id: str,
    path: str,
    pre_brain_s: float,
    ctx_timings: dict[str, float],
    brain_ttft_s: Optional[float],
    llm_first_token_s: Optional[float],
    packet_state: str = "eager",
    suffix: str = "",
) -> None:
    """One ``VOICE TIMING`` INFO line per voice brain turn (ms; -1 = no token).

    Read it with the same session's ``FLUE_PROMPT_CACHE`` line: a high
    ``brain_ttft_ms`` next to a large ``first_prompt_n`` is a llama-server
    prompt-cache miss, not a slow model. ``packet=`` (``_VoicePacket.state``)
    says whether the memory packet was built before dispatch (``eager``), only
    on a failover hop (``lazy`` — then it is inside ``brain_ttft_ms``), started
    on a hop but cancelled / timed out (``interrupted`` — ``memory_packet_ms``
    is the time it consumed), or never (``skipped`` — the Flue lane; the
    ``memory_packet_ms`` fields are then 0). ``suffix``: the trailing turn fields
    (``voice_turn_timing.voice_timing_suffix``: class, sid hash, first audio, slot);
    empty keeps the line exactly as before.
    """
    def _ms(v: Optional[float]) -> int:
        return int(round(v * 1000)) if v is not None else -1

    try:
        logger.info(
            "VOICE TIMING turn=%s session=%s path=%s pre_brain_ms=%d memory_packet_ms=%d "
            "(history=%d memory=%d domain=%d) brain_ttft_ms=%d llm_first_token_ms=%d packet=%s%s",
            turn, session_id, path, _ms(pre_brain_s),
            _ms(ctx_timings.get("memory_packet", 0.0)), _ms(ctx_timings.get("history", 0.0)),
            _ms(ctx_timings.get("memory", 0.0)), _ms(ctx_timings.get("domain", 0.0)),
            _ms(brain_ttft_s), _ms(llm_first_token_s),
            packet_state, suffix,
        )
    except Exception:  # instrumentation must never fail a turn
        pass


# ── Voice text pre-processor ───────────────────────────────────────────────
# Cleans LLM output for TTS synthesis: strips markdown, converts units,
# expands abbreviations.  Run before ANY synthesis call on voice paths.

_ABBREV = {
    r"\bDr\.": "Doctor",
    r"\bMr\.": "Mister",
    r"\bMrs\.": "Missus",
    r"\bMs\.": "Miss",
    r"\bSt\.": "Saint",
    r"\be\.g\.": "for example",
    r"\bi\.e\.": "that is",
    r"\betc\.": "et cetera",
    r"\bvs\.": "versus",
    r"\bApprox\.": "approximately",
}

_UNIT_RE = [
    (re.compile(r"(\d+)\s*°C\b"), r"\1 degrees Celsius"),
    (re.compile(r"(\d+)\s*°F\b"), r"\1 degrees Fahrenheit"),
    (re.compile(r"\$(\d+(?:\.\d{1,2})?)"), r"\1 dollars"),
    (re.compile(r"(\d+(?:\.\d+)?)\s*%"), r"\1 percent"),
    (re.compile(r"(\d{1,2})\s*(am|pm)\b", re.IGNORECASE), r"\1 \2"),
    (re.compile(r"(\d+)\s*km/h\b"), r"\1 kilometres per hour"),
    (re.compile(r"(\d+)\s*mph\b"), r"\1 miles per hour"),
    (re.compile(r"(\d+)\s*kg\b"), r"\1 kilograms"),
    (re.compile(r"(\d+)\s*lbs?\b"), r"\1 pounds"),
]


def _voice_preprocess(text: str) -> str:
    """Strip markdown and normalise text so TTS sounds natural when spoken aloud."""
    if not text:
        return text

    # Remove markdown headers
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    # Remove bold/italic markers
    text = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", text)
    text = re.sub(r"_{1,3}([^_]+)_{1,3}", r"\1", text)
    # Remove bullet/numbered list markers (keep the content)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    # Remove blockquotes
    text = re.sub(r"^>\s+", "", text, flags=re.MULTILINE)
    # Remove inline code and code blocks (replace with just the content)
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # Remove URLs
    text = re.sub(r"https?://\S+", "", text)
    # Remove markdown links but keep link text
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    # Remove horizontal rules
    text = re.sub(r"^[-*_]{3,}\s*$", "", text, flags=re.MULTILINE)

    # Expand abbreviations
    for pattern, replacement in _ABBREV.items():
        text = re.sub(pattern, replacement, text)

    # Convert units and symbols
    for pattern, replacement in _UNIT_RE:
        text = pattern.sub(replacement, text)

    # Collapse multiple blank lines to single break
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Collapse multiple spaces
    text = re.sub(r"[ \t]{2,}", " ", text)

    return text.strip()


_VOICE_SYSTEM_PROMPT_SUFFIX = (
    "\n\n[VOICE MODE] Respond in 1-2 natural spoken sentences only. "
    "No markdown, no bullet points, no lists, no headers, no code blocks. "
    "Numbers and measurements in spoken form (e.g. '24 degrees' not '24°C'). "
    "Conversational tone. If asked for a list of more than 3 items, give the "
    "first 3 and offer to continue."
)


async def _validate_device_token(x_device_token: str = Header(default="")) -> Optional[dict]:
    """Validate raw X-Device-Token against panel_auth SHA-256 cache."""
    raw = (x_device_token or "").strip()
    if not raw:
        return None
    from routers.panel_auth import lookup_device_token

    info = lookup_device_token(raw)
    if not info:
        return None
    return {
        "panel_id": info.get("panel_id"),
        "user_id": "voice-daemon",
        "role": info.get("role") or "voice-daemon",
        "raw_token": raw,  # Preserved so voice_command can forward it to the chat endpoint
    }


async def _require_voice_auth(
    request: Request,
    device: Optional[dict] = Depends(_validate_device_token),
    user: dict = Depends(get_current_user),
) -> dict:
    """Allow voice endpoints if caller has a valid device token OR is authenticated."""
    if device:
        # A provisioned device token IS the panel: a guest voice turn may use the household list (a fridge list). Over the
        # Cloudflare tunnel it is NOT (owner decision 2026-10-19; escape hatch ZOE_PANEL_TOKEN_VIA_CF=panel).
        if panel_principal.device_token_is_panel(request):
            panel_principal.mark_panel_turn()
            # A timer this turn sets is announced, when it ends, by THIS panel's daemon (skybridge_service, panel-scoped).
            try:
                from skybridge_service import bind_timer_panel

                bind_timer_panel(device.get("panel_id"))
            except Exception as exc:  # noqa: BLE001 - never costs the turn; the page still rings the timer
                logger.warning("voice auth: timer panel not bound (%s)", type(exc).__name__)
        # Home control (2026-10-18): judged on the validated TOKEN (the panel), so a zoe-auth outage cannot lock the lights.
        await panel_principal.record_turn_home_control(
            request, {"user_id": "guest", "role": "guest", "panel_id": device.get("panel_id")})
        return {
            "source": "device",
            "panel_id": device.get("panel_id"),
            "user_id": device.get("user_id", "voice-daemon"),
            "raw_token": device.get("raw_token", ""),
            "via_relay": _request_via_relay(request),
            # Crossed the Cloudflare tunnel: the token came from the internet, not from the panel on the LAN. The biometric
            # feeds and enrolment refuse it (biometric_scope, 2026-10-19).
            "via_tunnel": _request_via_tunnel(request),
        }
    if user.get("role") not in (None, "guest"):
        await panel_principal.record_turn_home_control(request, user)
        return {"source": "session", "user_id": user.get("user_id"), "role": user.get("role"),
                "via_relay": _request_via_relay(request)}
    raise HTTPException(status_code=401, detail="Voice endpoints require authentication or a device token")


def _request_via_tunnel(request: Request) -> bool:
    """True when the request carries a Cloudflare edge header (``panel_kiosk_credential.via_public_tunnel``). Fails closed."""
    try:
        import panel_kiosk_credential

        return bool(panel_kiosk_credential.via_public_tunnel(request))
    except Exception as exc:  # noqa: BLE001
        logger.warning("voice auth: tunnel check failed (%s) - treating the request as tunnelled", type(exc).__name__)
        return True


def _request_via_relay(request: Request) -> bool:
    """True when the request came through the panel relay (``relay_ingress``, #2095; absent module = no relay). Over the relay a
    device token proves WHICH panel, not that anyone stands at it, so its own speaker claim is refused. Raises = relayed."""
    try:
        import relay_ingress  # type: ignore[import-not-found]  # lands with panel-anywhere R1 (#2095)
    except ImportError:
        return False
    try:
        return bool(relay_ingress.is_relay(request))
    except Exception as exc:  # noqa: BLE001
        logger.warning("voice auth: relay check failed (%s) - treating the request as relayed", type(exc).__name__)
        return True


def _lane_panel_id(payload: Optional[dict], caller: Optional[dict], lane: str) -> str:
    """The panel a voice lane acts for, decided by the SERVER (2026-10-18): it keys the panel's fresh PIN member and voice session.

    A device token: ITS OWN panel (a payload naming another is overridden + logged; on the LAN only, a ``replay-`` instrument id
    may narrow it - no member, no broadcasts). The PIN replay: its panel. A member's own session: the payload id, for display
    only (``voice_command`` never gives such a caller the panel's member)."""
    p = payload or {}
    c = caller or {}
    claimed = str(p.get("panel_id") or "").strip()
    source = c.get("source")
    own = str(c.get("panel_id") or "").strip()
    if source == "device" and own:
        if not claimed or claimed == own:
            return own
        if _suppress_ui_broadcast(claimed) and not c.get("via_relay"):
            return claimed
        logger.warning("voice %s: payload panel_id %r is not the device token's panel %r - using the token's panel",
                       lane, claimed[:40], own)
        return own
    if source == "pin_resume" and own:
        return own
    return claimed or "unknown"


async def _require_livekit_auth(
    request: Request,
    device: Optional[dict] = Depends(_validate_device_token),
    user: dict = Depends(get_current_user),
) -> dict:
    """Gate for the LiveKit join token — never anonymous.

    A `/livekit-token` response is a signed room-join grant for a fresh per-session
    room (``zoe-voice-<panel>-<random>``, A10): whoever holds it can publish a mic
    track, hear Zoe's replies in that room, and publish data. So the caller must
    present SOMETHING. ``Depends(get_current_user)`` alone does not achieve
    that — it RESOLVES an identity (guest for a credential-less request) but
    never enforces one, so the endpoint handed a valid token to any LAN client.

    Accepted, in order of strength:
      1. a valid ``X-Device-Token`` (the Pi voice daemon / provisioned kiosk),
      2. a signed-in, non-guest session,
      3. a VALIDATED session that resolves to guest — the estate kiosk's own
         principal (`/api/auth/guest` at boot). ``get_current_user`` has already
         raised 401 for an expired or unknown session id by the time we get
         here, so reaching this branch with a session header means zoe-auth
         validated it.

    The distinguisher for (3) is the presence of the header, because a
    credential-less request and a real guest session both come back as
    ``role="guest"`` from ``get_current_user``.

    Deliberately WEAKER than `_require_voice_auth` (which rejects guests
    outright): the estate panel has no device token and boots as a guest, and
    breaking the panel's Talk button is not an acceptable price. This closes the
    anonymous path; it does not make the room private while `/api/auth/guest` is
    open on the LAN. See the PR body for the follow-up (issue the kiosk a real
    device token, then tighten this to `_require_voice_auth`).
    """
    if device:
        return {
            "source": "device",
            "panel_id": device.get("panel_id"),
            "user_id": device.get("user_id", "voice-daemon"),
            "role": device.get("role") or "voice-daemon",
        }
    if user.get("role") not in (None, "guest"):
        return {"source": "session", "user_id": user.get("user_id"), "role": user.get("role")}
    if request.headers.get("X-Session-ID", "").strip():
        return {
            "source": "guest-session",
            "user_id": user.get("user_id") or "guest",
            "role": user.get("role") or "guest",
        }
    raise HTTPException(
        status_code=401,
        detail="A LiveKit join token requires a session or a device token",
    )


VOICE_PROFILES = {
    "zoe_au_natural_v1": {
        "espeak_speed": 158,
        "espeak_pitch": 44,
        "espeak_volume": 150,
    }
}


def _should_supersede_voice_weather_action(row, nav_key: str, card_key: str) -> bool:
    if row["idempotency_key"] in {nav_key, card_key}:
        return False
    try:
        payload = json.loads(row["payload"] or "{}")
    except Exception:
        payload = {}
    url = str(payload.get("url") or "")
    base = url.split("?", 1)[0]
    # Legacy /touch/weather.html (retired) or the estate equivalent the weather
    # helper now navigates to (/touch/home.html?domain=weather). Anchor the base
    # path before testing the domain param, matching the skybridge superseder.
    nav_matches = base == "/touch/weather.html" or (
        base == "/touch/home.html" and "domain=weather" in url
    )
    return (
        row["action_type"] == "panel_navigate" and nav_matches
    ) or (
        row["action_type"] == "show_card"
        and payload.get("type") == "weather"
    )


def _should_supersede_voice_skybridge_action(row, nav_key: str, card_key: str) -> bool:
    if row["idempotency_key"] in {nav_key, card_key}:
        return False
    try:
        payload = json.loads(row["payload"] or "{}")
    except Exception:
        payload = {}
    action_type = row["action_type"]
    source = str(payload.get("source") or "").lower()
    if source == "voice:skybridge":
        return True
    if action_type == "panel_navigate":
        url = str(payload.get("url") or "")
        base = url.split("?", 1)[0]
        # Legacy per-domain pages (retired) plus the estate equivalents the voice
        # helpers now navigate to (/touch/home.html?domain=<domain>).
        if base in {
            "/touch/calendar.html",
            "/touch/weather.html",
            "/touch/lists.html",
            "/touch/chat.html",
        }:
            return True
        if base == "/touch/home.html":
            return any(
                f"domain={d}" in url
                for d in ("calendar", "weather", "lists", "chat", "reminders", "person")
            )
    if action_type == "show_card":
        return str(payload.get("type") or "").lower() in {
            "calendar",
            "weather",
            "list",
            "lists",
            "skybridge",
        }
    return False


def _split_sentences(text: str) -> list[str]:
    """Split text into spoken sentences for streaming TTS.

    Uses a regex that avoids splitting on common abbreviations like Dr., Mr., e.g.
    """
    # Protect common abbreviations from being treated as sentence ends.
    _ABBREVS_PROTECT = r"(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bSt)(?<!\be\.g)(?<!\bi\.e)(?<!\betc)"
    pattern = re.compile(_ABBREVS_PROTECT + r"(?<=[.!?])\s+(?=[A-Z])")
    raw = pattern.split(text.strip())
    # Filter empties, strip whitespace
    sentences = [s.strip() for s in raw if s.strip()]
    return sentences or [text.strip()]


def _extract_complete_sentences(buffer: str) -> tuple[list[str], str]:
    """Extract finished sentences from a streaming token buffer."""
    if not buffer:
        return [], ""
    complete: list[str] = []
    last_end = 0
    for m in re.finditer(r"(.+?[.!?])(?:\s+|$)", buffer, flags=re.DOTALL):
        sentence = m.group(1).strip()
        if sentence:
            complete.append(sentence)
        last_end = m.end()
    return complete, buffer[last_end:]


_FIRST_UNIT_MIN_CHARS = 12   # don't synthesize a tiny stub like "So,"
_FIRST_UNIT_CLAUSE_MIN = 60  # only clause-break (mid-sentence) once the opening is this long
_FIRST_UNIT_SOFT_CAP = 90    # word-boundary flush by here even without punctuation


def _fast_first_audio_enabled() -> bool:
    return env_bool("ZOE_VOICE_FAST_FIRST_AUDIO", default=True)


def _responding_nowait() -> bool:
    """ZOE_VOICE_RESPONDING_NOWAIT (default off): do not await the per-sentence voice:responding broadcast before synthesis
    (deep dive 2026-12-05, cause 7: it sat on the critical path of every spoken unit, unbounded if a panel socket stalls)."""
    return env_bool("ZOE_VOICE_RESPONDING_NOWAIT", default=False)


# ── Inter-sentence delivery pacing (ZOE_VOICE_TTS_MIN_SENTENCE_CADENCE_MS) ────
#
# Each spoken sentence is a STANDALONE Kokoro utterance, synthesized the instant
# a sentence closes in the streaming buffer (_emit_sentence). So the cadence of
# Kokoro /synthesize calls — and therefore the cadence at which audio chunks are
# delivered to the panel and played — tracks the cadence at which brain deltas
# arrive, one-for-one. That is fine when the brain streams tokens smoothly.
#
# The Flue 2.x sidecar (:3579, ZOE_FLUE_WIRE=2) does NOT: measured 2026-08-10 on
# the live box, it flushes its NDJSON deltas in TIME-BURSTS — a run of tokens
# arrives ~0ms apart, then the stream stalls ~1s, then the next burst. (Flue 1.x
# on :3578 paces token-by-token, ~60ms apart.) The delta SIZES are the same on
# both wires (~4 chars); only the timing bursts. When a burst lands, several
# sentences complete in the buffer at once and _emit_sentence fires back-to-back
# with ~0ms between synthesize calls, then nothing for ~1s — the "bursty then
# stalled" synthesis an operator hears as uneven, less-natural rhythm.
#
# This floor decouples DELIVERY cadence from ARRIVAL cadence: no two consecutive
# spoken sentences are delivered closer than the floor apart. It is a no-op on a
# smoothly-paced stream (wire-1's natural inter-sentence gaps already exceed any
# sane floor) and only spreads a burst back out to a natural speaking rhythm — so
# it targets exactly the regression without touching the smooth path. It is timed
# AFTER synthesis, so the knob is the true delivery cadence, independent of how
# long Kokoro takes. First-audio is never delayed (no previous emit to pace from).
#
# DEFAULT 0 = OFF (ship-dark): a change on the live voice path lands behind a flag
# and the operator enables it after an ear check. Recommended live value ~180-220.
def _min_sentence_cadence_s() -> float:
    """Minimum seconds between consecutive spoken-sentence deliveries (0 = off)."""
    ms = env_int("ZOE_VOICE_TTS_MIN_SENTENCE_CADENCE_MS", default=0)
    return (ms / 1000.0) if ms > 0 else 0.0


# The Pi brain surfaces "what Zoe is doing" as text sentinels riding alongside the
# spoken stream (see zoe_core_client._read_turn). They are NOT speech — the voice
# path must consume them, never synthesize them (otherwise Kokoro reads raw JSON).
_VOICE_TOOL_SENTINEL_PREFIXES = ("__TOOL__:", "__THINKING__:")


def _voice_tool_filler_enabled() -> bool:
    return env_bool("ZOE_VOICE_TOOL_FILLER", default=True)


# Short, generic, spoken acknowledgements keyed by tool. Tool turns can sit silent
# for several seconds while the brain calls a tool and then synthesizes the answer.
# When the brain emits a tool_call BEFORE saying anything itself, we speak ONE of
# these so first-audio comes fast — then the real answer follows unchanged. Kept
# deliberately generic: they never claim a result, so they're always truthful.
_VOICE_TOOL_FILLERS = {
    "calendar": "Let me check your calendar.",
    "lists": "Let me check your lists.",
    "list": "Let me check your list.",
    "reminders": "Let me check your reminders.",
    "reminder": "Let me check your reminders.",
    "memory": "Let me look that up.",
    "weather": "Let me check the weather.",
    "web": "Let me look that up.",
    "search": "Let me look that up.",
}
_VOICE_TOOL_FILLER_DEFAULT = "One sec."


def _voice_tool_filler(tool_name: str) -> str:
    """Pick a short spoken acknowledgement for a brain tool_call.

    Matches the tool name (or a prefix of it, so 'calendar_show' -> 'calendar')
    to a templated line; falls back to a generic 'One sec.' Never embeds the
    result — purely a leading filler so audio starts before the tool returns.
    """
    name = (tool_name or "").strip().lower()
    if name in _VOICE_TOOL_FILLERS:
        return _VOICE_TOOL_FILLERS[name]
    for key, line in _VOICE_TOOL_FILLERS.items():
        if name.startswith(key):
            return line
    return _VOICE_TOOL_FILLER_DEFAULT


def _voice_tool_name_from_sentinel(delta: str) -> "Optional[str]":
    """Extract the tool name from a ``__TOOL__:`` sentinel, or None.

    Only ``phase == 'start'`` sentinels trigger a filler (one per turn); args/result
    phases return None so we never speak twice for the same tool call. Malformed
    sentinels return None rather than raising — a bad frame must not break the turn.
    """
    if not delta.startswith("__TOOL__:"):
        return None
    try:
        import json as _json
        tc = _json.loads(delta[len("__TOOL__:"):])
    except Exception:
        return None
    if not isinstance(tc, dict) or tc.get("phase") != "start":
        return None
    name = tc.get("name")
    return str(name) if name else None


def _extract_first_unit(buffer: str) -> tuple[Optional[str], str]:
    """Pull the FIRST speakable unit out of a streaming buffer as early as possible.

    Each unit is synthesized as a STANDALONE Kokoro utterance, so every split point
    gets sentence-final prosody + padding — an audible pause and pitch reset. Splitting
    mid-sentence therefore makes a short reply sound broken ("It's currently 22
    degrees," <pause> "mostly clear…"), and matching punctuation at the end of a still-
    streaming buffer even split inside numbers ("The time is 8:" <pause> "05…"). Kokoro
    is now fast on GPU, so we no longer need a sub-sentence break for first-audio on
    short replies. Rules:
      * emit a COMPLETE sentence as soon as one closes (`.!?` + following space) —
        short weather/time replies play as one natural utterance;
      * only clause-break (`,;:—`) once the opening is long (`_FIRST_UNIT_CLAUSE_MIN`),
        so a genuine paragraph still starts fast;
      * word-boundary flush by the soft cap as the last resort.
    Every boundary requires a FOLLOWING SPACE, so a comma/period/colon inside a partial
    token or a number ("8:05", "12.4", "22,") can never trigger a split — the trailing
    unpunctuated remainder is emitted by the stream loop's end-of-turn flush.
    ZOE_FIRST_SOUND_CLAUSE (default OFF) adds a clause-boundary first unit; with it off this is unchanged.
    Returns (unit|None, remainder)."""
    stripped = buffer.lstrip()
    if len(stripped) < _FIRST_UNIT_MIN_CHARS:
        return None, buffer
    # 1. A complete sentence closed → emit it whole (never sub-split a short reply).
    m = re.search(r"(.{%d,}?[.!?])\s" % _FIRST_UNIT_MIN_CHARS, buffer)
    if m:
        return m.group(1).strip(), buffer[m.end():]
    # ZOE_FIRST_SOUND_CLAUSE (default OFF): cut at the first clause boundary instead of waiting (voice_first_sound.py).
    if _first_sound.clause_enabled():
        clause, rest = _first_sound.extract_first_clause(buffer)
        if clause:
            return clause, rest
    # 2. Long opening with no sentence end yet → clause-break to keep first-audio
    #    snappy. The boundary itself must be at least _FIRST_UNIT_CLAUSE_MIN chars in
    #    (not just the buffer), so a short sentence with an early comma is never split
    #    ("It's 22 degrees, mostly clear…" stays whole) — only a genuinely long opening
    #    with a late clause boundary breaks early.
    if len(buffer) >= _FIRST_UNIT_CLAUSE_MIN:
        m = re.search(r"(.{%d,}?[,;:—–])\s" % _FIRST_UNIT_CLAUSE_MIN, buffer)
        if m:
            return m.group(1).strip(), buffer[m.end():]
    # 3. Very long opening, still no punctuation → flush at a word boundary.
    if len(buffer) >= _FIRST_UNIT_SOFT_CAP:
        cut = buffer.rfind(" ", _FIRST_UNIT_MIN_CHARS, _FIRST_UNIT_SOFT_CAP)
        if cut > 0:
            return buffer[:cut].strip(), buffer[cut:]
    return None, buffer


def _skybridge_only() -> bool:
    """When set, voice never navigates the panel to legacy domain pages.

    The Skybridge-first path (`_broadcast_skybridge_ui`) still renders real cards.
    The legacy `_broadcast_*_ui` helpers below navigate to per-domain pages
    (`/touch/weather.html`, etc.), which yanks the panel off Skybridge whenever the
    Skybridge resolver falls through. Gating them keeps the panel on Skybridge.
    """
    return env_bool("ZOE_SKYBRIDGE_ONLY", default=False)


def _status_card(title: str, summary: str) -> dict:
    """A panel-renderable card for the voice domain summaries.

    The panel's renderSkybridgeCardPayload only renders a card when the payload
    carries `card`/`cards` (the {type,data} shape alone falls back to plain text).
    A `status` card with NO specialized `source` renders a safe generic title+body
    card (a `source` like weather_current would call renderWeather, which needs
    structured props we don't have here and would render blank).
    """
    return {"component": "status", "props": {"title": title, "body": (summary or "")[:300], "level": "info"}}


async def _broadcast_weather_ui(
    panel_id: str,
    summary: str = "Fetching weather...",
    turn_key: Optional[str] = None,
    *,
    deliver_to: Optional[str],
) -> None:
    """Mirror chat weather navigation on voice path with durable delivery."""
    if _skybridge_only():
        return
    delivery_key = turn_key or str(time.monotonic_ns())
    nav_action = {
        "id": f"voice_weather_nav_{panel_id}_{delivery_key}",
        "action_type": "panel_navigate",
        "payload": {
            # Estate is the sole kiosk: land on home.html and let the estate open
            # the weather surface (DOMAIN_SCREEN['weather']). ?say= shows the spoken
            # summary in the dock, mirroring _broadcast_skybridge_ui.
            "url": "/touch/home.html?domain=weather" + (
                f"&say={quote_plus(str(summary or '')[:300])}" if summary else ""
            ),
            "label": "Opening weather",
            "panel_id": panel_id,
        },
    }
    _wcard = _status_card("Weather", summary)
    card_action = {
        "id": f"voice_weather_card_{panel_id}_{delivery_key}",
        "action_type": "show_card",
        "payload": {
            "type": "weather",
            "data": {"summary": summary[:200]},
            "card": _wcard,
            "cards": [_wcard],
            "panel_id": panel_id,
        },
    }
    try:
        from database import get_db as _get_db
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action
        async for _db in _get_db():
            _panel_user_id = _voice_mailbox(deliver_to)   # the turn's own settled identity - never a panel lookup
            nav_key = f"voice_weather_nav_{panel_id}_{delivery_key}"
            card_key = f"voice_weather_card_{panel_id}_{delivery_key}"
            async with _db.transaction():
                await _enqueue_ui_action(
                    _db,
                    voice_panel_delivery=True,
                    user_id=_panel_user_id,
                    panel_id=panel_id,
                    action_type="panel_navigate",
                    payload=nav_action["payload"],
                    requested_by="voice",
                    idempotency_key=nav_key,
                    commit=False,
                    broadcast=False,
                )
                await _enqueue_ui_action(
                    _db,
                    voice_panel_delivery=True,
                    user_id=_panel_user_id,
                    panel_id=panel_id,
                    action_type="show_card",
                    payload=card_action["payload"],
                    requested_by="voice",
                    idempotency_key=card_key,
                    commit=False,
                    broadcast=False,
                )
                import ui_orchestrator as _uio_sup

                # "newest wins" within ONE owner only: this delivery supersedes the same mailbox's older voice rows on this
                # panel, never another person's (the screen's choice among several people's cards is made at serve time)
                _cur = await _db.execute(
                    """SELECT id, action_type, payload, idempotency_key
                       FROM ui_actions
                       WHERE user_id = ? AND panel_id = ?
                         AND requested_by = 'voice'
                         AND status IN ('queued', 'running')""",
                    (_panel_user_id, panel_id),
                )
                _rows = await _cur.fetchall()
                _superseded_at = datetime.now(timezone.utc).isoformat()
                for _row in _rows:
                    if not _should_supersede_voice_weather_action(_row, nav_key, card_key):
                        continue
                    await _uio_sup.update_ui_actions(
                        _db, "status = 'skipped', error_code = 'superseded', "
                             "error_message = 'Superseded by newer voice weather request', updated_at = ?",
                        (_superseded_at,), owner=_panel_user_id, row_id=_row["id"])
            try:
                from push import broadcaster
                await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": nav_action})
                await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": card_action})
            except Exception as exc:
                logger.debug("voice weather ui broadcast failed (non-fatal): %s", exc)
            break
    except Exception as exc:
        logger.warning(
            "voice weather ui_actions enqueue failed for panel=%s — weather card/navigate dropped (non-fatal): %s",
            panel_id, exc,
        )


async def _queue_scoped_write_ui(panel_id: str, prefix: str, delivery_key: str, nav_action: dict, card_action: dict, *,
                                 deliver_to: Optional[str]) -> None:
    """The durable per-panel queue, for a scoped WRITE only (a reminder or event just made): its navigation and confirmation
    card wait for the panel's next poll when no push subscriber is connected. A read-out never comes here."""
    try:
        from database import get_db as _get_db
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action
        async for _db in _get_db():
            _panel_user_id = _voice_mailbox(deliver_to)   # the turn's own settled identity - never a panel lookup
            for _kind, _action in (("nav", nav_action), ("card", card_action)):
                await _enqueue_ui_action(
                    _db,
                    voice_panel_delivery=True,
                    user_id=_panel_user_id,
                    panel_id=panel_id,
                    action_type=_action["action_type"],
                    payload=_action["payload"],
                    requested_by="voice",
                    idempotency_key=f"{prefix}_{_kind}_{panel_id}_{delivery_key}",
                )
            break
    except Exception as exc:
        logger.debug("%s ui enqueue failed (non-fatal): %s", prefix, exc)


async def _broadcast_calendar_ui(
    panel_id: str,
    summary: str = "Opening your calendar...",
    turn_key: Optional[str] = None,
    durable: bool = False,
    *,
    deliver_to: Optional[str],
) -> None:
    """Mirror calendar intents on the voice path. A scoped read-out goes to this panel's own channel only, never the durable
    queue; ``durable=True`` (a WRITE: an event just made) also queues it for the panel's poll, as before."""
    if _skybridge_only():
        return
    delivery_key = turn_key or str(time.monotonic_ns())
    nav_action = {
        "id": f"voice_calendar_nav_{panel_id}_{delivery_key}",
        "action_type": "panel_navigate",
        "payload": {
            # Estate is the sole kiosk: land on home.html; the estate opens the
            # calendar surface (DOMAIN_SCREEN['calendar'] -> 'day').
            "url": "/touch/home.html?domain=calendar" + (
                f"&say={quote_plus(str(summary or '')[:300])}" if summary else ""
            ),
            "label": "Opening calendar",
            "panel_id": panel_id,
        },
    }
    _ccard = _status_card("Calendar", summary)
    card_action = {
        "id": f"voice_calendar_card_{panel_id}_{delivery_key}",
        "action_type": "show_card",
        "payload": {
            "type": "calendar",
            "data": {"summary": summary[:200]},
            "card": _ccard,
            "cards": [_ccard],
            "panel_id": panel_id,
        },
    }
    try:
        from push import broadcaster
        await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": nav_action})
        await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": card_action})
    except Exception as exc:
        logger.debug("voice calendar ui broadcast failed (non-fatal): %s", exc)
    if durable:
        await _queue_scoped_write_ui(panel_id, "voice_calendar", delivery_key, nav_action, card_action, deliver_to=deliver_to)


# A pushed voice navigate is written `success` + this note the moment it is BROADCAST (delivery, not execution). The
# page's ack (routers/ui_actions.ack_ui_action) then rewrites the row and clears the note - so a row still carrying it
# is "delivered, never acknowledged". Do not reword it without the reader below.
_NAV_DELIVERED_NOTE = "Delivered over panel push"
_NAV_UNACKED_GRACE_S = 10.0
_NAV_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d(?::?(\d\d))?)?$")


def _nav_row_age_s(updated_at: Any) -> Optional[float]:
    """Seconds since a ui_actions.updated_at value (TEXT in the schema); None when it cannot be read."""
    try:
        if isinstance(updated_at, datetime):
            ts = updated_at
        else:
            # NOW()::TEXT reads "2026-11-01 08:00:00.5+08": a short fraction and an hour-only offset, which
            # datetime.fromisoformat refuses before Python 3.11. Parse the parts instead of trusting it.
            m = _NAV_TS_RE.match(str(updated_at).strip())
            if not m:
                return None
            ts = datetime.strptime(m.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
            ts = ts.replace(microsecond=int((m.group(2) or "0")[:6].ljust(6, "0")))
            if m.group(3) and m.group(3) != "Z":
                sign = -1 if m.group(3)[0] == "-" else 1
                off = timedelta(hours=int(m.group(3)[1:3]), minutes=int(m.group(4) or 0))
                ts = ts.replace(tzinfo=timezone(sign * off))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds())
    except Exception:
        return None


async def _note_unacked_voice_nav(db: Any, panel_id: str, current_action_id: str, mailbox: Optional[str] = None) -> bool:
    """Say ONCE when this panel's previous voice navigate was delivered and the page never acknowledged it.

    Runs after the current navigate has been sent, so it costs the panel nothing. A page that has stopped
    executing what it is pushed looks healthy from here (socket up, broadcast delivered): on 2026-11-26 a page
    open for 16 days had run fewer than half of its voice navigations and every row read `success`. The line is
    closed-code (panel id and age only: no words, no url) and the row is stamped `delivered_unacked` so it is
    reported once; a late ack still overwrites it. Never raises.
    """
    try:
        import ui_orchestrator as _uio_nav

        # only the delivery's OWN mailbox's earlier navigates on this panel: never another person's row
        _owner = _voice_mailbox(mailbox)
        cur = await db.execute(
            """SELECT id, status, error_message, updated_at
               FROM ui_actions
               WHERE user_id = ? AND panel_id = ?
                 AND requested_by = 'voice'
                 AND action_type = 'panel_navigate'
                 AND id != ?
               ORDER BY created_at DESC
               LIMIT 5""",
            (_owner, panel_id, current_action_id),
        )
        # The newest earlier navigate that is still only "delivered" AND past the grace: one still inside the grace is
        # skipped, not forgotten (a later turn looks again), and an older stuck one behind it is still found.
        row = None
        age = None
        for cand in await cur.fetchall():
            if cand["status"] != "success" or cand["error_message"] != _NAV_DELIVERED_NOTE:
                continue
            cand_age = _nav_row_age_s(cand["updated_at"])
            if cand_age is not None and cand_age < _NAV_UNACKED_GRACE_S:
                continue
            row, age = cand, cand_age
            break
        if row is None:
            return False
        # Conditional: an ack that lands between the read above and this write must win, so the stamp applies only while
        # the row still carries the delivered note.
        upd = await _uio_nav.update_ui_actions(
            db, "error_code = 'delivered_unacked', error_message = 'Delivered over panel push; the page never acknowledged it'",
            owner=_owner, row_id=row["id"], where_sql="status = 'success' AND error_message = ?",
            where_params=(_NAV_DELIVERED_NOTE,))
        if int(getattr(upd, "rowcount", 1) or 0) == 0:
            return False
        logger.warning("PANEL_NAV_UNACKED panel=%s age_s=%d", panel_id, -1 if age is None else int(age))
        await db.commit()
        return True
    except Exception as exc:
        logger.warning("voice navigate ack check failed for panel=%s (non-fatal): %s", panel_id, type(exc).__name__)
        return False


async def _broadcast_skybridge_ui(
    panel_id: str,
    skybridge_result: dict,
    *,
    utterance: str = "",
    turn_key: Optional[str] = None,
    deliver_to: Optional[str],
) -> None:
    """Display a Skybridge result on the touch panel without routing to a domain page."""
    if not skybridge_result or not skybridge_result.get("handled"):
        return
    delivery_key = turn_key or str(time.monotonic_ns())
    # Voice lands on the ESTATE home with display-only params (heard/say/domain):
    # the estate shows the transcript + summary and opens the matching screen.
    # It must NOT re-execute the command (?q= would double-run mutations).
    query = quote_plus(str(utterance or "")[:200])
    say = quote_plus(str(skybridge_result.get("spoken_summary") or "")[:300])
    domain = quote_plus(str((skybridge_result.get("intent") or {}).get("domain") or ""))
    params = "&".join(p for p in (f"heard={query}" if query else "", f"say={say}" if say else "", f"domain={domain}" if domain else "",
                                  _screens_nav_param(domain)) if p)
    url = "/touch/home.html" + (f"?{params}" if params else "")
    cards = skybridge_result.get("cards") if isinstance(skybridge_result.get("cards"), list) else []
    summary = str(skybridge_result.get("spoken_summary") or "Showing this in Skybridge.")
    nav_payload = {
        "url": url,
        "label": "Showing on the panel",
        "panel_id": panel_id,
        "source": "voice:skybridge",
    }
    card_payload = {
        "type": "skybridge",
        "data": {"summary": summary[:300]},
        "card": cards[0] if cards else None,
        "cards": cards,
        "panel_id": panel_id,
        "source": "voice:skybridge",
    }
    try:
        from database import get_db as _get_db
        from push import broadcaster
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action
        async for _db in _get_db():
            _panel_user_id = _voice_mailbox(deliver_to)   # the turn's own settled identity - never a panel lookup
            nav_message = await _enqueue_ui_action(
                _db,
                voice_panel_delivery=True,
                user_id=_panel_user_id,
                panel_id=panel_id,
                action_type="panel_navigate",
                payload=nav_payload,
                requested_by="voice",
                idempotency_key=f"voice_skybridge_nav_{panel_id}_{delivery_key}",
                broadcast=False,
                commit=False,
            )
            card_message = await _enqueue_ui_action(
                _db,
                voice_panel_delivery=True,
                user_id=_panel_user_id,
                panel_id=panel_id,
                action_type="show_card",
                payload={**card_payload, "result": skybridge_result},
                requested_by="voice",
                idempotency_key=f"voice_skybridge_card_{panel_id}_{delivery_key}",
                broadcast=False,
                commit=False,
            )
            nav_key = f"voice_skybridge_nav_{panel_id}_{delivery_key}"
            card_key = f"voice_skybridge_card_{panel_id}_{delivery_key}"
            try:
                import ui_orchestrator as _uio_sup

                # "newest wins" within ONE owner only: this delivery supersedes the same mailbox's older voice rows on this
                # panel, never another person's (the screen's choice among several people's cards is made at serve time)
                _cur = await _db.execute(
                    """SELECT id, action_type, payload, idempotency_key
                       FROM ui_actions
                       WHERE user_id = ? AND panel_id = ?
                         AND requested_by = 'voice'
                         AND status IN ('queued', 'running')""",
                    (_panel_user_id, panel_id),
                )
                _rows = await _cur.fetchall()
                _superseded_at = datetime.now(timezone.utc).isoformat()
                for _row in _rows:
                    if not _should_supersede_voice_skybridge_action(_row, nav_key, card_key):
                        continue
                    await _uio_sup.update_ui_actions(
                        _db, "status = 'skipped', error_code = 'superseded', "
                             "error_message = 'Superseded by newer Skybridge voice request', updated_at = ?",
                        (_superseded_at,), owner=_panel_user_id, row_id=_row["id"])
            except Exception as _sup_exc:
                logger.warning(
                    "voice skybridge stale ui_actions supersede UPDATE failed for panel=%s user=%s — old queued actions may replay (non-fatal): %s",
                    panel_id, _panel_user_id, _sup_exc,
                )
            await _db.commit()
            nav_delivered = await broadcaster.broadcast(
                _panel_channel(panel_id),
                "ui_action",
                {**nav_message, "payload": nav_payload},
            )
            # Keep the card queued. Navigating the old Skybridge page immediately
            # can unload the socket before a following show_card frame is handled;
            # the freshly loaded page will poll /api/ui/actions/pending and render it.
            if nav_delivered:
                # Only while the page has not answered: a fast ack that lands while the broadcast is still going out
                # has already written the row, and this delivery note must not overwrite it.
                import ui_orchestrator as _uio_note

                await _uio_note.update_ui_actions(
                    _db, "status = 'success', error_code = NULL, error_message = ?, updated_at = NOW(), acked_at = NOW()",
                    (_NAV_DELIVERED_NOTE,), owner=_panel_user_id, row_id=nav_message["action_id"],
                    where_sql="acked_at IS NULL")
                await _db.commit()
                await _note_unacked_voice_nav(_db, panel_id, str(nav_message["action_id"]), _panel_user_id)
            break
    except Exception as exc:
        logger.warning(
            "voice skybridge ui_actions enqueue failed for panel=%s — skybridge card/navigate dropped (non-fatal): %s",
            panel_id, exc,
        )


def _parse_voice_form_field(text: str, panel_type: str) -> dict:
    """Extract field updates from a voice utterance directed at the active action form.

    Returns a dict of {field_name: value} pairs, or {} if no match found.
    For shopping_list, field_name may be "add" or "remove" (list ops).
    """
    import re as _re
    t = text.lower().strip()
    result: dict = {}

    if panel_type == "shopping_list":
        # "add <item>", "put <item> on the list", "we also need <item>"
        m = _re.match(
            r"^(?:add|put|we need|also need|get|buy)\s+(.+?)(?:\s+(?:to|on)(?:\s+(?:the|my)\s+)?(?:list|shopping list))?$",
            t,
        )
        if m:
            result["add"] = m.group(1).strip().rstrip(".,;")
            return result
        # "remove <item>", "cross off <item>", "we got <item>"
        m = _re.match(
            r"^(?:remove|delete|take off|cross off|we got|got|we have)\s+(.+?)(?:\s+(?:from|off)(?:\s+(?:the|my)\s+)?(?:list))?$",
            t,
        )
        if m:
            result["remove"] = m.group(1).strip().rstrip(".,;")
            return result
        return result

    if panel_type == "calendar_event":
        # Title: "the title is X", "call it X", "name it X", "event title X"
        m = _re.match(r"^(?:the\s+)?(?:title|name|event)\s+(?:is\s+|should be\s+)?(?:called?\s+)?(.+)$", t)
        if m:
            result["title"] = m.group(1).strip().rstrip(".,;")
            return result
        m = _re.match(r"^(?:call|name)\s+it\s+(.+)$", t)
        if m:
            result["title"] = m.group(1).strip().rstrip(".,;")
            return result
        # Date: "on <date>", "the date is <date>", "change the date to <date>"
        m = _re.match(r"^(?:on|the\s+date\s+is|date\s+is|change(?:\s+the)?\s+date\s+to|set(?:\s+the)?\s+date\s+to)\s+(.+)$", t)
        if m:
            from intent_router import _parse_date as _pd
            _raw_date = m.group(1).strip().rstrip(".,;")
            _parsed = _pd(_raw_date)
            if _parsed:
                result["date"] = _parsed
                return result
        # Time: "at <time>", "the time is <time>", "change the time to <time>"
        m = _re.match(r"^(?:at|the\s+time\s+is|time\s+is|change(?:\s+the)?\s+time\s+to|set(?:\s+the)?\s+time\s+to)\s+(.+)$", t)
        if m:
            from intent_router import _parse_time as _pt
            _raw_time = m.group(1).strip().rstrip(".,;")
            _parsed_t = _pt(_raw_time)
            if _parsed_t:
                result["time"] = _parsed_t
                return result
        # Location: "at <location>", "the location is X", "in <location>"
        m = _re.match(r"^(?:(?:(?:the\s+)?location\s+(?:is|should be)|located?\s+at)\s+)(.+)$", t)
        if m:
            result["location"] = m.group(1).strip().rstrip(".,;")
            return result
        # Notes: "add a note X", "notes say X"
        m = _re.match(r"^(?:(?:add\s+a?\s+)?note[s]?\s+(?:saying|says?|is|:)\s+|add\s+notes?\s+)(.+)$", t)
        if m:
            result["notes"] = m.group(1).strip().rstrip(".,;")
            return result
        # Duration: "for <N> hours/minutes"
        m = _re.match(r"^(?:for|duration\s+is|lasts?)\s+(\d+\s*(?:hour|hr|minute|min)s?)$", t)
        if m:
            result["duration"] = m.group(1).strip()
            return result
        return result

    return result


def _panel_is_live(panel_id: Optional[str]) -> bool:
    """Can this panel be told to show something right now? A reply must not send the user to "tap Done" / "check the
    panel" when it is not - the result is said aloud instead. One liveness source (``push.panel_live``, via
    ``_panel_can_see``): fail-closed, any error means not live."""
    return _panel_can_see(panel_id)


async def _broadcast_action_form_panel(
    panel_id: str,
    panel_type: str,
    data: dict,
    title: str = "",
    turn_key: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    *,
    deliver_to: Optional[str],
) -> None:
    """Broadcast a panel_show_action_form event so the touch overlay opens.

    panel_type: "calendar_event" | "shopping_list"
    data: pre-fill data dict (slots already parsed)
    owner_user_id: the member the form is presented for. Bound server-side so the Done
    (/api/ui/panel/form/confirm) refuses a guest session instead of saving the member's
    entry under ``guest`` (the push socket that shows the form is not authenticated).
    """
    from panel_form_state import set_active_form
    set_active_form(panel_id, panel_type, data, owner_user_id=owner_user_id)

    delivery_key = turn_key or str(time.monotonic_ns())
    form_action = {
        "id": f"voice_action_form_{panel_id}_{delivery_key}",
        "action_type": "panel_show_action_form",
        "payload": {
            "panel_type": panel_type,
            "title": title,
            "data": data,
            "panel_id": panel_id,
        },
    }
    try:
        from push import broadcaster
        await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": form_action})
    except Exception as exc:
        logger.debug("_broadcast_action_form_panel broadcast failed (non-fatal): %s", exc)
    try:
        from database import get_db as _get_db
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action
        async for _db in _get_db():
            _panel_user_id = _voice_mailbox(deliver_to)   # the turn's own settled identity - never a panel lookup
            await _enqueue_ui_action(
                _db,
                voice_panel_delivery=True,
                user_id=_panel_user_id,
                panel_id=panel_id,
                action_type="panel_show_action_form",
                payload=form_action["payload"],
                requested_by="voice",
                idempotency_key=f"voice_action_form_{panel_id}_{delivery_key}",
            )
            break
    except Exception as exc:
        logger.debug("_broadcast_action_form_panel enqueue failed (non-fatal): %s", exc)


async def _broadcast_reminder_ui(
    panel_id: str,
    summary: str,
    turn_key: Optional[str] = None,
    durable: bool = False,
    *,
    deliver_to: Optional[str],
) -> None:
    """Like the calendar one: a scoped read-out goes to this panel's own channel only; ``durable=True`` (a reminder just made
    or cancelled) also queues it for the panel's poll."""
    if _skybridge_only():
        return
    delivery_key = turn_key or str(time.monotonic_ns())
    nav_action = {
        "id": f"voice_reminder_nav_{panel_id}_{delivery_key}",
        "action_type": "panel_navigate",
        "payload": {
            # Estate is the sole kiosk: land on home.html; the estate opens the
            # reminder surface (DOMAIN_SCREEN['reminders'] -> 'reminder').
            "url": "/touch/home.html?domain=reminders" + (
                f"&say={quote_plus(str(summary or '')[:300])}" if summary else ""
            ),
            "label": "Opening reminders",
            "panel_id": panel_id,
        },
    }
    _rcard = _status_card("Reminder", summary)
    card_action = {
        "id": f"voice_reminder_card_{panel_id}_{delivery_key}",
        "action_type": "show_card",
        "payload": {
            "type": "reminder",
            "data": {"summary": summary[:200]},
            "card": _rcard,
            "cards": [_rcard],
            "panel_id": panel_id,
        },
    }
    try:
        from push import broadcaster
        await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": nav_action})
        await broadcaster.broadcast(_panel_channel(panel_id), "ui_action", {"action": card_action})
    except Exception as exc:
        logger.debug("voice reminder ui broadcast failed (non-fatal): %s", exc)
    if durable:
        await _queue_scoped_write_ui(panel_id, "voice_reminder", delivery_key, nav_action, card_action, deliver_to=deliver_to)


def _screens_nav_param(domain: str) -> str:
    """The page's flag channel for ``ZOE_VOICE_SESSION_SCREENS``: ``screens=1`` rides on a ``people`` navigation ONLY when the flag
    is on, and the page maps ``people`` to Contacts only when it sees it (flag off = no param = main: the page lands on Home)."""
    try:
        import voice_grant as _vg_p

        return "screens=1" if str(domain or "") == "people" and _vg_p.enabled() else ""
    except Exception:  # noqa: BLE001
        return ""


async def _open_contacts_screen(panel_id: str, text: str, *, turn_key: Optional[str] = None,
                                deliver_to: Optional[str]) -> bool:
    """"Show me my contacts" OPENS the Contacts screen (owner decision 2026-11-29; ``docs/knowledge/voice-unlocks-screens.md``).

    Flag-dark with the screens grant (``ZOE_VOICE_SESSION_SCREENS``): off = nothing is sent, the turn is today's. Only for the
    navigation phrases (``intent_router.is_contacts_navigation``); a "who is X" lookup or a list-all stays spoken. The screen is
    switched IN PAGE by a ``voice_screen`` frame on the panel's own channel (a reload would drop the in-memory voice grant); when
    no socket took it, a ``panel_navigate`` to ``?domain=people`` is queued instead. The frame names a screen, never a member or a
    row: the screen reads with the page's own credentials. Returns True when something was sent. Never raises."""
    try:
        import intent_router as _ir_nav
        import voice_grant as _vg_nav

        if not _vg_nav.enabled() or not panel_id or _suppress_ui_broadcast(panel_id) or not _ir_nav.is_contacts_navigation(text):
            return False
        import voice_session as _vs_nav

        if await _vs_nav.send_to_panel(panel_id, "voice_screen", {"panel_id": panel_id, "screen": "person"}):
            return True
        from database import get_db as _get_db
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action

        delivery_key = turn_key or str(time.monotonic_ns())
        async for _db in _get_db():
            await _enqueue_ui_action(
                _db,
                voice_panel_delivery=True,
                user_id=_voice_mailbox(deliver_to),
                panel_id=panel_id,
                action_type="panel_navigate",
                payload={"url": "/touch/home.html?domain=people&screens=1", "label": "Opening contacts", "panel_id": panel_id},
                requested_by="voice",
                idempotency_key=f"voice_contacts_nav_{panel_id}_{delivery_key}",
            )
            break
        return True
    except Exception as exc:  # noqa: BLE001 - the spoken answer stands on its own
        logger.debug("voice contacts screen failed (non-fatal): %s", exc)
        return False


async def _request_auth_ui(panel_id: str, challenge_id: str, reason: str, *, deliver_to: Optional[str]) -> bool:
    """Request panel auth UI via both websocket broadcast and durable queue."""
    if not challenge_id:
        return False
    auth_action = {
        "id": f"voice_auth_{panel_id}_{challenge_id}",
        "action_type": "panel_request_auth",
        "payload": {
            "panel_id": panel_id,
            "challenge_id": challenge_id,
            "action_context": reason,
            "summary": "Please authenticate on the touch panel to continue.",
            "title": "Confirm it is you",
            "message": "Zoe needs to know who is speaking before showing or changing personal data.",
            "domain": "Private data",
            "intent_action": "continue",
            "cta": "Continue",
        },
    }
    delivered = False
    try:
        from push import broadcaster as _bc_auth
        await _bc_auth.broadcast(_panel_channel(panel_id), "ui_action", {"action": auth_action})
        delivered = True
    except Exception as exc:
        logger.debug("voice auth ui broadcast failed (non-fatal): %s", exc)
    try:
        from database import get_db as _get_db
        from ui_orchestrator import enqueue_ui_action as _enqueue_ui_action
        async for _db in _get_db():
            _panel_user_id = _voice_mailbox(deliver_to)   # the turn's own settled identity - never a panel lookup
            await _enqueue_ui_action(
                _db,
                voice_panel_delivery=True,
                user_id=_panel_user_id,
                panel_id=panel_id,
                action_type="panel_request_auth",
                payload=auth_action["payload"],
                requested_by="voice",
                idempotency_key=f"voice_auth_{panel_id}_{challenge_id}",
            )
            delivered = True
            break
    except Exception as exc:
        logger.warning("voice auth ui enqueue failed: %s", exc)
    return delivered


async def _request_voice_identity_challenge(
    *,
    panel_id: str,
    text: str,
    session_id: str,
    caller: dict | None,
    reason: str = "Voice command needs identity. Enter your PIN to continue.",
    step_up: bool = False,
    deliver_to: Optional[str],
) -> dict:
    """Hold a voice turn and ask the touch panel to identify the speaker.

    With ZOE_VOICE_SESSION on, the panel also gets the privacy-safe ``locked`` card (voice_cards.locked): no member,
    no rows - "say it again so I know it's you, or unlock with your PIN" (or the step-up line)."""
    import uuid as _uuid_mod

    try:
        import voice_session as _vs_chal

        if _vs_chal.enabled():
            import voice_cards as _vc_chal

            await _vc_chal.push(_vc_chal.locked(panel_id, step_up=step_up))
    except Exception as _lock_card_exc:
        logger.debug("voice locked card push failed (non-fatal): %s", _lock_card_exc)

    _pending_id = _uuid_mod.uuid4().hex
    _PENDING_VOICE_IDENT[panel_id] = {
        "pending_id": _pending_id,
        "transcript": text,
        "session_id": session_id,
        "expire_at": time.monotonic() + 120,
    }
    _pin_phrase = "Please authenticate on the touch panel. Choose your profile and enter your PIN to continue."
    _pin_b64 = None
    _pin_content_type = "audio/wav"
    try:
        _pin_audio_resp = await synthesize({"text": _pin_phrase}, caller=caller)
        _pin_b64 = base64.b64encode(_pin_audio_resp.body).decode("ascii")
        _pin_content_type = _pin_audio_resp.media_type
    except Exception as _tts_exc:
        logger.warning("voice/command auth challenge TTS failed: %s", _tts_exc)
    _challenge_id = None
    try:
        from routers.panel_auth import create_pin_challenge_internal
        from database import get_db as _get_db
        async for _db in _get_db():
            _challenge = await create_pin_challenge_internal(
                panel_id=panel_id,
                user_id=None,
                action_context={
                    "kind": "voice_turn",
                    "pending_id": _pending_id,
                    "panel_id": panel_id,
                    "pending_transcript": text,
                    "pending_session_id": session_id,
                },
                db=_db,
            )
            _challenge_id = (_challenge or {}).get("challenge_id")
            break
    except Exception as _challenge_exc:
        logger.warning("voice/command PIN challenge failed: %s", _challenge_exc)
    if not _challenge_id:
        _fail_phrase = "I could not open the authentication screen just now. Please open the touch login page and try again."
        _fail_audio = await synthesize({"text": _fail_phrase}, caller=caller)
        return {
            "ok": True,
            "panel_id": panel_id,
            "reply": _fail_phrase,
            "status": "auth_unavailable",
            "audio_base64": base64.b64encode(_fail_audio.body).decode("ascii"),
            "content_type": _fail_audio.media_type,
        }

    _requested = await _request_auth_ui(
        panel_id=panel_id,
        challenge_id=_challenge_id,
        reason=reason,
        deliver_to=deliver_to,
    )
    if not _requested:
        logger.warning(
            "voice/command auth challenge created but panel auth action was not delivered: panel=%s challenge=%s",
            panel_id,
            _challenge_id,
        )
    try:
        from voice_metrics import voice_turn_count
        voice_turn_count.labels(outcome="ok", path="awaiting_pin").inc()
    except Exception:
        pass
    try:
        from push import broadcaster as _bc_auth_state
        await _bc_auth_state.broadcast(_panel_channel(panel_id), "voice:responding", {"panel_id": panel_id, "text": _pin_phrase[:200]})
        await _bc_auth_state.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
    except Exception:
        pass
    return {
        "ok": True,
        "panel_id": panel_id,
        "reply": _pin_phrase,
        "status": "awaiting_pin",
        "audio_base64": _pin_b64,
        "content_type": _pin_content_type,
    }


def _turn_own_identity(caller: Optional[dict], identified_user_id=None) -> Optional[str]:
    """The member THIS turn names by ITSELF, or None (privacy, 2026-10-14).

    Either its own identification (``identified_user_id``: an accepted voice claim, the
    daemon's VID, the replay after a correct PIN - already vetted by the caller of this
    helper) or the caller's own signed-in member session. Never a panel binding, the
    panel's operator-declared owner, its last signed-in member, or even its FRESH PIN
    session: those say who is signed in at the panel, not who is speaking. This is the
    test for anything that WRITES on a speaker's behalf without a turn of its own
    (ambient capture) and for extending a member's session (the voice heartbeat).
    """
    own = _real_user_or_none(identified_user_id)
    if own:
        return own
    if (caller or {}).get("source") == "session":
        return _real_user_or_none((caller or {}).get("user_id"))
    return None


async def _resolve_fresh_panel_member(panel_id: str, fallback_db=None, *, only_user: Optional[str] = None) -> Optional[str]:
    """THE panel half of the voice fresh-identity rule (#2026): the member of a FRESH PIN
    panel session on ``panel_id`` (``_resolve_recent_panel_session_user``: the panel
    idle-logout window is the expiry authority - never add a second TTL), else None.

    Every voice-shaped lane resolves a panel's member through this one function -
    ``voice_command``, the wake prewarm and the LiveKit device-token lane - so none of
    them can drift back to the panel's LAST signed-in member or its declared owner
    (``panel_user_bindings``), which are not voice identities. Normalised (a sentinel is
    None). Reads on a DEDICATED pooled connection (P-F8: the request ``db`` may be in use
    concurrently on the streaming path); ``fallback_db`` is tried only when that
    connection cannot be acquired. Fails closed: any error is None, i.e. guest.

    ``only_user``: ask only whether the panel's fresh sign-in is THAT member's own (the query is keyed by them, so another
    member's sign-in is never read) - for a turn whose own voice already names its speaker.
    """
    if not panel_id:
        return None
    try:
        from db_pool import get_db_ctx as _get_db_ctx
        async with _get_db_ctx() as _conn:
            return _real_user_or_none(await _recent_panel_session_user(panel_id, _conn, only_user))
    except Exception:
        if fallback_db is None:
            return None
        # On the awaited /turn path the request db is still valid -> correct identity under
        # pool pressure; on the detached streaming/PIN-replay path it is released/racy, so the
        # query just fails -> None. Never a WRONG attribution either way.
        logger.warning("voice identity: dedicated conn unavailable for panel=%s; trying request db", panel_id)
        try:
            return _real_user_or_none(await _recent_panel_session_user(panel_id, fallback_db, only_user))
        except Exception:
            return None


async def _touch_panel_session(panel_id: str, user_id: str) -> None:
    """Refresh the panel's ui_panel_sessions heartbeat for user_id (last_seen_at=NOW()).

    The session row is otherwise only written on touch login / UI actions, so a
    VOICE-only session silently expired after the trust window (~15 min) even while
    the user was still talking. ``voice_command`` calls this ONLY for a turn that
    identifies itself as that member (``_turn_own_identity``: an accepted claim, the
    PIN replay, the member's own session) - never for an unidentified voice, which
    would keep the member's session alive while anyone at all kept talking
    (2026-10-14). Best-effort on a dedicated
    connection (the request db is released on the detached streaming path); never
    raises. Does NOT create a session for guest/None.
    """
    if not panel_id or not user_id or user_id in _GUEST_SENTINEL_USERS:
        return
    try:
        from db_pool import get_db_ctx as _get_db_ctx
        async with _get_db_ctx() as _conn:
            await _conn.execute(
                """INSERT INTO ui_panel_sessions (panel_id, user_id, last_seen_at, updated_at)
                   VALUES (?, ?, NOW(), NOW())
                   ON CONFLICT(panel_id) DO UPDATE SET
                     user_id=excluded.user_id,
                     last_seen_at=NOW(),
                     updated_at=NOW()""",
                (panel_id, user_id),
            )
            await _conn.commit()
    except Exception as exc:
        logger.warning(
            "voice: ui_panel_sessions heartbeat UPSERT failed for panel=%s user=%s — session may lapse to guest (non-fatal): %s",
            panel_id, user_id, exc,
        )


_PANEL_IDLE_LOGOUT_KEY = "panel_idle_logout_s"
_PANEL_IDLE_MAX_S = 24 * 60 * 60
_panel_idle_cache: dict = {"value": None, "expires": 0.0}


def _clamp_idle_s(value: int) -> int:
    return max(0, min(int(value), _PANEL_IDLE_MAX_S))


def _panel_session_trust_window_s() -> int:
    """Env/default fallback for the idle-logout window (used when nothing is
    persisted in app_settings). The panel setting overrides this — see
    _panel_idle_logout_s()."""
    raw = str(os.environ.get("ZOE_PANEL_SESSION_TRUST_WINDOW_S", "900")).strip()
    try:
        return _clamp_idle_s(int(raw))
    except Exception:
        return 900


async def _read_persisted_idle_logout_s() -> Optional[int]:
    """Panel idle-logout window persisted in system_preferences (settable from the
    panel settings screen) or None; never raises (fail-open to the env default)."""
    try:
        from database import get_db_ctx
        async with get_db_ctx() as db:
            cur = await db.execute(
                "SELECT value FROM system_preferences WHERE key = ?", (_PANEL_IDLE_LOGOUT_KEY,)
            )
            row = await cur.fetchone()
        if row and str(row["value"]).strip():
            return _clamp_idle_s(int(str(row["value"]).strip()))
    except Exception as exc:
        logger.debug("panel idle-logout read failed (fail-open to env): %s", exc)
    return None


async def _panel_idle_logout_s() -> int:
    """Effective idle-logout window: persisted panel setting → env → default,
    cached in-process (30s) so it isn't a DB read on every voice turn."""
    import time as _t
    if _panel_idle_cache["value"] is not None and _t.monotonic() < _panel_idle_cache["expires"]:
        return _panel_idle_cache["value"]
    persisted = await _read_persisted_idle_logout_s()
    value = persisted if persisted is not None else _panel_session_trust_window_s()
    _panel_idle_cache["value"] = value
    _panel_idle_cache["expires"] = _t.monotonic() + 30.0
    return value


async def _set_panel_idle_logout_s(seconds: int, updated_by: str = "panel-settings") -> int:
    """Persist the panel idle-logout window to system_preferences; invalidate cache."""
    seconds = _clamp_idle_s(seconds)
    from database import get_db_ctx
    async with get_db_ctx() as db:
        await db.execute(
            """INSERT INTO system_preferences (key, value, updated_by, updated_at)
               VALUES (?, ?, ?, NOW()::text)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                 updated_by = excluded.updated_by, updated_at = NOW()::text""",
            (_PANEL_IDLE_LOGOUT_KEY, str(seconds), updated_by),
        )
        await db.commit()
    _panel_idle_cache["value"] = None
    return seconds


def _recent_panel_session_user(panel_id: str, db, only_user: Optional[str]):
    """The unkeyed read is called exactly as it always was; ``only_user`` is passed only for a keyed one."""
    if only_user:
        return _resolve_recent_panel_session_user(panel_id, db, only_user=only_user)
    return _resolve_recent_panel_session_user(panel_id, db)


async def _resolve_recent_panel_session_user(panel_id: str, db, *, only_user: Optional[str] = None) -> Optional[str]:
    """
    Resolve panel user only when the panel session heartbeat is fresh enough
    to be considered actively authenticated. ``only_user``: the row is read only if it is THAT member's (keyed in the query).
    """
    trust_window_s = await _panel_idle_logout_s()
    if trust_window_s <= 0:
        return None
    try:
        import panel_sessions as _panel_sessions

        if only_user:
            row = await _panel_sessions.own_row(db, panel_id, only_user)
        else:
            row = await _panel_sessions.unplaced_fallback_row(db, panel_id)
        if not row or not row["user_id"] or not row["last_seen_at"]:
            return None

        raw_last_seen = str(row["last_seen_at"]).strip()
        # Normalise timezone suffixes before parsing:
        # "+00" (PostgreSQL shorthand) → "+00:00" required by fromisoformat.
        # Also handle "Z" → "+00:00".
        import re as _re
        normalised = _re.sub(r"([+-]\d{2})$", r"\1:00", raw_last_seen.replace("Z", "+00:00"))
        parsed: Optional[datetime] = None
        try:
            parsed = datetime.fromisoformat(normalised)
        except Exception:
            try:
                parsed = datetime.strptime(raw_last_seen, "%Y-%m-%d %H:%M:%S")
            except Exception:
                logger.debug("voice scope trust: unsupported last_seen_at format: %s", raw_last_seen)
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        age_s = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
        if age_s <= trust_window_s:
            return str(row["user_id"])
    except Exception:
        pass
    return None


def _contains_decision_keyword(text: str, keywords: frozenset[str]) -> bool:
    normalized = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not normalized:
        return False
    for kw in keywords:
        # escape the WORDS, then join with \s+: re.escape("go ahead") is "go\ ahead", which the old sub turned into a pattern that
        # could never match, so "go ahead" / "do it" / "that's right" / "never mind" were not keywords at all
        phrase = r"\s+".join(re.escape(w) for w in kw.strip().lower().split())
        if re.search(rf"(?<![a-z0-9]){phrase}(?![a-z0-9])", normalized):
            return True
    return False


# DESIGN: with a form open, an utterance cancels/confirms it only when it is ENTIRELY a command phrase plus filler (<= 8 words).
# Anything unrecognised deliberately falls through to the normal conversation tiers - the safe direction (the form stays open and
# Zoe still hears the person, e.g. distress), so this vocabulary is intentionally conservative. Phrases are removed longest-first.
_FORM_MAX_WORDS = 8
_FORM_CANCEL_PHRASES = ("cancel", "dismiss", "close", "never mind", "nevermind", "forget it", "stop")
_FORM_CANCEL_FILLER = frozenset({
    "it", "that", "this", "the", "form", "panel", "window", "please", "just", "ok", "okay", "oh", "hey", "zoe", "now",
    "thanks", "thank", "you", "and", "all", "of", "can", "could", "would", "will",
    "event", "list", "shopping", "reminder", "entry", "note", "item", "items", "calendar", "right", "away",
})


def _strip_command_phrases(words: list[str], phrases: tuple[str, ...], filler: frozenset[str]) -> bool:
    """True when `words` is at least one of `phrases` (whole words, longest first) and nothing but `filler` besides."""
    rest = " ".join(words)
    found = False
    for phrase in sorted(phrases, key=lambda ph: (-len(ph.split()), -len(ph))):
        if re.search(rf"\b{phrase}\b", rest):
            found = True
            rest = re.sub(rf"\b{phrase}\b", " ", rest)
    return found and all(w in filler for w in rest.split())


def _is_form_cancel_command(lc_text: str) -> bool:
    """True only when the whole utterance is a cancel command ("stop", "cancel it", "close the form").

    A bare substring match swallowed distress ("I can't stop the bleeding", "the fire is close to the house") as a
    form cancel before the emergency tiers ran, so every word beyond a cancel phrase must be filler.
    """
    lc_text = lc_text.lower().replace("\u2019", "'").replace("\u2018", "'")  # the STT's curly apostrophes
    words = re.findall(r"[a-z0-9']+", lc_text)
    if not words or len(words) > _FORM_MAX_WORDS:
        return False
    return _strip_command_phrases(words, _FORM_CANCEL_PHRASES, _FORM_CANCEL_FILLER)


_FORM_CONFIRM_PHRASES = (
    "that's correct", "thats correct", "looks good", "looks right", "sounds good", "go ahead", "yes please",
    "yes do it", "save it", "do it", "of course", "all right", "confirm", "save", "yes", "yeah", "yep", "yup", "sure", "alright",
    "absolutely", "definitely", "certainly", "submit", "done", "accept", "ok", "okay", "perfect", "correct",
)
_FORM_CONFIRM_FILLER = frozenset({
    "it", "that", "this", "the", "form", "event", "list", "please", "just", "oh", "hey", "zoe", "now", "thanks",
    "thank", "you", "and", "all", "right", "can", "could", "would", "will",
    "shopping", "reminder", "entry", "note", "item", "items", "calendar", "appointment", "away",
})


def _is_form_confirm_command(lc_text: str) -> bool:
    """True only when the whole utterance is a confirm command ("yes", "ok save it", "that's correct").

    Prefix/suffix/substring matching let "I'm not okay", "yes I'm bleeding" and "save the dog" submit the open form
    before the distress tiers ran, so every word beyond a confirm phrase must be filler and negation never confirms.
    """
    lc_text = lc_text.lower().replace("\u2019", "'").replace("\u2018", "'")  # the STT's curly apostrophes
    words = re.findall(r"[a-z0-9']+", lc_text)
    if not words or len(words) > _FORM_MAX_WORDS or _NEGATION_RE.search(lc_text):
        return False
    if _QUESTIONING_RE.search(lc_text) or re.search(r"\b(?:you|u)\s+sure\b", lc_text):  # "you sure", "are you sure", "really"
        return False
    return _strip_command_phrases(words, _FORM_CONFIRM_PHRASES, _FORM_CONFIRM_FILLER)


_NEGATION_RE = re.compile(r"\b(?:not|never|isn'?t|wasn'?t|aren'?t|can'?t|won'?t|don'?t|doesn'?t)\b|n't\b", re.IGNORECASE)
_QUESTIONING_RE = re.compile(
    r"\b(?:are|were|r)\s+you\s+(?:sure|certain|serious)\b|\b(?:really|why|what|who|how|where|when|which)\b", re.IGNORECASE)
_NOT_RIGHT_RE = re.compile(r"\bnot\s+(?:right|correct|true|what)\b|\b(?:wrong|incorrect)\b", re.IGNORECASE)
_YES_OPENERS = frozenset({"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "correct", "proceed", "please", "go", "do"})
_YES_BUT_RE = re.compile(r"\b(?:but|instead|except|actually|wait|hang on|rather|change|make it)\b", re.IGNORECASE)


def _pending_decision(text: str) -> Optional[str]:
    """What a WAITING spoken write (the read-back "Add Percival, your brother, to your contacts?") makes of the next words:
    ``"yes"`` (do it), ``"no"`` (cancel, say so), ``"drop"`` (the person moved on or corrected it: forget the waiting write and
    treat these words as a new request) or None (not an answer at all: the write keeps waiting and these words are a new request).

    A yes is a COMPLETE affirmative reply: every word is part of a yes ("yes please add him", "sure, go ahead"), and it is a
    statement. A question ("sure?", "sounds good?", "yes?", "are you sure?", "is that right?") is never a yes, and neither is an
    unrelated sentence that happens to contain a yes-word ("sure is cold"). The old test was "any keyword anywhere", so a
    question or a negated "correct" CONFIRMED the write."""
    raw = (text or "").strip()
    t = re.sub(r"\s+", " ", raw.lower()).strip(" .!,;:")
    if not t or "?" in raw:
        return None
    words = re.findall(r"[a-z0-9'’]+", t)
    if not words or _QUESTIONING_RE.search(t):
        return None
    cancel = _contains_decision_keyword(t, _CANCEL_KEYWORDS) or bool(_NOT_RIGHT_RE.search(t))
    confirm = _contains_decision_keyword(t, _CONFIRM_KEYWORDS)
    negated = bool(_NEGATION_RE.search(t))
    if cancel or (confirm and negated):
        return "no" if len(words) <= 4 else "drop"
    if confirm:
        if _YES_BUT_RE.search(t):
            return "drop" if words[0] in _YES_OPENERS else None
        return "yes" if _is_plain_yes(t) else None
    return None


_YES_PHRASES = ("go ahead", "do it", "sounds good", "that's right", "thats right", "of course", "please do", "thank you")
_YES_VOCAB = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "alright", "please", "confirm", "correct", "absolutely", "definitely",
    "certainly", "then", "and", "add", "save", "him", "her", "them", "it", "that", "thanks", "go_ahead", "do_it", "sounds_good",
    "thats_right", "of_course", "please_do", "thank_you", "right", "do", "go",
})


def _is_plain_yes(t: str) -> bool:
    """True when EVERY word of ``t`` belongs to an affirmative reply and at least one is a real yes (``right`` / ``add`` alone are not)."""
    folded = t.replace("’", "'")
    for ph in _YES_PHRASES:
        folded = folded.replace(ph, ph.replace("'", "").replace(" ", "_"))
    toks = re.findall(r"[a-z0-9_]+", folded)
    core = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "alright", "confirm", "correct", "absolutely", "definitely",
            "certainly", "go_ahead", "do_it", "sounds_good", "thats_right", "of_course", "please_do"}
    return bool(toks) and all(w in _YES_VOCAB for w in toks) and any(w in core for w in toks)


def _cap_voice_list_show_reply(text: str, *, max_items: int = 5) -> str:
    """Keep voice list reads short while leaving non-voice list responses untouched."""
    if max_items <= 0:
        return text
    lines = (text or "").splitlines()
    if not lines:
        return text
    capped: list[str] = []
    item_count = 0
    omitted = 0
    def flush_omitted() -> None:
        nonlocal omitted
        if omitted:
            capped.append(f"And {omitted} more.")
            omitted = 0

    for line in lines:
        if line.lstrip().startswith("- "):
            item_count += 1
            if item_count > max_items:
                omitted += 1
                continue
        elif item_count:
            flush_omitted()
            item_count = 0
        capped.append(line)
    flush_omitted()
    return "\n".join(capped)


def _should_handoff_calendar(user_text: str, reply_text: str, intent_name: Optional[str] = None) -> bool:
    if intent_name in {"calendar_show", "daily_briefing", "calendar_create"}:
        return True
    u = (user_text or "").lower()
    r = (reply_text or "").lower()
    user_hint = any(k in u for k in ("calendar", "schedule", "weekly", "week plan"))
    reply_hint = any(k in r for k in ("calendar", "schedule", "this week", "upcoming"))
    return user_hint and reply_hint


@router.post("/synthesize")
async def synthesize(payload: dict, caller: dict = Depends(_require_voice_auth)):
    text = (payload or {}).get("text", "")
    if not text or not str(text).strip():
        raise HTTPException(status_code=400, detail="text is required")
    if _TEXT_ONLY_TURN.get():     # one part of a two-request turn: only its words are used (_two_requests_turn speaks them all)
        return Response(content=b"", media_type="audio/wav")

    # Pre-process: strip markdown and normalise units so TTS sounds natural.
    text = _clean_for_speech(_voice_preprocess(str(text).strip()))[:1200]
    mode = tts_mode()
    profile = str((payload or {}).get("profile") or os.getenv("ZOE_VOICE_PROFILE", "zoe_au_natural_v1"))
    prof = VOICE_PROFILES.get(profile, VOICE_PROFILES["zoe_au_natural_v1"])
    speed = int(os.getenv("ZOE_ESPEAK_SPEED", str(prof["espeak_speed"])))
    pitch = int(os.getenv("ZOE_ESPEAK_PITCH", str(prof["espeak_pitch"])))
    volume = int(os.getenv("ZOE_ESPEAK_VOLUME", str(prof["espeak_volume"])))
    local_tts_url = os.getenv("ZOE_LOCAL_TTS_URL", "")

    audio_bytes = None
    content_type = "audio/wav"
    provider = "none"

    # ── TTS: Kokoro sidecar ONLY by default (ZOE_TTS_MODE=kokoro) ──
    # Owner decision 2026-10-21: Kokoro is Zoe's only voice. No fallback voice,
    # and reply text never leaves the box (there is no off-box engine: Edge TTS
    # was retired 2026-11-16). If Kokoro fails, the request 503s below. The
    # legacy LOCAL waterfall (Kokoro → local sidecar → espeak-ng) runs only when
    # another mode is set explicitly (hybrid/local/offline; see tts_mode).
    # Kokoro sidecar — GPU-accelerated natural af_sky voice (~150ms warm on Jetson).
    audio_bytes = await _synthesize_kokoro_sidecar(text)
    if audio_bytes:
        provider = "kokoro-sidecar"
        content_type = "audio/wav"

    if audio_bytes is None and mode in {"hybrid", "local"}:
        audio_bytes = await _synthesize_local_service(text, profile=profile, base_url=local_tts_url)
        if audio_bytes:
            provider = "local-tts"
            if not audio_bytes.startswith(b"RIFF"):
                content_type = "audio/mpeg"

    if audio_bytes is None and mode != TTS_MODE_KOKORO:
        try:
            audio_bytes = await _synthesize_espeak(text, speed=speed, pitch=pitch, volume=volume)
            provider = "espeak-ng"
            content_type = "audio/wav"
        except Exception:
            audio_bytes = None

    if audio_bytes is None:
        raise HTTPException(status_code=503, detail="No speech provider available")

    headers = {"X-Zoe-TTS-Provider": provider}
    return Response(content=audio_bytes, media_type=content_type, headers=headers)


@router.post("/speak")
async def speak(payload: dict, caller: dict = Depends(_require_voice_auth)):
    response = await synthesize(payload, caller=caller)
    b64 = base64.b64encode(response.body).decode("ascii")
    return {
        "ok": True,
        "provider": response.headers.get("X-Zoe-TTS-Provider", "unknown"),
        "content_type": response.media_type,
        "audio_base64": b64,
    }


@router.get("/announcements")
async def voice_announcements(caller: dict = Depends(_require_voice_auth), db=Depends(get_db)):
    """P-W2.3: claim-and-return pending spoken announcements for the voice daemon.

    Device-token ONLY: `_require_voice_auth` already rejects guests, but a
    non-guest browser session must not be able to drain the speaker queue
    either — the daemon (the proven audio path) is the sole consumer, and it
    authenticates with the panel device token. Claims are atomic server-side
    (voice_announce.claim_announcements), so overlapping polls never
    double-speak; TTL-expired rows are marked expired and never returned.
    """
    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="Announcement claim requires a device token")
    import voice_announce

    items = await voice_announce.claim_announcements(
        db, panel_id=str(caller.get("panel_id") or "")
    )
    return {"ok": True, "announcements": items}


@router.post("/announcements/{announcement_id}/played")
async def voice_announcement_played(
    announcement_id: str, caller: dict = Depends(_require_voice_auth), db=Depends(get_db)
):
    """The daemon's playback ACK: the claimed announcement was actually played.

    Device-token ONLY, like the claim, and only for a row this panel claimed
    (``voice_announce.mark_played``). ``delivered_at`` records the claim, which
    happens before TTS and playback; ``played_at`` is what "heard" means.
    """
    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="Announcement ACK requires a device token")
    import voice_announce

    updated = await voice_announce.mark_played(
        db, announcement_id=announcement_id, panel_id=str(caller.get("panel_id") or "")
    )
    if updated:
        # An enrolment OFFER that was actually heard is the moment its yes/no becomes meaningful (flag-dark; never raises).
        try:
            import voice_enrollment

            await voice_enrollment.on_announcement_played(announcement_id)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "updated": updated}


_STREAM_TEXT_MAX = 2000  # character cap for streaming TTS to prevent runaway requests


@router.post("/stream")
async def voice_stream(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Streaming TTS endpoint: sentence-splits text and streams WAV chunks.

    Pi daemon plays each chunk as it arrives, so first audio starts within ~1.2s.
    Request: { "text": "...", "profile": "zoe_au_natural_v1" }
    Response: application/x-zoe-audio-stream — each chunk is a JSON header line
              followed by a base64-encoded WAV audio block.  Failed chunks yield
              an error JSON line (no audio block) so the client can skip silently.
    """
    from fastapi.responses import StreamingResponse as _StreamingResponse
    import json as _json

    raw_text = str((payload or {}).get("text", "")).strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="text is required")

    text = _voice_preprocess(raw_text)[:_STREAM_TEXT_MAX]

    mode = tts_mode()
    profile = str((payload or {}).get("profile") or os.getenv("ZOE_VOICE_PROFILE", "zoe_au_natural_v1"))
    prof = VOICE_PROFILES.get(profile, VOICE_PROFILES["zoe_au_natural_v1"])
    local_tts_url = os.getenv("ZOE_LOCAL_TTS_URL", "")

    sentences = _split_sentences(text)

    async def _generate_chunks():
        for i, sentence in enumerate(sentences):
            sentence = sentence.strip()
            if not sentence:
                continue
            audio_bytes: Optional[bytes] = None
            provider = "none"
            error_msg: Optional[str] = None

            # Kokoro ONLY by default (see /synthesize). The local waterfall
            # (Kokoro → local sidecar → espeak) needs an explicit mode.
            audio_bytes = await _synthesize_kokoro_sidecar(sentence)
            if audio_bytes:
                provider = "kokoro-sidecar"

            if audio_bytes is None and mode in {"hybrid", "local"} and local_tts_url:
                audio_bytes = await _synthesize_local_service(sentence, profile=profile, base_url=local_tts_url)
                if audio_bytes:
                    provider = "local-tts"

            if audio_bytes is None and mode != TTS_MODE_KOKORO:
                try:
                    audio_bytes = await _synthesize_espeak(sentence, prof["espeak_speed"], prof["espeak_pitch"], prof["espeak_volume"])
                    if audio_bytes:
                        provider = "espeak-ng"
                except Exception as exc:
                    error_msg = str(exc)
                    audio_bytes = None

            if audio_bytes:
                header = _json.dumps({
                    "chunk": i,
                    "total": len(sentences),
                    "text": sentence[:80],
                    "provider": provider,
                })
                yield (header + "\n").encode()
                yield base64.b64encode(audio_bytes) + b"\n"
            else:
                # Yield an error object so the client knows a chunk failed.
                err_line = _json.dumps({
                    "chunk": i,
                    "total": len(sentences),
                    "error": error_msg or "all providers failed",
                    "text": sentence[:80],
                })
                yield (err_line + "\n").encode()

    return _StreamingResponse(
        _generate_chunks(),
        media_type="application/x-zoe-audio-stream",
        headers={"X-Chunk-Count": str(len(sentences)), "Cache-Control": "no-cache"},
    )


def _normalize_voice_command_text(text: str) -> str:
    """Correct common STT homophones that block deterministic voice intents."""
    normalized = (text or "").strip()
    if not normalized:
        return normalized
    replacements = [
        (r"\b(show|open|display|bring up|pull up)\s+(?:me\s+)?(?:the\s+)?whether\b", r"\1 weather"),
        (r"\bwhat(?:'s| is)\s+the\s+whether\b", "what is the weather"),
        (r"\bhow(?:'s| is)\s+the\s+whether\b", "how is the weather"),
        (r"^whether\b(?=\s+(?:today|tomorrow|forecast|this week|now)\b)", "weather"),
    ]
    for pattern, repl in replacements:
        normalized = re.sub(pattern, repl, normalized, flags=re.IGNORECASE)
    return normalized


def _env_float(name: str, default: float) -> float:
    # Delegates to typed_env (Wave-4 W4-T2). Same semantics as the old local
    # try/except (absent/empty/invalid -> default) + typed_env's warn-once on
    # invalid values, so a typo'd tunable is journal-visible.
    return env_float(name, default)


def _env_int(name: str, default: int) -> int:
    # Delegates to typed_env (Wave-4 W4-T2); see _env_float note.
    return env_int(name, default)


def _voice_stt_log_path() -> Path:
    import local_text_logs

    return local_text_logs.log_path(local_text_logs.VOICE_STT)


def _wav_duration_seconds(wav_path: str) -> float | None:
    try:
        with wave.open(wav_path, "rb") as wf:
            rate = wf.getframerate() or 0
            if rate <= 0:
                return None
            return round(wf.getnframes() / float(rate), 3)
    except Exception:
        return None


def _rotate_voice_stt_log(path: Path) -> None:
    import local_text_logs

    if path != local_text_logs.log_path(local_text_logs.VOICE_STT):
        raise ValueError("STT rotation path differs from the erase path")
    local_text_logs.append_line(local_text_logs.VOICE_STT, None,
                               max_bytes=_env_int("ZOE_VOICE_STT_LOG_MAX_BYTES", 5_000_000))


def _stt_erase_epoch() -> int | None:
    """The forget erase generation, read BEFORE a clip is handed to STT and held as the TURN's epoch (``local_text_logs.begin_turn``,
    a ContextVar): the STT audit line and every later writer of this turn (the intent-miss log, the router shadow log, the recall
    trace) check their append against it, so an erase that lands while the clip is transcribed drops them all (the words may name
    what was just forgotten). One module-global int read and a ContextVar set (no disk, no env, no lock); STT itself is untouched.
    None only if the module cannot load (append fails too)."""
    try:
        import local_text_logs

        return local_text_logs.begin_turn()
    except Exception:  # noqa: BLE001 - an audit-log helper must never break a turn
        return None


def _log_voice_stt_sample(
    *,
    route: str,
    panel_id: str,
    audio_bytes: int,
    suffix: str,
    transcript: str = "",
    duration_seconds: float | None = None,
    stt_seconds: float | None = None,
    error: str | None = None,
    epoch: int | None = None,
    caller: dict | None = None,
) -> None:
    try:
        import local_text_logs

        # the turn's epoch (held before STT) wins; a pre-STT reading that differs from it means an erase ran between them
        epoch = local_text_logs.writer_epoch(epoch)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "route": route,
            "panel_id": panel_id,
            "audio_bytes": audio_bytes,
            "audio_suffix": suffix,
            "audio_duration_seconds": duration_seconds,
            "stt_seconds": round(stt_seconds, 3) if stt_seconds is not None else None,
            "transcript": transcript,
            "transcript_chars": len(transcript or ""),
            # Actual backend that produced this transcript (was hardcoded base.en).
            "model": _stt_backend_var.get() or env_str("ZOE_STT_BACKEND", "moonshine"),
            "moonshine_arch": moonshine_arch(),
            # P-2: household | harness | probe | ci, server-derived (traffic_class.py) - NOT the body panel_id
            "traffic_class": traffic_class.current(),
        }
        if error:
            record["error"] = error[:500]
        local_text_logs.append_line(local_text_logs.VOICE_STT, json.dumps(record, ensure_ascii=False), epoch,
                                    max_bytes=_env_int("ZOE_VOICE_STT_LOG_MAX_BYTES", 5_000_000),
                                    hold=True,      # ZOE_TEXT_LOG_OWNER_TAG on: waits for the turn's speaker; off: written now
                                    principal=caller)   # on: the tag if the speaker is never resolved

    except Exception as exc:
        logger.debug("voice STT audit log failed: %s", exc)


# --- Moonshine ONNX STT (edge real-time; faster on short commands, CPU-only so
# it never competes with the brain's GPU). Model + tokenizer are cached once. ---
_moonshine_model = None  # moonshine_voice v2 Transcriber
_moonshine_load_error = None
_moonshine_lock = threading.Lock()
# Serializes Moonshine INFERENCE across executor threads: the wake-time warmup dummy
# inference and a real command transcription share one singleton transcriber, so they
# must not run concurrently (the model isn't guaranteed thread-safe per-inference).
_moonshine_infer_lock = threading.Lock()


def moonshine_arch() -> str:
    return env_str("ZOE_MOONSHINE_ARCH", "MEDIUM_STREAMING")


def moonshine_ready() -> bool:
    return _moonshine_model is not None


def moonshine_error() -> Optional[str]:
    return _moonshine_load_error


# ZOE_MOONSHINE_KEYTERMS — runtime decoder biasing (moonshine-voice >= 0.1.2,
# `Transcriber.set_keyterms`). Default EMPTY = off: the rock decodes exactly as it
# did on 0.0.62. Feature-detected, never version-gated: 0.0.62 reports
# `__version__ == "0.1.0"`, so the only honest probe is `hasattr(tr, "set_keyterms")`.
# The list is applied ONCE, right after the singleton loads (a restart re-reads it).
# State is kept for /readyz so an operator can see "configured N / applied N".
_moonshine_keyterms_state: dict = {"configured": 0, "applied": 0, "supported": None, "error": None}


def moonshine_keyterms() -> tuple[str, ...]:
    """Parsed ZOE_MOONSHINE_KEYTERMS: comma-separated, stripped, empties dropped,
    de-duplicated in order. Splitting on the comma is what makes every term
    comma-free BY CONSTRUCTION — the library uses the comma as its own delimiter
    and raises on a term containing one."""
    seen: set = set()
    out: list = []
    for term in env_list("ZOE_MOONSHINE_KEYTERMS"):
        if term not in seen:
            seen.add(term)
            out.append(term)
    return tuple(out)


def moonshine_keyterms_state() -> dict:
    """`configured` is the ENV (what the operator asked for), read at call time and
    independent of the model load; `applied`/`supported`/`error` describe what the
    transcriber did with it and stay at their zero-values until it has loaded."""
    state = dict(_moonshine_keyterms_state)
    state["configured"] = len(moonshine_keyterms())
    return state


def _apply_moonshine_keyterms(tr) -> None:
    """Best-effort: biasing must never cost the rock its transcriber. A missing
    API (0.0.62) or a refused list logs a WARNING and leaves decoding unbiased;
    the singleton is still installed by the caller."""
    terms = moonshine_keyterms()
    supported = callable(getattr(tr, "set_keyterms", None))
    state = {"configured": len(terms), "applied": 0, "supported": supported, "error": None}
    if terms:
        if not supported:
            logger.warning(
                "ZOE_MOONSHINE_KEYTERMS has %d term(s) but this moonshine-voice has no "
                "Transcriber.set_keyterms (needs >= 0.1.2; installed %s) — biasing OFF",
                len(terms), _moonshine_dist_version(),
            )
        else:
            try:
                tr.set_keyterms(list(terms))
                state["applied"] = len(terms)
                logger.info("Moonshine keyterms applied: %d term(s)", len(terms))
            except Exception as exc:
                state["error"] = exc.__class__.__name__
                logger.warning("Moonshine set_keyterms refused the list (%s: %s) — biasing OFF",
                               exc.__class__.__name__, exc)
    _moonshine_keyterms_state.update(state)


def _moonshine_dist_version() -> str:
    try:
        from importlib.metadata import version
        return version("moonshine-voice")
    except Exception:
        return "unknown"


def _ensure_moonshine():
    """Lazily build the Moonshine v2 transcriber (MEDIUM_STREAMING by default —
    accurate on real room audio, ~0.5s/clip). Locked so a concurrent first call
    can't race the model load. Call shape is identical on moonshine-voice 0.0.62
    and 0.1.5 (`get_model_for_language` / `Transcriber` / `transcribe_without_streaming`
    are unchanged); only the optional keyterms step is version-sensitive."""
    global _moonshine_model, _moonshine_load_error
    if _moonshine_model is not None:
        return _moonshine_model
    with _moonshine_lock:
        if _moonshine_model is None:
            try:
                import moonshine_voice as mv
                from moonshine_voice.transcriber import Transcriber

                archname = env_str("ZOE_MOONSHINE_ARCH", "MEDIUM_STREAMING")
                arch = getattr(mv.ModelArch, archname, mv.ModelArch.MEDIUM_STREAMING)
                model_path, resolved_arch = mv.get_model_for_language("en", arch)
                tr = Transcriber(model_path, resolved_arch)
                _apply_moonshine_keyterms(tr)
                _moonshine_model = tr
                _moonshine_load_error = None
            except Exception as exc:
                _moonshine_load_error = exc.__class__.__name__
                raise
    return _moonshine_model


_MOONSHINE_SAMPLE_RATE = 16000


def _prepare_audio_for_moonshine(audio, sample_rate: int):
    """Guarantee Moonshine gets the mono, 16 kHz float audio it expects.

    Moonshine's own ``load_wav_file`` mixes to mono but does NOT resample — it
    hands the file's native rate straight to ``transcribe_without_streaming``,
    which silently degrades accuracy if a panel ever captures at something other
    than 16 kHz. This helper closes that gap.

    Deliberately NOT a denoiser/normaliser: replaying the operator's real corpus
    (see tests + the wake-strip note) showed Moonshine is extremely sensitive to
    *any* per-sample edit — peak/RMS gain, DC-offset removal, and leading-silence
    / wake-audio trimming each regressed as many clips as they fixed (a clean
    "What time is it?" flipped to "Mom is it"). So for audio that is already mono
    16 kHz — every live panel turn today — this returns the samples unchanged
    (zero regression by construction). It only edits the samples to resample when
    the input rate genuinely differs.

    Returns ``(audio, rate)`` where ``rate`` is 16000 whenever the input rate was
    known. An unknown/invalid rate (``<= 0``) cannot be resampled, so the samples
    pass through and that rate is returned for the caller to surface.
    """
    import numpy as np

    try:
        sr = int(sample_rate)
    except (TypeError, ValueError):
        sr = 0

    a = np.asarray(audio, dtype=np.float32)
    needs_downmix = a.ndim > 1
    if needs_downmix:
        # Defensive mono downmix (load_wav_file already mixes, but a caller handing
        # us a 2-D array must not crash the C transcribe call).
        a = a.mean(axis=1).astype(np.float32)

    if sr == _MOONSHINE_SAMPLE_RATE and not needs_downmix:
        # Fast path: already mono at the target rate -> return UNCHANGED samples
        # (identity for the live 16 kHz path; no decode perturbation).
        return audio, _MOONSHINE_SAMPLE_RATE
    if a.size == 0:
        return [], (_MOONSHINE_SAMPLE_RATE if sr > 0 else sr)
    if sr <= 0:
        # Unknown/invalid native rate — we can't honestly resample. Don't pretend
        # it's 16 kHz; hand the (mono) samples back with the rate as-is so the
        # caller doesn't mistake malformed metadata for valid 16 kHz audio.
        return (audio if not needs_downmix else a.tolist()), sr
    if sr == _MOONSHINE_SAMPLE_RATE:
        # Was a 2-D 16 kHz array we just downmixed; no resample needed.
        return a.tolist(), _MOONSHINE_SAMPLE_RATE

    # Only reached when capture-format drifts off 16 kHz. Linear interpolation
    # resample (numpy-only — scipy is NOT a declared zoe-data dependency, so the
    # off-rate path must not import it). Adequate for 16 kHz speech STT and it
    # can't make a 16 kHz clip worse because this branch never runs for 16 kHz.
    n_out = max(1, int(round(a.shape[0] * _MOONSHINE_SAMPLE_RATE / sr)))
    src_idx = np.arange(a.shape[0], dtype=np.float64)
    dst_idx = np.linspace(0.0, a.shape[0] - 1, n_out)
    resampled = np.interp(dst_idx, src_idx, a).astype(np.float32)
    return resampled.tolist(), _MOONSHINE_SAMPLE_RATE


def _moonshine_empty_reason(lines: list, audio, sample_rate: int) -> str:
    """Why Moonshine produced nothing, as ``reason=... key=value`` for the log.

    ``no_segments``: the C-side VAD found no speech (zero lines) - the signature
    of the fast (~0.1 s) empty. Moonshine's batch path shares ONE process-global
    Silero VAD, so a borderline clip used to segment differently by history (proven;
    cleared per call by ``moonshine_vad_state`` - see docs/knowledge/voice-pipeline.md). ``blank_lines``: lines
    came back but all blank (the decoder ran). ``audio_active_s`` (seconds above a
    low amplitude floor) separates "silence" from "speech the VAD missed". Numbers
    only - never the audio or any text."""
    try:
        import numpy as np

        a = np.abs(np.asarray(audio, dtype=np.float32).reshape(-1))
        rate = sample_rate if isinstance(sample_rate, int) and sample_rate > 0 else _MOONSHINE_SAMPLE_RATE
        dur = a.size / rate
        active = float((a > 0.02).sum()) / rate
        peak = float(a.max()) if a.size else 0.0
    except Exception:
        dur = active = peak = -1.0
    try:
        n_lines = len(lines)
    except Exception:
        n_lines = -1
    reason = "no_segments" if n_lines == 0 else "blank_lines"
    return f"reason={reason} lines={n_lines} audio_s={dur:.2f} active_s={active:.2f} peak={peak:.3f}"


def _open_moonshine_stream():
    """A started under-speech STT stream whose VAD begins from a clean Silero state (same reset as the batch path).

    The reset takes the infer lock but only briefly (``acquire(timeout=0.25)``): behind a long batch/other-stream
    inference it is skipped (best effort - the stream then just starts from the carried state, as before) rather than
    stalling the first chunk of the turn."""
    tr = _ensure_moonshine()
    st = tr.create_stream()  # constructs the global Silero on first use, so reset after it
    if env_bool("ZOE_MOONSHINE_VAD_RESET", default=True) and _moonshine_infer_lock.acquire(timeout=0.25):
        try:
            reset_silero_state(transcriber_lib(tr), path="stream")
            st.start()  # same lock hold: no batch call can re-dirty the Silero between the reset and the start
        finally:
            _moonshine_infer_lock.release()
        return st
    st.start()
    return st


_STT_SRCS = ("panel", "pendant", "probe", "harness", "other")


def _hearing_note_kwargs(text: str, payload: Optional[dict], caller: Optional[dict]) -> dict:
    """ZOE_UNCLEAR_TURN_NOTE (unclear_turn.py): asked just before the brain is dispatched, i.e. after every fast tier, the STT snap
    and the device confirm guard passed on the words. ``{"hearing_note": True}`` for the first turn after a WAKE at the PANEL (no
    follow-up / conversation window, not a member's own session) whose few words may be misheard; ``{}`` (every other turn) leaves
    the brain call's arguments exactly as they were. The flag is read FIRST: with it off nothing else runs. Never raises."""
    try:
        if not unclear_turn.enabled() or not unclear_turn.ready():
            return {}           # (not warmed yet: the turn goes unnoted, and nothing below runs or is imported)
        window = (payload or {}).get("window")
        if window:
            # ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP (default OFF): a follow-up / conversation window turn - no wake word - gets the
            # follow-up variant of the note, unless Zoe's previous reply asked something (a short answer is expected then).
            if window not in ("followup", "conversation") or (payload or {}).get("prev_reply_question") \
                    or not unclear_turn.followup_enabled():
                return {}
            import device_confirm

            if unclear_turn.noted(text, wake=False, panel=device_confirm.at_the_panel(caller), followup=True):
                return {"hearing_note": "followup"}
            return {}
        import device_confirm   # already loaded: the device confirm guard above imported it on this same turn

        if unclear_turn.noted(text, wake=True, panel=device_confirm.at_the_panel(caller)):
            return {"hearing_note": True}
    except Exception as exc:  # noqa: BLE001 - the note is optional; the turn is not
        logger.debug("hearing note check failed (non-fatal): %s", exc)
    return {}


def _stt_src_tag(src: str = "other", trigger: str = "") -> str:
    """``src=<caller> [trigger=wake|followup]`` for the STT_EMPTY marker, built in the CALLER's task and handed down as an
    argument (the executor thread that logs the marker has none of the request's context variables). A turn the traffic class
    marks as an instrument is never counted as the panel's, whatever lane it came through. Fields only, never text."""
    src = src if src in _STT_SRCS else "other"
    try:
        cls = traffic_class.current()
    except Exception:  # noqa: BLE001
        cls = ""
    if src != "pendant" and cls == traffic_class.PROBE:
        src = "probe"
    elif src != "pendant" and cls in (traffic_class.HARNESS, traffic_class.CI):
        src = "harness"
    tag = f"src={src}"
    if src == "panel" and trigger in ("wake", "followup"):
        tag += f" trigger={trigger}"
    return tag


def _turn_stt_src(payload: Optional[dict], caller: Optional[dict]) -> dict:
    """``src`` / ``trigger`` kwargs for a voice-turn lane: the panel's daemon (device token) or another caller. The daemon sends
    ``window`` (followup | conversation) only for a no-wake-word window, so its absence is a wake-word turn."""
    if (caller or {}).get("source") != "device":
        return {"src": "other"}
    window = (payload or {}).get("window")
    return {"src": "panel", "trigger": "followup" if window in ("followup", "conversation") else "wake"}


async def _run_moonshine(wav_path: str, src_tag: str = "src=other") -> str:
    from moonshine_voice.utils import load_wav_file

    # The turn's holder for the transcript BEFORE the wake word is stripped (see _stt_raw_var): the executor thread writes into the dict
    # the calling task owns - a ContextVar set in the thread would not reach the task.
    _raw_holder = _stt_raw_var.get()

    def _work() -> str:
        tr = _ensure_moonshine()
        audio, sr = load_wav_file(wav_path)
        # Moonshine wants mono 16 kHz; load_wav_file doesn't resample. This is an
        # identity for the live 16 kHz path and only resamples off-rate capture.
        audio, sr = _prepare_audio_for_moonshine(audio, sr)
        if not isinstance(sr, int) or sr <= 0:
            # Corrupt/malformed WAV metadata (rate 0/None): _prepare_audio... hands
            # the rate back for us to surface — never feed it into the C transcribe
            # call. Treat the clip as unusable -> empty transcript (the caller's
            # empty_transcript handling re-prompts).
            logger.warning("Moonshine: unusable sample rate %r for %s — skipping clip", sr, wav_path)
            logger.info("STT_EMPTY %s reason=bad_sample_rate", src_tag)
            return ""
        with _stt_stream.infer_guard(_moonshine_infer_lock):
            if env_bool("ZOE_MOONSHINE_VAD_RESET", default=True):
                # Moonshine's batch VAD is ONE process-global Silero whose recurrent state is never cleared, so a
                # clip's segmentation (hence transcript, or an empty one) depended on the audio heard before it.
                # Zero it so every clip is segmented exactly as in a fresh process. See moonshine_vad_state.py.
                reset_silero_state(transcriber_lib(tr), path="batch")
            out = tr.transcribe_without_streaming(audio, sr)
        # Moonshine segments speech into lines and emits the wake phrase ("Hey Zoe.")
        # as its own leading line. Strip the wake word from those lines so the
        # leading "Hey Zoe" can't corrupt the command transcript (wake-word bleed).
        lines = [getattr(ln, "text", "") or "" for ln in getattr(out, "lines", [])]
        if _raw_holder is not None:
            _raw_holder["raw"] = " ".join(ln.strip() for ln in lines if ln.strip()) or str(getattr(out, "text", "") or "")
        if lines:
            text = _strip_wake_word(lines)
            if text:
                return text
        # Fallback: some builds expose a flat .text; strip the wake prefix from it.
        flat = getattr(out, "text", None)
        if isinstance(flat, str) and flat.strip():
            return _strip_wake_word([flat])
        logger.info("STT_EMPTY %s %s", src_tag, _moonshine_empty_reason(lines, audio, sr))
        return ""

    return await asyncio.get_running_loop().run_in_executor(None, _work)


async def warm_moonshine() -> bool:
    """Pre-load the Moonshine STT model+tokenizer so the first panel turn isn't
    cold (saves the ~1-2s ONNX session load on the first utterance). Moonshine is
    the only live STT engine, so this ALWAYS warms regardless of ZOE_STT_BACKEND —
    a stale whisper-era value must not skip the warmup the live path depends on."""
    started = time.monotonic()
    try:
        await asyncio.get_running_loop().run_in_executor(None, _ensure_moonshine)
        logger.info("Moonshine STT warmup completed in %.2fs", time.monotonic() - started)
        return True
    except Exception as exc:
        logger.warning("Moonshine STT warmup failed (non-fatal): %s", exc)
        return False


async def _maybe_capture_stt(wav_path: str, primary: str) -> None:
    """When ZOE_VOICE_SAVE_AUDIO is set, save the real utterance to the operator's
    permanent regression corpus (~/.zoe-voice-samples) and log the Moonshine
    transcript. This is corpus capture only — there is NO whisper A/B; whisper
    must never run on a live turn (Moonshine is the only STT engine)."""
    if not env_bool("ZOE_VOICE_SAVE_AUDIO", default=False):
        return
    try:
        import shutil
        import time as _t

        d = os.environ.get("ZOE_VOICE_SAMPLE_DIR") or "/home/zoe/.zoe-voice-samples"
        os.makedirs(d, exist_ok=True)
        # YYYYmmdd-HHMMSS_mmm.wav: the date is in the name (2026-11-06) - an HHMMSS-only name repeats every day, so
        # a clip could only be dated by its mtime. Readers accept both forms (scripts/lib/panel_voice_log.clip_time).
        _now = _t.time()
        dst = os.path.join(d, f"{_t.strftime('%Y%m%d-%H%M%S', _t.localtime(_now))}_{int(_now*1000)%1000:03d}.wav")
        # Copy synchronously (fast) before the caller unlinks the original.
        shutil.copyfile(wav_path, dst)
        import voice_clips as _vc
        _vc.note_saved(dst)         # the server's speaker verdict is written beside it once the turn is judged (ZOE_VOICE_CLIP_VERDICT)
    except Exception as exc:
        logger.warning("STT capture failed: %s", exc)
        return

    logger.info("STT_CAPTURE file=%s moonshine %s", dst, _utt_tag(primary or ""))


async def _transcribe_audio(wav_path: str, capture: bool = True, pre_text: str | None = None, *, src: str = "other",
                            trigger: str = "") -> str:
    """``src`` (panel | pendant | probe | harness | other) and ``trigger`` (wake | followup, panel turns) only label the
    STT_EMPTY marker; they never change what is transcribed or returned."""
    _stt_raw_var.set({})  # a fresh holder per transcription: never a previous turn's raw text
    import voice_clips as _vc
    _vc.begin()           # ... and never a previous turn's saved clip
    # ``pre_text``: a transcript the under-speech STT stream already finished for THIS clip (voice_stt_stream; the caller
    # verified the sample counts match). Capture below still runs, so the corpus keeps growing exactly as before.
    if pre_text:
        _stt_backend_var.set("moonshine-stream:" + env_str("ZOE_MOONSHINE_ARCH", "v2"))
        text = pre_text
        # The stream result arrives wake-stripped; carry the unstripped transcript so "Zoe, ..." still counts as naming Zoe.
        _stt_raw_var.get()["raw"] = _stt_stream_raw_var.get() or pre_text
    else:
        text = await _transcribe_audio_impl(wav_path, src_tag=_stt_src_tag(src, trigger))
    # capture=False for instrument callers (replay- panel ids): the replay gate
    # POSTs EXISTING corpus WAVs through here, and recapturing them fed the
    # corpus duplicates of its own newest samples — 62 byte-identical copies in
    # one day of gate runs (quarantine-replay-dups-20260727), a feedback loop
    # where the nightly "newest 20" becomes replays of replays. Caught by Codex
    # on #1572. Real user turns keep capturing unconditionally.
    if capture:
        await _maybe_capture_stt(wav_path, text)
    return text


# Records which backend produced the transcript for the current turn, so the STT
# audit log reflects reality instead of a hardcoded "base.en". A ContextVar (not a
# module global) keeps this per-asyncio-task, so overlapping voice turns / an A/B
# capture running beside a live turn can't clobber each other's value.
_stt_backend_var: contextvars.ContextVar[str] = contextvars.ContextVar("stt_backend", default="")
# The transcript as Moonshine heard it BEFORE the leading wake word was stripped (``{"raw": str}``, per task, filled by _run_moonshine). A
# window turn that opens "Zoe, what time is it" reaches the gates as "what time is it"; this keeps the fact that Zoe was named.
_stt_raw_var: contextvars.ContextVar = contextvars.ContextVar("stt_raw", default=None)
# The under-speech stream's transcript before the wake word was stripped, set by _take_stt_stream_text (an awaited coroutine,
# so the set reaches its caller) and read by _transcribe_audio when it is handed that stream's text as ``pre_text``.
_stt_stream_raw_var: contextvars.ContextVar = contextvars.ContextVar("stt_stream_raw", default="")


async def _transcribe_audio_impl(wav_path: str, src_tag: str = "src=other") -> str:
    """Transcribe with Moonshine v2 — the ONLY live STT engine.

    Moonshine is the rock: there is no whisper fallback in the live path (it
    cold-loaded onto a memory-starved GPU and corrupted accuracy). A genuinely
    empty transcription returns "" (silence — callers re-prompt / no-op). A
    Moonshine BACKEND failure (missing model, OOM, runtime dep) RAISES, so callers
    can tell a real failure apart from silence instead of masking it as success.
    """
    try:
        text = await _run_moonshine(wav_path, src_tag=src_tag)
    except Exception as exc:
        logger.warning("Moonshine STT failed (backend error, surfacing): %s", exc)
        raise
    if text:
        _stt_backend_var.set("moonshine:" + env_str("ZOE_MOONSHINE_ARCH", "v2"))
        return text
    logger.info("Moonshine STT returned empty transcript")
    return ""


def _suppress_ui_broadcast(panel_id: Optional[str]) -> bool:
    """True for callers whose STT must NOT touch the panels.

    The replay harness (tests/replay_samples.py --stt remote) transcribes real
    corpus audio through this endpoint at 04:30 nightly. The UI push consumer
    (websocket-sync.js) applies NO panel_id filter to voice events — every kiosk
    flips its orb to "thinking" and resets its auto-home timer on each one — so a
    20-sample gate run would poke the house panels 20 times in the night. Callers
    that are instruments, not users, identify themselves with the replay- prefix.
    """
    return (panel_id or "").startswith("replay-")


@router.post("/transcribe")
async def voice_transcribe(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """
    Transcribe base64 WAV/PCM audio using Moonshine v2 on the Jetson (Pi voice daemon).
    Request: { \"audio_base64\": \"...\", \"panel_id\": \"...\" }
    """
    try:
        from voice_activity import note_voice_activity as _note_voice_activity
        _note_voice_activity()
    except Exception:  # noqa: BLE001 - the deploy quiet signal must never break a turn
        pass
    b64 = str((payload or {}).get("audio_base64") or "").strip()
    panel_id = _lane_panel_id(payload, caller, "transcribe")
    if not b64:
        raise HTTPException(status_code=400, detail="audio_base64 is required")
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid base64 audio") from exc

    suffix = ".wav"
    if len(raw) >= 4 and raw[:4] == b"RIFF":
        suffix = ".wav"
    elif len(raw) >= 2 and raw[:2] == b"\xff\xfb":
        suffix = ".mp3"

    duration_s: float | None = None
    stt_s: float | None = None
    t_stt_start: float | None = None
    stt_epoch = _stt_erase_epoch()   # BEFORE the clip reaches STT
    try:
        text = ""
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(raw)
            wav_path = tmp.name
        duration_s = _wav_duration_seconds(wav_path) if suffix == ".wav" else None
        t_stt_start = time.monotonic()
        # Instrument treatment (no broadcasts, no corpus capture) requires BOTH the
        # replay- prefix AND device-token auth. panel_id is caller-chosen payload,
        # so on its own it would let any session-authenticated client opt out of
        # corpus capture by picking a name (Greptile, #1572). The harness
        # authenticates with the device token, so it satisfies both.
        is_instrument = _suppress_ui_broadcast(panel_id) and caller.get("source") == "device"
        try:
            text = await _transcribe_audio(wav_path, capture=not is_instrument,
                                           src="harness" if is_instrument else
                                           ("panel" if caller.get("source") == "device" else "other"))
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        stripped = text.strip()
        stt_s = time.monotonic() - t_stt_start
        _log_voice_stt_sample(
            epoch=stt_epoch,
            caller=caller,
            route="transcribe",
            panel_id=panel_id,
            audio_bytes=len(raw),
            suffix=suffix,
            transcript=stripped,
            duration_seconds=duration_s,
            stt_seconds=stt_s,
        )
        logger.info(
            "voice/transcribe panel=%s audio=%.2fs STT=%.2fs chars=%d",
            panel_id, duration_s or 0.0, stt_s, len(stripped),
        )
        # Broadcast the transcribed user text so the UI shows what was heard.
        if stripped and not is_instrument:
            try:
                from push import broadcaster
                await broadcaster.broadcast(_panel_channel(panel_id), "voice:transcript", {
                    "panel_id": panel_id,
                    "text": stripped,
                })
            except Exception:
                pass
        # Broadcast thinking state — STT done, LLM processing next.
        if not is_instrument:
            try:
                from push import broadcaster
                await broadcaster.broadcast(_panel_channel(panel_id), "voice:thinking", {"panel_id": panel_id})
            except Exception:
                pass
        return {"ok": True, "panel_id": panel_id, "text": stripped}
    except asyncio.TimeoutError as exc:
        if t_stt_start is not None:
            stt_s = time.monotonic() - t_stt_start
        _log_voice_stt_sample(
            epoch=stt_epoch,
            caller=caller,
            route="transcribe",
            panel_id=panel_id,
            audio_bytes=len(raw),
            suffix=suffix,
            duration_seconds=duration_s,
            stt_seconds=stt_s,
            error=str(exc) or "Transcription timed out",
        )
        logger.warning("voice/transcribe timeout panel=%s", panel_id)
        raise HTTPException(status_code=504, detail="Transcription timed out") from None
    except RuntimeError as exc:
        if t_stt_start is not None:
            stt_s = time.monotonic() - t_stt_start
        _log_voice_stt_sample(
            epoch=stt_epoch,
            caller=caller,
            route="transcribe",
            panel_id=panel_id,
            audio_bytes=len(raw),
            suffix=suffix,
            duration_seconds=duration_s,
            stt_seconds=stt_s,
            error=str(exc),
        )
        logger.warning("voice/transcribe unavailable: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        if t_stt_start is not None:
            stt_s = time.monotonic() - t_stt_start
        _log_voice_stt_sample(
            epoch=stt_epoch,
            caller=caller,
            route="transcribe",
            panel_id=panel_id,
            audio_bytes=len(raw),
            suffix=suffix,
            duration_seconds=duration_s,
            stt_seconds=stt_s,
            error=str(exc),
        )
        logger.error("voice/transcribe error: %s", exc)
        raise HTTPException(status_code=500, detail="Transcription failed") from exc


async def _handle_introduce_intent(
    name: str, user_id: str, panel_id: str, session_id: str, turn_key: str, db
) -> str:
    """Create or find a person record, navigate the touch panel to their card, return person_id.

    Nobody identified: no contact is filed (a guest's introduction is not anyone's people record) and there is no card to
    open - "" is returned; the spoken greeting is the caller's and is unchanged."""
    person_id: str = ""
    if _is_unidentified(user_id):
        logger.info("GUEST_MEMORY_DISCARD lane=voice writer=people_introduce")
        return person_id
    import people_service

    stamps_at = people_service.stamps_now()      # the Zoe OS contacts door: stamped before anything is awaited
    try:
        # Try to find existing person
        cursor = await db.execute(
            "SELECT id FROM people WHERE user_id=? AND deleted=0 AND lower(name) LIKE lower(?) LIMIT 1",
            (user_id, f"%{name}%"),
        )
        row = await cursor.fetchone()
        if row:
            person_id = row[0]
        else:
            # Create a new contact
            import uuid as _uuid
            person_id = str(_uuid.uuid4())
            await people_service.write_contact(db, "introduced", (person_id, user_id, name, "contact", "circle", "personal", "family"),
                                               actor=user_id, person_id=person_id, owner=user_id, visibility="family",
                                               stamps_at=stamps_at)
            await db.commit()
    except people_service.ContactRefused as exc:      # the Zoe OS kernel said no: no contact is filed and there is no card to open
        logger.info("_handle_introduce_intent: contact not filed (kernel: %s)", exc.reason)
        return ""
    except Exception as exc:
        logger.warning("_handle_introduce_intent: DB error: %s", exc)
        import uuid as _uuid2
        person_id = str(_uuid2.uuid4())

    # Navigate touch panel to their people card
    try:
        from push import broadcaster as _bc_intro
        await _bc_intro.broadcast(_panel_channel(panel_id), "ui_action", {
            "action": {
                "action": "panel_navigate",
                # Estate is the sole kiosk: land on home.html; the estate opens the
                # person surface (DOMAIN_SCREEN falls through to FULL['person']).
                "url": f"/touch/home.html?domain=person&person={person_id}&intro=1",
            },
            "panel_id": panel_id,
            "turn_key": turn_key,
        })
    except Exception:
        pass

    return person_id


class _ArrivalRow:
    """The user row of ONE spoken turn. ``voice_command`` writes it the moment the turn ARRIVES; ``saved`` is True only once an
    insert is CONFIRMED (``_save_chat_message`` returns False on a swallowed failure); ``settled`` is set when that attempt is over
    either way, so the reply's later save can wait for the outcome and write the row itself when the first attempt failed.

    ONE ROW BY CONSTRUCTION: the row's id (``mid``) is minted HERE, once per turn, and every writer of the turn's user row goes
    through ``write`` under that id (``chat_messages.id`` is the primary key and the insert is ``ON CONFLICT DO NOTHING``), so an
    arrival insert that commits after the reply's recovery save gave up on it is a no-op instead of a second row. The row's
    content (session, words, user, speaker verdict) is fixed here too, so it is the same whichever insert wins. The turn is
    COUNTED (``count_turn``: provenance numbering + the "forget that" turn note) by whichever writer reaches the save first.

    The turn KEEPS this identity when its words are rewritten mid-turn (an STT snap acted on, or a confirmed "Did you mean ...?"):
    ``also_said`` records the rewritten words, so the reply's save still names this row instead of minting a second one."""

    __slots__ = ("session_id", "text", "saved", "settled", "mid", "user_id", "speaker_verified", "counted", "aliases")

    def __init__(self, session_id: str, text: str, user_id: Optional[str] = None,
                 speaker_verified: Optional[bool] = None) -> None:
        self.session_id, self.text, self.saved = session_id, text, False
        self.settled = asyncio.Event()
        self.mid = uuid.uuid4().hex                   # the turn's ONE user-row id (in-memory mint, no I/O)
        self.user_id, self.speaker_verified = user_id, speaker_verified
        self.counted = False
        self.aliases: set = set()                     # the words this turn was rewritten to (``also_said``)

    def also_said(self, text: str) -> None:
        """The turn's words were rewritten to ``text`` (the row keeps the words as said; the identity and the count stay)."""
        if text and text != self.text:
            self.aliases.add(text)

    def names(self, text: str) -> bool:
        """True when ``text`` is this turn's words, as said or as rewritten mid-turn."""
        return text == self.text or text in self.aliases

    async def write(self, save, user_id: Optional[str] = None) -> bool:
        """Insert the turn's user row under its minted id through ``save`` (``routers.chat._save_chat_message``). True when the row
        is committed (by this insert or, on a conflict, by the other writer's). The FIRST call counts the turn; every later one
        passes ``count_turn=False``. ``user_id`` is only a fallback for a row made without one."""
        count, self.counted = not self.counted, True   # claimed before the await: the save counts synchronously at its start
        ok = bool(await save(
            self.session_id, "user", self.text, user_id=self.user_id or user_id, count_turn=count, message_id=self.mid,
            **({"speaker_verified": False} if self.speaker_verified is False else {})))
        if ok:
            self.saved = True      # never cleared: a later writer's failed attempt does not un-commit the row
        return ok


#: the arrival row of the turn running in this task. ``_schedule_voice_chat_save`` reads it so the exchange's user row is written
#: ONCE (live 2026-10-12: every fast-tier turn carried two identical user rows, which polluted exact-words recall, the digest
#: and the history) - and writes it itself when the arrival insert did not land. A ContextVar because the exits that save are
#: plain calls inside the same task; ``voice_command`` resets it at the start of every turn.
# When this turn's user message was saved, for the memory digest's ``turn_at`` (``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on); ``None`` =
# the flag is off for this turn. Set ONCE per turn, at arrival, by ``_mark_voice_turn_at`` (the turn's only read of the flag);
# background tasks inherit it. Unset (a memory pass run outside ``voice_command``) = the memory pass reads the flag itself.
_TURN_AT_UNSET = object()
_VOICE_TURN_AT: "contextvars.ContextVar" = contextvars.ContextVar("zoe_voice_turn_at", default=_TURN_AT_UNSET)


def _mark_voice_turn_at() -> None:
    """The turn's one read of the flag: on, note when the user's message was saved; off, nothing else (no clock read, no field)."""
    _VOICE_TURN_AT.set(time.time() if env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False) else None)


_USER_TURN_SAVED: "contextvars.ContextVar[Optional[_ArrivalRow]]" = contextvars.ContextVar(
    "voice_user_turn_saved", default=None)
def _turn_words_rewritten(text: str) -> None:
    """This turn's words were rewritten (STT snap): the arrival row keeps naming the turn (``_ArrivalRow.also_said``)."""
    arrival = _USER_TURN_SAVED.get()
    if arrival is not None:
        arrival.also_said(text)


#: how long the reply's save waits for the arrival insert to settle before it writes the user row itself (never lose a row).
_ARRIVAL_SETTLE_TIMEOUT_S = 10.0


@_conv.accessor
async def _session_last_reply(session_id) -> Optional[str]:
    """Zoe's newest saved reply in THIS voice session, or None when there is none / it cannot be read (fail closed).
    ``session_id``: a verified ``conversation_handle``."""
    if not session_id:
        return None
    try:
        session_id = _conv.require(session_id)
        from db_pool import get_db_ctx

        async with get_db_ctx() as db:
            cur = await db.execute(
                "SELECT content FROM chat_messages WHERE session_id = ? AND role = 'assistant' "
                "ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            )
            row = await cur.fetchone()
        return (str(row[0]) or None) if row is not None else None
    except Exception:  # noqa: BLE001
        return None


async def _schedule_voice_chat_save(
    session_id: str, user_text: str, reply: str, user_id: str,
    speaker_verified: Optional[bool] = None, forget_claimed: bool = False,
) -> None:
    """Fire-and-forget: persist the reply of a voice exchange (and its user turn, unless ``voice_command`` already did) to chat_messages.

    Called from every exit path in voice_command so the full transcript ends up
    in the DB regardless of which fast-path handled the turn. The nightly digest
    and _load_voice_history both read from chat_messages, so this is the single
    fix that unblocks multi-turn context, transcript search, and nightly extraction.

    ``voice_command`` persists the user turn the moment it arrives (so every downstream path sees the transcript); that turn is
    NOT written a second time here (``_USER_TURN_SAVED``).
    """
    if not session_id or user_id in _GUEST_SENTINEL_USERS:
        return
    arrival = _USER_TURN_SAVED.get()
    # An EMPTY user_text is intentional (the streaming finalizer: the user turn was saved pre-stream), so it names the turn by
    # session alone; a non-empty one must also be the arrival's words, as said or as an STT snap rewrote them (``names``).
    if arrival is None or arrival.session_id != session_id or (user_text and not arrival.names(user_text)):
        arrival = None
    user_text = user_text or (arrival.text if arrival is not None else "")   # the row to recover when the arrival insert failed
    # ZOE_VOICE_SESSION_BRIDGE (default OFF): hold a CONFIRMED speaker's exchange in memory for the bridge a session rollover
    # carries (voice_session_bridge.py: verified-only, off-record / forget cues dropped). Never raises.
    try:
        import voice_session_bridge

        voice_session_bridge.note_exchange(session_id, user_id, user_text, reply, speaker_verified, forget_claimed=forget_claimed)
    except Exception:  # noqa: BLE001 - the save below must run whatever the bridge does
        pass
    try:
        # lazy — avoids circular import (routers.chat lazily imports us back)
        from routers.chat import _ensure_user_and_chat_session, _save_chat_message as _svc

        async def _persist() -> None:
            # Voice sessions are minted server-side and never go through
            # POST /sessions/, so the chat_sessions parent row must be created
            # here or every insert dies on the session FK (the silent zero-
            # voice-rows outage behind W0).
            conv = await _ensure_user_and_chat_session(session_id, user_id)
            sid = conv if isinstance(conv, _conv.ConversationHandle) else session_id   # the verified one (a test double: the id)
            row = arrival
            if row is not None:
                # the arrival insert is the user row's first attempt: wait for its OUTCOME (bounded), and only a confirmed
                # insert makes this one redundant - a swallowed failure must not leave the turn with no user row at all. The
                # recovery reuses the turn's minted id, so an arrival insert that lands after this gave up adds no second row.
                try:
                    await asyncio.wait_for(row.settled.wait(), _ARRIVAL_SETTLE_TIMEOUT_S)
                except asyncio.TimeoutError:
                    pass
            elif user_text:
                # no arrival row for these words: this save is the user row's only writer (it mints the id, and counts the turn)
                row = _ArrivalRow(sid, user_text, user_id, speaker_verified)
            if row is not None and not row.saved:
                await row.write(_svc, user_id)
            if reply:
                await _svc(sid, "assistant", reply, user_id=user_id)

        _spawn_bg(_persist())
    except Exception as exc:
        logger.warning(
            "voice chat save scheduling failed for user %s (session %s): %s",
            user_id, session_id, exc,
        )


# The member's erase generation is read when the turn queues this (``_spawn_bg(_run_voice_memory_passes(...))``): every memory write
# of the passes is dropped if the member is erased after that (``user_erase_gate.scheduled``; mirrors chat's post-turn hook).
@_erase_gate.scheduled_at_call("user_id")
async def _run_voice_memory_passes(
    user_text: str, reply: str, user_id: str, session_id: str,
    speaker_verified: Optional[bool] = None, interrupted: bool = False, forget_claimed: bool = False,
) -> None:
    """Run both memory extraction passes for a completed voice exchange.

    Standalone (non-nested) version so it can be called from any early-return
    path — not just the main LLM path at the bottom of voice_command.

    ``speaker_verified`` is the speaker gate's verdict for the turn (``_speaker_verdict``):
    ``False`` makes a self-fact the turn states ``user_unverified`` instead of the owner's
    own statement (memory_authority); ``None`` = no verdict = unchanged. Third-person
    person-facts (the two person extractors) are not self-assertions and are unaffected.

    ``interrupted`` = the streamed reply ended early (barge-in / disconnect): only the struggle detector reads it.
    ``forget_claimed`` = the forget route owned the turn (``DispatchResult.forget_claimed``): its forget is finished, so nothing below
    reads the words and nothing is captured, not even for a named guest (mirrors chat's hook).
    """
    try:  # a person's turn just completed on this lane (fast paths never enter the brain slot): the post-turn passes below are fresh
        import brain_slot_guard
        brain_slot_guard.note_turn_completed()
    except Exception:  # noqa: BLE001
        pass
    if forget_claimed:
        return
    try:  # the struggle detector (post-turn, already off the reply path; a bounded put_nowait that never raises)
        import struggle_detector

        struggle_detector.observe("voice", user_text, reply, user_id, session_id, interrupted=interrupted,
                                  speaker_verified=speaker_verified)
    except Exception:  # noqa: BLE001
        pass
    # Nobody identified (an unrecognised voice is a guest): no durable memory from this turn - no fact, digest, person,
    # suggestion or tombstone pass, for anyone. DISCARD, not hold: the words cannot be attributed to a member later without
    # proof. The turn's in-session context (the voice conversation history) is not touched here.
    if _is_unidentified(user_id):
        logger.info("GUEST_MEMORY_DISCARD lane=voice passes=all")
        # A NAMED guest's exchange is kept in THEIR own space only (named_guest_memory; ZOE_NAMED_GUEST_MEMORY), never a member's.
        try:
            import named_guest_memory as _ngm
            import named_guests as _ng_mem

            await _ngm.remember(_ng_mem.current(), session_id, user_text, reply)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        # Mirror of the chat lane: a reply the hold-the-fact tier wrote means the owner's contradicting
        # claim was not accepted this turn, so it is not mined (routers/chat.py::_persist_memory_candidates_impl).
        try:
            from hold_the_fact import is_own_reply as _htf_own_reply
            if _htf_own_reply(reply):
                return
        except Exception:
            pass
        # A turn the caregiver-curation lane answered (memories_voice._curate: the write OR its refusal) is an instruction, not the
        # curator's own words: no extractor / digest / person / suggestion pass may mine it into the curator's store.
        try:
            import memories_voice as _mv

            if _mv.curation_handled(user_id, user_text):
                logger.info("CURATION_TURN user=%s skipped=memory_passes lane=voice", user_id)
                return
        except Exception:  # noqa: BLE001
            pass
        # BM5: an off-the-record spoken turn reaches no extractor, digest, person extractor or suggestion detector.
        try:
            import memory_provenance as _mp

            if _mp.is_off_record(user_id, user_text):
                logger.info("OFF_RECORD user=%s skipped=memory_passes lane=voice", user_id)
                return
        except Exception:  # noqa: BLE001
            pass
        # Mirror of the chat-lane guard: a forget instruction is never mined back into the thing it forgot.
        try:
            import forget_route

            if forget_route.decide(user_text) is not None:
                return
        except Exception:  # noqa: BLE001
            pass
        # Mirror of the chat-lane guard: an EXPLICIT "remember/note that …"
        # spoken turn clears any forget tombstone it names, whichever lane
        # answers (see routers/chat.py::_persist_memory_candidates).
        try:
            from memory_tombstones import clear_matching as _tomb_clear, is_explicit_teach
            if is_explicit_teach(user_text):
                _tomb_clear(user_id, user_text)
        except Exception:
            pass
        from memory_extractor import extract_and_ingest as _mi
        from memory_digest import run_turn_digest as _td
        from person_extractor import process_text as _person_extract
        from person_extractor_llm import process_text_llm as _person_extract_llm
        from latent_intent_detector import detect_and_store as _detect_suggestions
        # Only a verdict is passed on: no verdict = the exact call the lane always made.
        _verdict_kw = {} if speaker_verified is None else {"speaker_verified": speaker_verified}
        # ZOE_MEMORY_IMPLICIT_SUPERSEDE on: stamp the digest with when this turn was said, so the nightly re-read never sees this
        # turn's own rows as a later statement. Off: one flag read.
        # The turn's own answer (set at arrival, when the user message was saved, and inherited by this background task): no second
        # flag read. Outside ``voice_command`` there is no answer, so the pass reads the flag once itself and stamps "now".
        _marked = _VOICE_TURN_AT.get()
        if _marked is _TURN_AT_UNSET:
            _marked = time.time() if env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False) else None
        # the turn's one answer goes down into the digest, which then reads the flag NOT at all (``implicit_on``)
        _turn_kw = {"implicit_on": _marked is not None, **({"turn_at": _marked} if _marked is not None else {})}
        import voice_session as _vs_strict

        if speaker_verified is False and _vs_strict.pin_window_strict():
            # ZOE_PIN_WINDOW_STRICT: a refused voice files nothing about other people (the person passes take no verdict)
            async def _no_person_pass(*_a, **_k):
                return None

            _person_extract = _person_extract_llm = _no_person_pass
        _mx_results = await asyncio.gather(
            _mi(user_text, reply, user_id=user_id, session_id=session_id,
                source="voice_regex", auto_approve=True, **_verdict_kw),
            _td(user_id, user_text, reply, session_id=session_id,
                source="voice_turn_digest", **_verdict_kw, **_turn_kw),
            # USER TEXT ONLY — never mine the assistant reply for facts
            # (poisoned-store bug 2026-07-07: Zoe's own sentences were stored
            # as approved user memories; see the matching comment in
            # routers/chat.py and tests/test_memory_extractor_purity.py).
            _person_extract(
                user_text,
                user_id=user_id,
                source="voice",
                session_id=session_id,
            ),
            _person_extract_llm(
                user_text,
                user_id=user_id,
                source="voice",
                session_id=session_id,
            ),
            return_exceptions=True,
        )
        # QA review F13 / #1261: name-and-shame each failed pass at WARNING and
        # count it, so silent fact loss behind the instant "Got it" reply is
        # visible in ops (mirrors routers/chat.py::_persist_memory_candidates).
        for _mx_name, _mx_res in zip(
            ("extract_and_ingest", "run_turn_digest",
             "person_extract", "person_extract_llm"),
            _mx_results,
        ):
            if isinstance(_mx_res, BaseException):
                logger.warning(
                    "voice memory pass %s FAILED for user=%s (fact loss possible): %s",
                    _mx_name, user_id, _mx_res,
                )
                try:
                    from memory_metrics import memory_async_extract_fail_count
                    memory_async_extract_fail_count.labels(
                        lane="voice", pass_name=_mx_name).inc()
                except Exception:
                    pass
        _spawn_bg(_detect_suggestions(
            user_text,
            user_id=user_id,
            session_id=session_id,
        ))
    except Exception as exc:
        logger.warning("voice memory passes failed (non-fatal): %s", exc)




def _flag_is_on(name: str) -> bool:
    """One typed flag read; an unreadable flag is off (the path stays exactly main's)."""
    try:
        from typed_env import flag as _flag_x

        return bool(_flag_x(name))
    except Exception:  # noqa: BLE001
        return False


def _advance_play_end(play_end: Optional[float], now: float, seconds: float) -> float:
    """ZOE_VOICE_SAVE_HEARD: the panel's estimated playback end after one more chunk of ``seconds`` leaves at ``now``. A chunk
    sent after the queued audio ran out (a gap: a cached acknowledgement, then the answer seconds later) starts playing when it
    arrives, not when the previous chunk ended - so the gap is never counted as audio already played."""
    return max(play_end if play_end is not None else now, now) + max(0.0, seconds)


def _heard_save_wait_s(payload: Optional[dict], play_end: Optional[float], *, abnormal: bool) -> Optional[float]:
    """ZOE_VOICE_SAVE_HEARD: how long the reply's save should wait for the panel's played report, or None to save at once as
    before (flag off, no utt_id from the panel, nothing was sent). The wait is the audio the panel has not played yet (the
    estimated playback end, gaps included - ``_advance_play_end`` - minus now, +0.3 s) - a reply that plays to its end with no barge sends no report,
    and its row lands as the playback ends, before the person can have spoken again. That wait has NO fixed cap: saving at a cap
    while audio is still queued would store words not yet heard, and a later barge could no longer shorten them (the waiter
    re-arms in slices, ``_HEARD_WAIT_SLICE_S``). A barged turn waits at most ZOE_VOICE_SAVE_HEARD_WAIT_S (the panel posts its
    report the moment it stops). Never raises."""
    try:
        from typed_env import flag as _flag_sh

        if not _flag_sh("ZOE_VOICE_SAVE_HEARD") or play_end is None:
            return None
        import voice_turn_mailbox as _mailbox

        if not _mailbox.valid_utt((payload or {}).get("utt_id")):
            return None
        remaining = max(0.0, play_end - time.monotonic())
        cap = float(_flag_sh("ZOE_VOICE_SAVE_HEARD_WAIT_S"))
        return remaining + 0.3 if not abnormal else min(max(remaining + 0.3, 0.5), cap)
    except Exception:  # noqa: BLE001
        return None


def heard_parts(parts: list[str], chunk_part: dict[int, int], played: Optional[frozenset]) -> list[str]:
    """The spoken parts the panel PLAYED: those whose audio chunk is in ``played`` (in reply order). ``played`` None (no report)
    = every part, exactly as before. A part that never got audio (still synthesizing at the barge) was never heard."""
    if played is None:
        return [p for p in parts if p and p.strip()]
    keep = sorted({chunk_part[c] for c in played if c in chunk_part})
    return [parts[i] for i in keep if 0 <= i < len(parts) and parts[i].strip()]


#: ZOE_VOICE_SAVE_HEARD: one wait on the played-report mailbox is at most this long (well inside its slot TTL); a longer playback
#: re-arms the wait until the estimated playback end.
_HEARD_WAIT_SLICE_S = 30.0


async def _save_heard_reply(*, panel_id: str, utt_id: str, wait_s: float, parts: list[str], chunk_part: dict[int, int],
                            text: str, session_id: str, user_id: str, speaker_verified: Optional[bool],
                            interrupted: bool, erase_gen: Optional[int] = None) -> None:
    """Wait (bounded) for the panel's played report, then save only what was heard (ZOE_VOICE_SAVE_HEARD).

    ``erase_gen`` is the member's erase generation when the turn queued this (the caller snapshots it). A member erased during the
    wait moves the generation (or is mid-erase): the deferred write then belongs to the world before the erase and is DROPPED, for
    both the chat save and the memory passes (which would otherwise snapshot the generation AFTER the erase and write anew)."""
    import voice_turn_mailbox as _mailbox

    if erase_gen is None:
        erase_gen = _erase_gate.generation(user_id)
    # Wait in slices so the mailbox slot is re-armed well inside its TTL (a slot older than that is aged out, and a report
    # posted after it would land in a fresh slot nobody waits on): a long queued reply keeps waiting for the WHOLE playback,
    # and a barge at any point - however late - still shortens what is saved. Nothing is saved until playback has ended or
    # the panel reported, so no unheard word is ever stored as heard.
    deadline = time.monotonic() + max(0.0, float(wait_s))
    played = None
    while True:
        left = deadline - time.monotonic()
        played = await _mailbox.played_reports.wait_for(panel_id, utt_id, max(0.0, min(left, _HEARD_WAIT_SLICE_S)))
        if played is not None or left <= _HEARD_WAIT_SLICE_S or not _mailbox.valid_utt(utt_id):
            break
    if _erase_gate.in_progress(user_id) or _erase_gate.generation(user_id) != erase_gen:
        logger.info("VOICE_HEARD panel=%s dropped=member_erased_during_wait", panel_id[:40])
        return
    kept = heard_parts(parts, chunk_part, played)
    reply = " ".join(p.strip() for p in kept).strip()
    logger.info("VOICE_HEARD panel=%s report=%s saved_parts=%d of %d", panel_id[:40], played is not None, len(kept),
                len([p for p in parts if p.strip()]))
    if not reply:
        return
    await _schedule_voice_chat_save(session_id, "", reply, user_id, speaker_verified=speaker_verified)
    _spawn_bg(_run_voice_memory_passes(text, reply, user_id, session_id, speaker_verified=speaker_verified,
                                       interrupted=interrupted or played is not None))
#: a part ended in one of these = the turn now needs the PERSON (an identity / PIN challenge is open, or could not be opened): the rest
#: of the utterance does not run. (role_blocked is a plain refusal: the other part still runs.)
_SPLIT_STOP_STATUSES = frozenset({"awaiting_pin", "auth_unavailable"})
_SPLIT_STOP_NOTES = {
    "awaiting_pin": "I haven't done the rest yet, so ask me again once you're signed in.",
    "auth_unavailable": "I haven't done the rest yet, so ask me again once that's sorted.",
}


def _whole_utterance_is_private(text: str) -> bool:
    """Does a privacy cue cover the WHOLE utterance (off the record / "don't remember this", a forget instruction, a distress
    hand-off)? Those are judged on the whole turn: cutting it first would leave the cue on the first part only and let the rest be
    remembered. Fails closed: a detector that errors means "private" (the utterance is not split)."""
    try:
        import memory_provenance as _mp
        import turn_forget as _tf

        return bool(_mp.parse_off_record(text) is not None or _mp._distress(text) or _tf.is_forget_instruction(text)
                    or _tf.claimed(text))
    except Exception:  # noqa: BLE001
        return True


async def _two_requests_turn(payload: dict, caller: dict, stream, db, *, forget_epoch=None) -> Optional[dict]:
    """"add milk to the shopping list and what's on tomorrow": a fast-path command with a SECOND request riding on it. Each part
    (``two_requests.split``) runs as its own turn through ``voice_command`` (the first on its fast path, the rest wherever they
    belong: another fast path or the brain), and the replies are said together, in order, as ONE reply. None = one request (the
    usual case: the caller runs the turn exactly as before). ``ZOE_TWO_REQUESTS`` (default OFF, issue #2819: until a retry cannot repeat the first action) turns it on.

    Each part is a whole turn: it records its own words and reply, shows its own card and has its own speaker check. The parts
    run text-only (their audio would be thrown away); the combined reply is synthesised once (non-stream) or sentence by
    sentence by /turn_stream. A part that ends on a question (a confirmation, "which one?") is said LAST, so a "yes" answers it;
    a part left waiting on a confirmation stops the rest (the next words answer it), and each part not run is named. A part
    that produced nothing is named too: never a silent half.
    """
    try:
        from typed_env import flag as _flag

        # Re-entry is decided by the ContextVar only (set by this function around each part), never by a request field.
        if not _flag("ZOE_TWO_REQUESTS") or _SPLIT_PART_N.get() is not None:
            return None
        import two_requests as _two

        whole = _normalize_voice_command_text(str((payload or {}).get("text", "")))
        if _whole_utterance_is_private(whole):
            return None      # a cue that covers the WHOLE utterance is judged on the whole turn (as before), never on a cut-off part
        parts = _two.split(whole)
    except Exception as exc:  # noqa: BLE001 - the split is a nicety; on any doubt the turn runs whole, as before
        logger.warning("voice/command two-requests split skipped: %s", exc)
        return None
    if len(parts) < 2:
        return None
    logger.info("voice/command two requests in one utterance: %d parts", len(parts))
    results: list[dict] = []
    skipped: list[str] = []
    stopped_note = ""
    token, epoch_token = _TEXT_ONLY_TURN.set(True), _SPLIT_FORGET_EPOCH.set(forget_epoch)
    try:
        for n, part in enumerate(parts):
            if results and results[-1].get("pending_confirmation"):
                # a part asked a question ("which list?"): the next words are its answer, so the rest waits - and is named
                skipped.append(f"After that, ask me \"{part.rstrip('.?! ')}\" again.")
                continue
            sub = {**(payload or {}), "text": part}
            part_token = _SPLIT_PART_N.set(n + 1)
            from reminder_turn_id import bind_part as _bind_part, reset_part as _reset_part
            _rt_part = _bind_part(n + 1)      # part 1 and part 2 of one utterance get different reminder request ids
            try:
                res = await voice_command(sub, caller=caller, stream=False, db=db)
                if hasattr(res, "body_iterator"):
                    res = await _drain_turn_reply(res)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one part failing never hides the other; it is said plainly below
                logger.warning("voice/command two-requests part %d failed: %s", n + 1, type(exc).__name__)
                res = {}
            finally:
                _SPLIT_PART_N.reset(part_token)
                _reset_part(_rt_part)
            res = res if isinstance(res, dict) else {}
            if not str(res.get("reply") or "").strip():
                # never a silent half: a part that produced nothing is named, so the person knows to ask again
                res = dict(res, reply=f"I didn't manage \"{part.rstrip('.?! ')}\" - could you ask me that again?")
            results.append(res)
            if str(res.get("status") or "") in _SPLIT_STOP_STATUSES:
                # the person must act (enter a PIN) before anything else can run: a second part would open a second challenge and
                # replace the first part's pending request. Stop; the first part's request stays pending; it is said plainly that
                # the rest was NOT done (never silently dropped).
                if n + 1 < len(parts):
                    stopped_note = _SPLIT_STOP_NOTES[str(res.get("status"))]
                break
    finally:
        _TEXT_ONLY_TURN.reset(token)
        _SPLIT_FORGET_EPOCH.reset(epoch_token)
    replies = [str(r.get("reply") or "").strip() for r in results]
    asks = [r for r in replies if r.endswith("?")]
    ordered = [r for r in replies if r and not r.endswith("?")] + skipped + asks
    reply = " ".join(r if r[-1] in ".!?" else r + "." for r in ordered if r)
    if stopped_note:
        reply = f"{reply} {stopped_note}".strip()
    merged = {k: v for r in results for k, v in r.items() if k not in ("reply", "audio_base64", "content_type")}
    out: dict = {**merged, "ok": True, "panel_id": (payload or {}).get("panel_id") or merged.get("panel_id"), "reply": reply,
                 "audio_base64": None, "content_type": "audio/wav",
                 "pending_confirmation": any(bool(r.get("pending_confirmation")) for r in results),
                 "intent": "two_requests:" + "+".join(str(r.get("intent") or "brain") for r in results)}
    if not stream and reply:
        try:
            audio = await synthesize({"text": reply}, caller=caller)
            out["audio_base64"] = base64.b64encode(audio.body).decode("ascii") or None
            out["content_type"] = audio.media_type
        except Exception as exc:  # noqa: BLE001 - a reply with no audio is still the reply (the panel shows it)
            logger.warning("voice/command two-requests TTS failed: %s", exc)
    return out


async def _drain_turn_reply(resp) -> dict:
    """A part answered with a streamed body (the brain's stream wire): its reply is the ``done`` frame's."""
    import json as _json

    reply = ""
    async for chunk in resp.body_iterator:
        for line in (chunk.decode("utf-8", "ignore") if isinstance(chunk, bytes) else str(chunk)).splitlines():
            if line.startswith("{"):
                try:
                    frame = _json.loads(line)
                except ValueError:
                    continue
                if isinstance(frame, dict) and frame.get("done"):
                    reply = str(frame.get("reply") or reply)
    return {"reply": reply}


@router.post("/command")
async def voice_command(
    payload: dict,
    caller: dict = Depends(_require_voice_auth),
    stream: bool = Query(False, description="When true, stream audio chunks as they are produced."),
    db=Depends(get_db),
):
    """
    Receive a transcribed voice command from the Pi daemon (after wake word + STT).

    The Pi daemon POSTs: { "text": "...", "panel_id": "...", "session_id": "..." }
    Zoe routes the text through the chat pipeline and returns a JSON response
    with the reply text and synthesised audio (base64) so the Pi can play it back.
    """
    try:
        from voice_activity import note_voice_activity as _note_voice_activity
        _note_voice_activity()
    except Exception:  # noqa: BLE001 - the deploy quiet signal must never break a turn
        pass
    # The turn's erase epoch: kept when /turn or /turn_stream already read it before STT (same task / a copied context), else read
    # here, where a text turn's words enter this process. Every erasable write of the turn checks against it. In memory only.
    _stt_erase_epoch()
    try:  # read FIRST, before any await: a revoke that completes during this turn must win over its speaker note
        import warm_speaker as _ws_mod
        _ws_forget_epoch = _ws_mod.forget_epoch()
        if _TEXT_ONLY_TURN.get():      # one part of a two-request utterance: the epoch the whole utterance read first
            _ws_forget_epoch = _SPLIT_FORGET_EPOCH.get()
    except Exception:  # noqa: BLE001 - the memo is a cache hint; no epoch = the old unconditional note
        _ws_forget_epoch = None
    # AFTER the two epoch reads (no await may come before them): the parts run in this task's context, so they keep the
    # utterance's erase epoch, and its forget epoch is handed to them
    try:    # which utterance this is, for a retry-stable reminder request id (reminder_turn_id: the daemon's one utt_id per utterance)
        from reminder_turn_id import bind_turn as _bind_rt
        _bind_rt("voice", (payload or {}).get("panel_id") or "", (payload or {}).get("utt_id") or "")
    except Exception:  # noqa: BLE001 - without an identity a reminder create is main's
        pass
    _two_out = await _two_requests_turn(payload, caller, stream, db, forget_epoch=_ws_forget_epoch)
    if _two_out is not None:      # two requests in one utterance: each ran as its own turn, one reply (two_requests.py)
        return _two_out
    text = str((payload or {}).get("text", "")).strip()
    # SERVER-DECIDED identity (2026-10-18): the panel is the token's own (``_lane_panel_id``); ``identified_user_id`` counts only
    # on the internal PIN replay (``panel_auth.submit_pin``, source ``pin_resume``). Over HTTP it is a raw payload field: ignored.
    panel_id = _lane_panel_id(payload, caller, "command")
    _panel_compose.abandon(panel_id)    # an early return below must not leave the previous turn's card current
    if _pec.enabled():      # the just-added card hears every turn on its panel: any turn that is not a follow-up ends listening
        _pic.note_turn(panel_id, window_turn=(payload or {}).get("window") in ("followup", "conversation"),
                       at=(payload or {}).get("_t_turn_start"),
                       utt=str((payload or {}).get("utt_id") or "") if isinstance((payload or {}).get("utt_id"), str) else "")
    # Only a member's OWN session is not the panel; every in-process caller keeps the panel lookups it always had.
    _panel_caller = (caller or {}).get("source") != "session"
    identified_user_id: Optional[str] = None
    if (caller or {}).get("source") == "pin_resume":
        identified_user_id = (payload or {}).get("identified_user_id") or None
    elif (payload or {}).get("identified_user_id"):
        logger.warning("voice/command: payload identified_user_id ignored (source=%s panel=%s) - not a server-verified identity",
                       (caller or {}).get("source"), panel_id[:40])
    # The speaker gate's verdict for THIS turn, carried to every memory write it causes
    # (None = the lane reports no verdict = today's behaviour; see _speaker_verdict).
    _speaker_verified: Optional[bool] = None
    # ZOE_VOICE_SESSION (flag-dark, voice_session.py): "an identified voice is a password". Off = every line it guards
    # below is skipped and this handler is today's, byte for byte.
    import voice_session as _voice_session

    _by_claim = False
    _voice_member: Optional[str] = None      # the member the speaker gate matched THIS turn (composed-card viewer check)
    _unproven_member: Optional[str] = None   # a claim the voice session's model gate refused: NOT recognised (see below)
    if not identified_user_id:
        # Panels that match speaker profiles locally send a claim + score; the
        # threshold decision stays server-side so a panel can never lower it,
        # and only device-token callers may claim at all. The claimed user must
        # STILL hold consent in the DB — a panel whose profile cache predates a
        # revocation must not keep identifying that user (fail closed).
        _claimed = await _accepted_voice_claim(payload, caller)
        if _claimed:
            identified_user_id = _claimed
            _voice_member = _claimed
            _by_claim = True
        _speaker_verified = _speaker_verdict(payload, caller, identified_by_claim=_by_claim)
        # THE SETTLE POINT for a claim, before anything records who spoke (the clip label, the named-guest and voice-learning
        # observations, the text-log tag, the restraint verdict, and everything after): with ZOE_VOICE_SESSION on, the voice
        # session's model gate is what makes a voice count as a password. A claim it refuses is NOT recognised for this turn -
        # the claimed member is dropped here as a claim, a verdict and an identity, so every later reader and writer sees a
        # voice Zoe cannot place. The only thing kept is whose OWN fresh sign-in may stand in (``_unproven_member``, read keyed
        # by them below): never the panel holder's. The gate reads only the payload, so it is decided here, once.
        if _by_claim and _voice_session.enabled() and not _voice_session.model_gate(payload)[0]:
            _unproven_member = identified_user_id
            identified_user_id, _voice_member, _by_claim, _speaker_verified = None, None, False, None
            logger.info("voice identity: panel=%s the voice session's model gate refused the claim - not recognised", panel_id[:40])
        if _speaker_verified is not None:
            logger.info("voice speaker verdict panel=%s verified=%s", panel_id[:40], _speaker_verified)
    # ZOE_NAMED_GUESTS (flag-dark, named_guests.py): a voice the server matched to a NAMED GUEST - a person in a member's own layer,
    # never an account. It changes nothing about scope (the turn stays a guest turn below); it only lets the brain greet them by
    # name and their own conversation space be read and kept. Bound for every turn (None resets it), never from the payload alone.
    import named_guests as _named_guests

    # A member claim the model gate refused is an unplaced voice, nothing more: no named guest may place it either (the guest
    # match would label the clip as that guest and override the member's own fresh sign-in), and nothing is learnt from it.
    _named_guests.bind_turn(None if _unproven_member else
                            await _named_guests.accept(payload, caller, member_identified=bool(identified_user_id)))
    # ZOE_GUEST_VOICE_LEARN (flag-dark, named_guest_learning.py): a scored voice no member and no named guest matched keeps its
    # EMBEDDING (never audio) under an unknown voice; once Zoe is sure it is one person she asks its name, and the answer makes it a
    # named guest. Off = no work at all.
    import named_guest_learning as _ng_learn

    _ng_learn.bind_ask(False)
    if (_ng_learn.mode() != "off" and _named_guests.current() is None and not identified_user_id and not _unproven_member
            and _SPLIT_PART_N.get() in (None, 1)      # one voice, one observation per utterance
            and _speaker_verified is False):
        _learned = await _ng_learn.observe(payload, caller, session_id=str((payload or {}).get("session_id") or panel_id),
                                           wake=not (payload or {}).get("window"), text=text)
        if _learned.get("action") == "named":
            _named_guests.bind_turn(_learned["guest"])      # this turn answered "what's your name?": greet them by it
        _ng_learn.bind_ask(_learned.get("action") == "ask")
        _learned_cluster = str(_learned.get("cluster_id") or "")
    else:
        _learned_cluster = ""
    # ZOE_VOICE_CLIP_VERDICT (flag-dark): label the saved corpus clip with what the server judged this voice to be (voice_clips.py).
    # A turn with no verdict at all (the gate off) stays unlabelled = a legacy clip, exactly as before.
    import voice_clips as _voice_clips

    # ZOE_TEXT_LOG_OWNER_TAG (default off: this one read, nothing else): the turn's text-log lines carry whose words they are.
    # The speaker is final only further down (a fresh PIN member, a panel binding, a named guest), so every line written before
    # then (the router lines just below) is held until ``turn_identified`` tags it with them.
    _text_log_tags = env_str("ZOE_TEXT_LOG_OWNER_TAG", "off").strip().lower() == "on"
    if _text_log_tags:
        import local_text_logs as _ltl_owner

        _ltl_owner.open_turn(caller, identified_user_id)   # after the voice / named-guest match: the tag if never resolved
    if identified_user_id:
        _voice_clips.record("member", identified_user_id)
    elif (_clip_guest := _named_guests.current()) is not None:
        _voice_clips.record("guest", _clip_guest.person_id)
    elif _speaker_verified is False:
        _voice_clips.record("unknown", "", _learned_cluster)
    # ZOE_RESTRAINT: a voice the gate did NOT confirm (False) may be a guest in the room; the brief, the raise and
    # the recall packet withhold sensitive classes for this turn whatever it asks (restraint.decide, "guest").
    from restraint import bind_verdict as _restraint_bind_verdict

    _restraint_bind_verdict(_speaker_verified)
    # Forwarded by /voice/turn so end-to-end total can be recorded from the
    # true start of the request (audio upload). Falls back to command start.
    _t_turn_start = (payload or {}).get("_t_turn_start")
    _t_cmd_start = time.monotonic()
    _turn_key = str(time.monotonic_ns())
    _panel_compose.note_turn(panel_id, _turn_key)   # a card still composing for this panel's previous turn is abandoned (no-op with ZOE_PANEL_COMPOSE off)
    _quick_intent_name: Optional[str] = None
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    normalized_text = _normalize_voice_command_text(text)
    if normalized_text != text:
        logger.info("voice/command normalized transcript %s -> %s", _utt_tag(text), _utt_tag(normalized_text))
        text = normalized_text

    # Tier-1 semantic router (SHADOW by default): log what it would classify this
    # utterance as, so we can validate routing accuracy on live traffic before it
    # ever changes behavior. Logged at WARNING so it's visible past the log level.
    _router_decision: Optional[dict] = None
    try:
        import semantic_router as _sr
        if _sr.is_enabled():
            # in-process hand-over only (turn_stream): a JSON body carries no SpacerTurn, so HTTP cannot pick the route
            from voice_spacer import SpacerTurn as _SpacerTurnRR

            _pre_rr = (payload or {}).get("_router_decision") if isinstance((payload or {}).get("_spacer"), _SpacerTurnRR) else None
            # reuse a verdict the mishear guard computed on this exact text (turn_stream); otherwise route here as always
            # off the loop (A1): the two-stage sidecar decode blocks ~400 ms on the one uvicorn worker
            _rr = (_pre_rr if isinstance(_pre_rr, dict) and (payload or {}).get("_router_text") == text
                   else await asyncio.to_thread(_sr.route, text))
            _router_decision = _rr
            # hash + length only: the shadow log is keyed by the same digest, so nothing the family said is in the service log
            logger.warning("ROUTER_SHADOW %s -> routed=%s (best=%s %.2f) %.1fms scores=%s",
                           _utt_tag(text), _rr["routed"], _rr["domain"], _rr["score"], _rr["ms"], _rr["scores"])
            # A bare "what else?" names no topic: it follows the panel's previous turn, never a random fast domain.
            import turn_continuation as _turn_cont

            _router_decision = _turn_cont.follow(
                str((payload or {}).get("session_id") or panel_id or ""), text, _rr)
            if (_router_decision or {}).get("continuation"):
                logger.warning("ROUTER_CONTINUATION %s follows %s (router said %s)", _utt_tag(text),
                               _router_decision["routed"], _router_decision.get("continuation_of"))
    except Exception as _rexc:
        logger.debug("semantic router shadow failed: %s", _rexc)

    # The turn's SPACER state (voice_spacer): ONE spoken filler per turn across the layers. The outer /voice/turn_stream wrapper
    # hands in the instance its timer filler also reads (payload["_spacer"]); any other caller gets a private one.
    from voice_spacer import SpacerTurn as _SpacerTurn

    _spacer = (payload or {}).get("_spacer")
    if not isinstance(_spacer, _SpacerTurn):
        _spacer = _SpacerTurn(panel_key=panel_id, text=text, user_id=str(identified_user_id or ""))
    _spacer.text = text   # the NORMALISED command (wake word stripped): the identity / recall shapes are anchored
    _spacer.note_router(_router_decision)

    # ── B1.1 phase 2: a SPECULATIVE turn (daemon verdict pending) runs now only
    # if the intent layer calls it a read or chat. Anything write-capable —
    # a write intent, a Skybridge action, a write-capable routed domain (whose
    # brain turn may call a write tool) — waits HERE for the verdict, before any
    # side effect (pending confirmation, history, intent, brain) can start;
    # dropped on cancel. The write funnels (execute_intent, Skybridge, expert
    # dispatch, _spawn_bg) hold again for anything this misjudges. No-op unless a
    # speculative turn is bound (flag ON + a speculative payload).
    _spec_turn = _speculation.bound_gate() is not None      # the lookup main already made here; the screen gates below reuse it
    if _spec_turn:
        _spec_safe, _spec_why = False, "classify_failed"
        try:
            from intent_router import detect_intent as _detect_spec
            from skybridge_service import classify_skybridge_intent as _sky_spec
            _spec_intent = _detect_spec(text, log_miss=False)
            _spec_sky = _sky_spec(text, None)
            _spec_safe, _spec_why = _speculation.turn_is_speculation_safe(
                _spec_intent.name if _spec_intent else None,
                (_router_decision or {}).get("routed"),
                (_spec_sky.domain, _spec_sky.action) if _spec_sky else None,
            )
        except Exception as _spec_exc:
            logger.debug("voice/command speculation classify failed (holding turn): %s", _spec_exc)
        if not _spec_safe:
            await _speculation.await_commit(f"turn:{_spec_why}")

    # Classify identity source for Pass 3 observability (Pass 1 is measurement-only).
    try:
        from voice_metrics import voice_identity_source_count
        if identified_user_id:
            voice_identity_source_count.labels(source="daemon_vid").inc()
        elif caller.get("panel_id"):
            # device-token path resolves to family-admin today (Pass 0 finding).
            voice_identity_source_count.labels(source="fallback_family_admin").inc()
        else:
            voice_identity_source_count.labels(source="fallback_guest").inc()
    except Exception:
        pass

    # Session continuity: reuse the same session for follow-up commands within 5 min.
    # Caller can override with an explicit session_id (e.g. for HA bridge routing).
    explicit_session = str((payload or {}).get("session_id", "")).strip()
    # ZOE_VOICE_SESSION_PER_SPEAKER (default OFF = the line in the else, as it always was): the conversation is the SPEAKER's, so
    # it is chosen further down, once this turn's speaker is final. Nothing between here and there reads ``session_id``.
    _per_speaker = _speaker_sessions.takes_turn(_VOICE_SESSIONS, panel_id, explicit_session, (caller or {}).get("source"))
    if _per_speaker:
        session_id = ""
    else:
        session_id = explicit_session if explicit_session else _get_or_create_voice_session(panel_id)

    # PRIVACY (2026-10-13, default on): a voice turn's member identity never outlives its source. It comes ONLY from
    #   * THIS turn's identification (`identified_user_id`: an accepted voice claim, the daemon's VID, a PIN replay),
    #   * a FRESH PIN panel session (`_resolve_fresh_panel_member` -> `_resolve_recent_panel_session_user`: the panel
    #     idle-logout window, the existing session-expiry authority - no new TTL), or
    #   * the caller's own signed-in member session (a non-device caller authenticated as itself), or
    #   * with ZOE_VOICE_SESSION on, the panel's OPEN, unexpired voice session (`_vs_decision` below) - which only ever
    #     names the member THIS turn's verified voice claims, and is closed by any other / unverified voice or its TTL.
    # Anything else is guest. A claim answers for its own turn only, so it never writes the panel binding (it used to,
    # "so the next turn doesn't re-verify" - and the next voice was ANYONE's), and `bound_user_id` only mirrors the fresh
    # panel session (below). The panel's LAST signed-in member (the retired `_resolve_panel_default_user`, no freshness
    # check) is no longer an attribution fallback. Pinned by tests/test_voice_identity_freshness.py.

    # Resolve effective user once so all downstream branches (intent fast path,
    # scope checks, Zoe Agent, and Hermes escalation) share the same identity.
    #
    # P-F8: identity lookups MUST use a dedicated connection, not the shared request
    # `db`. On the streaming panel path (voice_turn_stream) voice_command is launched
    # via asyncio.ensure_future(..., db=db) and runs CONCURRENTLY with turn_stream's
    # use of that same pooled asyncpg connection. asyncpg forbids concurrent operations
    # on one connection, so a resolver query on the shared `db` raises mid-flight and
    # the resolvers' best-effort `except: pass` swallows it → None → effective_user
    # ='guest' → every panel voice turn was silently dropped from memory. A private
    # short-lived connection removes the race (reproduced: solo→jason, concurrent→None).
    # A sentinel in the slot is NO binding (a truthy "guest" once shadowed a real
    # login, 2026-08-10). The cached value is only compared below, never trusted.
    _cached_binding = _real_user_or_none(
        (_VOICE_SESSIONS.get(panel_id) or {}).get("bound_user_id")
    )
    # The shared fresh-panel resolver: dedicated connection first, the request `db` only if
    # one cannot be acquired (see `_resolve_fresh_panel_member`). Normalised: never a sentinel.
    # Only the panel ITSELF (its device token; the internal PIN replay) gets the panel's fresh member: a member's own session
    # that names a panel in its payload is that member, never whoever is signed in at that panel (2026-10-18).
    # THE turn's speaker FIRST (VoicePrincipal: an accepted voice claim, the PIN replay, or a member's own session; none for a
    # rejected voice or a named guest). A voice Zoe recognised never reads the panel's sign-in: only whether it is the SPEAKER'S
    # OWN (keyed by them - another member's sign-in is not read, extended, consumed or closed), which today's rule needs to keep
    # a member's own voice extending their own PIN window. Only a voice Zoe cannot place consults the panel's fresh sign-in.
    _voice_principal = VoicePrincipal.of(caller, identified_user_id, _speaker_verified,
                                         named_guest=_named_guests.current() is not None, by_claim=_by_claim)
    if not _panel_caller:
        _panel_recent_user = None
    elif _voice_principal.member:
        _panel_recent_user = await _resolve_fresh_panel_member(panel_id, fallback_db=db, only_user=_voice_principal.member)
    elif _unproven_member:
        # a claim the model gate refused: only the claimed member's OWN sign-in may stand in (keyed) - never the holder's
        _panel_recent_user = await _resolve_fresh_panel_member(panel_id, fallback_db=db, only_user=_unproven_member)
    else:
        _panel_recent_user = await _resolve_fresh_panel_member(panel_id, fallback_db=db)
    # Keep the panel's login alive while its MEMBER is actively using it (#1349): ui_panel_sessions
    # is written only on touch/login, so a VOICE-only session expired mid-conversation.
    # PRIVACY (2026-10-14): only a turn that identifies ITSELF as that member extends the session
    # (`_turn_own_identity`: an accepted voice claim, the PIN replay, the member's own session). An
    # unidentified voice still USES a fresh session (above), but it no longer refreshes it - before,
    # any voice on the panel kept the member's session alive for as long as anybody kept talking.
    # Another member's claim never refreshes it either (nor rewrites the row to themselves).
    #
    # A lapsed session must NOT be revived here. `_panel_recent_user` is the
    # freshness-gated signal, and it feeds `_scope_identity_user` → the skybridge
    # user and every `user_scoped` PIN gate. The panel's LAST signed-in member (the
    # newest `ui_panel_sessions` row, no freshness filter - the retired
    # `_resolve_panel_default_user`) re-trusted a logged-OUT user indefinitely, so
    # anyone at the panel read their lists/calendar/reminders with no PIN, and the
    # heartbeat refreshing it on every turn meant idle logout could never fire and
    # #1348's stale-owner reclaim could never arm. Freshness confers trust (#1348).
    _recent_real_user = _panel_recent_user
    # (the heartbeat itself is written below, once the voice session has had its say: a voice it refuses is not the member)
    # The binding MIRRORS the fresh session: rewritten from it every turn, cleared once it has lapsed or been signed
    # out (or another member signed in). It used to be filled once and never cleared, so one PIN made every later
    # voice on this panel that member until a restart. Only a REAL user is ever stored (a sentinel poisoned it once).
    _bound_user = _recent_real_user
    # a recognised voice leaves the panel's binding mirror alone (it did not read the panel's sign-in to mirror it)
    _ses = _VOICE_SESSIONS.get(panel_id) if (_panel_caller and not _voice_principal.member and not _unproven_member) else None
    if _ses is not None:
        if _bound_user:
            _ses["bound_user_id"] = _bound_user
        else:
            _ses.pop("bound_user_id", None)
    if _cached_binding and _cached_binding != _bound_user and not _voice_principal.member and not _unproven_member:
        logger.info(
            "voice identity: panel=%s binding to %s dropped - no fresh panel session backs it (fresh=%s)",
            panel_id, _cached_binding, _bound_user,
        )
    # The PIN / sensitive-scope gate reads these two. Every input is normalised
    # so a sentinel can neither (a) shadow the real signed-in user — which made
    # a successful panel login invisible and re-challenged it forever — nor
    # (b) pose as an identity itself: `bool("guest")` is True, so a guest used
    # to satisfy `_has_scope_identity` and walk straight through the
    # `user_scoped` gates below. Absent identity must be None, not "guest".
    # ``_turn_own_identity``: this turn's own identification (accepted claim / PIN replay) or, for a member's own signed-in
    # session, that member (2026-10-18: the session caller used to need a payload ``identified_user_id`` to count here).
    # THE turn's speaker, decided ONCE (VoicePrincipal): a voice the speaker gate positively recognises as household member X
    # (an accepted claim), the replay after a correct PIN, or a member's own session. When there is one, the turn runs as THAT
    # person everywhere on the voice path - even at a panel where someone else signed in with a PIN (owner decision 2026-12-22:
    # "Zoe should be smart enough to pick the voice and log that person in"). A voice Zoe cannot place (no verdict, or rejected
    # with nobody identified) has no principal and follows the fresh PIN sign-in exactly as before.
    _scope_identity_user = (
        _voice_principal.member or _bound_user or _recent_real_user
    )
    # ZOE_VOICE_SESSION: for a panel device's spoken turn the VOICE decides the member scope - an accepted claim that
    # meets the model gate opens / renews the panel's voice session; any other voice closes it and the turn gets only a
    # FRESH PIN sign-in (never a stale binding). A caller that named its speaker itself stays on the legacy chain.
    _vs_decision = None
    _vs_model_ok = True
    if _voice_session.enabled() and (_by_claim or not identified_user_id):
        _vs_model_ok, _vs_model_reason = (
            _voice_session.model_gate(payload) if _by_claim else (False, "no_claim")
        )
        _vs_decision = _voice_session.observe_turn(
            panel_id=panel_id,
            caller_source=(caller or {}).get("source"),
            verdict=_speaker_verified,
            claimed=identified_user_id if _by_claim else None,
            pin_user=_recent_real_user,
            model_ok=_vs_model_ok,
            model_reason=_vs_model_reason,
            text=text,
        )
        if _vs_decision is not None:
            if not _voice_principal.member:
                _scope_identity_user = _vs_decision.scope_user   # a voice Zoe cannot place: the session's member / fresh PIN / nobody
            if _vs_decision.events:
                _spawn_bg(_voice_session.publish(list(_vs_decision.events)))
    # A recognised speaker's scope and attribution change TOGETHER or not at all: the voice session may only narrow the
    # principal, through `_settle_voice_principal`. Narrowed = this voice is not recognised this turn, so its claim stops
    # counting everywhere below (the confirmation window, the home door, the day review) and its verdict is no verdict -
    # exactly an unplaced voice at the speaker's own fresh sign-in, or a guest.
    _settled = _settle_voice_principal(_voice_principal, _vs_decision, model_ok=_vs_model_ok, own_pin=_recent_real_user)
    if _settled is not _voice_principal:
        logger.info("voice identity: panel=%s the voice session refused the recognised voice (%s)", panel_id, _settled.how)
        _voice_principal = _settled
        identified_user_id, _by_claim, _speaker_verified = None, False, None
        _scope_identity_user = _settled.member
    if _recent_real_user and _turn_own_identity(caller, identified_user_id) == _recent_real_user:
        await _touch_panel_session(panel_id, _recent_real_user)
    _has_scope_identity = bool(_scope_identity_user)
    effective_user = (
        _voice_principal.member
        or identified_user_id
        or _bound_user
        or _panel_recent_user
        or caller.get("user_id")
        or "guest"
    )
    if effective_user == "voice-daemon":
        effective_user = "guest"   # a device token is the DEVICE, never a member (no fresh source = guest)
    if effective_user in _GUEST_SENTINEL_USERS:
        # P-F6: a guest-sentinel identity (e.g. a client-supplied
        # identified_user_id="voice-guest") must not out-rank a panel that is
        # actually bound to a real user in ui_panel_sessions — the turn would
        # be mis-attributed and its chat_messages save would die on the users
        # FK. Reuse the panel lookups already resolved above.
        #
        # STILL REACHABLE, deliberately: `effective_user` above starts from the
        # RAW `identified_user_id`, so a client-supplied sentinel lands here even
        # though `_scope_identity_user` normalises it. This block is attribution
        # only — the PIN/sensitive-scope gate reads
        # `_scope_identity_user`/`_has_scope_identity`, which now reject a
        # sentinel outright rather than being rescued after the fact.
        _panel_bound_user = _recent_real_user
        if _panel_bound_user:
            logger.info(
                "voice/command guest-sentinel identity %r replaced by panel-bound user %s (panel=%s)",
                effective_user, _panel_bound_user, panel_id,
            )
            effective_user = _panel_bound_user

    # ZOE_PIN_WINDOW_STRICT (default OFF = ``_pin_borrowed`` is False and nothing here or below changes): a voice the gate did
    # not verify has a member only through the panel's PIN sign-in. REFUSED (False) = an unidentified voice for this turn;
    # no verdict keeps the member, and both meet the step-up check below.
    _pin_borrowed = _voice_session.pin_window_borrowed(
        caller_source=(caller or {}).get("source"), own_identity=_turn_own_identity(caller, identified_user_id),
        pin_user=_recent_real_user, verdict=_speaker_verified)
    if _pin_borrowed and _speaker_verified is False:
        _scope_identity_user, _has_scope_identity, effective_user = None, False, "guest"
    # ZOE_SPEAKER_LATE_CLAIM (only voice_turn_stream's late-claim wait sets _SPEAKER_LATE_TURN; flag off = never set): the late claim's
    # verdict is UNVERIFIED (refused, or nothing arrived) -> an unidentified voice for this turn, whatever ZOE_PIN_WINDOW_STRICT
    # says: it never borrows the panel's fresh member sign-in (the PIN replay and an own session still identify themselves).
    if (_SPEAKER_LATE_TURN.get() and _speaker_verified is False
            and not _turn_own_identity(caller, identified_user_id)):
        _scope_identity_user, _has_scope_identity, effective_user = None, False, "guest"

    if _named_guests.current() is not None:
        # A voice the server matched to a NAMED GUEST is that guest, whatever member session the panel holds (a fresh PIN, a
        # binding): never member scope, member data or a member's attribution for their turn (review #2339).
        _scope_identity_user, _has_scope_identity, effective_user = None, False, "guest"
    # The speaker is final: every panel DELIVERY this turn makes (the screen's navigation and cards, a form, the PIN request,
    # a write's confirmation - before, during and after the reply) is addressed to THIS identity, the one scope and attribution
    # share, or to the panel as a device (``guest``). No delivery looks up who is signed in at the panel.
    _deliver_to = _real_user_or_none(effective_user)
    if _text_log_tags:
        import local_text_logs as _ltl_owner

        # the speaker is final: the identity this turn's own writes are attributed to (a fresh PIN member included); the lines
        # held since the turn opened (the STT line, the router lines) are written now, tagged with them
        _ltl_owner.turn_identified(effective_user)
    # ZOE_VOICE_SESSION_PER_SPEAKER: the speaker is final here, so the turn is keyed ONCE (it never migrates) and this is the
    # one place a committed utterance touches a conversation's idle clock - its own speaker's, nobody else's.
    _slot_key: Optional[str] = None
    if _per_speaker:
        _slot_key = _speaker_sessions.speaker_key(scope_user=_scope_identity_user, guest=_named_guests.current(),
                                                  verdict=_speaker_verified, attributed_user=effective_user)
        session_id = await _speaker_sessions.session_for_turn(_VOICE_SESSIONS, panel_id, _slot_key, spawn=_spawn_bg)
    # The speaker is final: the turn's conversation, VERIFIED before anything reads it. A conversation id the CLIENT supplied is
    # never taken on trust: it is considered only for a speaker THIS turn's voice proves (VoicePrincipal - never the panel's PIN
    # sign-in), and then only if it verifies through routers.chat's get-or-create-then-verify for that member; anything else
    # (an unidentified or rejected voice, a named guest, a borrowed panel identity) gets the panel's own room conversation.
    # The room conversation itself is the server's own (unchanged: owner decision 2026-12-20).
    session_id = await _voice_turn_conversation(session_id, explicit_session if not _per_speaker else "", _voice_principal,
                                                panel_id)
    # The HOME door's own per-turn note (home_opening.decide, read by no other door): the fresh PIN member, the speaker
    # verified THIS turn and a named guest's match. Who may open the house or use an adults-only device is decided from it.
    import home_opening as _home_opening

    _home_opening.note_voice_turn(
        _recent_real_user,
        identified_user_id if (_by_claim and _speaker_verified is True and _named_guests.current() is None) else None,
        _named_guests.current() is not None)
    # Home control: a turn whose member the server verified is a member's turn whatever the caller verdict said (a relayed panel).
    if _scope_identity_user and panel_principal.home_control_verdict() is False:
        panel_principal.record_home_control(True)
    if _scope_identity_user:
        # The Zoe OS action doors (music, home control): this turn entered as the shared PANEL, and the server has now said
        # who is speaking. From here the doors ask as that member, so a child's home-control level applies to a child at the
        # panel (asked as the panel, a recognised child would have the panel's reach). The turn's erase stamps are kept.
        import kernel_door as _kernel_door

        _kernel_door.rebind_actor(_scope_identity_user)

    logger.info(
        "voice/command panel=%s session=%s user=%s len=%d "
        "[identity: identified=%s bound=%s panel_recent=%s scope_user=%s has_scope=%s]",
        panel_id, session_id, effective_user, len(text),
        identified_user_id, _bound_user, _panel_recent_user,
        _scope_identity_user, _has_scope_identity,
    )
    _note_voice_speaker(panel_id, _scope_identity_user, epoch=_ws_forget_epoch)
    # The day review's raise / pull (day_review_raise, ZOE_DAY_REVIEW_RAISE, default OFF = returns at once): who THIS turn
    # identified and who else this panel heard, keyed by session for the brain lane's first-turn brief - the streaming brain
    # runs outside this task, so a ContextVar would not reach it. In-memory only; never raises.
    import day_review_raise as _day_review_raise

    _day_review_raise.note_voice_turn(session_id, panel_id, scope_user=_scope_identity_user, verdict=_speaker_verified,
                                      claimed=identified_user_id if _by_claim else None)
    # The morning transcript check (ZOE_TRANSCRIPT_CHECK, default OFF = returns at once): who this turn was VERIFIED as, so the one daily
    # ask can ride the reply of a turn the owner started - never a guest's, an unverified voice's, or a typed one. In-memory; never raises.
    import transcript_check as _transcript_check

    _transcript_check.note_voice_turn(session_id, panel_id, scope_user=_scope_identity_user, verdict=_speaker_verified)
    # Household notifications (ZOE_NOTIFICATIONS; off = returns at once): the same verified-turn note for the end-of-turn line.
    import notification_tail as _notification_tail

    _notification_tail.note_voice_turn(session_id, panel_id, scope_user=_scope_identity_user, verdict=_speaker_verified)

    if _vs_decision is not None and _vs_decision.lock:
        # "lock" / "sign me out": the session is already closed (published above); say so and stop - nothing to store.
        _lock_reply = str(_voice_session.text_for("reply_locked", default="") or "")
        _lock_b64: Optional[str] = None
        _lock_ct = "audio/wav"
        if not stream:
            try:
                _lock_audio = await synthesize({"text": _lock_reply}, caller=caller)
                _lock_b64 = base64.b64encode(_lock_audio.body).decode("ascii")
                _lock_ct = _lock_audio.media_type
            except Exception as _lock_exc:
                logger.warning("voice/command lock reply TTS failed: %s", _lock_exc)
        try:
            from push import broadcaster as _bc_lock
            await _bc_lock.broadcast(_panel_channel(panel_id), "voice:responding", {"panel_id": panel_id, "text": _lock_reply})
            await _bc_lock.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
        except Exception:
            pass
        return {"ok": True, "panel_id": panel_id, "reply": _lock_reply, "audio_base64": _lock_b64,
                "content_type": _lock_ct, "intent": "voice_session_lock"}

    if (_vs_decision is not None and _vs_decision.by_session) or _pin_borrowed:
        # STEP-UP: a member known only by VOICE still needs the PIN for payments, security / admin / settings,
        # biometrics, forgetting a person and anything for another member (voice_session_policy.json + the lexicon).
        # ZOE_PIN_WINDOW_STRICT: so does an unverified voice inside a member's PIN window (``_pin_borrowed``).
        # A check that cannot run fails CLOSED (asks for the PIN).
        try:
            from intent_router import detect_intent as _detect_su
            from skybridge_service import classify_skybridge_intent as _sky_su

            _su_intent = _detect_su(text, log_miss=False)
            _su_sky = _sky_su(text, _speaker_sessions.sky_context(_VOICE_SESSIONS, panel_id, _slot_key) or None)
            _su_reason = _voice_session.step_up_reason(
                text,
                intent_name=_su_intent.name if _su_intent else None,
                skybridge=(_su_sky.domain, _su_sky.action) if _su_sky else None,
                other_member_names=await _voice_session.other_member_names(str(_scope_identity_user or "")),
            )
        except Exception as _su_exc:
            logger.warning("voice/command step-up check failed (asking for the PIN): %s", _su_exc)
            _su_reason = "check_failed"
        if _su_reason:
            _voice_session._audit("step_up", str(_scope_identity_user or ""), panel_id, _su_reason)
            return await _request_voice_identity_challenge(
                panel_id=panel_id,
                deliver_to=_deliver_to,
                text=text,
                session_id=session_id,
                caller=caller,
                reason=str(_voice_session.text_for("step_up_reason", default="") or "")
                or "Voice command needs identity. Enter your PIN to continue.",
                step_up=True,
            )

    # Persist user turn to chat_messages immediately so all downstream paths
    # (nightly digest, _load_voice_history, multi-turn context) have the transcript.
    _USER_TURN_SAVED.set(None)   # a new turn: nothing saved yet (the var outlives one call in a long-lived task)
    _mark_voice_turn_at()        # this turn's one flag read; the memory pass below uses its answer
    if text and effective_user not in _GUEST_SENTINEL_USERS:
        try:
            from routers.chat import (
                _ensure_user_and_chat_session as _ensure_sess_user_turn,
                _save_chat_message as _svc_user_turn,
            )

            _arrival = _ArrivalRow(session_id, text, effective_user, _speaker_verified)   # mints the turn's ONE user-row id

            async def _persist_user_turn() -> None:
                try:
                    # Same FK guard as _schedule_voice_chat_save: voice session ids
                    # never pass through POST /sessions/, so mint the parent row.
                    conv = await _ensure_sess_user_turn(session_id, effective_user)
                    if isinstance(conv, _conv.ConversationHandle):
                        _arrival.session_id = conv       # the row is written only into the verified conversation
                    # `_save_chat_message` swallows a DB failure and returns False: only a CONFIRMED insert marks the row saved,
                    # so the reply's later save writes the user row itself (under the same id) when this one did not land
                    await _arrival.write(_svc_user_turn)   # sets _arrival.saved on a confirmed commit
                finally:
                    _arrival.settled.set()

            _spawn_bg(_persist_user_turn())
            _USER_TURN_SAVED.set(_arrival)   # _schedule_voice_chat_save defers to it once its insert is confirmed
        except Exception as exc:
            logger.warning(
                "voice user-turn save scheduling failed for user %s (session %s): %s",
                effective_user, session_id, exc,
            )

    # A verdict on the last answer ("that was wrong") is recorded BEFORE a waiting write or an open form can consume the words as a
    # cancel; the conversation tiers below call the same function and it writes one row per verdict per reply.
    try:
        import conversation_feedback as _cf_top

        await _cf_top.handle(text, effective_user, session_id, speaker_verified=_speaker_verified)
    except Exception as _cf_exc:
        logger.debug("voice/command feedback record failed (non-fatal): %s", _cf_exc)

    async def _show_words() -> None:
        """The user's words and the thinking state on the panel's voice overlay."""
        # Show the user's words in the voice overlay before processing.
        try:
            from push import broadcaster as _bc
            _warn_if_panel_deaf(panel_id)
            _tx = _bc.broadcast(_panel_channel(panel_id), "voice:transcript", {"panel_id": panel_id, "text": text})
            if not _spec_turn:
                await _tx
            else:
                _spawn_bg(_tx)   # B1.1: a speculative prefix's words reach the screen only on commit (deferred like history)
        except Exception:
            pass

        # Broadcast thinking state so orb shows processing animation.
        try:
            from push import broadcaster as _bc
            await _bc.broadcast(_panel_channel(panel_id), "voice:thinking", {"panel_id": panel_id})
        except Exception:
            pass

    async def _answer_from_tier(_xresult, intent: Optional[str] = None) -> dict:
        """Speak, save and return a deterministic tier's reply (the shared core's `DispatchResult`)."""
        reply_text = _xresult.reply
        if getattr(_xresult, "tier", "") not in ("transcript_check", "forget_offer"):     # an ask, or its answer, never carries a second ask
            reply_text = await _transcript_check.append_to_reply(reply_text, text, effective_user, session_id)
        if getattr(_xresult, "tier", "") not in ("transcript_check", "forget_offer", "pull", _notification_tail.TIER):   # one line per reply; the pull says it
            # never on a replay instrument's turn (the ``replay-`` panel ids the harness uses): the streaming path's replay_isolation rule
            reply_text = await _notification_tail.append_to_reply(reply_text, text, effective_user, session_id,
                                                                  replay=_suppress_ui_broadcast(panel_id))
        _ui = (_xresult.ui or {}).get("kind")
        # a WRITE (an event / reminder just made, cancelled or changed) keeps its card in the panel's queue, as the quick
        # create / cancel sites do; a read-out stays panel-direct only
        _ui_write = str(getattr(_xresult, "intent", "") or "").rsplit("_", 1)[-1] in ("create", "cancel", "update", "delete")
        try:
            if _ui == "weather":
                await _broadcast_weather_ui(panel_id, reply_text, turn_key=_turn_key, deliver_to=_deliver_to)
            elif _ui == "calendar":
                await _broadcast_calendar_ui(panel_id, reply_text, turn_key=_turn_key, durable=_ui_write, deliver_to=_deliver_to)
            elif _ui == "reminder":
                await _broadcast_reminder_ui(panel_id=panel_id, summary=reply_text, turn_key=_turn_key, durable=_ui_write, deliver_to=_deliver_to)
        except Exception:
            pass
        _xaudio_b64: Optional[str] = None
        _xct = "audio/wav"
        if not stream:
            _xaudio = await synthesize({"text": reply_text}, caller=caller)
            _xaudio_b64 = base64.b64encode(_xaudio.body).decode("ascii")
            _xct = _xaudio.media_type
        try:
            from push import broadcaster as _bc_xd
            await _bc_xd.broadcast(_panel_channel(panel_id), "voice:responding", {"panel_id": panel_id, "text": reply_text})
            await _bc_xd.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
        except Exception:
            pass
        _forgot = {"forget_claimed": True} if getattr(_xresult, "forget_claimed", False) else {}      # one fact for every step after the reply
        await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified, **_forgot)
        _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified, **_forgot))
        return {
            "ok": True, "panel_id": panel_id, "reply": reply_text,
            "audio_base64": _xaudio_b64, "content_type": _xct,
            "intent": intent or f"expert:{_xresult.domain}:{_xresult.intent}",
        }

    # ── Pass 3 B3/B4: scope gate + PIN challenge ─────────────────────────────
    _UNREAD_INTENT = object()

    async def _scope_gate(scope_intent: Any = _UNREAD_INTENT, *, forget: str = "", proven: bool = False) -> Optional[dict]:
        """The reply that ends the turn when its speaker may not have what it asks for (blocked role, PIN challenge), else None.
        ``forget``: the intent the forget route has claimed the turn as. WHO is asking is settled as for anything personal (nobody known = the PIN
        challenge), but no role setting is asked: a person can always forget their own things, and that is all the route reaches.
        ``proven``: a sign-in at the panel does not say who spoke; this turn's own voice, PIN replay or session must.
        DECIDE, then record, then act: a record or a step of the answer that fails never changes what was decided."""
        # Check if this utterance needs a known user. If so, and we have none,
        # challenge via panel_auth rather than leaking personal data to guest.
        if os.environ.get("ZOE_VOICE_IDENT", "").strip() not in ("1", "true"):
            return None
        # outside the `try` below: a gate that cannot load ends the turn, it is never skipped
        from guest_policy import can_use_voice_intent as _can_use_voice_intent, record_policy_decision as _record_guest_policy

        _voice_policy_user = {"user_id": _scope_identity_user or "guest", "role": "user" if _has_scope_identity else "guest"}
        _known = "auth_ok" if _scope_identity_user else "guest_allowed"
        if forget:                       # nothing is looked up, so nothing can fail: who is asking is the whole question
            _scope_name, _scope_action, _scope_allowed = "user_scoped", forget, True
            _verdict = _known if (_voice_principal.proven if proven else _scope_identity_user) else "auth_required"
        else:
            try:
                from voice_scope import classify as _vscope
                from intent_router import detect_intent as _detect_scope

                # log_miss=False: this turn's miss, if it is one, is written once, by the keyword matcher above
                _scope_intent = _detect_scope(text, log_miss=False) if scope_intent is _UNREAD_INTENT else scope_intent
                _scope = _vscope(text, _scope_intent)
                _scope_name, _scope_action, _scope_allowed = _scope.scope, _scope.intent_name or "text", True
                if _scope.intent_name:
                    # Detached-task safety: dedicated connection, not the released request db.
                    try:
                        from db_pool import get_db_ctx as _get_db_ctx
                        async with _get_db_ctx() as _scopeconn:
                            _scope_allowed = await _can_use_voice_intent(_scopeconn, _voice_policy_user, _scope.intent_name)
                    except Exception:
                        # Dedicated conn unavailable: request db (valid on the awaited path);
                        # else fail closed.
                        try:
                            _scope_allowed = await _can_use_voice_intent(db, _voice_policy_user, _scope.intent_name)
                        except Exception:
                            logger.warning("voice auth (scope) failed on both conns intent=%s", _scope.intent_name)
                            _scope_allowed = False
            except Exception as _scope_exc:
                logger.debug("voice/command scope gate failed (non-fatal): %s", _scope_exc)
                return None
            if _scope_name == "user_scoped" and not _scope_identity_user:
                _verdict = "auth_required"
            else:
                _verdict = _known if _scope_allowed else "blocked"

        try:
            logger.info(
                "voice/scope panel=%s scope=%s intent=%s allowed=%s ident=%s policy_role=%s",
                panel_id, _scope_name, _scope_action, _scope_allowed, _scope_identity_user, _voice_policy_user.get("role"),
            )
            _record_guest_policy(_verdict, surface="voice", resource="scope_gate", action=_scope_action)
        except Exception as _record_exc:  # noqa: BLE001 - the decision stands
            logger.warning("voice/command scope decision not recorded (%s)", type(_record_exc).__name__)

        if _verdict not in ("auth_required", "blocked"):
            return None
        _refusal, _status = "That request is blocked for this role. Please sign in with an allowed profile.", "role_blocked"
        if _verdict == "auth_required":
            try:
                return await _request_voice_identity_challenge(
                    panel_id=panel_id,
                    deliver_to=_deliver_to,
                    text=text,
                    session_id=session_id,
                    caller=caller,
                    reason="Voice command needs identity. Enter your PIN to continue.",
                )
            except Exception as _auth_exc:  # noqa: BLE001 - refused all the same, never answered as a guest
                logger.warning("voice/command scope challenge failed (%s)", type(_auth_exc).__name__)
                _refusal, _status = ("I need to know who's asking before I can do that. I could not open the authentication screen just now.",
                                     "auth_unavailable")
        _refusal_b64, _refusal_type = None, "audio/wav"
        try:
            _refusal_audio = await synthesize({"text": _refusal}, caller=caller)
            _refusal_b64, _refusal_type = base64.b64encode(_refusal_audio.body).decode("ascii"), _refusal_audio.media_type
        except Exception as _tts_exc:  # noqa: BLE001 - a refusal nobody could speak is still a refusal
            logger.warning("voice/command scope refusal TTS failed (%s)", type(_tts_exc).__name__)
        return {
            "ok": True,
            "panel_id": panel_id,
            "reply": _refusal,
            "status": _status,
            "audio_base64": _refusal_b64,
            "content_type": _refusal_type,
        }

    # Who these words are attributed to, for the confirmation window: on a panel the server-verified speaker (a claim the
    # gate accepted, or the PIN replay) - never the panel's recent-user fallback, which is what let anyone's "yes" run
    # another member's pending write (2026-11-02); for a member's own session (desktop, Telegram) the session itself.
    _confirm_speaker = identified_user_id if _panel_caller else effective_user

    import fast_tiers as _fp_conv
    import forget_route as _forget_route

    async def _claimed_forget() -> Optional[dict]:
        """The answer when these words are a forget instruction (``forget_route.decide``), else None."""
        claim = _forget_route.decide(text)
        offers = _forget_route.offers_on()
        if offers:
            # the yes, no or "the second one" to what a forget just asked here (forget_offer); any other turn ends that question. Only the
            # member the fact belongs to may say yes, by this turn's own voice: a voice nobody placed gets the PIN, which replays it
            import forget_offer

            place = panel_id or session_id
            speaker = _voice_principal.member if _voice_principal.proven and _voice_principal.member == _scope_identity_user else ""
            kind = await forget_offer.heard(place, text)
            if kind:
                out = await _scope_gate(forget="memory_forget_entity", proven=True) if kind != "no" and _speaker_verified is not False else None
                if out is None:
                    said = await forget_offer.answer(place, text, speaker, session_id=session_id,
                                                     speaker_verified=None if kind == "no" else _speaker_verified)
                    out = await _answer_from_tier(said) if said is not None else None
                if out is not None:
                    await _show_words()
                    return out
        if claim is None:
            return None
        waiting = _PENDING_CONFIRMATIONS.get(panel_id)
        if waiting and waiting.get("speaker") == _confirm_speaker:
            # the member moved on: a "yes" to what Zoe says next must not run the write that was waiting (another voice's is left alone)
            del _PENDING_CONFIRMATIONS[panel_id]
        await _show_words()
        safe = await _fp_conv.distress(text, effective_user)
        if safe is not None:
            return await _answer_from_tier(safe)
        answered = await _scope_gate(forget=claim.name)
        if answered is not None:
            return answered
        member = _scope_identity_user or "guest"
        with forget_offer.may_ask(place if speaker else "", spoken=True) if offers else contextlib.nullcontext():
            done = await _fp_conv.resolve(
                text, member, session_id, channel="voice", phase="forget",
                extra_ctx={"db": db, "panel_id": panel_id, "speaker_verified": _speaker_verified, "scope_user": _scope_identity_user},
            ) or await _forget_route.answer(text, member, speaker_verified=_speaker_verified, lane="voice")
        return await _answer_from_tier(done)

    # A forget instruction is the forget route's (forget_route): never the brain's, and never the ANSWER to something open on this
    # panel (the item card would read it as a spelling, a form as a field, a waiting write as a "no") or a card's or keyword's. So it
    # comes before everything below that can end the turn, and after what comes first for any words: lock / sign out, the PIN step-up,
    # then (inside) the distress hand-off and the identity half of the scope gate, because it erases: it acts only for the member they
    # settled on (nobody = a guest, who has nothing). No role setting can block it. A new early return above this line must be listed in
    # tests/test_forget_first.py, with the reason it may come before a forget.
    _forget_out = await _claimed_forget()
    if _forget_out is not None:
        return _forget_out

    # ── The just-added item card (ZOE_PANEL_EVENT_CARD; off = this one flag read, nothing else): while the requester's card is
    # open, a follow-up turn's edit, "no" / "cancel" / "undo" or "yes" acts on the SAVED item by id; a new wake word closes it.
    if _pec.enabled():
        _lc_card = text.lower().strip().rstrip(".!?")
        _card_dismiss = _pec.is_dismiss(text)      # "close the window": the card goes, the saved event stays
        _card_retry = (payload or {}).get("utt_id")      # the daemon retrying the utterance that MADE the card: falls through to the add, which answers from its first save
        _card_said = None if (isinstance(_card_retry, str) and _pic.made_by(panel_id, _card_retry)) else await _pic.spoken(
            panel_id, effective_user, text,
            window_turn=(payload or {}).get("window") in ("followup", "conversation"),
            cancel=not _card_dismiss and (_is_form_cancel_command(_lc_card) or _pec.is_extra_cancel(text) or _pec.is_undo(text)),
            confirm=_card_dismiss or ("?" not in text and (_is_form_confirm_command(_lc_card) or _pec.is_extra_confirm(text))))
        if _card_said is not None:
            _card_reply = _card_said.line
            _card_audio = await synthesize({"text": _card_reply}, caller=caller)
            if _card_said.mark and _pic.forgot_since(_card_said.mark, _card_reply) and _card_reply != _pic.OK_LINE:
                _card_reply = _pic.OK_LINE      # a forget landed while the line was made: none of the item's words
                _card_audio = await synthesize({"text": _card_reply}, caller=caller)
            return {
                "ok": True, "panel_id": panel_id, "reply": _card_reply,
                "audio_base64": base64.b64encode(_card_audio.body).decode("ascii"),
                "content_type": _card_audio.media_type,
            }

    # ── Active action-form panel: route voice to field-filling ─────────────
    # When the touch panel has an action form open (calendar_event or shopping_list),
    # incoming voice utterances are interpreted as field updates rather than new
    # chat commands. Simple NLU extracts the field/value and emits panel_update_field
    # or panel_list_update events. "Cancel" / "dismiss" closes the form.
    try:
        from panel_form_state import get_active_form, clear_active_form
        _active_form = get_active_form(panel_id)
        if _active_form:
            _form_panel_type = _active_form.get("panel_type", "")
            _lc_voice = text.lower().strip().rstrip(".!?")
            if _is_form_cancel_command(_lc_voice):
                # User said cancel — dismiss the panel
                clear_active_form(panel_id)
                try:
                    from push import broadcaster as _bc_af
                    await _bc_af.broadcast(_panel_channel(panel_id), "ui_action", {
                        "action": {
                            "id": f"voice_form_close_{panel_id}_{_turn_key}",
                            "action_type": "panel_close_action_form",
                            "payload": {"panel_id": panel_id},
                        }
                    })
                except Exception:
                    pass
                _cancel_reply = "Okay, cancelled."
                _cancel_audio = await synthesize({"text": _cancel_reply}, caller=caller)
                return {
                    "ok": True, "panel_id": panel_id, "reply": _cancel_reply,
                    "audio_base64": base64.b64encode(_cancel_audio.body).decode("ascii"),
                    "content_type": _cancel_audio.media_type,
                }
            # Confirm words: submit the active form without requiring a tap on the button.
            _is_form_confirm = "?" not in text and _is_form_confirm_command(_lc_voice)  # "sure?" is a question
            if _is_form_confirm:
                _form_data = _active_form.get("slots") or {}
                _confirm_reply = "Event saved." if _form_panel_type == "calendar_event" else "List saved."
                try:
                    if _form_panel_type == "calendar_event":
                        from intent_router import execute_intent as _exec_cal_confirm
                        from dataclasses import dataclass as _dc_cal

                        @_dc_cal
                        class _SynthIntentVCal:
                            name: str
                            slots: dict

                        _synth_cal = _SynthIntentVCal(name="calendar_create", slots=_form_data)
                        _cal_result = await _exec_cal_confirm(_synth_cal, effective_user)
                        _confirm_reply = _cal_result or "Event saved."
                    elif _form_panel_type == "shopping_list":
                        from intent_router import execute_intent as _exec_list_confirm
                        from dataclasses import dataclass as _dc_list

                        @_dc_list
                        class _SynthIntentVList:
                            name: str
                            slots: dict

                        # Prefer new_item when panel was prefilled with existing list.
                        _new_item_save = _form_data.get("new_item") or ""
                        if _new_item_save:
                            _items_to_save = [_new_item_save]
                        else:
                            _items_to_save = _form_data.get("items") or (
                                [_form_data["item"]] if _form_data.get("item") else []
                            )
                        _list_name_save = _form_data.get("list_name", "shopping")
                        _save_results = []
                        for _it_save in _items_to_save:
                            _sy = _SynthIntentVList(
                                name="list_add",
                                slots={"item": str(_it_save), "list_name": _list_name_save,
                                       "list_type": _list_name_save},
                            )
                            _r_save = await _exec_list_confirm(_sy, effective_user)
                            if _r_save:
                                _save_results.append(_r_save)
                        _confirm_reply = "; ".join(_save_results) if _save_results else "List saved."
                except Exception as _conf_exc:
                    logger.warning("voice form voice-confirm failed: %s", _conf_exc)
                clear_active_form(panel_id)
                try:
                    from push import broadcaster as _bc_conf
                    await _bc_conf.broadcast(_panel_channel(panel_id), "ui_action", {
                        "action": {
                            "id": f"voice_form_close_{panel_id}_{_turn_key}",
                            "action_type": "panel_close_action_form",
                            "payload": {"panel_id": panel_id},
                        }
                    })
                except Exception:
                    pass
                _confirm_audio = await synthesize({"text": _confirm_reply}, caller=caller)
                return {
                    "ok": True, "panel_id": panel_id, "reply": _confirm_reply,
                    "audio_base64": base64.b64encode(_confirm_audio.body).decode("ascii"),
                    "content_type": _confirm_audio.media_type,
                }
            # Try to extract a field update from the utterance.
            _field_updates = _parse_voice_form_field(text, _form_panel_type)
            if _field_updates:
                try:
                    from push import broadcaster as _bc_af2
                    for _fname, _fval in _field_updates.items():
                        _af_action_type = (
                            "panel_list_update"
                            if _form_panel_type == "shopping_list" and _fname in ("add", "remove")
                            else "panel_update_field"
                        )
                        _af_payload: dict = {"panel_id": panel_id}
                        if _af_action_type == "panel_list_update":
                            _af_payload["op"] = _fname
                            _af_payload["item"] = _fval
                        else:
                            _af_payload["field"] = _fname
                            _af_payload["value"] = _fval
                        await _bc_af2.broadcast(_panel_channel(panel_id), "ui_action", {
                            "action": {
                                "id": f"voice_field_{panel_id}_{_fname}_{_turn_key}",
                                "action_type": _af_action_type,
                                "payload": _af_payload,
                            }
                        })
                except Exception as _afe:
                    logger.debug("voice form field broadcast failed (non-fatal): %s", _afe)
                # Persist field changes into in-memory slots so a subsequent voice
                # "confirm" command uses the latest values.
                try:
                    _slots_ref = _active_form.setdefault("slots", {})
                    for _usf_name, _usf_val in _field_updates.items():
                        if _form_panel_type == "shopping_list":
                            _slot_items = _slots_ref.setdefault("items", [])
                            if _usf_name == "add" and _usf_val not in _slot_items:
                                _slot_items.append(_usf_val)
                            elif _usf_name == "remove" and _usf_val in _slot_items:
                                _slot_items.remove(_usf_val)
                        else:
                            _slots_ref[_usf_name] = _usf_val
                except Exception:
                    pass
                _field_reply_parts = []
                for _fn, _fv in _field_updates.items():
                    if _fn == "add":
                        _field_reply_parts.append(f"Added {_fv} to the list.")
                    elif _fn == "remove":
                        _field_reply_parts.append(f"Removed {_fv}.")
                    elif _fn == "title":
                        _field_reply_parts.append(f"Title set to {_fv}.")
                    elif _fn == "date":
                        _field_reply_parts.append(f"Date updated.")
                    elif _fn == "time":
                        _field_reply_parts.append(f"Time set to {_fv}.")
                    elif _fn == "location":
                        _field_reply_parts.append(f"Location set to {_fv}.")
                    else:
                        _field_reply_parts.append("Updated.")
                _field_reply = " ".join(_field_reply_parts) or _vp.say("ack", text)
                _field_audio = await synthesize({"text": _field_reply}, caller=caller)
                return {
                    "ok": True, "panel_id": panel_id, "reply": _field_reply,
                    "audio_base64": base64.b64encode(_field_audio.body).decode("ascii"),
                    "content_type": _field_audio.media_type,
                }
            # Utterance didn't match a known field — let it fall through to normal chat.
    except Exception as _af_outer_exc:
        logger.debug("voice form routing failed (non-fatal): %s", _af_outer_exc)

    # ── Voice confirmation: check if we're waiting for yes/no ─────────────
    from user_filters import is_unidentified as _user_filters_is_unidentified
    pending = _PENDING_CONFIRMATIONS.get(panel_id)
    if pending:
        now = time.monotonic()
        if now > pending.get("expire_at", 0):
            del _PENDING_CONFIRMATIONS[panel_id]
            pending = None
        elif pending.get("speaker") != _confirm_speaker or (
            pending.get("speaker") is None and not _user_filters_is_unidentified(pending.get("user_id"))
        ):
            # (second clause) an ask with NO verified speaker may only ever run as a guest: if attribution gave that entry
            # a member's id, no unverified "yes" is allowed to spend it - identity, not the panel, confirms a member's write.
            # Another voice, or an unverified one, inside the window: the waiting write belongs to whoever asked. These words
            # neither run it nor drop it; they are a new request from the person who said them.
            logger.info("voice/command pending confirmation held: speaker mismatch (panel=%s intent=%s)",
                        panel_id[:40], pending.get("intent_name"))
            pending = None
        else:
            lc = text.lower().strip().rstrip(".!?")
            _decision = _pending_decision(text)
            if _decision == "drop":
                # corrected or moved on ("no, that's not correct, it's Percy"): the waiting write is off, these words are a new request
                del _PENDING_CONFIRMATIONS[panel_id]
            if _decision == "yes" and pending.get("stt_snap_text"):
                # A confirmed STT snap ("Did you mean: cancel the timer?" - "yes"): from here on this turn's words ARE the snapped
                # command, so every gate below (PIN / guest policy / speculation / Skybridge's router veto) judges it like any other.
                del _PENDING_CONFIRMATIONS[panel_id]
                text = str(pending["stt_snap_text"])
                _spacer.text = text
                _turn_words_rewritten(text)   # still this spoken turn: one user row, counted once
                try:
                    import stt_snap as _stt_snap_yes

                    _router_decision = await _stt_snap_yes.route_for(text)
                    logger.warning("STT_SNAP from=%s to=%s outcome=confirmed", pending.get("stt_snap_from", ""),
                                   pending.get("stt_snap_intent", ""))
                except Exception as _snap_yes_exc:
                    logger.debug("voice/command stt snap confirm re-route failed: %s", _snap_yes_exc)
            elif _decision == "yes":
                # User confirmed — execute the intent now.
                del _PENDING_CONFIRMATIONS[panel_id]
                from intent_router import execute_intent, Intent
                confirmed_intent = Intent(
                    name=pending["intent_name"],
                    slots=pending["slots"],
                    confidence=1.0,
                )
                # voice_phrases: the variant is keyed on what was confirmed (stable on replay), never random
                _vp_key = f"{pending['intent_name']}:{pending.get('slots')!r}"
                try:
                    from auth import get_current_user as _gcu
                    _uid = identified_user_id or pending.get("user_id", "voice-daemon")
                    result = await execute_intent(confirmed_intent, _uid)
                    reply_text = result or _vp.say("done", _vp_key)
                    if confirmed_intent.name in {"calendar_create", "calendar_show", "daily_briefing"}:
                        # a confirmed create is a WRITE: its card also waits in the queue for a panel with no push subscriber
                        await _broadcast_calendar_ui(panel_id, reply_text, turn_key=_turn_key,
                                                     durable=confirmed_intent.name == "calendar_create",
                                                     deliver_to=_deliver_to)
                except Exception as exc:
                    logger.error("Confirmed intent execution failed: %s", exc)
                    reply_text = _vp.say("action_failed", _vp_key)
                try:
                    audio_resp = await synthesize({"text": reply_text}, caller=caller)
                    audio_b64_conf = base64.b64encode(audio_resp.body).decode("ascii")
                    ct_conf = audio_resp.media_type
                except Exception:
                    audio_b64_conf = None
                    ct_conf = "audio/wav"
                try:
                    from push import broadcaster as _bc_conf
                    await _bc_conf.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
                except Exception:
                    pass
                await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                return {"ok": True, "panel_id": panel_id, "reply": reply_text,
                        "audio_base64": audio_b64_conf, "content_type": ct_conf}
            elif _decision == "no":
                del _PENDING_CONFIRMATIONS[panel_id]
                reply_text = "Okay, cancelled."
                try:
                    audio_resp = await synthesize({"text": reply_text}, caller=caller)
                    audio_b64_can = base64.b64encode(audio_resp.body).decode("ascii")
                    ct_can = audio_resp.media_type
                except Exception:
                    audio_b64_can = None
                    ct_can = "audio/wav"
                try:
                    from push import broadcaster as _bc_can
                    await _bc_can.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
                except Exception:
                    pass
                return {"ok": True, "panel_id": panel_id, "reply": reply_text,
                        "audio_base64": audio_b64_can, "content_type": ct_can}
            # Not a clear yes/no — fall through to normal processing (treat as new command)

    await _show_words()

    # ── The conversation tiers, FIRST - in chat's order ───────────────────────
    # Chat runs `fast_tiers.resolve` before any intent of its own. This lane used to run its confirmation gate, Skybridge cards,
    # keyword intents and public intents first, so "that was wrong" was filed as an engineering ticket instead of rating the answer,
    # and everything the conversation tiers learned since (feedback, the correction of a stored note) had to be re-ported here by
    # hand. Now the same tiers answer on both lanes: `phase="conversation"` is the half about WHAT THE PERSON JUST SAID; the domain
    # half (Tier-0, router, experts) still runs where it always did, below this lane's cards and intents.
    try:
        _conv_result = await _fp_conv.resolve(
            text, effective_user, session_id,
            channel="voice",
            router_decision=_router_decision,
            extra_ctx={"db": db, "panel_id": panel_id, "speaker_verified": _speaker_verified,
                       "scope_user": _scope_identity_user},
            phase="conversation",
        )
        if _conv_result is not None and getattr(_conv_result, "reply", ""):
            return await _answer_from_tier(_conv_result)
    except Exception as _conv_exc:
        logger.warning("voice/command conversation tiers failed (non-fatal): %s", _conv_exc)

    # ── STT snap (ZOE_STT_SNAP = off | shadow (default) | on; stt_snap.py) ─────
    # ONE misheard word of a command ("two on the light", "turn of the lights", "set a time for 5 minutes"): the conversation tiers
    # above missed, and stt_snap.decide runs only when no Skybridge / keyword matcher claims the words and the domain experts could
    # not act on them either (expert_may_claim) - so a turn a fast tier owns is never touched. A snap to a read or a low-risk write
    # (one light on/off, music play/pause, one list item, one new timer) continues as the snapped command, whose own receipt says
    # it back; any other write asks "Did you mean: ...?" (the pending-confirmation "yes" above runs it). shadow = log + struggle note.
    try:
        import stt_snap as _stt_snap

        _snap_mode = _stt_snap.mode()
        if _snap_mode != "off" and not _stt_snap.expert_may_claim(_router_decision) and _forget_route.decide(text) is None:
            _snap_decision = _stt_snap.decide(
                text, context=_speaker_sessions.sky_context(_VOICE_SESSIONS, panel_id, _slot_key) or None)
            _snap = _snap_decision.snap
            try:
                # the trial's denominators (counts only): every decision's reason, a snap's safety class, the mode
                from voice_metrics import voice_stt_snap_count
                voice_stt_snap_count.labels(reason=_snap_decision.reason,
                                            safety=_snap.safety if _snap is not None else "none",
                                            mode=_snap_mode).inc()
            except Exception:  # noqa: BLE001
                pass
            if _snap is not None:
                _snap_guest = effective_user in _GUEST_SENTINEL_USERS or _speaker_verified is False
                if _snap_mode == "on" and _speculation.bound_gate() is not None:
                    # a speculative turn (daemon verdict pending) neither asks nor changes its words before the verdict
                    await _speculation.await_commit("turn:stt_snap")
                if _snap_mode != "on":
                    _stt_snap.log_line(_snap, f"shadow_{_snap.safety}", guest=_snap_guest)
                    _stt_snap.note_struggle(_snap, f"shadow_{_snap.safety}", turn_text=text)
                elif _snap.safety == _stt_snap.CONFIRM:
                    _stt_snap.log_line(_snap, "asked", guest=_snap_guest)
                    _stt_snap.note_struggle(_snap, "asked", turn_text=text)
                    _PENDING_CONFIRMATIONS[panel_id] = {
                        "intent_name": "stt_snap",
                        "slots": {},
                        "stt_snap_text": _snap.text,
                        "stt_snap_intent": _snap.intent,
                        "stt_snap_from": _snap.from_hash,
                        "expire_at": time.monotonic() + _CONFIRM_TIMEOUT_S,
                        "session_id": session_id,
                        "user_id": effective_user,
                        "speaker": _confirm_speaker,
                    }
                    from types import SimpleNamespace as _SnapNS

                    try:
                        _snap_out = await _answer_from_tier(
                            _SnapNS(reply=_stt_snap.confirm_question(_snap), ui=None, domain="stt_snap", intent="confirm"),
                            intent="stt_snap_confirm")
                    except BaseException:
                        # the question was never heard: a later "yes" must not run a command nobody was asked about
                        _PENDING_CONFIRMATIONS.pop(panel_id, None)
                        raise
                    _snap_out["pending_confirmation"] = True
                    return _snap_out
                else:
                    _stt_snap.log_line(_snap, "acted", guest=_snap_guest)
                    text = _snap.text
                    _spacer.text = text
                    _turn_words_rewritten(text)   # still this spoken turn: one user row, counted once
                    _router_decision = await _stt_snap.route_for(text)
                    _stt_snap.note_struggle(_snap, "acted", turn_text=text)
    except Exception as _snap_exc:
        logger.warning("voice/command stt snap failed (non-fatal): %s", _snap_exc)

    _forget_out = await _claimed_forget()     # again: a confirmed or snapped command ("Did you mean ...?" - "yes") rewrote the words above
    if _forget_out is not None:
        return _forget_out

    # ── Device confirm guard (ZOE_DEVICE_CONFIRM_GUARD, default ON; device_confirm.py) ──
    # A quiet "turn on the light" heard as a sound-alike ("shone the lots", "two of the one"): nothing claims it, and the brain
    # answered a request nobody made (live 2026-11-06/07). At the PANEL, a short light-shaped transcript no matcher claims gets ONE
    # question ("Light on?"); a plain yes runs the real command through the STT-snap pending confirmation above (its words become
    # the command, so every gate below judges it and the resolver's receipt says it back). Never mid-conversation, never for a
    # caller who may not drive the house.
    try:
        import device_confirm as _dc

        if _dc.at_the_panel(caller) and _dc.enabled() and panel_id not in _PENDING_CONFIRMATIONS:
            _dc_ask = _dc.decide(text, router_decision=_router_decision, panel_key=panel_id,
                                 context=_speaker_sessions.sky_context(_VOICE_SESSIONS, panel_id, _slot_key) or None)
            if _dc_ask is not None:
                _dc_guest = effective_user in _GUEST_SENTINEL_USERS or _speaker_verified is False
                from panel_principal import home_control_refused as _dc_refused

                if _dc_refused("device_confirm"):
                    _dc.log_line(_dc_ask, "refused_home", guest=_dc_guest)
                else:
                    if _speculation.bound_gate() is not None:
                        await _speculation.await_commit("turn:device_confirm")
                    _dc.log_line(_dc_ask, "asked", guest=_dc_guest)
                    _PENDING_CONFIRMATIONS[panel_id] = {
                        "intent_name": "stt_snap",
                        "slots": {},
                        "stt_snap_text": _dc_ask.command,
                        "stt_snap_intent": _dc_ask.intent,
                        "stt_snap_from": "device_confirm",
                        "expire_at": time.monotonic() + _CONFIRM_TIMEOUT_S,
                        "session_id": session_id,
                        # a light at the panel needs the PANEL, not a member: an unverified ask is a guest's, so the same
                        # unverified voice's "yes" may answer it (a member id from the recent-user fallback would hold it forever)
                        "user_id": effective_user if _confirm_speaker else "voice-guest",
                        "speaker": _confirm_speaker,
                    }
                    from types import SimpleNamespace as _DcNS

                    try:
                        _dc_out = await _answer_from_tier(
                            _DcNS(reply=_dc_ask.question, ui=None, domain="device_confirm", intent="confirm"),
                            intent="device_confirm")
                    except BaseException:
                        # the question was never heard: a later "yes" must not switch a light nobody was asked about
                        _PENDING_CONFIRMATIONS.pop(panel_id, None)
                        raise
                    _dc_out["pending_confirmation"] = True
                    return _dc_out
    except Exception as _dc_exc:
        logger.warning("voice/command device confirm failed (non-fatal): %s", _dc_exc)

    _voice_processing_ack_sent = False
    if not stream:
        try:
            from pi_hybrid_production import (
                PiHybridProductionConfig,
                pi_hybrid_production_eligible,
                processing_cue_packet,
                try_pi_hybrid_production,
            )

            _pi_hybrid_config = PiHybridProductionConfig.from_env()
            _pi_hybrid_eligible, _pi_hybrid_reason = pi_hybrid_production_eligible(text, config=_pi_hybrid_config)
            if _pi_hybrid_eligible:
                _pi_cue = await processing_cue_packet(text=text)
                _ack_text = str(_pi_cue.get("text") or "").strip()
                if _ack_text:
                    try:
                        from push import broadcaster as _bc_pi_hybrid

                        await _bc_pi_hybrid.broadcast(_panel_channel(panel_id), "voice:responding", {
                            "panel_id": panel_id,
                            "text": _ack_text,
                            "processing_ack": True,
                            "source": "pi_hybrid_production",
                        })
                        _voice_processing_ack_sent = True
                    except Exception:
                        pass
                _pi_hybrid = await try_pi_hybrid_production(
                    text,
                    user_id=effective_user,
                    context_turns="",
                    config=_pi_hybrid_config,
                )
                if _pi_hybrid.get("accepted") and _pi_hybrid.get("response_text"):
                    reply_text = str(_pi_hybrid.get("response_text") or "")
                    if str(_pi_hybrid.get("intent") or "") == "list_show":
                        reply_text = _cap_voice_list_show_reply(reply_text)
                    _pi_audio = await synthesize({"text": reply_text}, caller=caller)
                    try:
                        from push import broadcaster as _bc_pi_done

                        await _bc_pi_done.broadcast(_panel_channel(panel_id), "voice:responding", {
                            "panel_id": panel_id,
                            "text": reply_text,
                            "pi_hybrid": True,
                        })
                        if str(_pi_hybrid.get("intent") or "") == "weather":
                            await _broadcast_weather_ui(panel_id, reply_text, turn_key=_turn_key, deliver_to=_deliver_to)
                        await _bc_pi_done.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
                    except Exception:
                        pass
                    await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                    _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                    return {
                        "ok": True,
                        "panel_id": panel_id,
                        "reply": reply_text,
                        "audio_base64": base64.b64encode(_pi_audio.body).decode("ascii"),
                        "content_type": _pi_audio.media_type,
                        "intent": str(_pi_hybrid.get("intent") or "pi_hybrid"),
                        "pi_hybrid": {
                            "accepted": True,
                            "reason": _pi_hybrid.get("reason"),
                            "intent_group": _pi_hybrid.get("intent_group"),
                            "agreement_kind": _pi_hybrid.get("agreement_kind"),
                            "processing_cue": {"available": bool(_pi_cue.get("available")), "text": _ack_text},
                        },
                    }
            elif _pi_hybrid_config.enabled:
                logger.debug("voice/command Pi hybrid production skipped: %s", _pi_hybrid_reason)
        except Exception as _pi_hybrid_exc:
            logger.debug("voice/command Pi hybrid failed open to existing voice route: %s", _pi_hybrid_exc)

    if not stream and not _voice_processing_ack_sent:
        try:
            from pi_hybrid_production import processing_cue_packet
            from push import broadcaster as _bc_voice_fallback

            _fallback_cue = await processing_cue_packet(text=text)
            _fallback_ack_text = str(_fallback_cue.get("text") or "").strip()
            if _fallback_ack_text:
                await _bc_voice_fallback.broadcast(_panel_channel(panel_id), "voice:responding", {
                    "panel_id": panel_id,
                    "text": _fallback_ack_text,
                    "processing_ack": True,
                    "source": "voice_command_fallback",
                })
        except Exception as _fallback_ack_exc:
            logger.debug("voice/command fallback processing acknowledgement failed: %s", _fallback_ack_exc)

    # Skybridge-first touch prototype: supported visual domains render as cards
    # on the single Skybridge surface instead of navigating to domain pages.
    try:
        from skybridge_service import resolve_skybridge_request

        _voice_entry = _VOICE_SESSIONS.get(panel_id, {})
        _skybridge_context = _speaker_sessions.sky_context(_VOICE_SESSIONS, panel_id, _slot_key) or {}
        _skybridge_user = _scope_identity_user or "guest"
        _sky_t0 = time.monotonic()
        # No db= here: voice_command runs as a detached task on the turn_stream
        # lane (raced since #1106), so the request-scoped connection can already
        # be back in the pool by now — asyncpg then rejects every query with
        # "connection has been released back to the pool" and the fast path
        # silently dies. resolve_skybridge_request acquires a fresh pooled
        # connection itself when db is omitted.
        # router_decision: the fast path DEFERS to the two-stage router — when the
        # router ran and said chat (or another domain), Skybridge may not claim
        # the turn; it falls through to the brain. Logged as SKYBRIDGE_GATE.
        # None (router off/failed) = no veto, today's behaviour. Flag:
        # ZOE_SKYBRIDGE_ROUTER_VETO (default on). Live over-claim 2026-09-28.
        _skybridge_result = await resolve_skybridge_request(
            text,
            _skybridge_user,
            context=_skybridge_context,
            router_decision=_router_decision,
            surface=panel_id,   # this panel: a list add made elsewhere never pre-empts its calendar re-ask (skybridge_service)
        )
        _sky_t_resolve = time.monotonic() - _sky_t0
        if _skybridge_result and _skybridge_result.get("auth_required"):
            _intent = _skybridge_result.get("intent") or {}
            try:
                from guest_policy import record_policy_decision as _record_guest_policy
                _record_guest_policy(
                    "auth_required",
                    surface="voice",
                    resource="skybridge",
                    action=f"{_intent.get('domain', 'unknown')}:{_intent.get('action', 'show')}",
                )
            except Exception as _policy_exc:
                logger.warning("voice/command skybridge auth policy record failed: %s", _policy_exc)
            try:
                return await _request_voice_identity_challenge(
                    panel_id=panel_id,
                    deliver_to=_deliver_to,
                    text=text,
                    session_id=session_id,
                    caller=caller,
                    reason="Skybridge needs to know who is speaking before showing personal data.",
                )
            except Exception as _auth_exc:
                logger.warning("voice/command skybridge auth challenge failed: %s", _auth_exc)
                _auth_fail_phrase = "Authentication is required before I can show that. I could not open the touch panel authentication screen just now."
                try:
                    _auth_fail_audio = await synthesize({"text": _auth_fail_phrase}, caller=caller)
                    _auth_fail_b64 = base64.b64encode(_auth_fail_audio.body).decode("ascii")
                    _auth_fail_type = _auth_fail_audio.media_type
                except Exception:
                    _auth_fail_b64 = None
                    _auth_fail_type = "audio/wav"
                return {
                    "ok": True,
                    "panel_id": panel_id,
                    "reply": _auth_fail_phrase,
                    "status": "auth_unavailable",
                    "audio_base64": _auth_fail_b64,
                    "content_type": _auth_fail_type,
                }
        if _skybridge_result and _skybridge_result.get("handled"):
            try:    # "what's the weather tomorrow" answered by Skybridge: "and in albany" next is the same question (weather_followup)
                if str((_skybridge_result.get("intent") or {}).get("domain") or "") == "weather":
                    import weather_followup as _wf_note

                    _wf_note.note(effective_user, session_id, text)
            except Exception:  # noqa: BLE001 - the note never breaks a turn
                pass
            _speaker_sessions.set_sky_context(_VOICE_SESSIONS, panel_id, _slot_key,
                                              _skybridge_result.get("skybridge_context") or {})
            _skybridge_reply = str(_skybridge_result.get("spoken_summary") or "Showing that in Skybridge.")
            _bcast_t0 = time.monotonic()
            # An AUTHORISED calendar / list read (a fresh PIN sign-in, the member's voice session, a named speaker) shows
            # its real rows on THIS panel (a private voice_card on the panel's own channel) - flag or no flag: "if I ask
            # what is on my calendar I want to see the results as well as hear them" (owner, 2026-10-13/14). The events
            # are spoken by the Skybridge answer itself. Delivered = no page-reloading navigate (it would wipe the card);
            # not delivered (no live socket) = nothing shown for a member's read. A guest has no real user here: no card.
            _vs_card_sent, _vs_scoped_read = 0, False
            if _real_user_or_none(_skybridge_user):
                # classify FIRST, apart from the card setup: a read that cannot be classified, or whose card cannot be
                # prepared, fails CLOSED - its card is dropped, never handed to the durable queue below
                _vs_kind_known = False
                try:
                    _sky_rd = _skybridge_result.get("intent") or {}
                    _vs_scoped_read = bool(_voice_session.private_read_kind(
                        skybridge=(_sky_rd.get("domain"), _sky_rd.get("action"))))
                    _vs_kind_known = True
                except Exception:  # noqa: BLE001 - unclassifiable: no card, no queue
                    _vs_scoped_read = True
                if _vs_scoped_read and _vs_kind_known:
                    try:
                        import voice_cards as _voice_cards

                        _vs_card_sent = await _voice_cards.push(
                            _voice_cards.from_skybridge(panel_id, str(_skybridge_user), _skybridge_result))
                    except Exception as _vs_card_exc:
                        logger.debug("voice/command private card failed (dropped, not queued): %s", type(_vs_card_exc).__name__)
            # a member's scoped read is shown panel-direct or not at all: its rows never wait in the durable queue
            if not _vs_card_sent and not _vs_scoped_read:
                await _broadcast_skybridge_ui(
                    panel_id,
                    _skybridge_result,
                    deliver_to=_deliver_to,
                    utterance=text,
                    turn_key=_turn_key,
                )
            _bcast_dt = time.monotonic() - _bcast_t0
            _synth_t0 = time.monotonic()
            # In stream mode, /turn_stream synthesizes the reply sentence-by-
            # sentence for fast first-audio, so skip the blocking full synth here
            # and hand back just the text (audio_base64=None).
            _skybridge_audio_b64: Optional[str] = None
            _skybridge_ct = "audio/wav"
            if not stream:
                _skybridge_audio = await synthesize({"text": _skybridge_reply}, caller=caller)
                _skybridge_audio_b64 = base64.b64encode(_skybridge_audio.body).decode("ascii")
                _skybridge_ct = _skybridge_audio.media_type
            logger.info("SKYBRIDGE TIMING resolve=%.2fs broadcast=%.2fs synth=%.2fs stream=%s reply=%s",
                        _sky_t_resolve, _bcast_dt, time.monotonic() - _synth_t0, stream, _utt_tag(_skybridge_reply))
            try:
                from push import broadcaster as _bc_sky
                await _bc_sky.broadcast(_panel_channel(panel_id), "voice:responding", {"panel_id": panel_id, "text": _skybridge_reply})
                await _bc_sky.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
            except Exception:
                pass
            await _schedule_voice_chat_save(session_id, text, _skybridge_reply, _skybridge_user, speaker_verified=_speaker_verified)
            _spawn_bg(_run_voice_memory_passes(text, _skybridge_reply, _skybridge_user, session_id, speaker_verified=_speaker_verified))
            return {
                "ok": True,
                "panel_id": panel_id,
                "reply": _skybridge_reply,
                "audio_base64": _skybridge_audio_b64,
                "content_type": _skybridge_ct,
                "intent": f"skybridge:{(_skybridge_result.get('intent') or {}).get('domain', 'unknown')}",
                "skybridge": True,
            }
        # ZOE_CALENDAR_REASK_CARRY (default off = {} as before): keep the calendar-read memo across this unclaimed turn
        from skybridge_service import unclaimed_turn_context as _sky_unclaimed_ctx
        _speaker_sessions.set_sky_context(_VOICE_SESSIONS, panel_id, _slot_key, _sky_unclaimed_ctx(_skybridge_context))
    except Exception as _skybridge_exc:
        # Surfaced at warning (was debug): when this fires the turn falls through to
        # the legacy intent path, which is the silent bounce-to-domain-page behavior.
        logger.warning("voice/command skybridge fast path failed (non-fatal): %s", _skybridge_exc)

    # A private READ the Skybridge did not answer (reminders; a calendar / list ask it was vetoed on) still SHOWS its
    # rows when the turn is authorised for that member (fresh PIN sign-in, voice session, named speaker) - read in the
    # background, so whichever lane speaks the answer is not delayed.
    if _has_scope_identity:
        try:
            from intent_router import detect_intent as _detect_rd

            _rd_intent = _detect_rd(text, log_miss=False)
            _rd_kind = _voice_session.private_read_kind(intent_name=_rd_intent.name if _rd_intent else None)
            if _rd_kind:
                import voice_cards as _voice_cards_rd

                async def _push_read_card(_k: str = _rd_kind, _u: str = str(_scope_identity_user)) -> None:
                    await _voice_cards_rd.push(await _voice_cards_rd.for_read(panel_id, _u, _k, text))

                _spawn_bg(_push_read_card())
        except Exception as _rd_exc:
            logger.debug("voice/command private read card failed (non-fatal): %s", _rd_exc)

    # Fallback audio used when any part of the pipeline fails — panel never goes silent. A one-variant sentinel in
    # voice_phrases.json ("turn_failed"): samantha_bar and struggle_signals read it as "the brain did not answer".
    _FALLBACK_PHRASE = _vp.say("turn_failed")

    async def _make_fallback_audio() -> tuple[Optional[str], str]:
        try:
            fb_resp = await synthesize({"text": _FALLBACK_PHRASE}, caller=caller)
            return base64.b64encode(fb_resp.body).decode("ascii"), fb_resp.media_type
        except Exception:
            return None, "audio/wav"

    # ── Voice confirmation gate: intercept write intents before sending to LLM ──
    # Detect intent locally and if it's a write intent, speak back parsed data and
    # wait for 'yes/confirm' from the user before actually executing.
    try:
        from intent_router import detect_and_extract_intent as _detect_async
        from conversation_context import ConversationContext as _CC
        _t_scope_start = time.monotonic()
        if _slot_key is not None:
            # per-speaker: this speaker's own "it / that", plus the panel's household just-now item for the resolver only
            _ctx = _speaker_sessions.turn_context(_VOICE_SESSIONS, panel_id, _slot_key)
        else:
            _voice_entry = _VOICE_SESSIONS.get(panel_id, {})
            _ctx = _voice_entry.get("context") or _CC()
            _voice_entry["context"] = _ctx
            if panel_id not in _VOICE_SESSIONS:
                _VOICE_SESSIONS[panel_id] = _voice_entry
        _quick_intent = await _detect_async(text, effective_user, context=_ctx)
        if _quick_intent:
            _ctx.activate(_quick_intent.name, getattr(_quick_intent, "slots", {}), text)
            if panel_id:      # this panel's voice is one conversation: "cancel that" reaches the reminder IT just made, no other's
                _quick_intent.conversation = f"panel:{panel_id}"
        # (Removed Tier-0.5 LLM classifier.) It produced 0 hits across 7 days of
        # live logs and 0 non-None returns over 41 real missed utterances, while
        # costing a ~1.5s LLM call on every short missed utterance. The Tier-1
        # semantic_router + Tier-1.5 expert_dispatch now cover this ground, so a
        # detect_intent miss falls straight through to them / the brain.
        _quick_intent_name = _quick_intent.name if _quick_intent else None
        try:
            from voice_metrics import voice_stage_seconds, voice_intent_hit_count
            voice_stage_seconds.labels(stage="scope").observe(time.monotonic() - _t_scope_start)
            voice_intent_hit_count.labels(
                intent=(_quick_intent.name if _quick_intent else "none"),
            ).inc()
        except Exception:
            pass
        if _quick_intent and _quick_intent.name in _CONFIRM_INTENTS:
            # User-scoped intents must go through PIN challenge first.
            try:
                from voice_scope import classify as _vscope_pre
                _quick_scope = _vscope_pre(text, _quick_intent)
                if _quick_scope.scope == "user_scoped" and not _has_scope_identity:
                    _quick_intent = None
            except Exception:
                pass


        if _quick_intent and _quick_intent.name == "people_introduce":
            try:
                intro_name = (_quick_intent.slots or {}).get("name", "").strip()
                if intro_name:
                    person_id = await _handle_introduce_intent(
                        intro_name, effective_user, panel_id, session_id, _turn_key, db
                    )
                    reply_text = (
                        f"Hi {intro_name}, I'm Zoe. So nice to meet you! "
                        f"What do you do for work, or what are you passionate about?"
                    )
                    _INTRO_STATE[panel_id] = {
                        "person_id": person_id,
                        "person_name": intro_name,
                        "step": 0,
                        "expires": time.monotonic() + 120,
                    }
                    _intro_audio = await synthesize({"text": reply_text}, caller=caller)
                    await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                    _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                    return {
                        "ok": True,
                        "panel_id": panel_id,
                        "reply": reply_text,
                        "audio_base64": base64.b64encode(_intro_audio.body).decode("ascii"),
                        "content_type": _intro_audio.media_type,
                        "intent": "people_introduce",
                        "person_id": person_id,
                    }
            except Exception as _intro_exc:
                logger.warning("voice/command people_introduce failed: %s", _intro_exc)

        if _quick_intent and _quick_intent.name == "list_add":
            # Show the shopping list action-form panel with the item pre-filled.
            # The panel's Done button POSTs to /api/ui/panel/form/confirm which
            # then adds all confirmed items to the list.
            _allow_quick_list = True
            try:
                from voice_scope import classify as _vscope_list
                _list_scope = _vscope_list(text, _quick_intent)
                if _list_scope.scope == "user_scoped" and not _has_scope_identity:
                    _allow_quick_list = False
            except Exception:
                pass
            if _allow_quick_list:
                # The head is the authority over every keyword claim (INTENT_GATE): this legacy panel path had no gate, so
                # a turn the router sent to memory/chat was still claimed here and its whole sentence stored (live
                # 2026-10-12, after SKYBRIDGE_GATE had already vetoed it).
                try:
                    import fast_tiers as _ft_list_gate

                    if not _ft_list_gate.keyword_intent_allowed("list_add", text, lane="voice"):
                        _allow_quick_list = False
                except Exception:
                    pass
            if _allow_quick_list and not str((_quick_intent.slots or {}).get("item", "")).strip() and not _panel_is_live(panel_id):
                # Nothing to add and no live panel to show the list on: the brain asks what to add, in words.
                _allow_quick_list = False
            if _allow_quick_list:
                try:
                    slots = _quick_intent.slots or {}
                    _item_text = str(slots.get("item", "")).strip()
                    _list_type = str(slots.get("list_type", "shopping"))
                    _list_title = "Shopping List" if _list_type == "shopping" else f"{_list_type.title()} List"

                    if _item_text and (not _panel_is_live(panel_id) or not str(slots.get("list_type") or "").strip()
                                       or slots.get("list_phrase")):
                        # Nobody can tap Done on a panel that is not rendering: do the add NOW and say what really
                        # happened ("Added …", or that it did not work) - never "check the panel".
                        # A list the user NAMED ("my pharmacy list", "the christmas shopping list") goes straight to the executor:
                        # it adds to that list or ASKS - the shopping-list form must never stand in for it (QA 2026-11-06).
                        from intent_router import execute_intent as _exec_list_direct

                        reply_text = (await _exec_list_direct(_quick_intent, effective_user)) or (
                            "I couldn't add that just now. Want me to try again?")
                        _list_audio = await synthesize({"text": reply_text}, caller=caller)
                        await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                        _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                        return {
                            "ok": True,
                            "panel_id": panel_id,
                            "reply": reply_text,
                            "audio_base64": base64.b64encode(_list_audio.body).decode("ascii"),
                            "content_type": _list_audio.media_type,
                            "intent": "list_add",
                        }

                    # Pre-load existing non-completed items so the panel shows the full list.
                    _existing_list_items: list = []
                    try:
                        from database import get_db as _get_db_prefill
                        _norm_lt = _list_type.replace("_todos", "") if "_todos" in _list_type else _list_type
                        async for _pdb in _get_db_prefill():
                            _lc = await _pdb.execute(
                                """SELECT id FROM lists
                                   WHERE list_type = ? AND deleted = 0
                                     AND (visibility = 'family' OR user_id = ?)
                                   ORDER BY updated_at DESC LIMIT 1""",
                                (_norm_lt, effective_user),
                            )
                            _lr = await _lc.fetchone()
                            if _lr:
                                _ic = await _pdb.execute(
                                    """SELECT text FROM list_items
                                       WHERE list_id = ? AND deleted = 0 AND completed = 0
                                       ORDER BY sort_order, created_at""",
                                    (_lr["id"],),
                                )
                                _irs = await _ic.fetchall()
                                _existing_list_items = [
                                    r["text"] for r in _irs if r and r["text"]
                                ]
                            break
                    except Exception as _pf_exc:
                        logger.debug("voice list prefill fetch failed (non-fatal): %s", _pf_exc)

                    # Place the new item first, then existing items (deduped).
                    if _item_text:
                        _prefill_items = [_item_text] + [
                            i for i in _existing_list_items if i != _item_text
                        ]
                    else:
                        _prefill_items = list(_existing_list_items)

                    _list_form_data = {
                        "list_name": _list_type,
                        "items": _prefill_items,
                        "item": _item_text,
                        # Flag so confirm endpoint knows which item is the new addition.
                        "new_item": _item_text,
                    }
                    _form_live = _panel_can_see(panel_id)
                    reply_text = _list_add_reply_text(_item_text, _prefill_items, _form_live)
                    # Dead panel: queue NO form. The reply says nothing was added, and a form
                    # that surfaced later would let a stale Done add it after the person asked again.
                    if _form_live:
                        await _broadcast_action_form_panel(
                            panel_id=panel_id,
                            deliver_to=_deliver_to,
                            panel_type="shopping_list",
                            data=_list_form_data,
                            title=_list_title,
                            turn_key=_turn_key,
                            owner_user_id=effective_user,
                        )
                    _list_audio = await synthesize({"text": reply_text}, caller=caller)
                    await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                    _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                    return {
                        "ok": True,
                        "panel_id": panel_id,
                        "reply": reply_text,
                        "audio_base64": base64.b64encode(_list_audio.body).decode("ascii"),
                        "content_type": _list_audio.media_type,
                        "intent": "list_add",
                        "action_panel": "shopping_list",
                    }
                except Exception as _list_exc:
                    logger.warning("voice/command list_add panel failed: %s", _list_exc)
        if _quick_intent and _quick_intent.name == "calendar_create":
            # Show the interactive action-form panel so the user can verify / edit
            # the extracted slots before the event is created. The panel's Confirm
            # button POSTs to /api/ui/panel/form/confirm which executes the intent.
            _allow_quick_calendar = True
            try:
                from voice_scope import classify as _vscope_cal
                _cal_scope = _vscope_cal(text, _quick_intent)
                if _cal_scope.scope == "user_scoped" and not _has_scope_identity:
                    _allow_quick_calendar = False
            except Exception:
                pass
            if _allow_quick_calendar:
                try:
                    import fast_tiers as _ft_cal_gate

                    if not _ft_cal_gate.keyword_intent_allowed("calendar_create", text, lane="voice"):
                        _allow_quick_calendar = False
                except Exception:
                    pass
            if _allow_quick_calendar and not _panel_is_live(panel_id):
                _cal_slots = _quick_intent.slots or {}
                if not ((_cal_slots.get("title") or _cal_slots.get("event")) and _cal_slots.get("time")):
                    # A Confirm button nobody can see cannot collect the missing title/time: the brain asks, in words.
                    _allow_quick_calendar = False
            if _allow_quick_calendar:
                try:
                    import datetime as _dt
                    from intent_router import _parse_date, _parse_time
                    slots = _quick_intent.slots or {}
                    if (slots.get("title") or slots.get("event")) and slots.get("time") and not _panel_is_live(panel_id):
                        # Title and time are known and the panel cannot show a Confirm button: book it now and read back
                        # what was booked (the executor names the day and the time), or say it did not work.
                        from intent_router import execute_intent as _exec_cal_direct

                        reply_text = (await _exec_cal_direct(_quick_intent, effective_user)) or (
                            "I couldn't add that to your calendar just now. Want me to try again?")
                        _cal_audio = await synthesize({"text": reply_text}, caller=caller)
                        await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                        _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                        return {
                            "ok": True,
                            "panel_id": panel_id,
                            "reply": reply_text,
                            "audio_base64": base64.b64encode(_cal_audio.body).decode("ascii"),
                            "content_type": _cal_audio.media_type,
                            "intent": "calendar_create",
                        }
                    _date_raw = slots.get("date", "")
                    _time_raw = slots.get("time", "")
                    _parsed_date = (_parse_date(_date_raw) if _date_raw else None) or _dt.date.today().isoformat()
                    _parsed_time = (_parse_time(_time_raw) if _time_raw else "") or ""
                    _cal_form_data = {
                        "title": slots.get("title") or slots.get("event") or "",
                        "date": _parsed_date,
                        "time": _parsed_time,
                        "duration": slots.get("duration") or "",
                        "category": slots.get("category") or "general",
                        "location": slots.get("location") or "",
                        "notes": slots.get("notes") or "",
                    }
                    _form_live = _panel_can_see(panel_id)
                    reply_text = _calendar_form_reply_text(
                        str(_cal_form_data["title"] or ""), str(_parsed_date), str(_parsed_time or ""),
                        _form_live,
                    )
                    if _form_live and _pec.enabled():
                        # The just-added card: saved NOW for the requester, "Added: ...", and the card shows it while Zoe keeps
                        # listening (the daemon's follow-up window); a typed turn's card closes after a few seconds.
                        _card_mark = _pic.seen(effective_user)      # before the first await
                        # the daemon's one id per utterance: its retry of a failed stream is the SAME save, never a second event
                        _card_utt = (payload or {}).get("utt_id")
                        _card_key = (f"utt:{panel_id}:{effective_user}:{_card_utt}"
                                     if isinstance(_card_utt, str) and _card_utt else _turn_key)
                        _added = await _pic.add(
                            _pec.KIND, panel_id, effective_user,
                            {"slots": slots, "date": str(_parsed_date), "time": str(_parsed_time or ""),
                             "date_said": bool(_date_raw and _parse_date(_date_raw)), "time_said": bool(_parsed_time)},
                            turn_key=_card_key, listening=_t_turn_start is not None,
                            utt=_card_utt if isinstance(_card_utt, str) else "")
                        reply_text = _added.line
                        _cal_audio = await synthesize({"text": reply_text}, caller=caller)
                        _card_title = _cal_form_data.get("title")
                        if _added.forgotten or _pic.forgot_since(_card_mark, _added.line, _card_title):
                            # a forget overtook the save or the line: none of the item's words are said or shown
                            if not _added.forgotten:
                                reply_text = _pic.OK_LINE
                                _cal_audio = await synthesize({"text": reply_text}, caller=caller)
                        elif _added.card_id:
                            _pic.shown(_added.card_id, spoken_s=_pic.audio_seconds(_cal_audio.body, reply_text))
                        # ... and the turn is not stored when the forget is about it: a member erase, or a forget of something the
                        # event's title or the turn's words name (no such forget moves an erase generation, so the memory passes'
                        # gate would not catch it, and the chat save has none). An unrelated forget keeps it.
                        if (_added.forgotten or _pic.forgot_since(_card_mark, text, _card_title)) \
                                and await _pic.forget_touches(_card_mark, (text, _card_title)):
                            return {
                                "ok": True, "panel_id": panel_id, "reply": reply_text,
                                "audio_base64": base64.b64encode(_cal_audio.body).decode("ascii"),
                                "content_type": _cal_audio.media_type,
                            }
                    else:
                        if _form_live:   # dead panel: no form queued (the reply says nothing was saved)
                            await _broadcast_action_form_panel(
                                panel_id=panel_id,
                                deliver_to=_deliver_to,
                                panel_type="calendar_event",
                                data=_cal_form_data,
                                title="New Calendar Event",
                                turn_key=_turn_key,
                                owner_user_id=effective_user,
                            )
                        _cal_audio = await synthesize({"text": reply_text}, caller=caller)
                    await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                    _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                    return {
                        "ok": True,
                        "panel_id": panel_id,
                        "reply": reply_text,
                        "audio_base64": base64.b64encode(_cal_audio.body).decode("ascii"),
                        "content_type": _cal_audio.media_type,
                        "intent": "calendar_create",
                        "action_panel": "calendar_event",
                    }
                except Exception as _cal_exc:
                    logger.warning("voice/command calendar_create panel failed: %s", _cal_exc)
        # reminder_cancel is "cancel that" right after a reminder was set (conversation_context); its executor always answers.
        # reminder_correct ("No, four", detected only with ZOE_REMINDER_CORRECTION on) edits that reminder; it always answers.
        if _quick_intent and (_quick_intent.name in ("reminder_create", "reminder_correct") or (
                _quick_intent.name == "reminder_cancel" and (getattr(_quick_intent, "slots", None) or {}).get("after") == "reminder_create")):
            _allow_quick_reminder = True
            try:
                from voice_scope import classify as _vscope_rem
                _rem_scope = _vscope_rem(text, _quick_intent)
                if (_rem_scope.scope == "user_scoped" or _quick_intent.name == "reminder_correct") and not _has_scope_identity:
                    _allow_quick_reminder = False      # (a correction edits a member's reminder: an identity, as for the create)
            except Exception:
                pass
            if _allow_quick_reminder:
                try:
                    from intent_router import execute_intent as _exec_rem
                    _rem_reply = await _exec_rem(_quick_intent, effective_user)
                    if _rem_reply:
                        reply_text = _rem_reply
                    else:      # no confirmation came back: never claimed as set (nothing was written - see the executor)
                        from reminder_service import SPOKEN as _rem_spoken
                        reply_text = _rem_spoken["create_not_saved"]
                    await _broadcast_reminder_ui(panel_id=panel_id, summary=reply_text, turn_key=_turn_key, durable=True, deliver_to=_deliver_to)   # durable as on main, whatever the executor answered
                    _rem_audio = await synthesize({"text": reply_text}, caller=caller)
                    await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
                    _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))
                    return {
                        "ok": True,
                        "panel_id": panel_id,
                        "reply": reply_text,
                        "audio_base64": base64.b64encode(_rem_audio.body).decode("ascii"),
                        "content_type": _rem_audio.media_type,
                        "intent": _quick_intent.name,
                    }
                except Exception as _rem_exc:
                    logger.warning("voice/command quick %s failed: %s", _quick_intent.name, _rem_exc)
        if _quick_intent and _quick_intent.name == "people_search" and _scope_identity_user:
            # Contacts READS ("list my contacts", "who is Percival", "how many contacts do I have") are answered from the contacts by
            # the SAME executor chat uses, not guessed by the 4B: the lookup is a deterministic read of the speaker's own rows. Only
            # for an identified speaker (the rows are personal), only through the head's veto (S1: "who is flying in on Thursday" is
            # not a contacts lookup), and only when it FOUND something or the list is the answer: "I don't have anyone called ..."
            # is not said here, because the brain also holds what was said about that person in conversation.
            try:
                import fast_tiers as _ft_people

                if _ft_people.keyword_intent_allowed("people_search", text, lane="voice"):
                    from intent_router import execute_intent as _exec_people
                    _people_reply = ((await _exec_people(_quick_intent, _scope_identity_user)) or "").strip()
                    if _people_reply and not _people_reply.lower().startswith(("i don't have", "i'm not sure who")):
                        # the shared reply path: speaks, pushes voice:responding + voice:done, saves, runs the memory passes
                        from types import SimpleNamespace as _NS

                        _people_out = await _answer_from_tier(
                            _NS(reply=_people_reply, ui=None, domain="people", intent="search"), intent="people_search")
                        await _open_contacts_screen(panel_id, text, turn_key=_turn_key, deliver_to=_deliver_to)   # flag-dark; navigation phrases only
                        return _people_out
                    # An empty book (or a declined lookup) still OPENS the screen for "show me my contacts"; the turn then takes
                    # its ordinary path for the words. Flag-dark and navigation phrases only, like above.
                    await _open_contacts_screen(panel_id, text, turn_key=_turn_key, deliver_to=_deliver_to)
            except Exception as _people_exc:
                logger.warning("voice/command people_search failed: %s", _people_exc)
        if _quick_intent and _quick_intent.name in _CONFIRM_INTENTS:
            slots = _quick_intent.slots or {}
            # Build a human-readable confirmation phrase.
            _phrases = {
                "calendar_create": lambda s: f"Add a calendar event: {s.get('title', 'untitled')}"
                    + (f" on {s.get('date', '')}" if s.get("date") else "")
                    + (f" at {s.get('time', '')}" if s.get("time") else "")
                    + ". Shall I confirm?",
                "list_add": lambda s: f"Add '{s.get('item', 'item')}' to "
                    + ("your shopping list" if s.get("list_type") == "shopping"
                       else f"your {s.get('list_type', 'shopping').replace('_', ' ')} list")
                    + ". Shall I confirm?",
                "reminder_create": lambda s: f"Set a reminder: {s.get('title', s.get('text', 'reminder'))}. Shall I confirm?",
                "note_create": lambda s: "Create a new note. Shall I confirm?",
                "journal_create": lambda s: "Create a journal entry. Shall I confirm?",
                "transaction_create": lambda s: f"Record a transaction of {s.get('amount', '')}. Shall I confirm?",
                "people_create": lambda s: _cc_confirm_create(s.get("name", ""), s.get("relationship")),
            }
            _gen = _phrases.get(_quick_intent.name)
            confirm_phrase = _gen(slots) if _gen else f"Confirm this action: {_quick_intent.name}?"
            _PENDING_CONFIRMATIONS[panel_id] = {
                "intent_name": _quick_intent.name,
                "slots": slots,
                "expire_at": time.monotonic() + _CONFIRM_TIMEOUT_S,
                "session_id": session_id,
                "user_id": effective_user,
                "speaker": _confirm_speaker,
            }
            try:
                audio_resp = await synthesize({"text": confirm_phrase}, caller=caller)
                audio_b64_confirm = base64.b64encode(audio_resp.body).decode("ascii")
                ct_confirm = audio_resp.media_type
            except Exception:
                audio_b64_confirm = None
                ct_confirm = "audio/wav"
            try:
                from push import broadcaster as _bc_pend
                await _bc_pend.broadcast(_panel_channel(panel_id), "voice:responding", {
                    "panel_id": panel_id,
                    "text": confirm_phrase[:200],
                })
                await _bc_pend.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
            except Exception:
                pass
            return {"ok": True, "panel_id": panel_id, "reply": confirm_phrase,
                    "pending_confirmation": True,
                    "audio_base64": audio_b64_confirm, "content_type": ct_confirm}
    except Exception as exc:
        logger.debug("voice confirmation pre-check failed (non-fatal): %s", exc)

    # ── Pass 2e A7: public-intent short-circuit ─────────────────────────────
    # If intent_router already has a direct answer (time, date, timer, recipe)
    # we skip the LLM entirely — TTS the answer straight from execute_intent.
    # This gives <=500ms first-audio-byte for the most common "quick query" phrases.
    from guest_policy import (
        PUBLIC_HOUSEHOLD_INTENTS as _PUBLIC_VOICE_INTENTS,
        can_use_voice_intent as _can_use_voice_intent,
        record_policy_decision as _record_guest_policy,
    )
    _voice_policy_user = {
        "user_id": _scope_identity_user or "guest",
        "role": "user" if _has_scope_identity else "guest",
    }
    try:
        from intent_router import detect_intent as _detect_pub, execute_intent as _exec_pub
        _pub_intent = _detect_pub(text, log_miss=False)
        if _pub_intent is not None and _pub_intent.name not in ("reminder_create", "acknowledgement"):
            # "yes please, 2:45" answering Zoe's own reminder offer is NOT a time question: skip the fast tier so the
            # brain (which has the conversation) acts on the offer. Flag-gated; unknown/expired offer never binds.
            try:
                from intent_router import reminder_offer_reply_text as _rem_offer_reply

                if await _rem_offer_reply(text, effective_user, session_id=session_id):
                    _pub_intent = None
            except Exception:
                pass
        # A bare "thank you" / "cheers" / "ok" is a social micro-reply: no data, no policy question, no brain round-trip (live
        # 2026-10-23: "Thank you" was classified `acknowledgement` here and still went to the brain, which answered "I'm Zoe.").
        # It is not in the capability matrix, so it skips the matrix lookup. An "ok" that ACCEPTS Zoe's last offer is not a bare
        # acknowledgement: it falls through to the brain, which has the conversation (the same rule the chat lane applies).
        _pub_social_ack = bool(_pub_intent and _pub_intent.name == "acknowledgement")
        if _pub_social_ack:
            try:
                from intent_router import ack_answers_offer as _ack_answers_offer
                _ack_prev = None
                if (_pub_intent.slots or {}).get("kind") == "ack":
                    # THIS voice session's last reply (never the member's latest across sessions); unknown (a guest's turns
                    # are not saved, or no reply yet) means the brain decides - it has the conversation.
                    _ack_prev = await _session_last_reply(session_id)
                if (_ack_prev is None and (_pub_intent.slots or {}).get("kind") == "ack") or await _ack_answers_offer(
                        _pub_intent, effective_user, previous=_ack_prev):
                    _pub_social_ack = False
                    _pub_intent = None
            except Exception:
                _pub_social_ack = False
                _pub_intent = None
        if _pub_intent and (_pub_social_ack or _pub_intent.name in _PUBLIC_VOICE_INTENTS):
            # Detached-task safety (see identity block above): run the auth check on a
            # dedicated connection, never the released request `db`. Fail closed.
            try:
                if _pub_social_ack:
                    _pub_allowed = True
                else:
                    from db_pool import get_db_ctx as _get_db_ctx
                    async with _get_db_ctx() as _authconn:
                        _pub_allowed = await _can_use_voice_intent(_authconn, _voice_policy_user, _pub_intent.name)
            except Exception:
                # Dedicated conn unavailable: on the awaited path the request db is valid;
                # on the detached path it fails → fail closed (deny).
                try:
                    _pub_allowed = await _can_use_voice_intent(db, _voice_policy_user, _pub_intent.name)
                except Exception:
                    logger.warning("voice auth (public) failed on both conns intent=%s", _pub_intent.name)
                    _pub_allowed = False
            if not _pub_allowed:
                _record_guest_policy(
                    "blocked",
                    surface="voice",
                    resource="intent_fast",
                    action=_pub_intent.name,
                )
                _blocked_phrase = "That request is not available in the current role."
                _blocked_audio = await synthesize({"text": _blocked_phrase}, caller=caller)
                return {
                    "ok": True,
                    "panel_id": panel_id,
                    "reply": _blocked_phrase,
                    "audio_base64": base64.b64encode(_blocked_audio.body).decode("ascii"),
                    "content_type": _blocked_audio.media_type,
                    "status": "role_blocked",
                }
            _pub_reply = await _exec_pub(_pub_intent, effective_user if effective_user != "family-admin" else "guest")
            if _pub_reply:
                if _pub_intent.name == "weather":
                    await _broadcast_weather_ui(panel_id, _pub_reply, turn_key=_turn_key, deliver_to=_deliver_to)
                if _pub_intent.name in {"calendar_show", "daily_briefing"}:
                    await _broadcast_calendar_ui(panel_id, _pub_reply, turn_key=_turn_key, deliver_to=_deliver_to)
                try:
                    from voice_metrics import voice_stage_seconds, voice_turn_count, voice_intent_hit_count
                    voice_stage_seconds.labels(stage="llm_first_token").observe(0.0)
                    voice_intent_hit_count.labels(intent=_pub_intent.name).inc()
                    voice_turn_count.labels(outcome="ok", path="intent_fast").inc()
                except Exception:
                    pass
                try:
                    from push import broadcaster as _bc_pub
                    await _bc_pub.broadcast(_panel_channel(panel_id), "voice:responding", {"panel_id": panel_id, "text": _pub_reply})
                except Exception:
                    pass
                _pub_audio_resp = await synthesize({"text": _pub_reply}, caller=caller)
                _pub_audio_b64 = base64.b64encode(_pub_audio_resp.body).decode("ascii")
                try:
                    from push import broadcaster as _bc_pub2
                    await _bc_pub2.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
                except Exception:
                    pass
                try:
                    from voice_metrics import voice_stage_seconds
                    voice_stage_seconds.labels(stage="tts_first_byte").observe(time.monotonic() - _t_cmd_start)
                    voice_stage_seconds.labels(stage="total").observe(time.monotonic() - _t_cmd_start)
                except Exception:
                    pass
                _record_guest_policy(
                    "guest_allowed" if not _has_scope_identity else "auth_ok",
                    surface="voice",
                    resource="intent_fast",
                    action=_pub_intent.name,
                )
                await _schedule_voice_chat_save(session_id, text, _pub_reply, effective_user, speaker_verified=_speaker_verified)
                _spawn_bg(_run_voice_memory_passes(text, _pub_reply, effective_user, session_id, speaker_verified=_speaker_verified))
                return {
                    "ok": True, "panel_id": panel_id,
                    "reply": _pub_reply,
                    "audio_base64": _pub_audio_b64,
                    "content_type": _pub_audio_resp.media_type,
                    "intent": _pub_intent.name,
                }
    except Exception as _pub_exc:
        logger.warning("voice/command public-intent check failed: %s", _pub_exc)

    # Weather fallback: if public-intent short-circuit failed for any reason,
    # still resolve weather deterministically instead of dropping to generic LLM text.
    try:
        from intent_router import detect_intent as _detect_weather_fb, execute_intent as _exec_weather_fb
        _weather_fb_intent = _detect_weather_fb(text, log_miss=False)
        if _weather_fb_intent and _weather_fb_intent.name == "weather":
            _weather_fb_reply = await _exec_weather_fb(
                _weather_fb_intent,
                effective_user if effective_user != "family-admin" else "guest",
            )
            if _weather_fb_reply:
                await _broadcast_weather_ui(panel_id, _weather_fb_reply, turn_key=_turn_key, deliver_to=_deliver_to)
                _weather_fb_audio = await synthesize({"text": _weather_fb_reply}, caller=caller)
                await _schedule_voice_chat_save(session_id, text, _weather_fb_reply, effective_user, speaker_verified=_speaker_verified)
                _spawn_bg(_run_voice_memory_passes(text, _weather_fb_reply, effective_user, session_id, speaker_verified=_speaker_verified))
                return {
                    "ok": True,
                    "panel_id": panel_id,
                    "reply": _weather_fb_reply,
                    "audio_base64": base64.b64encode(_weather_fb_audio.body).decode("ascii"),
                    "content_type": _weather_fb_audio.media_type,
                    "intent": "weather",
                }
    except Exception as _weather_fb_exc:
        logger.warning("voice/command weather fallback failed: %s", _weather_fb_exc)

    # ── Tier-1.5: router → domain-expert dispatch ────────────────────────────
    # Every deterministic fast-path above MISSED. If the semantic router was
    # confident about a domain, fulfill it via the existing handlers instead of
    # dropping to the slow general brain. Shadow by default (logs, returns None);
    # only ZOE_EXPERT_MODE=active + an allow-listed domain actually fulfills.
    try:
        import fast_tiers as _fp
        # Channel-agnostic deterministic core (shared with chat/LiveKit/Telegram).
        # channel="voice" runs the shared Tier-0 read shortcut, but only for the
        # public/idempotent reads (weather/time/date/list/calendar); user-scoped
        # reads are deferred (profile `tier0_defer_intents`) so the B3/B4 scope gate
        # below stays authoritative. The richer public-intent path above already
        # caught the household-safe reads, so Tier-0 here mainly backstops them.
        # Reuse the router decision from the shadow log and keep the dispatch ctx
        # identical via extra_ctx (db/panel_id).
        # NOTE: extra_ctx["db"] is inert — fast_tiers.dispatch never reads it and the
        # downstream execute_intent/store_fact open their own connections (audited
        # 2026-07-09). Left as-is (harmless dead-pass); do NOT rely on it for queries.
        # phase="domain": the conversation tiers (distress, provenance, feedback, correction, remember, ...) already ran at the top
        # of the turn (`_voice_conversation_tiers`), in chat's order, before this lane's own cards and keyword intents.
        _xresult = await _fp.resolve(
            text, effective_user, session_id,
            channel="voice",
            router_decision=_router_decision,
            extra_ctx={"db": db, "panel_id": panel_id, "speaker_verified": _speaker_verified},
            phase="domain",
        )
        if _xresult is not None:
            return await _answer_from_tier(_xresult)
    except Exception as _xd_exc:
        logger.warning("voice/command expert dispatch failed (non-fatal): %s", _xd_exc)

    # ── Pass 3 B3/B4: scope gate + PIN challenge (`_scope_gate`, above) ─────
    _scope_answer = await _scope_gate(_pub_intent if "_pub_intent" in dir() else _UNREAD_INTENT)
    if _scope_answer is not None:
        return _scope_answer

    # Forward to chat pipeline.
    reply_text = ""
    audio_b64: Optional[str] = None
    content_type = "audio/wav"

    try:
        t_chat_start = time.monotonic()

        # ── A4 (Pass 2c): in-process streaming + F3 identity fix ──────────
        # Previously we did an httpx.post -> /api/chat/?stream=false, which
        #   (a) paid TCP+JSON serialization cost twice,
        #   (b) silently dropped `identified_user_id` because chat.py never
        #       reads that field (Pass 0 finding), causing every identified
        #       turn to resolve to the device-token's user (family-admin).
        # We now call run_zoe_agent_streaming directly:
        #   * user_id is passed explicitly -> memory writes, MemPalace reads,
        #     transaction rows, etc. all land under the right user.
        #   * token_budget is the same tight voice budget.
        #   * Streaming tokens are accumulated so that Pass 2b can hand the
        #     sentence-buffered stream to Kokoro.create_stream() and bring
        #     first-audio-byte latency down further.
        from brain_dispatch import brain_streaming  # zoe-core by default

        voice_timeout = float(os.environ.get("ZOE_VOICE_CHAT_TIMEOUT_S", "20"))
        _t_first_token: Optional[float] = None

        if stream:
            # Stream mode: emit chunks as soon as sentence boundaries appear.
            async def _generate_voice_stream():
                from push import broadcaster as _bc_stream
                import json as _json

                nonlocal _t_first_token

                chunk_index = 0
                token_buf = ""
                full_reply_parts: list[str] = []
                _pc_tools: list[str] = []  # tools the brain started this turn (panel_compose: a state-changing tool turn gets no composed card)
                _pc_on = _panel_compose.enabled()  # the one flag read: with it off the sentinel parse below never runs
                _t_first_audio: Optional[float] = None
                # Set once the brain kwargs were prepared (the packet itself
                # may be lazy — see _voice_brain_kwargs): the VOICE TIMING line
                # is emitted in the finally below for every turn that reached
                # the brain, including ones that errored or were disconnected.
                _v_packet: Optional[_VoicePacket] = None
                _t_brain_dispatch: Optional[float] = None
                _v_slot: Optional[dict] = None   # what held the brain slot at dispatch (voice_turn_timing)
                _t_first_tts: Optional[float] = None   # synthesis time of the first audible sentence
                _filler_emitted = False  # at most one tool-turn filler per turn
                _prefetched = None  # the brain stream when a tool ack started it early (ZOE_FIRST_SOUND_TOOL_ACK)
                # The processing-ack path yields audio bytes directly (without going
                # through _emit_sentence), so _t_first_audio stays None even though
                # the user already heard audio — track it separately.
                _processing_ack_audio_sent = False
                # Delivery-cadence pacing (ZOE_VOICE_TTS_MIN_SENTENCE_CADENCE_MS):
                # monotonic time the previous spoken sentence was DELIVERED, so the
                # next one can be held back to the cadence floor. None until the
                # first delivery, so first-audio is never paced.
                _last_emit_ts: Optional[float] = None
                # The panel's screen must ALWAYS be told the turn ended (voice:done clears the
                # orb's "thinking"). The happy path sends it inline below; the `finally` sends
                # it for every other exit — a barge-in or client disconnect (GeneratorExit /
                # CancelledError), a timeout, an error — which used to leave the panel on
                # "thinking" until the next turn (2026-10-12).
                # Two flags, each set only AFTER its await completes: a CancelledError (not an
                # Exception, so the swallows below do not catch it) landing inside either
                # broadcast leaves it unset, and the `finally` below re-runs the missing step.
                # Setting one up front made a cancelled card send look "finished" and left the
                # panel on "thinking" (PR #1999 review).
                _card_sent = False
                _screen_finished = False
                # ZOE_VOICE_SAVE_HEARD: which spoken part each audio chunk carried (chunk index -> index in full_reply_parts),
                # and when the panel's playback should end (gaps between chunks included) - so the history row keeps only what was PLAYED.
                _chunk_part: dict[int, int] = {}
                _play_end: Optional[float] = None

                _track_heard = _flag_is_on("ZOE_VOICE_SAVE_HEARD")   # the ONE flag read of this feature; off = _note_sent is a no-op

                def _wav_secs(_wav: bytes) -> float:
                    try:
                        import io as _io
                        import wave as _wave

                        with _wave.open(_io.BytesIO(_wav), "rb") as _w:
                            return _w.getnframes() / float(_w.getframerate() or 1)
                    except Exception:  # noqa: BLE001 - an unreadable chunk only weakens the play-out estimate
                        return 0.0

                _lead_folded = 0   # how many of the outer stream's greeting / filler clips are already in _play_end

                def _fold_lead_audio() -> None:
                    """ZOE_VOICE_SAVE_HEARD: the outer stream's greeting / filler clips play ahead of the answer on the same panel."""
                    nonlocal _play_end, _lead_folded
                    _lead = getattr((payload or {}).get("_spacer"), "lead_audio", None)
                    if not isinstance(_lead, list):
                        return
                    while _lead_folded < len(_lead):
                        _sent_at, _lead_wav = _lead[_lead_folded]
                        _lead_folded += 1
                        _play_end = _advance_play_end(_play_end, _sent_at, _wav_secs(_lead_wav))

                def _note_sent(_idx: int, _wav: bytes, _part: Optional[int]) -> None:
                    nonlocal _play_end
                    if not _track_heard:
                        return
                    _fold_lead_audio()
                    if _part is not None:
                        _chunk_part[_idx] = _part
                    _play_end = _advance_play_end(_play_end, time.monotonic(), _wav_secs(_wav))

                def _ui_allowed() -> bool:
                    """B1.1: while a speculative turn is undecided (or was dropped), nothing reaches the panel SCREEN either:
                    the audio is held by the gate, and the words would otherwise show a reply to a prefix that may be
                    cancelled. No gate bound (every ordinary turn) = always allowed."""
                    if not _spec_turn:
                        return True
                    _g = _speculation.bound_gate()
                    return _g is None or (_g.resolved and _g.verdict() in _speculation.RELEASED_VERDICTS)
                # ZOE_VOICE_RESPONDING_NOWAIT (default off): the per-sentence voice:responding text is sent in the background,
                # in order (each send waits for the one before it), so a slow panel socket never sits in front of synthesis.
                # The card / voice:done wait (bounded) for the last one, so the panel never gets text after "done".
                _responding_tail: list = [None]
                _responding_live: set = set()
                # FIRST_TEXT (first_text_trace, ZOE_FIRST_TEXT_LOG): the brain chain's wrappers mark when the first
                # speakable text left each of them; the loop adds its own marks and logs one line per turn.
                _ft_trace: Optional[dict] = None
                # ZOE_SPOKEN_MAX_SENTENCES (default off): speak about N sentences; the rest still goes to the card,
                # the done line and the transcript (voice_reply_shape.py). Never mid-sentence.
                _spoken_limit = _reply_shape.spoken_limit(text)
                _spoken_sentences = 0
                _spoken_capped = False
                _spoken_parts: list[str] = []

                def _send_responding(payload: dict):
                    """voice:responding: awaited inline (default), or queued in order behind the previous send."""
                    if not _responding_nowait():
                        return _bc_stream.broadcast(_panel_channel(panel_id), "voice:responding", payload)
                    prev = _responding_tail[0]

                    async def _send() -> None:
                        if prev is not None:
                            # STRICT order: wait for the earlier send to END (done, or cancelled by the finish below), however long
                            # it takes. ``asyncio.wait`` neither raises its result nor cancels it. It cannot hang: every send's
                            # own broadcast is capped just below.
                            await asyncio.wait([prev])
                        try:
                            await asyncio.wait_for(
                                _bc_stream.broadcast(_panel_channel(panel_id), "voice:responding", payload), 5.0)
                        except Exception:  # noqa: BLE001 - a slow/hung socket drops THIS (stale) text; never reorders the next
                            pass

                    task = asyncio.ensure_future(_send())
                    _BG_TASKS.add(task)
                    task.add_done_callback(_BG_TASKS.discard)
                    _responding_live.add(task)
                    task.add_done_callback(_responding_live.discard)
                    _responding_tail[0] = task
                    return None

                _deferred_responding: list[dict] = []   # B1.1: voice:responding texts held while the speculation was undecided

                async def _send_deferred_responding() -> None:
                    """Release the held voice:responding texts, in order, once the verdict is a commit."""
                    while _deferred_responding:
                        _held = _send_responding(_deferred_responding.pop(0))
                        if _held is not None:
                            await _held

                async def _finish_panel_screen(reply: str) -> None:
                    """The answer card (FULL text — the estate scrolls, and a card REPLACES the
                    accumulated per-sentence text, so a slice here cut every long reply short),
                    then voice:done. Idempotent per step; cancellation-safe (see above)."""
                    nonlocal _card_sent, _screen_finished
                    if _screen_finished:
                        return
                    if reply and not _card_sent and _spec_turn and not _ui_allowed():
                        try:
                            # the answer card is a side effect of a speculative turn: shown on commit, dropped on cancel
                            await _speculation.await_commit("ui:answer_card")
                        except _speculation.SpeculativeTurnCancelled:
                            reply = ""
                    if _deferred_responding:
                        if reply and _ui_allowed():
                            await _send_deferred_responding()   # committed: the per-sentence texts reach the panel before the card
                        else:
                            _deferred_responding.clear()   # cancelled / dropped: a reply to a prefix that never happened
                    _pending = [t for t in _responding_live if not t.done()]
                    if _pending:
                        # Wait (bounded) for the queued texts; any still unsent after that are STALE (the card below carries the
                        # full reply) and are cancelled, so no responding text can reach the panel after the card / voice:done.
                        _, _late = await asyncio.wait(_pending, timeout=2.0)
                        if _late:
                            for _t in _late:
                                _t.cancel()
                            await asyncio.wait(_late)
                    if reply and not _card_sent:
                        try:
                            await _bc_stream.broadcast(_panel_channel(panel_id), "ui_action", {
                                "action": {
                                    "id": f"voice_card_{panel_id}",
                                    "action_type": "show_card",
                                    "payload": {
                                        "type": "answer",
                                        "data": {"text": reply},
                                        "panel_id": panel_id,
                                    },
                                }
                            })
                        except Exception:
                            pass
                    _card_sent = True
                    try:
                        await _bc_stream.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
                    except Exception:
                        pass
                    _screen_finished = True

                async def _pace_delivery() -> None:
                    # Hold the just-synthesized audio until at least the cadence
                    # floor has elapsed since the previous delivery, converting a
                    # Flue-2.x delta burst back into an even speaking rhythm. Timed
                    # AFTER synthesis, so the floor is the true delivery cadence and
                    # is independent of how long Kokoro took. A no-op (floor 0, or a
                    # gap already ≥ floor — the smoothly-paced wire-1 case).
                    nonlocal _last_emit_ts
                    floor = _min_sentence_cadence_s()
                    if floor > 0.0 and _last_emit_ts is not None:
                        wait = floor - (time.monotonic() - _last_emit_ts)
                        if wait > 0.0:
                            await asyncio.sleep(wait)
                    _last_emit_ts = time.monotonic()

                try:
                    async def _emit_sentence(sentence: str, *, record: bool = True):
                        nonlocal chunk_index, _t_first_audio, _t_first_tts, _spoken_sentences, _spoken_capped
                        s = sentence.strip()
                        if not s:
                            return
                        # record=False for the leading tool filler: it's spoken but
                        # must NOT join the persisted/displayed answer (it's an
                        # acknowledgement, not part of what Zoe actually answered).
                        _part = None
                        if record:
                            full_reply_parts.append(s)
                            _part = len(full_reply_parts) - 1
                        if _ui_allowed():
                            await _send_deferred_responding()
                            _responding = _send_responding({
                                "panel_id": panel_id,
                                "text": s,
                            })
                            if _responding is not None:
                                await _responding
                        elif _spec_turn:
                            _deferred_responding.append({"panel_id": panel_id, "text": s})
                        if record and _spoken_limit and _spoken_sentences >= _spoken_limit:
                            # Spoken length limit: this sentence is on the card and in the transcript, not spoken.
                            _spoken_capped = True
                            return
                        if record:
                            _spoken_parts.append(s)
                            if _reply_shape.ends_sentence(s):
                                _spoken_sentences += 1
                            _first_text_trace.mark(_ft_trace, "unit")

                        # Prefer kokoro-sidecar (natural GPU voice); fall back to the
                        # /synthesize path (Kokoro-only by default) if it's down.
                        _t_synth0 = time.monotonic()
                        wav_bytes = await _synthesize_kokoro_sidecar(s)
                        _tts_provider = "kokoro-sidecar"
                        if wav_bytes:
                            _t_synth_s = time.monotonic() - _t_synth0
                            await _pace_delivery()
                            if _t_first_audio is None:
                                _t_first_tts = _t_synth_s
                                _first_text_trace.mark(_ft_trace, "audio")
                                _t_first_audio = time.monotonic() - t_chat_start
                                try:
                                    from voice_metrics import voice_stage_seconds
                                    voice_stage_seconds.labels(stage="tts_first_byte").observe(_t_first_audio)
                                except Exception:
                                    pass
                            header = _json.dumps({
                                "chunk": chunk_index,
                                "text": s[:80],
                                "provider": _tts_provider,
                            })
                            _note_sent(chunk_index, wav_bytes, _part)
                            yield (header + "\n").encode()
                            yield base64.b64encode(wav_bytes) + b"\n"
                            chunk_index += 1
                            return

                        # Sidecar down — fall back to the full synth waterfall.
                        audio_resp = await synthesize({"text": s}, caller=caller)
                        _t_synth_s = time.monotonic() - _t_synth0
                        await _pace_delivery()
                        if _t_first_audio is None:
                            _t_first_tts = _t_synth_s
                            _t_first_audio = time.monotonic() - t_chat_start
                            try:
                                from voice_metrics import voice_stage_seconds
                                voice_stage_seconds.labels(stage="tts_first_byte").observe(_t_first_audio)
                            except Exception:
                                pass
                        header = _json.dumps({
                            "chunk": chunk_index,
                            "text": s[:80],
                            "provider": audio_resp.headers.get("X-Zoe-TTS-Provider", "fallback"),
                        })
                        _note_sent(chunk_index, audio_resp.body, _part)
                        yield (header + "\n").encode()
                        yield base64.b64encode(audio_resp.body) + b"\n"
                        chunk_index += 1

                    async def _emit_line(line: dict):
                        yield (_json.dumps(line) + "\n").encode()

                    # ZOE_ACK_CACHED (default OFF): the early acknowledgement. Right after routing - every fast tier, gate and
                    # PIN check has already passed, so this IS a brain turn - and BEFORE the context is built, a short line is
                    # played from the pre-rendered bank (voice_ack_bank) when the predicted wait passes the threshold:
                    # tool-class turns (with ZOE_FIRST_SOUND_TOOL_ACK, the same pools) and, with ZOE_ACK_CHAT, a soft starter
                    # on a chat turn that is not a disclosure (voice_spacer.SpacerTurn.early_ack). It takes the turn's one
                    # spacer, so the dispatch ack, the tool filler and the timer filler stay silent; the reply's own audio
                    # follows on the same stream (the panel plays it gaplessly after this chunk). Never part of the reply.
                    _early_ack_line = None
                    _ack_on = _flag_is_on("ZOE_ACK_CACHED")   # the ONE flag read of the early ack / warmth signal; off = main's path
                    try:
                        if _ack_on:
                            import voice_ack_bank as _ack_bank

                            _early = _spacer.early_ack()
                            if _early is not None:
                                _ea_line, _ea_kind, _ea_wait = _early
                                _ea_wav = await _ack_bank.get(_ea_line)
                                if _ea_wav:
                                    _note_sent(chunk_index, _ea_wav, None)
                                    yield (_json.dumps({
                                        "chunk": chunk_index, "text": _ea_line[:80], "provider": "ack-cache",
                                        "kind": "tool_ack" if _ea_kind == "tool_ack" else "filler",
                                    }) + "\n").encode()
                                    yield base64.b64encode(_ea_wav) + b"\n"
                                    chunk_index += 1
                                    _filler_emitted = True
                                    _early_ack_line = _ea_line
                                    logger.info("FIRST_SOUND early_ack kind=%s domain=%s predicted_wait_ms=%d turn=%s",
                                                _ea_kind, _spacer.domain or "-", int(_ea_wait * 1000), _turn_key)
                                    try:
                                        from voice_metrics import voice_ack_count
                                        voice_ack_count.labels(kind=_ea_kind, outcome="spoken").inc()
                                    except Exception:  # noqa: BLE001
                                        pass
                                else:
                                    _spacer.ack_not_spoken()
                                    try:
                                        from voice_metrics import voice_ack_count
                                        voice_ack_count.labels(kind=_ea_kind, outcome="miss").inc()
                                    except Exception:  # noqa: BLE001
                                        pass
                    except Exception as _ea_exc:  # noqa: BLE001 - an acknowledgement is optional; the turn is not
                        logger.debug("voice/command early ack failed (non-fatal): %s", _ea_exc)

                    try:
                        from voice_presence import processing_ack_event

                        # one spacer per turn: after an early acknowledgement the cached processing-ack stays silent
                        ack_event = processing_ack_event() if _early_ack_line is None else None
                        if ack_event:
                            ack_text = str(ack_event.get("text") or "").strip()
                            if ack_text:
                                await _bc_stream.broadcast(_panel_channel(panel_id), "voice:responding", {
                                    "panel_id": panel_id,
                                    "text": ack_text,
                                    "processing_ack": True,
                                })
                            if ack_event.get("audio_base64"):
                                header = _json.dumps({
                                    "chunk": chunk_index,
                                    "text": ack_text[:80],
                                    "provider": str(ack_event.get("audio_source") or "cached-processing-ack"),
                                    "processing_ack": True,
                                })
                                yield (header + "\n").encode()
                                yield str(ack_event["audio_base64"]).encode() + b"\n"
                                chunk_index += 1
                                _processing_ack_audio_sent = True
                            else:
                                async for out_line in _emit_line({"processing_ack": True, "text": ack_text, "panel_id": panel_id}):
                                    yield out_line
                    except Exception as ack_exc:
                        logger.debug("voice/command stream processing acknowledgement failed: %s", ack_exc)

                    # Flue lane: the packet is LAZY (never built unless a
                    # failover hop lands on a lane that reads it).
                    (
                        _v_brain_kwargs, _v_packet,
                    ) = await _voice_brain_kwargs(session_id, effective_user, text, _router_decision)
                    _observe_pre_brain_stages(t_chat_start - _t_cmd_start)
                    _t_brain_dispatch = time.monotonic()
                    if _ack_on:
                        try:
                            import voice_spacer as _vs_dispatch
                            _vs_dispatch.note_brain_dispatch(panel_id, _t_brain_dispatch)   # the wait predictor's warmth signal
                        except Exception:  # noqa: BLE001
                            pass
                    _v_slot = _voice_turn_timing.slot_snapshot()
                    _ft_trace = _first_text_trace.begin()
                    _brain_stream = brain_streaming(
                        text, session_id, user_id=effective_user,
                        voice_mode=True, **_v_brain_kwargs, **_hearing_note_kwargs(text, payload, caller),
                    )
                    # ZOE_FIRST_SOUND_TOOL_ACK (default OFF): a tool-class brain turn says ONE short cached line NOW,
                    # with the brain request already in flight (prefetched), not when the tool-start sentinel arrives.
                    _ack_line = _first_sound.dispatch_ack(
                        _router_decision,
                        audio_started=_t_first_audio is not None,
                        filler_emitted=_filler_emitted,
                        processing_ack_sent=_processing_ack_audio_sent,
                        spacer=_spacer,
                    )
                    if _ack_line:
                        _brain_stream = _prefetched = _first_sound.prefetch(_brain_stream)
                        _filler_emitted = True
                        async for out_chunk in _emit_sentence(_ack_line, record=False):
                            yield out_chunk
                        logger.info("FIRST_SOUND tool_ack domain=%s line=%r", _router_decision.get("routed"), _ack_line)
                    async for delta in _brain_stream:
                        if not delta:
                            continue
                        # Brain "what I'm doing" sentinels ride alongside the spoken
                        # stream — they must NEVER be synthesized. On the FIRST
                        # tool_call (phase=start), if the brain hasn't spoken anything
                        # yet, emit ONE short generic filler so first-audio comes fast
                        # instead of sitting silent while the tool runs + the answer
                        # synthesizes. Skip the filler when the user already heard (or
                        # is about to hear) real content: audio was synthesized
                        # (_t_first_audio), brain text is buffering toward a sentence
                        # boundary (token_buf), or the cached processing-ack already
                        # played audio — any of those would make it a double lead-in.
                        if delta.startswith(_VOICE_TOOL_SENTINEL_PREFIXES):
                            if _pc_on:
                                _pc_tool = _voice_tool_name_from_sentinel(delta)
                                if _pc_tool:
                                    _pc_tools.append(_pc_tool)
                            if (
                                not _filler_emitted
                                and _t_first_audio is None
                                and not token_buf
                                and not _processing_ack_audio_sent
                                and _voice_tool_filler_enabled()
                            ):
                                _tool_name = _voice_tool_name_from_sentinel(delta)
                                if _tool_name is not None:
                                    _filler_emitted = True
                                    # one spacer per turn, never a repeat of the panel's last line, none on a disclosure
                                    _tool_line = _spacer.tool_filler_line(_voice_tool_filler(_tool_name))
                                    if _tool_line:
                                        async for out_chunk in _emit_sentence(_tool_line, record=False):
                                            yield out_chunk
                            continue
                        if _t_first_token is None:
                            _t_first_token = time.monotonic() - t_chat_start
                            if any(c.isalnum() for c in delta):
                                _first_text_trace.mark(_ft_trace, "loop")
                            try:
                                from voice_metrics import voice_stage_seconds
                                voice_stage_seconds.labels(stage="llm_first_token").observe(_t_first_token)
                            except Exception:
                                pass
                        elif any(c.isalnum() for c in delta):
                            _first_text_trace.mark(_ft_trace, "loop")
                        token_buf += delta
                        # Snap the FIRST audio out on a short clause so the reply
                        # starts almost immediately instead of after a full sentence.
                        if _t_first_audio is None and _fast_first_audio_enabled():
                            first_unit, token_buf = _extract_first_unit(token_buf)
                            if first_unit:
                                async for out_chunk in _emit_sentence(first_unit):
                                    yield out_chunk
                        ready, token_buf = _extract_complete_sentences(token_buf)
                        for sentence in ready:
                            async for out_chunk in _emit_sentence(sentence):
                                yield out_chunk

                    if token_buf.strip():
                        async for out_chunk in _emit_sentence(token_buf):
                            yield out_chunk
                        token_buf = ""

                    final_reply = " ".join(part.strip() for part in full_reply_parts if part.strip()).strip()
                    # REPLY_SHAPE (ZOE_REPLY_SHAPE_LOG): numbers only - sentences, questions, list/markdown, spoken vs card length
                    _reply_shape.log_shape(final_reply, " ".join(_spoken_parts), _spoken_sentences, _spoken_capped,
                                           lane="voice", turn=_turn_key)
                    await _finish_panel_screen(final_reply)
                    # A composed card for an answer with no built screen (ZOE_PANEL_COMPOSE, default off): offered only
                    # now, with every sentence already synthesized and the panel told the turn is done. It only creates a
                    # task; the card, if any, arrives later as its own frame. A speculative turn gets one only once its verdict
                    # released the screen (_finish_panel_screen waited for the commit): never before it, nothing on a cancel.
                    if _pc_on and _ui_allowed():
                        _panel_compose.offer(
                            panel_id=panel_id, turn_key=_turn_key, heard=text, reply=final_reply,
                            routed=(_router_decision or {}).get("routed") or "chat", tools=_pc_tools,
                            viewer_verified=_compose_viewer_verified(_speaker_verified, _voice_member, _scope_identity_user),
                            degraded=(final_reply == _FALLBACK_PHRASE),
                        )
                    try:
                        from voice_metrics import voice_stage_seconds, voice_turn_count
                        if _t_turn_start is None:
                            voice_stage_seconds.labels(stage="total").observe(time.monotonic() - _t_cmd_start)
                        voice_turn_count.labels(outcome="ok", path="command").inc()
                    except Exception:
                        pass
                    async for out_line in _emit_line({"done": True, "reply": final_reply, "panel_id": panel_id}):
                        yield out_line
                except asyncio.TimeoutError:
                    async for out_line in _emit_line({"error": "voice command stream timeout"}):
                        yield out_line
                except Exception as exc:
                    logger.warning("voice/command stream error: %s", exc)
                    async for out_line in _emit_line({"error": "voice command stream failure"}):
                        yield out_line
                finally:
                    if not _screen_finished:
                        # Abnormal exit (barge-in / disconnect / timeout / error). Schedule, never
                        # await: a GeneratorExit unwind must not suspend, and a cancelled task
                        # must not lose the voice:done to its own cancellation.
                        _heard_now = " ".join(p.strip() for p in full_reply_parts if p.strip()).strip()
                        try:
                            _done_task = asyncio.ensure_future(_finish_panel_screen(_heard_now))
                            _BG_TASKS.add(_done_task)
                            _done_task.add_done_callback(_BG_TASKS.discard)
                        except Exception as _done_exc:  # no running loop
                            logger.debug("voice stream: could not schedule voice:done: %s", _done_exc)
                    if _prefetched is not None:
                        _prefetched.close_nowait()  # no-op once the stream ran to its end
                    _first_text_trace.log(_ft_trace, _turn_key)   # FIRST_TEXT: one line per voice brain turn, ids and ms only
                    if _v_packet is not None and _t_brain_dispatch is not None:
                        _log_voice_timing(
                            turn=_turn_key, session_id=session_id, path="stream",
                            pre_brain_s=t_chat_start - _t_cmd_start,
                            ctx_timings=_v_packet.log_timings(),
                            brain_ttft_s=(
                                t_chat_start + _t_first_token - _t_brain_dispatch
                                if _t_first_token is not None else None
                            ),
                            llm_first_token_s=_t_first_token,
                            packet_state=_v_packet.state(),
                            suffix=_voice_turn_timing.voice_timing_suffix(
                                session_id=session_id, snap=_v_slot,
                                first_audio_s=(
                                    t_chat_start - _t_cmd_start + _t_first_audio
                                    if _t_first_audio is not None else None
                                ),
                                first_tts_s=_t_first_tts,
                                first_token_at=(
                                    t_chat_start + _t_first_token if _t_first_token is not None else None
                                ),
                            ),
                        )
                    # Persist whatever the user actually HEARD — the streaming
                    # lane never reaches voice_command's tail save, and a
                    # client disconnect (GeneratorExit) or mid-stream error
                    # must not drop sentences that were already spoken. Empty
                    # user_text: the user turn is saved pre-stream (the save matches its arrival row by session and retries a failed insert).
                    heard_reply = " ".join(
                        part.strip() for part in full_reply_parts if part.strip()
                    ).strip()
                    if _track_heard:
                        _fold_lead_audio()
                    _heard_wait = (_heard_save_wait_s(payload, _play_end, abnormal=not _screen_finished)
                                   if _track_heard else None)
                    if heard_reply and _heard_wait is not None:
                        # ZOE_VOICE_SAVE_HEARD: the panel may still be playing (or was barged): save once its played report
                        # says what was heard - or, with no report by the time the audio would have finished, all of it.
                        _spawn_bg(_save_heard_reply(
                            panel_id=panel_id, utt_id=str((payload or {}).get("utt_id") or ""), wait_s=_heard_wait,
                            parts=list(full_reply_parts), chunk_part=dict(_chunk_part), text=text, session_id=session_id,
                            user_id=effective_user, speaker_verified=_speaker_verified, interrupted=not _screen_finished,
                            erase_gen=_erase_gate.generation(effective_user)))
                    elif heard_reply:
                        # Safe during GeneratorExit unwind: neither call suspends
                        # (_schedule_voice_chat_save only spawns a bg task).
                        await _schedule_voice_chat_save(session_id, "", heard_reply, effective_user, speaker_verified=_speaker_verified)
                        _spawn_bg(_run_voice_memory_passes(text, heard_reply, effective_user, session_id, speaker_verified=_speaker_verified,
                                                           interrupted=not _screen_finished))

            # The body runs in THIS turn's context wherever it is pulled (/turn_stream pulls it from another task).
            return StreamingResponse(
                _stream_in_turn_context(_generate_voice_stream()),
                media_type="application/x-zoe-audio-stream",
                headers={"Cache-Control": "no-cache"},
            )

        collected: list[str] = []

        # Flue lane: the packet is LAZY (never built unless a failover hop
        # lands on a lane that reads it).
        (
            _v_brain_kwargs_nc, _v_packet_nc,
        ) = await _voice_brain_kwargs(session_id, effective_user, text, _router_decision)
        _observe_pre_brain_stages(t_chat_start - _t_cmd_start)
        _t_brain_dispatch_nc = time.monotonic()
        _v_slot_nc = _voice_turn_timing.slot_snapshot()

        _hearing_kwargs_nc = _hearing_note_kwargs(text, payload, caller)

        async def _stream_collect() -> None:
            nonlocal _t_first_token
            async for delta in brain_streaming(
                text,
                session_id,
                user_id=effective_user,
                voice_mode=True,
                **_v_brain_kwargs_nc,
                **_hearing_kwargs_nc,
            ):
                if not delta:
                    continue
                # Drop brain "what I'm doing" sentinels — they ride alongside the
                # stream and must never be collected into the spoken answer (the
                # non-stream path synthesizes the whole reply at once, so there's no
                # leading-audio gap to fill; we only strip the noise here).
                if delta.startswith(_VOICE_TOOL_SENTINEL_PREFIXES):
                    continue
                if _t_first_token is None:
                    _t_first_token = time.monotonic() - t_chat_start
                    try:
                        from voice_metrics import voice_stage_seconds
                        voice_stage_seconds.labels(stage="llm_first_token").observe(_t_first_token)
                    except Exception:
                        pass
                collected.append(delta)

        _llm_timed_out = False
        try:
            # Not a plain wait_for: a lazy packet built on a failover hop runs
            # INSIDE this window and must not eat the fallback brain's budget.
            await _await_brain_with_packet_budget(_stream_collect(), voice_timeout, _v_packet_nc)
        except asyncio.TimeoutError:
            logger.warning("voice/command LLM stream timeout after %.1fs", voice_timeout)
            _llm_timed_out = True

        reply_text = "".join(collected).strip()
        _t_llm_total = time.monotonic() - t_chat_start

        logger.info(
            "voice/command LLM first_token=%.2fs total=%.2fs reply=%d chars user=%s",
            (_t_first_token if _t_first_token is not None else -1.0),
            _t_llm_total, len(reply_text), effective_user,
        )
        _log_voice_timing(
            turn=_turn_key, session_id=session_id, path="command",
            pre_brain_s=t_chat_start - _t_cmd_start, ctx_timings=_v_packet_nc.log_timings(),
            brain_ttft_s=(
                t_chat_start + _t_first_token - _t_brain_dispatch_nc
                if _t_first_token is not None else None
            ),
            llm_first_token_s=_t_first_token,
            packet_state=_v_packet_nc.state(),
            suffix=_voice_turn_timing.voice_timing_suffix(
                session_id=session_id, snap=_v_slot_nc, first_audio_s=None, first_tts_s=None,
                first_token_at=t_chat_start + _t_first_token if _t_first_token is not None else None,
            ),
        )

        # ── Fix 3: If an action form is still open, try to extract field-fill
        # events from the LLM response text and broadcast them to the panel.
        # This handles utterances that fell through field-NLU but whose intent
        # the LLM successfully interpreted (e.g. "change the time to three pm").
        if reply_text:
            try:
                from panel_form_state import get_active_form as _get_af_llm
                _llm_active_form = _get_af_llm(panel_id)
                if _llm_active_form:
                    _llm_form_type = _llm_active_form.get("panel_type", "")
                    _llm_field_updates = _parse_voice_form_field(reply_text, _llm_form_type)
                    if _llm_field_updates:
                        try:
                            from push import broadcaster as _bc_llm_ff
                            for _lf_name, _lf_val in _llm_field_updates.items():
                                _lf_action_type = (
                                    "panel_list_update"
                                    if _llm_form_type == "shopping_list"
                                    and _lf_name in ("add", "remove")
                                    else "panel_update_field"
                                )
                                _lf_payload: dict = {"panel_id": panel_id}
                                if _lf_action_type == "panel_list_update":
                                    _lf_payload["op"] = _lf_name
                                    _lf_payload["item"] = _lf_val
                                else:
                                    _lf_payload["field"] = _lf_name
                                    _lf_payload["value"] = _lf_val
                                await _bc_llm_ff.broadcast(_panel_channel(panel_id), "ui_action", {
                                    "action": {
                                        "id": f"llm_field_{panel_id}_{_lf_name}_{_turn_key}",
                                        "action_type": _lf_action_type,
                                        "payload": _lf_payload,
                                    }
                                })
                        except Exception as _llm_ff_exc:
                            logger.debug("LLM form field broadcast failed (non-fatal): %s", _llm_ff_exc)
                        # Persist field changes into in-memory slots.
                        try:
                            _llm_slots_ref = _llm_active_form.setdefault("slots", {})
                            for _lsf_n, _lsf_v in _llm_field_updates.items():
                                if _llm_form_type == "shopping_list":
                                    _llm_slot_items = _llm_slots_ref.setdefault("items", [])
                                    if _lsf_n == "add" and _lsf_v not in _llm_slot_items:
                                        _llm_slot_items.append(_lsf_v)
                                    elif _lsf_n == "remove" and _lsf_v in _llm_slot_items:
                                        _llm_slot_items.remove(_lsf_v)
                                else:
                                    _llm_slots_ref[_lsf_n] = _lsf_v
                        except Exception:
                            pass
                        # Replace spoken reply with concise field-update confirmation.
                        _llm_ff_parts = []
                        for _lf_n, _lf_v in _llm_field_updates.items():
                            if _lf_n == "add":
                                _llm_ff_parts.append(f"Added {_lf_v} to the list.")
                            elif _lf_n == "remove":
                                _llm_ff_parts.append(f"Removed {_lf_v}.")
                            elif _lf_n == "title":
                                _llm_ff_parts.append(f"Title set to {_lf_v}.")
                            elif _lf_n == "date":
                                _llm_ff_parts.append(f"Date updated.")
                            elif _lf_n == "time":
                                _llm_ff_parts.append(f"Time set to {_lf_v}.")
                            elif _lf_n == "location":
                                _llm_ff_parts.append(f"Location set to {_lf_v}.")
                            else:
                                _llm_ff_parts.append("Got it, updated.")
                        if _llm_ff_parts:
                            reply_text = " ".join(_llm_ff_parts)
            except Exception as _fix3_outer:
                logger.debug("LLM form field routing failed (non-fatal): %s", _fix3_outer)

    except Exception as exc:
        logger.error("voice/command chat error: %s", exc)
        try:
            from voice_metrics import voice_failure_reason_count
            voice_failure_reason_count.labels(path="command", reason="llm_error").inc()
        except Exception:
            pass
        audio_b64, content_type = await _make_fallback_audio()
        try:
            from push import broadcaster as _bc_err
            await _bc_err.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
        except Exception:
            pass
        return {
            "ok": False,
            "panel_id": panel_id,
            "reply": _FALLBACK_PHRASE,
            "audio_base64": audio_b64,
            "content_type": content_type,
        }

    degraded_reason: Optional[str] = None
    if not reply_text:
        degraded_reason = "llm_timeout" if _llm_timed_out else "llm_empty"
        # ZOE_TURN_HONEST_FALLBACK (default off): a write that landed this turn is said, never "try again". The flag is read
        # FIRST: off, this is main's fallback exactly (no import, no replay check, no await beyond main's own).
        from typed_env import flag as _flag

        _honest_line = None
        if _flag("ZOE_TURN_HONEST_FALLBACK"):
            import honest_fallback as _honest_fb

            _honest_line = await _honest_fb.voice_line(
                effective_user, session_id, _t_brain_dispatch_nc,
                replay=_suppress_ui_broadcast(panel_id) or bool(_v_brain_kwargs_nc.get("replay_isolation")),
            )
        if _honest_line:
            reply_text = _honest_line           # synthesized by _run_tts below like any reply
        else:
            reply_text = _FALLBACK_PHRASE
            audio_b64, content_type = await _make_fallback_audio()
        logger.warning("voice/command degraded fallback reason=%s panel=%s", degraded_reason, panel_id)

    # Fire broadcasts and TTS concurrently — TTS is the slow path (~1-2s).
    if reply_text:
        async def _broadcast_response():
            try:
                from push import broadcaster as _bc2
                await _bc2.broadcast(_panel_channel(panel_id), "voice:responding", {
                    "panel_id": panel_id,
                    "text": reply_text,
                })
                await _bc2.broadcast(_panel_channel(panel_id), "ui_action", {
                    "action": {
                        "id": f"voice_card_{panel_id}",
                        "action_type": "show_card",
                        "payload": {
                            "type": "answer",
                            "data": {"text": reply_text},
                            "panel_id": panel_id,
                        },
                    }
                })
                if _should_handoff_calendar(text, reply_text, _quick_intent_name):
                    await _broadcast_calendar_ui(panel_id, reply_text, turn_key=_turn_key, deliver_to=_deliver_to)
            except Exception:
                pass

        async def _run_tts():
            nonlocal audio_b64, content_type, degraded_reason
            if degraded_reason and audio_b64:
                return
            try:
                t0 = time.monotonic()
                audio_resp = await synthesize({"text": reply_text}, caller=caller)
                audio_b64 = base64.b64encode(audio_resp.body).decode("ascii")
                content_type = audio_resp.media_type
                _tts_elapsed = time.monotonic() - t0
                try:
                    # Pre-streaming: this is full TTS duration. Post-A3 it becomes
                    # first-audio-byte latency.
                    from voice_metrics import voice_stage_seconds
                    voice_stage_seconds.labels(stage="tts_first_byte").observe(_tts_elapsed)
                except Exception:
                    pass
                logger.info("voice/command TTS %.1fs for %d chars", _tts_elapsed, len(reply_text))
            except Exception as exc:
                logger.warning("voice/command TTS failed: %s", exc)
                audio_b64, content_type = await _make_fallback_audio()
                if not degraded_reason:
                    degraded_reason = "tts_failed"

        await asyncio.gather(_broadcast_response(), _run_tts())

    # Broadcast done so orb returns to idle.
    try:
        from push import broadcaster as _bc3
        await _bc3.broadcast(_panel_channel(panel_id), "voice:done", {"panel_id": panel_id})
    except Exception:
        pass

    # Record command-path total. If /voice/turn forwarded _t_turn_start we use
    # that so "total" is true end-to-end including STT; otherwise we bound it
    # to the command path only so the two labels stay comparable.
    try:
        from voice_metrics import voice_stage_seconds, voice_turn_count, voice_failure_reason_count
        if _t_turn_start is None:
            voice_stage_seconds.labels(stage="total").observe(time.monotonic() - _t_cmd_start)
        voice_turn_count.labels(outcome="degraded" if degraded_reason else "ok", path="command").inc()
        if degraded_reason:
            voice_failure_reason_count.labels(path="command", reason=degraded_reason).inc()
    except Exception:
        pass

    # Persist assistant turn + extract facts from this voice exchange.
    # _schedule_voice_chat_save handles the DB write; _run_voice_memory_passes
    # handles both regex and LLM extraction passes in the background.
    if reply_text and effective_user and effective_user not in ("guest", "voice-daemon"):
        await _schedule_voice_chat_save(session_id, text, reply_text, effective_user, speaker_verified=_speaker_verified)
        _spawn_bg(_run_voice_memory_passes(text, reply_text, effective_user, session_id, speaker_verified=_speaker_verified))

    return {
        "ok": True,
        "panel_id": panel_id,
        "reply": reply_text,
        "audio_base64": audio_b64,
        "content_type": content_type,
    }


async def _media_playing() -> bool:
    """True when Music Assistant or a Home Assistant media_player reports PLAYING (bounded; any failure = False, fail-open)."""
    async def _ma() -> bool:
        import music_service
        snap = await music_service.now_playing()
        return bool(snap) and str(snap.get("state") or "").lower() == "playing"

    async def _ha() -> bool:
        import smart_home_service
        data = await smart_home_service._ha_get("/entities?domain=media_player")
        rows = (data or {}).get("entities", []) if isinstance(data, dict) else []
        return any(str(r.get("state") or "").lower() == "playing" for r in rows if isinstance(r, dict))

    try:
        results = await asyncio.wait_for(asyncio.gather(_ma(), _ha(), return_exceptions=True), 2.0)
    except Exception:
        return False
    return any(r is True for r in results)


async def _window_speaker_drop(payload: dict, caller: dict, transcript: str, panel_id: str, *, route: str,
                               side_effects: bool = True) -> Optional[dict]:
    """The ``skipped`` done frame for a no-wake-word window turn whose speaker gate RAN and did not confirm a member, else None.

    ONE rule for both /turn and /turn_stream: the daemon's streaming request falls back to the blocking /turn when it dies before a
    response, and a /turn that skipped this check let a background clip clear only the wake bar. Side effects of a drop (crowd note,
    voice-session close) live here so the two paths cannot drift. An ERROR while judging a window turn FAILS CLOSED (dropped).
    ``side_effects=False`` only asks (a speculative window turn: it is cancelled and the normal turn re-runs this with them).
    """
    if (payload or {}).get("window") not in _utterance_shape.WINDOWS:
        return None
    if _utterance_shape.skip_while_media_enabled():
        # ZOE_FOLLOWUP_SKIP_WHILE_MEDIA (default off): a television / music is the likeliest "speaker" of an open window. Not a voice
        # mismatch, so no crowd note and no session close; the chain just ends.
        try:
            _media_frame = _utterance_shape.media_playing_frame(
                payload, transcript, await _media_playing(),
                named_zoe=_utterance_shape.names_zoe(((_stt_raw_var.get() or {}).get("raw")) or ""))
        except Exception as _m_exc:
            logger.debug("voice/%s media-playing window check failed (fail-open): %s", route, _m_exc)
            _media_frame = None
        if _media_frame is not None:
            logger.info("voice/%s window turn dropped: media is playing", route)
            return _media_frame
    _gate = None
    try:
        _win_verdict = _speaker_verdict(
            payload, caller, identified_by_claim=bool(await _accepted_voice_claim(payload, caller)))
    except Exception as _win_exc:
        logger.warning("voice/%s window speaker gate failed (dropping the window turn): %s", route, _win_exc)
        _win_verdict = False
    if _win_verdict is False:
        # A follow-up whose voice the server matched to a NAMED GUEST (at the window's stricter bar) is that guest still talking:
        # it passes as a GUEST turn (no member identity is created here), so a conversation with them does not need the wake
        # word every time. Off / shadow / no match: unchanged.
        try:
            import named_guests as _ng_win

            if await _ng_win.accept(payload, caller, member_identified=False) is not None:
                _win_verdict = None
        except Exception:  # noqa: BLE001 - the drop stands
            pass
    if _win_verdict is None and side_effects:
        # No verdict at all on a no-wake-word turn: the gate is off / in shadow mode, or the panel could not score (its speaker model
        # is refused / loading - 2026-11-07, ~8 h). The turn still passes, but the VOICE gives it no identity: no claim was accepted,
        # so voice_command scopes it to a guest unless a FRESH panel PIN sign-in backs a member (voice_session: a PIN is its own
        # password, and the only way in while the speaker model is down). Say so loudly: a follow-up chain with no verdict is
        # exactly what a TV can keep alive.
        _sms = (payload or {}).get("speaker_model_state")
        _sms_state = str(_sms.get("state") or "?") if isinstance(_sms, dict) else "unreported"
        if _sms_state not in ("ready", "off"):
            logger.warning("voice/%s window turn passes with NO speaker verdict (panel speaker model %s): guest scope, no identity "
                           "from the voice (a fresh PIN sign-in only)", route, _sms_state)
    try:
        _gate = _utterance_shape.window_speaker_frame(
            payload, transcript, _win_verdict,
            named_zoe=_utterance_shape.names_zoe(((_stt_raw_var.get() or {}).get("raw")) or ""))
    except Exception as _win_exc:
        logger.warning("voice/%s window speaker frame failed (dropping the window turn): %s", route, _win_exc)
        _gate = {"done": True, "reply": "", "skipped": "not_addressed", "reason": "voice_mismatch"}
    if _gate is not None and side_effects:
        if _win_verdict is False:
            import voice_clips as _vc_win

            _vc_win.record("unknown")          # a voice the gate refused: not the owner's, whatever it said
        # The rejected voice is still SOMEONE in the room: record it in the crowd log (no session, no brain, no memory write), so the
        # day-review summary is not spoken aloud on the strength of a crowd that only ever spoke into skipped follow-ups.
        try:
            import day_review_raise as _dr_win
            _dr_win.note_voice_turn("", panel_id, scope_user=None, verdict=False, claimed=None)
        except Exception as _dr_exc:
            logger.debug("window mismatch crowd note failed (non-fatal): %s", _dr_exc)
        # An unverified voice closes the panel's voice session, exactly as on the voice_command path (flag off: no-op).
        try:
            import voice_session as _vs_win
            _vs_dec = _vs_win.observe_turn(
                panel_id=panel_id, caller_source=(caller or {}).get("source"), verdict=False, claimed=None,
                pin_user=None, model_ok=False, model_reason="window_mismatch", text="")
            if _vs_dec is not None and _vs_dec.events:
                _spawn_bg(_vs_win.publish(list(_vs_dec.events)))
        except Exception as _vs_exc:
            logger.debug("window mismatch session close failed (non-fatal): %s", _vs_exc)
    return _gate


@router.post("/turn")
async def voice_turn(payload: dict, caller: dict = Depends(_require_voice_auth), db=Depends(get_db)):
    """Combined STT + LLM + TTS in a single HTTP call.

    Accepts raw audio (base64 WAV), transcribes it, sends the transcript through
    the chat pipeline, synthesizes the reply, and returns everything in one response.
    Eliminates the extra network round-trip of separate /transcribe + /command calls.

    Request: { "audio_base64": "...", "panel_id": "..." } plus the panel's speaker claim. ``panel_id`` is the device
    token's own panel (``_lane_panel_id``); a member comes only from a server-verified source (see ``voice_command``).
    """
    b64 = str((payload or {}).get("audio_base64") or "").strip()
    panel_id = _lane_panel_id(payload, caller, "turn")
    if not b64:
        raise HTTPException(status_code=400, detail="audio_base64 is required")
    _note_panel_speaker_state(payload, caller, panel_id)
    _panel_compose.abandon(panel_id)   # a new turn on this panel: an old card loses, whichever path answers it

    t_turn_start = time.monotonic()

    # t_upload: base64 decode cost is our proxy for payload unpack time.
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid base64 audio") from exc
    t_upload = time.monotonic() - t_turn_start

    suffix = ".wav" if (len(raw) >= 4 and raw[:4] == b"RIFF") else ".raw"

    # ── Phase 1: STT ──
    t_stt_start = time.monotonic()
    duration_s: float | None = None
    stt_epoch = _stt_erase_epoch()   # BEFORE the clip reaches STT
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(raw)
            wav_path = tmp.name
        duration_s = _wav_duration_seconds(wav_path) if suffix == ".wav" else None
        try:
            transcript = await _transcribe_audio(wav_path, **_turn_stt_src(payload, caller))
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
    except Exception as exc:
        t_stt = time.monotonic() - t_stt_start
        _log_voice_stt_sample(
            epoch=stt_epoch,
            caller=caller,
            route="turn",
            panel_id=panel_id,
            audio_bytes=len(raw),
            suffix=suffix,
            duration_seconds=duration_s,
            stt_seconds=t_stt,
            error=str(exc),
        )
        logger.error("voice/turn STT failed: %s", exc)
        try:
            from voice_metrics import voice_turn_count, voice_failure_reason_count
            voice_turn_count.labels(outcome="error", path="turn").inc()
            voice_failure_reason_count.labels(path="turn", reason="stt_error").inc()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc

    t_stt = time.monotonic() - t_stt_start

    # Record upload + STT histograms right away so they're observable even
    # if the turn aborts later.
    try:
        from voice_metrics import voice_stage_seconds
        voice_stage_seconds.labels(stage="upload").observe(t_upload)
        voice_stage_seconds.labels(stage="stt").observe(t_stt)
    except Exception:
        pass

    transcript = transcript.strip()
    _log_voice_stt_sample(
        epoch=stt_epoch,
        caller=caller,
        route="turn",
        panel_id=panel_id,
        audio_bytes=len(raw),
        suffix=suffix,
        transcript=transcript,
        duration_seconds=duration_s,
        stt_seconds=t_stt,
    )
    if not transcript:
        try:
            from voice_metrics import voice_turn_count, voice_failure_reason_count
            voice_turn_count.labels(outcome="empty_transcript", path="turn").inc()
            voice_failure_reason_count.labels(path="turn", reason="stt_empty").inc()
        except Exception:
            pass
        return {"ok": True, "panel_id": panel_id, "text": "", "reply": "", "audio_base64": None}

    logger.info("voice/turn panel=%s STT=%.1fs %s", panel_id, t_stt, _utt_tag(transcript))

    # The streaming request's blocking fallback carries ``window`` too: a no-wake-word turn whose voice the gate ran on and did
    # not confirm is dropped here exactly as on /turn_stream (empty reply: the daemon returns to wake mode).
    if await _window_speaker_drop(payload, caller, transcript, panel_id, route="turn") is not None:
        return {"ok": True, "panel_id": panel_id, "text": "", "reply": "", "audio_base64": None,
                "skipped": "not_addressed", "reason": "voice_mismatch", "conversation_end": True}

    # Broadcast transcript so UI shows what was heard.
    try:
        from push import broadcaster as _bc_t
        _warn_if_panel_deaf(panel_id)
        await _bc_t.broadcast(_panel_channel(panel_id), "voice:transcript", {"panel_id": panel_id, "text": transcript})
    except Exception:
        pass

    # ── Phase 2+3: Delegate to /command handler (LLM + TTS) ──
    command_payload = {
        "text": transcript,
        "panel_id": panel_id,
        "_t_turn_start": t_turn_start,  # forwarded so voice_command can record end-to-end total
    }
    if (payload or {}).get("identified_user_id"):
        command_payload["identified_user_id"] = payload["identified_user_id"]
    for _claim_key in ("voice_user_id", "voice_score"):
        if (payload or {}).get(_claim_key) is not None:
            command_payload[_claim_key] = payload[_claim_key]
    # The daemon's per-turn speaker-gate block (memory provenance; see _speaker_verdict).
    if isinstance((payload or {}).get("speaker"), dict):
        command_payload["speaker"] = payload["speaker"]
    # Which kind of no-wake-word window this turn came from: voice_command's claim gate applies the stricter window bar to it.
    if (payload or {}).get("window") in ("followup", "conversation"):
        command_payload["window"] = payload["window"]
        if payload.get("prev_reply_question"):   # Zoe's last reply asked something (the follow-up hearing note's exemption)
            command_payload["prev_reply_question"] = True
    if isinstance((payload or {}).get("utt_id"), str):      # the daemon's one id per utterance: a retried reminder create is the same request
        command_payload["utt_id"] = payload["utt_id"]

    result = await voice_command(command_payload, caller=caller, stream=False, db=db)
    result["text"] = transcript
    t_total = time.monotonic() - t_turn_start
    try:
        from voice_metrics import voice_stage_seconds, voice_turn_count
        voice_stage_seconds.labels(stage="total").observe(t_total)
        voice_turn_count.labels(
            outcome="ok" if result.get("ok") else "error",
            path="turn",
        ).inc()
    except Exception:
        pass
    logger.info("voice/turn total=%.1fs (STT=%.1fs LLM+TTS=%.1fs)", t_total, t_stt, t_total - t_stt)
    return result


def _canned_turn_response(transcript: str, reply: str, audio: Optional[bytes], panel_id: str, flags: dict, gate) -> StreamingResponse:
    """One spoken sentence answered WITHOUT the brain (the conversation opener / ender ack, the mishear clarification), in the turn_stream wire
    format: transcript line, one audio chunk when there is audio, then the done frame carrying ``flags``. ``gate`` is the speculative turn's gate
    (its verdict still decides what is audible) or None."""
    import json as _json

    async def _stream():
        yield (_json.dumps({"transcript": transcript}) + "\n").encode()
        if audio:
            yield (_json.dumps({"chunk": 0, "text": reply, "provider": "kokoro"}) + "\n").encode()
            yield base64.b64encode(audio) + b"\n"
        yield (_json.dumps({"done": True, "reply": reply, "panel_id": panel_id, **flags}) + "\n").encode()

    return StreamingResponse(
        _speculation.gate_frames(_stream(), gate) if gate is not None else _stream(),
        media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"},
    )


#: panel -> monotonic time of its last spoken "Sorry?" repair (ZOE_STT_EMPTY_REPAIR cooldown)
_EMPTY_REPAIR_LAST: dict[str, float] = {}


async def _empty_transcript_repair(payload: Optional[dict], panel_id: str) -> "Optional[tuple[str, bytes]]":
    """``(line, wav)`` for a spoken "Sorry?" on an empty transcript, or None (flag off, the panel did not offer it - no speech
    in the recording, a follow-up window, a speculative turn -, inside the per-panel cooldown, or no pre-rendered audio yet:
    the panel then chimes as today). Never raises."""
    try:
        p = payload or {}
        if not p.get("empty_repair_ok") or p.get("speculative"):
            return None
        from typed_env import flag as _flag_er

        if not _flag_er("ZOE_STT_EMPTY_REPAIR"):
            return None
        now = time.monotonic()
        last = _EMPTY_REPAIR_LAST.get(panel_id)
        if last is not None and now - last < float(_flag_er("ZOE_STT_EMPTY_REPAIR_COOLDOWN_S")):
            logger.info("STT_EMPTY_REPAIR skip panel=%s reason=cooldown", panel_id[:40])
            return None
        import voice_ack_bank
        import voice_spacer

        line = voice_spacer.repair_line(panel_id)
        audio = await voice_ack_bank.get(line) if line else None
        if not audio:
            logger.info("STT_EMPTY_REPAIR skip panel=%s reason=no_audio", panel_id[:40])
            return None
        _EMPTY_REPAIR_LAST[panel_id] = now
        try:
            from voice_metrics import voice_turn_count
            voice_turn_count.labels(outcome="empty_repair", path="turn_stream").inc()
        except Exception:  # noqa: BLE001
            pass
        logger.info("STT_EMPTY_REPAIR spoken panel=%s", panel_id[:40])
        return line, audio
    except Exception as exc:  # noqa: BLE001 - the chime is the fallback
        logger.debug("STT_EMPTY_REPAIR failed: %s", exc)
        return None


@router.post("/turn_stream")
async def voice_turn_stream(payload: dict, caller: dict = Depends(_require_voice_auth), db=Depends(get_db)):
    """Streaming variant of /turn: STT, then stream brain→sentence→TTS audio
    chunks as they are produced, so the panel starts speaking the answer ~1.3s
    in instead of waiting for the whole reply to synthesize.

    Wire format (media type application/x-zoe-audio-stream):
      line 1:        {"transcript": "..."}
      per chunk:     {"chunk": N, "text": "...", "provider": "..."}\n<base64 wav>\n
      final:         {"done": true, "reply": "...", "panel_id": "..."}
    Reuses voice_command(stream=True) for the LLM+TTS pipeline.
    """
    b64 = str((payload or {}).get("audio_base64") or "").strip()
    panel_id = _lane_panel_id(payload, caller, "turn_stream")
    if not b64:
        raise HTTPException(status_code=400, detail="audio_base64 is required")
    _note_panel_speaker_state(payload, caller, panel_id)
    _panel_compose.abandon(panel_id)   # the canned fast paths below answer before voice_command's note_turn: an old card loses
    # ZOE_SPEAKER_LATE_CLAIM (default OFF): the panel (SPEAKER_ID_ASYNC) POSTed this turn without waiting for its speaker
    # embedding; the claim follows on /turn_stream/speaker. Start waiting NOW (it overlaps upload, STT and routing) and take it
    # before the first identity-dependent step below (the window speaker gate, then voice_command's claim, scope and permission
    # gates). Nothing arrives -> the turn is an UNVERIFIED voice (fail closed). Never on a speculative turn (the daemon scores
    # those inline). Flag off: the payload key is ignored and nothing waits (an older panel never sends it).
    _late_claim_task = None
    _late_claimed = False   # set only by _take_late_claim: the turn's verdict came by the late path (or never came)
    if (payload or {}).get("speaker_pending") and not (payload or {}).get("speculative"):
        try:
            from typed_env import flag as _flag_lc

            if _flag_lc("ZOE_SPEAKER_LATE_CLAIM"):
                import voice_turn_mailbox as _mailbox

                _late_claim_task = asyncio.ensure_future(_mailbox.speaker_claims.wait_for(
                    panel_id, str((payload or {}).get("utt_id") or ""), float(_flag_lc("ZOE_SPEAKER_LATE_CLAIM_WAIT_S"))))
        except Exception as _lc_exc:  # noqa: BLE001 - the turn runs as before (no claim) when the wait cannot start
            logger.warning("voice/turn_stream late speaker claim wait not started: %s", _lc_exc)

    async def _take_late_claim() -> None:
        """Merge the late claim into ``payload`` (exactly as if it had ridden inline), or mark the voice unverified."""
        nonlocal payload, _late_claim_task, _late_claimed
        if _late_claim_task is None:
            return
        _late_claimed = True
        _t_wait = time.monotonic()
        try:
            _fields = await _late_claim_task
        except Exception:  # noqa: BLE001
            _fields = None
        _late_claim_task = None
        import voice_turn_mailbox as _mailbox

        payload = _mailbox.apply_claim(payload, _fields)
        logger.info("SPEAKER_LATE panel=%s arrived=%s waited_ms=%d", panel_id[:40], _fields is not None,
                    int((time.monotonic() - _t_wait) * 1000))

    t_turn_start = time.monotonic()
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid base64 audio") from exc
    t_upload = time.monotonic() - t_turn_start
    suffix = ".wav" if (len(raw) >= 4 and raw[:4] == b"RIFF") else ".raw"

    # Stamp household activity ONCE, here, for every accepted turn: the canned fast paths below (the conversation opener / ender ack, the
    # mishear clarification, a gate-dropped window turn) return before voice_command, which is the only other stamp. Harness / probe / CI
    # traffic is filtered inside note_voice_activity by the server-bound traffic class.
    try:
        from voice_activity import note_voice_activity as _note_voice_activity
        _note_voice_activity()
    except Exception:  # noqa: BLE001 - the deploy quiet signal must never break a turn
        pass

    # ── B1.1 speculation gate (ZOE_SPECULATIVE_TURN, default OFF) ──
    # The daemon fired this turn at its FIRST end-of-turn verdict and is still
    # listening; everything audible is held until its commit/resolve/cancel
    # arrives on /turn_stream/speculation. Registered BEFORE STT so a verdict
    # can never outrun the gate. Flag off: the fields are never read.
    _spec_gate = None
    if _speculation.speculative_turn_enabled() and (payload or {}).get("speculative"):
        _spec_turn_id = str((payload or {}).get("turn_id") or "").strip()
        if not _spec_turn_id:
            raise HTTPException(status_code=400, detail="turn_id is required for a speculative turn")
        try:
            _spec_gate = _speculation.open_gate(_spec_turn_id)
            # The resolve POST carries only audio: remember this turn's trigger for its STT_EMPTY label.
            _spec_gate.stt_trigger = _turn_stt_src(payload, caller).get("trigger", "")
        except _speculation.DuplicateTurn:
            raise HTTPException(status_code=409, detail="speculative turn_id is already active")

    def _gated(gen):
        return _speculation.gate_frames(gen, _spec_gate) if _spec_gate is not None else gen

    # ── STT (Moonshine, same waterfall as /turn) ──
    t_stt_start = time.monotonic()
    duration_s: float | None = None
    stt_epoch = _stt_erase_epoch()   # BEFORE the stream result is taken and before batch STT
    # ZOE_STT_STREAM_UNDER_SPEECH (default OFF): the daemon fed this turn's audio to a Moonshine stream while the user
    # spoke; take its finished transcript if (and only if) it provably covers this exact clip. Else batch STT below.
    _pre_text = await _take_stt_stream_text(payload, raw, suffix)
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(raw)
            wav_path = tmp.name
        duration_s = _wav_duration_seconds(wav_path) if suffix == ".wav" else None
        try:
            # pre_text only when a stream result exists (flag off = batch STT as before); src/trigger only label STT_EMPTY
            transcript = await _transcribe_audio(wav_path, **({"pre_text": _pre_text} if _pre_text else {}),
                                                 **_turn_stt_src(payload, caller))
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
    except Exception as exc:
        if _spec_gate is not None:
            _speculation.close_gate(_spec_gate)
        logger.error("voice/turn_stream STT failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc

    t_stt = time.monotonic() - t_stt_start
    try:
        from voice_metrics import voice_stage_seconds
        voice_stage_seconds.labels(stage="upload").observe(t_upload)
        voice_stage_seconds.labels(stage="stt").observe(t_stt)
    except Exception:
        pass
    transcript = (transcript or "").strip()
    _log_voice_stt_sample(
        epoch=stt_epoch,
        caller=caller,
        route="turn_stream",
        panel_id=panel_id,
        audio_bytes=len(raw),
        suffix=suffix,
        transcript=transcript,
        duration_seconds=duration_s,
        stt_seconds=t_stt,
    )

    import json as _json

    if _spec_gate is not None:
        _spec_gate.speculative_transcript = transcript

    if not transcript:
        try:
            from voice_metrics import voice_turn_count
            voice_turn_count.labels(outcome="empty_transcript", path="turn_stream").inc()
        except Exception:
            pass
        if _spec_gate is not None:
            # Nothing was processed for this prefix (no brain, no write), so
            # the daemon must run the FULL recording as a normal turn — and it
            # does that only on a ``cancelled`` done frame. This is an upstream
            # FACT, not a verdict: the daemon's commit routinely wins the slot
            # before STT returns (fire→commit ≈ 320-480 ms < a Moonshine pass),
            # so it must not go through the gate, where a won commit would pass
            # a plain ``done`` and the turn would be lost. Close the slot and
            # answer ``cancelled`` directly.
            _speculation.close_gate(_spec_gate)
            _speculation.record_outcome("empty_transcript")
            _gate_for_frames = _spec_gate
            _voice_turn_timing.log_exit_timing("speculative_empty", path="turn_stream", stages={
                "upload": t_upload, "stt": t_stt}, total_s=time.monotonic() - t_turn_start)

            async def _empty_cancelled():
                yield _speculation.ack_frame(_gate_for_frames)
                yield _speculation.cancelled_frame(_gate_for_frames, reason="empty_transcript")
            return StreamingResponse(
                _empty_cancelled(), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
            )
        # ZOE_STT_EMPTY_REPAIR (default OFF): the panel says the recording closed on real SPEECH and the turn would chime
        # (``empty_repair_ok``): a short pre-rendered "Sorry?" asks instead of the machine sound, and the panel's follow-up
        # window opens for the repeat. One per cooldown per panel (a second empty in a row chimes as today).
        _repair = await _empty_transcript_repair(payload, panel_id) if (payload or {}).get("empty_repair_ok") else None
        if _repair is not None:
            _r_line, _r_audio = _repair
            # The kiosk's text and its completion transition arrive only as push events, never from the audio stream: the
            # repair turn broadcasts the answered-turn lifecycle like the other canned answers (an empty heard transcript).
            try:
                from push import broadcaster as _bc_rep

                _rep_ch = _panel_channel(panel_id)
                await _bc_rep.broadcast(_rep_ch, "voice:transcript", {"panel_id": panel_id, "text": ""})
                await _bc_rep.broadcast(_rep_ch, "voice:responding", {"panel_id": panel_id, "text": _r_line[:200]})
                await _bc_rep.broadcast(_rep_ch, "voice:done", {"panel_id": panel_id})
            except Exception as _rep_exc:  # noqa: BLE001 - the UI push never breaks the turn
                logger.debug("STT_EMPTY_REPAIR UI broadcast failed (non-fatal): %s", _rep_exc)

            async def _repaired():
                yield (_json.dumps({"transcript": ""}) + "\n").encode()
                yield (_json.dumps({"chunk": 0, "text": _r_line, "provider": "ack-cache", "kind": "canned"}) + "\n").encode()
                yield base64.b64encode(_r_audio) + b"\n"
                yield (_json.dumps({"done": True, "reply": _r_line}) + "\n").encode()
            return StreamingResponse(
                _gated(_repaired()), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
            )

        async def _empty():
            yield (_json.dumps({"transcript": "", "done": True, "reply": ""}) + "\n").encode()
        _voice_turn_timing.log_exit_timing("empty_transcript", path="turn_stream", stages={
            "upload": t_upload, "stt": t_stt}, total_s=time.monotonic() - t_turn_start)
        return StreamingResponse(
            _gated(_empty()), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
        )

    # ── Pre-brain utterance gate: hold a clause cut mid-sentence, drop side speech ──
    # Answers with a done frame INSTEAD of running the brain, before the transcript is
    # broadcast or any memory/tool work starts, so a held or dropped turn leaves no trace
    # but this log line. ``incomplete``: the transcript ends on "and"/"but"/...; the daemon
    # listens a short extra window and re-sends ONE merged clip. ``skipped``: a follow-up
    # window utterance that names someone else (ZOE_FOLLOWUP_ADDRESSED, default off).
    # Never on a speculative turn (its own verdict protocol owns it). Fail-open.
    if _spec_gate is not None and (payload or {}).get("window") in _utterance_shape.WINDOWS:
        # A speculative FOLLOW-UP / CONVERSATION turn (B1.1 in no-wake-word windows): the pre-brain gates below never run on a
        # speculative turn, so ask them here WITHOUT side effects. One that would drop the turn (an unconfirmed voice, side
        # speech) cancels the speculation instead: nothing ran, so the daemon runs the FULL recording as a normal window turn,
        # which meets the same gates with their side effects. Fail-closed: an error cancels too.
        try:
            _would_drop = await _window_speaker_drop(payload, caller, transcript, panel_id, route="turn_stream",
                                                     side_effects=False)
            if _would_drop is None:
                _would_drop = _utterance_shape.gate_frame(payload, transcript)
        except Exception as _spec_win_exc:
            logger.warning("voice/turn_stream speculative window gate failed (cancelling): %s", _spec_win_exc)
            _would_drop = {"error": True}
        if _would_drop is not None:
            _speculation.close_gate(_spec_gate)
            _speculation.record_outcome("window_gate")
            _gate_for_window = _spec_gate
            _voice_turn_timing.log_exit_timing("speculative_window", path="turn_stream", stages={
                "upload": t_upload, "stt": t_stt}, total_s=time.monotonic() - t_turn_start)

            async def _window_cancelled():
                yield _speculation.ack_frame(_gate_for_window)
                yield _speculation.cancelled_frame(_gate_for_window, reason="window_gate")
            return StreamingResponse(
                _window_cancelled(), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
            )

    # ZOE_SPEAKER_LATE_CLAIM: while the claim is still on its way, a WAKE turn's router runs now on the same normalised words
    # voice_command would route (read-only; handed over below, so it never runs twice). A window turn waits: the speaker gate
    # may drop it, and a dropped turn must leave no router row.
    _early_route_task = None
    _early_route_text = ""
    if _late_claim_task is not None and _spec_gate is None and not (payload or {}).get("window"):
        try:
            import semantic_router as _sr_early

            if _sr_early.is_enabled():
                _early_route_text = _normalize_voice_command_text(transcript)
                _early_route_task = asyncio.ensure_future(asyncio.to_thread(_sr_early.route, _early_route_text))
        except Exception as _er_exc:  # noqa: BLE001 - voice_command routes as always
            logger.debug("voice/turn_stream early route skipped: %s", _er_exc)
    if _late_claim_task is not None:
        await _take_late_claim()

    _gate = None
    _t_gate0 = time.monotonic()
    # A no-wake-word window turn must carry its OWN matching voice: one the speaker gate RAN on and did not confirm is
    # not for Zoe (a television, another person) - dropped here, before any brain / memory / identity work, which ends the
    # panel's follow-up chain. Never a speculative turn. A None verdict (gate off / shadow) is today's behaviour, but an
    # ERROR while judging a window turn FAILS CLOSED (dropped): unknown is not the member.
    if _spec_gate is None:
        _gate = await _window_speaker_drop(payload, caller, transcript, panel_id, route="turn_stream")
    try:
        if _gate is None:
            _gate = _utterance_shape.gate_frame(payload, transcript, speculative=_spec_gate is not None)
    except Exception as _gate_exc:
        logger.warning("voice/turn_stream utterance gate failed (non-fatal): %s", _gate_exc)
        _gate = None
    if _gate is not None:
        _gate_kind = "incomplete" if _gate.get("incomplete") else "not_addressed"
        logger.info("voice/turn_stream panel=%s %s (%s): %s", panel_id, _gate_kind,
                    _gate.get("reason") or "trailing continuation word", _utt_tag(transcript))
        try:
            from voice_metrics import voice_turn_count
            voice_turn_count.labels(outcome=_gate_kind, path="turn_stream").inc()
        except Exception:
            pass

        _voice_turn_timing.log_exit_timing(_gate_kind, path="turn_stream", stages={
            "upload": t_upload, "stt": t_stt, "gate": time.monotonic() - _t_gate0},
            total_s=time.monotonic() - t_turn_start)

        async def _gated_done():
            yield (_json.dumps(_gate) + "\n").encode()
        return StreamingResponse(
            _gated_done(), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
        )

    # ── Mishear clarification (ZOE_MISHEAR_CLARIFY, default OFF) ──
    # A SHORT feeling-shaped line whose STT looks unreliable (slow for its clip), that routes to chat and carries no explicit emotional cue,
    # is more likely a mishearing than a disclosure (2026-10-14: a device command heard as "I'm feeling a lot." drew a counsellor reply).
    # Zoe asks "Sorry, what was that?" INSTEAD of the brain: no transcript broadcast, no memory write; the question opens the panel's normal
    # follow-up window and the repeat is answered whatever it is (one clarification in a row). Never on a speculative turn. Fail-open.
    # Flag off: ``mode()`` is one env read and nothing else runs. Doc: docs/knowledge/voice-pipeline.md, mishear_clarify.py.
    import forget_route as _forget_route_ts

    # neither canned line below may answer a forget instruction (voice_command gives it to the forget route)
    _is_a_forget = _forget_route_ts.decide(_normalize_voice_command_text(transcript)) is not None
    _mc = None
    _mc_text = transcript
    try:
        import mishear_clarify as _mishear
        if _mishear.mode() != "off" and _spec_gate is None and not _is_a_forget:
            _mc_text = _normalize_voice_command_text(transcript)

            def _mc_route(_t: str):
                import semantic_router as _sr_mc
                return _sr_mc.route(_t) if _sr_mc.is_enabled() else None
            # evaluate() may call the router (sync, ~400 ms with the sidecar): run it off the event loop (A1)
            _mc = await asyncio.to_thread(
                _mishear.evaluate,
                _mc_text,
                panel_id=panel_id,
                clip_s=duration_s or _mishear.wav_seconds(raw),
                stt_s=t_stt,
                window=str((payload or {}).get("window") or ""),
                prev_reply_question=bool((payload or {}).get("prev_reply_question")),
                in_conversation=bool((payload or {}).get("conversation")),
                continued=bool((payload or {}).get("continued")),
                route_fn=_mc_route,
            )
    except Exception as _mc_exc:
        logger.warning("voice/turn_stream mishear guard failed (non-fatal): %s", _mc_exc)
        _mc = None
    if _mc is not None and _mc.action == "clarify" and not _mc.shadow:
        _mc_audio = None
        _t_mc_tts0 = time.monotonic()
        try:
            _mc_audio = await _synthesize_kokoro_sidecar(_mc.reply)
        except Exception as _mc_tts_exc:
            logger.warning("voice/turn_stream mishear clarification TTS failed: %s", _mc_tts_exc)
        if _mc_audio:
            try:
                from voice_metrics import voice_turn_count
                voice_turn_count.labels(outcome="mishear_clarify", path="turn_stream").inc()
            except Exception:
                pass
            try:
                from conversation_opener import broadcast_conversation_turn
                await broadcast_conversation_turn(panel_id, _mc.reply, {})
            except Exception:
                pass
            _voice_turn_timing.log_exit_timing("mishear_clarify", path="turn_stream", stages={
                "upload": t_upload, "stt": t_stt, "tts": time.monotonic() - _t_mc_tts0},
                total_s=time.monotonic() - t_turn_start)
            return _canned_turn_response(transcript, _mc.reply, _mc_audio, panel_id, {}, None)
        # No audio, no clarification: a silent turn is worse than answering. The memory of "just clarified" goes with it.
        _mishear.forget(panel_id)
        _mc = None

    logger.info("voice/turn_stream panel=%s STT=%.2fs %s", panel_id, t_stt, _utt_tag(transcript))
    try:
        from push import broadcaster as _bc_t
        _warn_if_panel_deaf(panel_id)
        _tx_push = _bc_t.broadcast(_panel_channel(panel_id), "voice:transcript", {"panel_id": panel_id, "text": transcript})
        if _spec_gate is None:
            await _tx_push
        else:
            # B1.1: a speculative turn's transcript is a PREFIX until the verdict: shown on commit, never on cancel (a cancelled
            # speculative start leaves no trace on the panel either; the full recording's own turn shows its words).
            _tx_token = _speculation.bind(_spec_gate)
            try:
                _spawn_bg(_tx_push)
            finally:
                _speculation.unbind(_tx_token)
    except Exception:
        pass

    # ── Conversation opener / ender fast-path (the REAL panel lane) ──
    # "hey zoe, let's talk" → instant warm ack + {"conversation_mode": true} on
    # the done frame; the panel daemon then holds an open conversation (long
    # no-wake-word listen windows). An ender ("that's all" / "goodbye") is
    # honoured ONLY when the daemon reports an active conversation in its
    # payload, and closes it with {"conversation_end": true}. Both skip the
    # brain entirely (voice_presence-style fast-path). Flag-gated OFF.
    try:
        from conversation_opener import (
            broadcast_conversation_turn,
            conversation_opener_enabled,
            is_conversation_ender,
            maybe_conversation_opener,
            next_ender_ack,
        )
        _fast_ack = None
        _fast_flags: dict = {}
        if conversation_opener_enabled() and not _is_a_forget:
            _in_conv = bool((payload or {}).get("conversation"))
            _opener = maybe_conversation_opener(transcript)
            if _opener:
                _fast_ack = str(_opener.get("phrase") or "I'm listening.")
                _fast_flags = {"conversation_mode": True}
            elif _in_conv and is_conversation_ender(transcript):
                _fast_ack = next_ender_ack()
                _fast_flags = {"conversation_end": True}
    except Exception as _conv_exc:  # never let the fast-path break a turn
        logger.debug("voice/turn_stream conversation fast-path skipped: %s", _conv_exc)
        _fast_ack = None
        _fast_flags = {}
    if _fast_ack:
        logger.info(
            "voice/turn_stream panel=%s conversation %s: %s",
            panel_id, "OPENED" if _fast_flags.get("conversation_mode") else "ENDED", _utt_tag(transcript),
        )
        _ack_audio = None
        _t_ack_tts0 = time.monotonic()
        try:
            _ack_audio = await _synthesize_kokoro_sidecar(_fast_ack)
        except Exception as _tts_exc:
            logger.warning("voice/turn_stream conversation ack TTS failed: %s", _tts_exc)
        _t_ack_tts = time.monotonic() - _t_ack_tts0

        # Panel text for the ack + the conversation flags (voice:responding/done),
        # as every voice_command turn already emits. A speculative turn's push
        # waits for the verdict and is dropped on cancel, like its other effects.
        _ui_push = broadcast_conversation_turn(panel_id, _fast_ack, _fast_flags)
        if _spec_gate is None:
            await _ui_push
        else:
            _ui_token = _speculation.bind(_spec_gate)
            try:
                _spawn_bg(_ui_push)
            finally:
                _speculation.unbind(_ui_token)

        try:
            from voice_metrics import voice_turn_count
            voice_turn_count.labels(outcome="ok", path="turn_stream").inc()
        except Exception:
            pass
        _voice_turn_timing.log_exit_timing(
            "conversation_open" if _fast_flags.get("conversation_mode") else "conversation_end", path="turn_stream",
            stages={"upload": t_upload, "stt": t_stt, "tts": _t_ack_tts}, total_s=time.monotonic() - t_turn_start)
        return _canned_turn_response(transcript, _fast_ack, _ack_audio, panel_id, _fast_flags, _spec_gate)

    # The turn's spacer state, shared with voice_command (which fills in the router's domain and may speak the tool ack): the
    # timer filler below and that ack are ONE budget, one spacer per turn (voice_spacer).
    from voice_spacer import SpacerTurn as _SpacerTurn

    _spacer = _SpacerTurn(panel_key=panel_id, text=transcript, user_id="")   # no payload identity (voice_command decides)
    command_payload = {
        "text": transcript,
        "panel_id": panel_id,
        "_t_turn_start": t_turn_start,
        "_spacer": _spacer,
    }
    if _mc is not None and _mc.router is not None:
        # The mishear guard already ran the router on this exact (normalised) text: hand it over instead of routing twice.
        command_payload["_router_decision"] = _mc.router
        command_payload["_router_text"] = _mc_text
    elif _early_route_task is not None:
        try:
            command_payload["_router_decision"] = await _early_route_task
            command_payload["_router_text"] = _early_route_text
        except Exception as _er_exc:  # noqa: BLE001 - voice_command routes as always
            logger.debug("voice/turn_stream early route failed: %s", _er_exc)
    if (payload or {}).get("identified_user_id"):
        command_payload["identified_user_id"] = payload["identified_user_id"]
    for _claim_key in ("voice_user_id", "voice_score"):
        if (payload or {}).get(_claim_key) is not None:
            command_payload[_claim_key] = payload[_claim_key]
    # The daemon's per-turn speaker-gate block (memory provenance; see _speaker_verdict).
    if isinstance((payload or {}).get("speaker"), dict):
        command_payload["speaker"] = payload["speaker"]
    # Which kind of no-wake-word window this turn came from: voice_command's claim gate applies the stricter window bar to it.
    if (payload or {}).get("window") in ("followup", "conversation"):
        command_payload["window"] = payload["window"]
        if payload.get("prev_reply_question"):   # Zoe's last reply asked something (the follow-up hearing note's exemption)
            command_payload["prev_reply_question"] = True
    if isinstance((payload or {}).get("utt_id"), str):      # the daemon's one id per utterance: a retried reminder create is the same request
        command_payload["utt_id"] = payload["utt_id"]

    # Delegate LLM + per-sentence TTS to the existing streaming pipeline.
    # (voice_command's stream generator records the downstream llm_first_token /
    # tts_first_byte / total stage metrics + a path="command" turn count.)
    # Launch the brain WITHOUT awaiting it here: voice_command does its tier
    # routing / brain work BEFORE returning (measured live: 5-11s on chat turns,
    # with the stream only starting afterwards). Racing it as a task lets the response
    # begin immediately — and lets the thinking filler actually speak while the
    # brain is still working, instead of timing an already-finished wait.
    # B1.1 phase 2: bind the gate for voice_command's task tree so its side
    # effects wait for the verdict (the task copies the context at creation).
    _spec_token = _speculation.bind(_spec_gate) if _spec_gate is not None else None
    # ZOE_SPEAKER_LATE_CLAIM: this turn's verdict came late (or never) -> tell voice_command through its task's copied context,
    # never through the payload (a client could send that key). Reset at once so nothing later in this request sees it.
    _late_token = _SPEAKER_LATE_TURN.set(True) if _late_claimed else None
    try:
        sub_task = asyncio.ensure_future(voice_command(command_payload, caller=caller, stream=True, db=db))
    finally:
        if _late_token is not None:
            _SPEAKER_LATE_TURN.reset(_late_token)
        if _spec_token is not None:
            _speculation.unbind(_spec_token)

    def _filler_enabled() -> bool:
        return env_bool("ZOE_VOICE_FILLER_ENABLED", default=False)

    async def _wrapped():
      # try/finally: if the client disconnects mid-stream, Starlette closes this
      # generator — without the cancel, sub_task (brain+TTS) would keep burning
      # resources for a dead connection.
      _first_task = None
      try:
        # Lead with the transcript so the panel can show/log what was heard
        # before the first audio chunk arrives.
        yield (_json.dumps({"transcript": transcript}) + "\n").encode()
        # ── First-turn-of-day greeting (flag-gated, default off) ─────────────
        # Emit the time-of-day greeting as its OWN leading spoken chunk so it fires
        # once per local day, ahead of the answer and decoupled from the reply text
        # (no UI-card pollution). The phrase is pre-warmed in the Kokoro sidecar, so
        # this is ~instant. Keyed by `panel_id` ONLY — a single stable namespace:
        # "first turn of the day at this panel". Mixing in a per-turn speaker id
        # would double-greet the same person across the two key spaces.
        try:
            from voice_greeting import greeting_prefix
            _greet = greeting_prefix(panel_id)
            if _greet:
                _greet_audio = await _synthesize_kokoro_sidecar(f"{_greet}.")
                if _greet_audio:
                    _spacer.lead_audio.append((time.monotonic(), _greet_audio))
                    yield (_json.dumps({"chunk": -2, "text": f"{_greet}.", "provider": "greeting"}) + "\n").encode()
                    yield base64.b64encode(_greet_audio) + b"\n"
        except Exception as _greet_exc:
            logger.debug("voice/turn_stream greeting skipped: %s", _greet_exc)
        # ── Thinking filler: if the first REAL audio isn't ready within
        # ZOE_VOICE_FILLER_AFTER_S (1.6s), speak a short ack NOW. The wait has
        # two lazy boundaries: voice_command returning (some tiers do all their
        # routing/brain work before returning) AND the first body chunk (the
        # chat tier returns its StreamingResponse instantly and does the brain
        # work inside the generator) — the filler must race BOTH. ──
        _t_stream0 = time.monotonic()
        try:
            _after = float(os.environ.get("ZOE_VOICE_FILLER_AFTER_S", "1.6"))
        except (TypeError, ValueError):
            _after = 1.6

        async def _filler_lines():
            # voice_spacer decides: ONE spacer per turn (the tool ack shares the budget), never the panel's last line, a
            # family that fits the router domain, and silence on a chat turn, a disclosure, or a first token expected
            # within ZOE_VOICE_FILLER_EXPECT_MIN_S. The pool is the lexicon's "spacer" (ZOE_VOICE_FILLER_PHRASES pins it).
            _phrase = _spacer.timer_line()
            if not _phrase:
                return []
            try:
                _fill_audio = await _synthesize_kokoro_sidecar(_phrase)
                if _fill_audio:
                    _spacer.lead_audio.append((time.monotonic(), _fill_audio))
                    logger.info("voice/turn_stream filler spoken (%r) while brain works", _phrase)
                    return [
                        (_json.dumps({"chunk": -1, "text": _phrase, "provider": "filler"}) + "\n").encode(),
                        base64.b64encode(_fill_audio) + b"\n",
                    ]
            except Exception as _f_exc:
                logger.debug("voice filler skipped: %s", _f_exc)
            _spacer.release("timer")   # nothing was spoken: the turn's spacer is free again
            return []

        sub = None
        # One filler attempt per turn: gate on attempted (not spoken), or a
        # failed synthesis in the first race would let the second race fire a
        # too-late filler on its 0.1s floor budget.
        _filler_attempted = False
        if _filler_enabled():
            try:
                sub = await asyncio.wait_for(asyncio.shield(sub_task), timeout=_after)
            except asyncio.TimeoutError:
                pass  # brain still working — speak the filler below
            except Exception:
                sub = None  # brain failed fast — the unified error frame below reports it
            if sub is None and not sub_task.done():
                _filler_attempted = True
                for _line in await _filler_lines():
                    yield _line
        if sub is None:
            try:
                sub = await sub_task
            except Exception as _sub_exc:
                # Errors used to raise before the StreamingResponse existed; now
                # the stream has started, so surface them as an error frame the
                # daemon already understands (logs + aborts the turn).
                logger.error("voice/turn_stream brain failed: %s", _sub_exc)
                yield (_json.dumps({"error": str(_sub_exc)[:200], "done": True, "reply": ""}) + "\n").encode()
                return
        try:
            from voice_metrics import voice_turn_count
            voice_turn_count.labels(outcome="ok", path="turn_stream").inc()
        except Exception:
            pass
        def _frame_has_audio(_frame: bytes) -> bool:
            # A "chunk" or "full_audio" header means audio is on the wire (the
            # b64 line follows immediately); a non-JSON line IS a b64 audio line.
            try:
                _o = _json.loads(_frame)
            except Exception:
                return True
            return isinstance(_o, dict) and ("chunk" in _o or "full_audio" in _o)

        if hasattr(sub, "body_iterator"):
            _body = sub.body_iterator
            if _filler_enabled() and not _filler_attempted:
                # voice_command returned fast, but its generator is lazy — the
                # brain work happens on the first pull. Race until the first
                # frame that actually CARRIES AUDIO, forwarding text-only frames
                # (processing_ack, status lines) as they arrive: a frame the
                # panel can't play must not silence the filler (live: the
                # text-only processing_ack landed at 0.6s and defeated the
                # race while first audio was still 4-6s away).
                _deadline = _t_stream0 + _after
                _ended = False
                while True:
                    _remaining = _deadline - time.monotonic()
                    if _remaining <= 0:
                        _filler_attempted = True
                        for _line in await _filler_lines():
                            yield _line
                        break
                    _first_task = asyncio.ensure_future(_body.__anext__())
                    try:
                        _frame = await asyncio.wait_for(asyncio.shield(_first_task), timeout=_remaining)
                        _first_task = None
                    except asyncio.TimeoutError:
                        _filler_attempted = True
                        for _line in await _filler_lines():
                            yield _line
                        try:
                            _frame = await _first_task
                        except StopAsyncIteration:
                            _ended = True
                        _first_task = None
                        if not _ended:
                            yield _frame
                        break
                    except StopAsyncIteration:
                        _first_task = None
                        _ended = True
                        break
                    yield _frame
                    if _frame_has_audio(_frame):
                        break
                if _ended:
                    return
            async for chunk in _body:
                yield chunk
            return
        # voice_command returns a plain dict (not a StreamingResponse) on the
        # skybridge / confirmation-dialog / pi-direct paths regardless of the
        # stream flag. Those already hold the full reply + synthesized audio, so
        # forward it as a one-shot full_audio frame the panel plays via its
        # robust player (handles wav AND mp3) instead of crashing on the missing
        # body_iterator.
        result = sub if isinstance(sub, dict) else {}
        reply_text = str(result.get("reply") or "")
        audio_b64 = result.get("audio_base64")
        if audio_b64:
            # Pre-synthesized (confirmation / pi-direct paths) — one-shot frame.
            yield (_json.dumps({
                "full_audio": str(audio_b64),
                "content_type": result.get("content_type") or "audio/wav",
                "reply": reply_text[:200],
            }) + "\n").encode()
        elif reply_text:
            # Instant segment-stitch for known TEMPLATED replies (weather/time):
            # assemble the audio from cached, finite-vocabulary phrase segments
            # (~7ms) instead of a ~1-2.5s full synth. Flag-gated + fully fallback-
            # safe — a non-match / out-of-vocab / synth miss returns None and we
            # drop straight into the normal per-sentence synth below unchanged.
            _stitched = None
            try:
                from voice_stitch import stitch_reply
                _stitched = await stitch_reply(reply_text, _synthesize_kokoro_sidecar)
            except Exception as _st_exc:
                logger.debug("voice/turn_stream stitch skipped: %s", _st_exc)
                _stitched = None
            if _stitched:
                yield (_json.dumps({"chunk": 0, "text": reply_text[:80], "provider": "stitch"}) + "\n").encode()
                yield base64.b64encode(_stitched) + b"\n"
            # Skybridge fast-path returned text only (stream mode) — synthesize it
            # sentence-by-sentence so the panel starts speaking in ~0.6s instead of
            # waiting for the whole reply to synthesize. (Skipped when stitched.)
            _chunk = 0
            for _sentence in (_split_sentences(reply_text) if not _stitched else []):
                _sentence = _sentence.strip()
                if not _sentence:
                    continue
                _provider = "kokoro-sidecar"
                try:
                    _wav = await _synthesize_kokoro_sidecar(_sentence)
                except Exception:
                    _wav = None
                if not _wav:
                    # Sidecar down — retry via synthesize(), which honours
                    # ZOE_TTS_MODE: Kokoro-only by default (503 -> chunk skipped);
                    # the legacy fallback chain runs only when explicitly set.
                    try:
                        _resp = await synthesize({"text": _sentence}, caller=caller)
                        _wav = _resp.body
                        _provider = _resp.headers.get("X-Zoe-TTS-Provider", "fallback")
                    except Exception:
                        _wav = None
                if not _wav:
                    continue
                yield (_json.dumps({"chunk": _chunk, "text": _sentence[:80],
                                    "provider": _provider}) + "\n").encode()
                yield base64.b64encode(_wav) + b"\n"
                _chunk += 1
        yield (_json.dumps({"done": True, "reply": reply_text}) + "\n").encode()

      finally:
        if _first_task is not None and not _first_task.done():
            _first_task.cancel()
        if not sub_task.done():
            sub_task.cancel()

    return StreamingResponse(
        _gated(_wrapped()), media_type="application/x-zoe-audio-stream", headers={"Cache-Control": "no-cache"}
    )


async def _take_stt_stream_text(payload: dict, raw: bytes, suffix: str) -> str | None:
    """Finished under-speech transcript for this turn's clip, or None (-> batch STT). Never raises."""
    _stt_stream_raw_var.set("")
    sid = (payload or {}).get("stt_stream_id")
    if not sid or not _stt_stream.stream_under_speech_enabled():
        return None
    # A speculative (B1.1) turn never takes a stream, whatever the client sends: take() is single-use, so a
    # speculative turn would consume the stream and leave the committed turn on batch STT. Server-enforced.
    if (payload or {}).get("speculative"):
        logger.info("STT_STREAM outcome=fallback reason=speculative finish_ms=0")
        return None
    t0 = time.monotonic()
    reason, text, sess = "ok", None, None
    try:
        sess = _stt_stream.take(sid) if _stt_stream.valid_stream_id(sid) else None
        n_wav = _stt_stream.wav_sample_count(raw) if suffix == ".wav" else None
        try:
            expected = int((payload or {}).get("stt_stream_samples"))
        except (TypeError, ValueError):
            expected = -1
        if sess is None:
            reason = "no_session"
        elif n_wav is None or n_wav != expected:
            sess.abort()
            reason = "wav_mismatch"
        else:
            lines, reason = await asyncio.get_running_loop().run_in_executor(
                None, sess.finish, expected, _stt_stream.finish_timeout_s())
            if lines is not None:
                text = _strip_wake_word(list(lines)) or None
                if text is None:
                    reason = "empty"
                else:
                    _stt_stream_raw_var.set(" ".join(ln.strip() for ln in lines if ln and ln.strip()))
                    # these words were transcribed while the member spoke, before this route read the turn's epoch: an
                    # erase since the first chunk makes every erasable write of the turn refuse
                    import local_text_logs

                    local_text_logs.turn_predates(getattr(sess, "erase_epoch", None))
    except Exception as exc:
        reason = f"error:{exc.__class__.__name__}"
        text = None
    # passes / max_pass_ms / leftover_ms / force / force_ms: SttStreamSession.log_fields (numbers and slugs, never text)
    fields = ""
    try:
        fields = " " + sess.log_fields() if sess is not None and hasattr(sess, "log_fields") else ""
    except Exception:  # noqa: BLE001 - instrumentation never touches the turn
        fields = ""
    logger.info("STT_STREAM outcome=%s reason=%s finish_ms=%d%s", "hit" if text else "fallback", reason,
                int((time.monotonic() - t0) * 1000), fields)
    return text


@router.post("/stt_stream/chunk")
async def voice_stt_stream_chunk(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Under-speech STT upload (flag ``ZOE_STT_STREAM_UNDER_SPEECH``, default OFF; 409 when off so a daemon latches).

    ``{"stream_id": <hex>, "seq": <int from 0>, "pcm_base64": <PCM16-LE 16 kHz mono>}``. The audio is queued for a
    worker thread (this handler never waits on the model). The turn that follows names the stream on /turn_stream.
    """
    if not _stt_stream.stream_under_speech_enabled():
        raise HTTPException(status_code=409, detail="stt stream upload is disabled")
    sid = (payload or {}).get("stream_id")
    if not _stt_stream.valid_stream_id(sid):
        raise HTTPException(status_code=400, detail="invalid stream_id")
    try:
        seq = int((payload or {}).get("seq"))
        pcm = base64.b64decode(str((payload or {}).get("pcm_base64") or ""), validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid chunk") from exc
    if not pcm:
        raise HTTPException(status_code=400, detail="empty chunk")

    epoch = _stt_erase_epoch()   # BEFORE these samples reach the stream: the taking turn compares it (_take_stt_stream_text)
    sess = await asyncio.get_running_loop().run_in_executor(
        None, _stt_stream.get_or_open, sid, seq, _open_moonshine_stream, _moonshine_infer_lock)
    if sess is None:
        raise HTTPException(status_code=429, detail="stt stream refused (unknown stream or too many sessions)")
    if epoch is not None and (getattr(sess, "erase_epoch", None) is None or epoch < sess.erase_epoch):
        sess.erase_epoch = epoch     # the EARLIEST chunk's reading (epochs only grow): words streamed after it may predate an erase
    return {"ok": sess.feed(seq, pcm), "samples": sess.samples_fed}


def _device_panel_only(caller: Optional[dict], what: str) -> str:
    """The panel whose DEVICE credential made this call. A late ``what`` is the panel's own report about its own turn: a member's
    session (accepted by ``_require_voice_auth`` for other voice lanes) must never write into a panel's turn, whatever panel_id it
    names, so only the device token's own panel is accepted (403 otherwise)."""
    c = caller or {}
    own = str(c.get("panel_id") or "").strip()
    if c.get("source") != "device" or not own:
        logger.warning("voice %s refused: caller is not a panel device credential (source=%s)", what, c.get("source"))
        raise HTTPException(status_code=403, detail=f"a {what} is accepted only from the panel's device credential")
    return own


@router.post("/turn_stream/speaker")
async def voice_turn_stream_speaker(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """The speaker claim of a turn the panel POSTed without waiting for it (panel ``SPEAKER_ID_ASYNC``, server
    ``ZOE_SPEAKER_LATE_CLAIM``). Delivered to the waiting turn by (the token's panel, ``utt_id``); only the claim keys a turn
    payload could carry are taken, and the turn's own gates judge it exactly as an inline claim. 409 with the flag off."""
    from typed_env import flag as _flag_lc

    if not _flag_lc("ZOE_SPEAKER_LATE_CLAIM"):
        raise HTTPException(status_code=409, detail="late speaker claims are off (ZOE_SPEAKER_LATE_CLAIM)")
    import voice_turn_mailbox as _mailbox

    panel_id = _device_panel_only(caller, "speaker claim")
    utt_id = str((payload or {}).get("utt_id") or "")
    if not _mailbox.claim_fields(payload or {}):
        raise HTTPException(status_code=400, detail="no valid speaker claim fields")
    ok = _mailbox.deliver_claim(panel_id, utt_id, payload or {})
    return {"ok": ok}


@router.post("/turn_stream/played")
async def voice_turn_stream_played(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Which chunks of a barged reply the panel fully PLAYED (panel ``VOICE_PLAYED_REPORT``, server ``ZOE_VOICE_SAVE_HEARD``):
    the reply's history row keeps only those. 409 with the flag off."""
    from typed_env import flag as _flag_sh

    if not _flag_sh("ZOE_VOICE_SAVE_HEARD"):
        raise HTTPException(status_code=409, detail="heard-only history is off (ZOE_VOICE_SAVE_HEARD)")
    import voice_turn_mailbox as _mailbox

    chunks = _mailbox.played_chunks(payload or {})
    if chunks is None:
        raise HTTPException(status_code=400, detail="played_chunks must be a list of chunk indexes")
    panel_id = _device_panel_only(caller, "played report")
    ok = _mailbox.played_reports.deliver(panel_id, str((payload or {}).get("utt_id") or ""), chunks)
    return {"ok": ok}


@router.post("/turn_stream/speculation")
async def voice_turn_stream_speculation(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """B1.1 verdict for a speculative /turn_stream turn (flag-gated, default OFF).

    ``{"turn_id": ..., "action": "commit" | "cancel" | "resolve", "audio_base64"?}``
    ``resolve`` carries the FINAL utterance (speech resumed after the first
    verdict): it is transcribed here and compared with the speculative
    transcript — equivalent releases the held audio, otherwise the speculative
    turn is cancelled and the daemon runs the normal turn. Unknown/expired
    turn_id → 404 (the max-hold valve already cancelled it).
    """
    if not _speculation.speculative_turn_enabled():
        raise HTTPException(status_code=409, detail="speculative turns are disabled")
    turn_id = str((payload or {}).get("turn_id") or "").strip()
    action = str((payload or {}).get("action") or "").strip().lower()
    if action not in _speculation.ACTIONS:
        raise HTTPException(status_code=400, detail="action must be commit, cancel or resolve")
    gate = _speculation.get_gate(turn_id)
    if gate is None:
        raise HTTPException(status_code=404, detail="unknown or expired speculative turn")
    final_transcript = None
    if action == "resolve":
        b64 = str((payload or {}).get("audio_base64") or "").strip()
        if not b64:
            raise HTTPException(status_code=400, detail="audio_base64 is required for resolve")
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid base64 audio") from exc
        suffix = ".wav" if (len(raw) >= 4 and raw[:4] == b"RIFF") else ".raw"
        _stt_erase_epoch()   # the class rule for every STT route (nothing here writes an erasable store today)
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(raw)
                wav_path = tmp.name
            try:
                final_transcript = (await _transcribe_audio(wav_path, src=_turn_stt_src(payload, caller)["src"],
                                                            trigger=getattr(gate, "stt_trigger", "")) or "").strip()
            finally:
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass
        except Exception as exc:
            # STT failure is not a verdict: fail closed. The gate drops the
            # held audio rather than guessing the resume was noise.
            gate.resolve("cancel", reason="resolve_stt_failed")
            logger.error("voice/turn_stream speculation resolve STT failed: %s", exc)
            return {"ok": True, "turn_id": turn_id, "action": "cancel", "verdict": "cancel"}
    gate.resolve(action, final_transcript=final_transcript)
    return {"ok": True, "turn_id": turn_id, "action": action, "verdict": gate.verdict()}


# The member this panel's last turn was server-verified as (a voice match OR a signed-in/PIN session: the turn's scope
# identity) is a GUESS of who speaks next, used ONLY to choose which member's system prompt the wake KV warm renders (a
# cache-shaping hint) - never as an identity, never to read or write anything for that member. It lives in ``warm_speaker``
# (persisted across restarts, 12 h age cap, removed by forget): a process-only memo left the first wake after every deploy
# on the guest envelope and the member's first turn re-prefilled ~1k tokens (2026-10-28).


def _note_voice_speaker(panel_id: str, member: Optional[str], epoch: Optional[int] = None) -> None:
    """Remember ``member`` as ``panel_id``'s likely next speaker (a real, server-verified member only). ``epoch`` is
    ``warm_speaker.forget_epoch()`` read at the START of the turn: a forget during the turn makes this a no-op."""
    real = _real_user_or_none(member)
    if not panel_id or not real:
        return
    import warm_speaker

    warm_speaker.note(panel_id, real, epoch=epoch)


def _brain_prewarm_on_wake_enabled() -> bool:
    return env_bool("ZOE_BRAIN_PREWARM_ON_WAKE", default=True)


_WARM_MEMO_READ_TIMEOUT_S = 0.2   # how long a wake's KV warm waits for the persisted likely-speaker memo


async def _prewarm_brain_for_panel(panel_id: str) -> None:
    """On wake-word, warm what the first turn would otherwise pay for cold. Fully
    best-effort and backgrounded - must never delay or break the wake acknowledgement.

    Runs on EVERY wake, identified or not. Identity decides only the member-scoped
    half (below); it is never a precondition for the warm itself:

    * The brain's cacheable prefix (system prompt + tool block) is the same bytes for
      every user and session up to the member's manner block and user-model card, which the sidecar
      appends to the system prompt ahead of the tool block - so ``zoe_flue_client.warm_kv_prefix`` loads it into llama-server's
      one slot with a throwaway turn (as the panel's likely speaker when known, else an explicit guest;
      the member's manner block + card sit ahead of the tool block, so a guest warm cannot serve a member). This is what hides the ~2.7k-token cold
      prefill (TTFT ~4.8 s cold vs ~1.1-1.7 s warm). Live lane only.
    * The core (Pi) worker is keyed on (user, session): warmed for the member of a FRESH
      panel session, else for ``guest`` - the same key the turn's ``effective_user`` gets
      (``_resolve_fresh_panel_member``, never the panel's last signed-in member). Only
      spawned when the core lane can serve; the Flue lane never reads it.
    * A member's facts cache is warmed only for a member. A guest has no memory to warm
      and nothing about a member is ever read on a guest's behalf.

    Nothing here refreshes a PIN or voice session (only a turn's own identity does, #2034).
    """
    try:
        if not _brain_prewarm_on_wake_enabled():
            return
        from brain_dispatch import failover_enabled, use_flue_brain
        flue_lane = use_flue_brain()
        _t0 = time.monotonic()
        # Started FIRST: it needs neither a session nor an identity, so nothing below (a session lookup, the
        # identity read) can lose the wake its warm. Never raises; detached from this coroutine's own failures.
        # The KV warm renders the system prompt of the panel's LIKELY speaker (the member this panel last
        # verified by voice, persisted memo; else a bound/fresh-PIN member; else guest), because the member's
        # manner block + user-model card sit ahead of the tool block and a guest warm cannot be resumed past
        # them (see zoe_flue_client._kv_warm_outbound). A wrong guess costs nothing over the old guest warm.
        member = _real_user_or_none(
            (_VOICE_SESSIONS.get(panel_id) or {}).get("bound_user_id")
        ) or ""
        import warm_speaker

        # Bounded like the fresh-PIN lookup below: the first wake after a restart reads the memo file, and a slow disk
        # must not eat the time the user is speaking. Past 0.2 s the warm starts with the fallback (member / guest);
        # the detached read is left to finish (its exception consumed) and the memo is warm for the next wake.
        _mk = asyncio.ensure_future(asyncio.to_thread(warm_speaker.get, panel_id))
        _mk.add_done_callback(lambda t: t.cancelled() or t.exception())   # never an unretrieved exception
        try:
            _mdone, _ = await asyncio.wait({_mk}, timeout=_WARM_MEMO_READ_TIMEOUT_S)
            likely = ((_mk.result() or "") if _mdone and not _mk.cancelled() and _mk.exception() is None else "") or member
        except Exception:  # noqa: BLE001 - the member / guest warm is the fallback
            likely = member
        if not likely:
            # After a restart / eviction the memo is empty: ask for a fresh-PIN member, but only briefly so the
            # warm is never held up (the lookup is re-awaited below for the worker + facts, unbounded as before).
            # asyncio.wait, not wait_for: wait_for awaits the cancelled coroutine's unwind, so it is not a hard bound.
            # The 0.4 s bounds when the WARM STARTS; the detached lookup is left to finish (its exception is consumed).
            _lk = asyncio.ensure_future(_resolve_fresh_panel_member(panel_id))
            _lk.add_done_callback(lambda t: t.cancelled() or t.exception())   # never an unretrieved exception
            try:
                _done, _ = await asyncio.wait({_lk}, timeout=0.4)
                likely = (_lk.result() or "") if _done and not _lk.cancelled() and _lk.exception() is None else ""
            except Exception:  # noqa: BLE001 - guest warm is the fallback
                likely = ""
        kv_task = None
        if flue_lane:
            import zoe_flue_client
            kv_task = asyncio.ensure_future(zoe_flue_client.warm_kv_prefix(likely))
        # ZOE_VOICE_SESSION_PER_SPEAKER: a wake is not an utterance, so it only PEEKS (the session is settled below, once the
        # member is known); off = the panel session, created / extended here as it always was.
        _per_speaker_warm = _speaker_sessions.enabled()
        session_id = "" if _per_speaker_warm else _get_or_create_voice_session(panel_id)
        member = member or _real_user_or_none(
            (_VOICE_SESSIONS.get(panel_id) or {}).get("bound_user_id")
        ) or ""
        if not member:
            member = await _resolve_fresh_panel_member(panel_id) or ""
        if _per_speaker_warm:
            session_id = _speaker_sessions.warm_session(_VOICE_SESSIONS, panel_id, member)
        jobs: dict[str, Any] = {}
        if kv_task is not None:
            jobs["kv"] = kv_task
        if (not flue_lane) or failover_enabled():
            import zoe_core_client
            # voice_mode=True: warm the SAME (voice-capped) worker the voice turn
            # will use, so prewarm actually hides the cold subprocess boot.
            jobs["worker"] = zoe_core_client.prewarm(member or "guest", session_id, voice_mode=True)
        if member:
            # The cold facts read is ~1.4s and otherwise lands on the turn's critical path
            # before the brain's first token; the cache TTL now outlives wake->turn.
            jobs["facts"] = _voice_brain_memory(member)
        if not jobs:
            return
        _res = await asyncio.gather(*jobs.values(), return_exceptions=True)
        _got = {k: (None if isinstance(v, BaseException) else v) for k, v in zip(jobs, _res)}
        _ms = int((time.monotonic() - _t0) * 1000)
        # INFO (not debug): the only way to know on-device whether the warm actually
        # overlaps the speech window. `user` names the member only; a guest is "guest".
        logger.info(
            "voice/wake brain prewarm panel=%s user=%s warmed=%s kv=%s spawn_ms=%d",
            panel_id, member or "guest", _got.get("worker"), _got.get("kv"), _ms,
        )
        if _got.get("kv") and _flag_is_on("ZOE_ACK_CACHED"):      # the one flag read; off = no import, no stamp
            try:
                import voice_spacer as _vs_warm
                _vs_warm.note_prewarm(panel_id)   # the early-ack wait predictor's warmth signal
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # never let prewarm affect the wake path
        # debug, not warning: a boot-time race (wake fires before zoe-core is up)
        # would otherwise warn on every turn until the core settles. The INFO
        # success line above (with spawn_ms) is the real signal - its ABSENCE
        # already tells us prewarm isn't completing.
        logger.debug("voice/wake brain prewarm failed (non-fatal): %s", exc)


def _stt_prewarm_on_wake_enabled() -> bool:
    return env_bool("ZOE_STT_PREWARM_ON_WAKE", default=True)


async def _prewarm_stt_on_wake() -> None:
    """On wake-word, warm Moonshine STT so the FIRST command after idle isn't decoded
    on a cold/swapped-out inference path. Symmetric to _prewarm_brain_for_panel: the
    brain is already prewarmed on wake, but Moonshine is warmed only ONCE at startup,
    and its (un-mlock'd) pages get swapped out during idle on this memory-tight box —
    so the first utterance after a gap hit a cold STT and mis-decoded ("first command
    after a while" mishears), then was clean once warm. Run a tiny dummy inference in
    the ~1-2s wake->command window (faults the model pages back in + primes the
    onnxruntime path) so the real command runs warm. Best-effort + backgrounded;
    never delays or breaks the wake acknowledgement.
    """
    try:
        if not _stt_prewarm_on_wake_enabled():
            return
        loop = asyncio.get_running_loop()

        def _warm() -> None:
            import numpy as _np
            tr = _ensure_moonshine()
            # ~1s of very-low-amplitude noise @ 16kHz — NOT pure silence (which Moonshine
            # may VAD-short-circuit without running the encoder, leaving the pages cold);
            # real low-level input forces the inference path so the model faults back in.
            # Serialized against real transcriptions so the warmup can't race a command.
            buf = _np.random.default_rng(0).standard_normal(16000).astype(_np.float32) * 0.003
            with _moonshine_infer_lock:
                # Moonshine's end-of-speech detector (Silero) is ONE process-global state shared with the under-speech
                # stream. A wake stream already open is warming the model itself, and decoding noise through that
                # detector mid-stream would shift where its lines split - so skip. Otherwise reset the detector after
                # the noise, so a stream opened next starts clean even if it could not take the lock for its own reset.
                if _stt_stream.any_open():
                    logger.debug("voice/wake STT prewarm skipped: an under-speech stream is open")
                    return
                tr.transcribe_without_streaming(buf, 16000)
                if env_bool("ZOE_MOONSHINE_VAD_RESET", default=True):
                    reset_silero_state(transcriber_lib(tr), path="prewarm")

        await loop.run_in_executor(None, _warm)
    except Exception as exc:
        logger.debug("voice/wake STT prewarm failed (non-fatal): %s", exc)


@router.post("/wake")
async def voice_wake(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """
    Signal from the Pi daemon that the wake word was detected.
    Used to update panel state (show orb animation, open mic indicator).
    Returns cached or fallback TTS audio for the wake acknowledgement.
    """
    panel_id = _lane_panel_id(payload, caller, "wake")
    ack_phrase = env_str("ZOE_WAKE_ACK_PHRASE")
    try:
        from voice_presence import wake_ack_variant

        ack_variant = wake_ack_variant()
        ack_phrase = str(ack_variant.get("phrase") or ack_phrase).strip()
    except Exception as exc:
        logger.warning("voice/wake ack variant lookup failed: %s", exc)
        ack_variant = {"audio_path": ""}

    logger.info("voice/wake panel=%s", panel_id)
    if _pec.enabled():      # a listening window opened on this panel: its just-added card stays revisable a little longer
        _pic.note_wake(panel_id)

    # A person is about to speak: no background brain call starts for a short grace (brain_gate, ZOE_BRAIN_GATE; off = a
    # timestamp nothing reads).
    try:
        import brain_gate

        if brain_gate.enabled():   # flag off: nothing is noted, so the wake path is main's
            brain_gate.note_wake()
    except Exception as exc:  # noqa: BLE001 - never affects the wake path
        logger.debug("voice/wake brain gate note failed (non-fatal): %s", exc)

    # Broadcast voice state so the touch UI orb shows the listening state.
    try:
        from push import broadcaster
        await broadcaster.broadcast(_panel_channel(panel_id), "voice:listening_started", {
            "panel_id": panel_id,
            "source": "wake_word",
        })
    except Exception as exc:
        logger.warning("voice/wake broadcast failed: %s", exc)

    # Start the brain worker now (non-blocking) so it's warm by the time the user
    # finishes speaking — hides the first-turn-of-session subprocess cold start.
    try:
        asyncio.ensure_future(_prewarm_brain_for_panel(panel_id))
        # Warm Moonshine STT too — the brain was prewarmed but the (un-mlock'd) STT
        # swaps out during idle, so the FIRST command after a gap was decoded cold.
        asyncio.ensure_future(_prewarm_stt_on_wake())
    except Exception as exc:
        logger.debug("voice/wake prewarm dispatch failed (non-fatal): %s", exc)

    audio_b64: Optional[str] = None
    content_type = "audio/wav"
    try:
        from voice_presence import wake_ack_audio_payload

        cached_audio = wake_ack_audio_payload(audio_path=str(ack_variant.get("audio_path") or ""))
    except Exception as exc:
        logger.warning("voice/wake cached ack lookup failed: %s", exc)
        cached_audio = None

    if cached_audio:
        audio_b64 = str(cached_audio.get("audio_base64") or "") or None
        content_type = str(cached_audio.get("content_type") or "audio/wav")
    elif ack_phrase:
        try:
            audio_resp = await synthesize({"text": ack_phrase}, caller=caller)
            audio_b64 = base64.b64encode(audio_resp.body).decode("ascii")
            content_type = audio_resp.media_type
        except Exception as exc:
            logger.warning("voice/wake TTS ack failed: %s", exc)

    return {
        "ok": True,
        "panel_id": panel_id,
        "state": "listening",
        "ack_text": ack_phrase or None,
        "ack_audio_base64": audio_b64,
        "content_type": content_type,
    }


@router.post("/ambient")
async def voice_ambient(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Receive an ambient audio segment from the Pi daemon, transcribe it, and store in DB.

    The Pi daemon's always-on VAD posts speech segments here.
    Raw audio is transcribed by Moonshine, then stored in ambient_memory.
    Raw audio bytes are discarded after transcription — only text is kept.

    PRIVACY (2026-10-14): a segment is filed ONLY under its own speaker's identification
    (``_turn_own_identity``: a voice claim that passes the server's threshold + consent,
    or the caller's own signed-in session). Ambient audio is overheard ROOM speech, so a
    panel's member - its fresh PIN session, its last signed-in member, its declared owner
    - is not its speaker. An unidentified segment is neither transcribed nor filed: not
    under a member, and not under ``guest`` (a scope every guest session's
    ``ambient_search`` would read). P-F4: ownerless ambient audio is never stored.
    """
    b64 = str((payload or {}).get("audio_base64", "")).strip()
    panel_id = _lane_panel_id(payload, caller, "ambient")
    room = str((payload or {}).get("room", "")).strip() or None
    duration_s = float((payload or {}).get("duration_seconds", 0.0))

    if not b64:
        raise HTTPException(status_code=400, detail="audio_base64 is required")

    # Transcribe via Moonshine — the only STT engine (no whisper anywhere).
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid base64 audio") from exc

    ambient_user_id = _turn_own_identity(caller, await _accepted_voice_claim(payload, caller))
    if not ambient_user_id:
        # debug, not warning: always-on capture posts every room utterance, and an
        # unidentified one is the expected case, not a fault.
        logger.debug("ambient_memory: unidentified speaker on panel=%s - not transcribed, not stored", panel_id)
        return {"ok": True, "panel_id": panel_id, "transcript": "", "stored": False}

    import uuid as _uuid
    _stt_erase_epoch()   # the class rule for every STT route (its store is ambient_memory, not a local text log)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(raw)
        wav_path = tmp.name
    transcript = ""
    try:
        transcript = await _transcribe_audio_impl(wav_path)
    except Exception as exc:
        logger.debug("ambient transcription failed: %s", exc)
        return {"ok": False, "panel_id": panel_id, "transcript": ""}
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass

    transcript = transcript.strip()
    if not transcript:
        return {"ok": True, "panel_id": panel_id, "transcript": ""}

    # Store in ambient_memory, scoped to the segment's own speaker (resolved above).
    stored = False
    try:
        from db_compat import get_compat_db as _get_compat_db

        async with _get_compat_db() as db:
            await db.execute(
                """INSERT INTO ambient_memory (panel_id, room, transcript, duration_seconds, source, user_id)
                   VALUES (?, ?, ?, ?, 'ambient', ?)""",
                (panel_id, room, transcript, duration_s, ambient_user_id),
            )
            await db.commit()
            stored = True
            logger.debug(
                "ambient_memory: panel=%s user=%s chars=%d",
                panel_id, ambient_user_id, len(transcript),
            )
    except Exception as exc:
        logger.warning("ambient_memory insert failed: %s", exc)

    return {"ok": True, "panel_id": panel_id, "transcript": transcript, "stored": stored}


# ── Speaker identification ─────────────────────────────────────────────────


def _speaker_id_threshold() -> float:
    """Legacy flat cosine threshold the sync feed still advertises, read per call so .env flips apply (the ResNet34 bar is
    per length group: ``speaker_models.claim_threshold``)."""
    try:
        return float(os.environ.get("ZOE_SPEAKER_ID_THRESHOLD", "0.82"))
    except ValueError:
        return 0.82


def _claim_fields(payload: dict) -> tuple[str, Any]:
    """``(member, score)`` of the panel's speaker claim: the legacy flat
    ``voice_user_id`` / ``voice_score`` pair, else the ``speaker`` block's
    ``member`` / ``score`` (a daemon that sends both sends the same values)."""
    user = str((payload or {}).get("voice_user_id") or "").strip()
    if user:
        return user, (payload or {}).get("voice_score")
    block = (payload or {}).get("speaker")
    if isinstance(block, dict):
        return str(block.get("member") or "").strip(), block.get("score")
    return "", None


def _claim_model(payload: dict) -> tuple:
    """``(model_id, speech_s)`` of the panel's speaker claim: which embedding space its score was computed in, and how long
    the clip was (the length group picks the threshold). A claim that names no model is the legacy Resemblyzer one - every
    panel that predates ``ZOE_SPEAKER_MODEL`` - and an unknown length picks the stricter group."""
    payload = payload or {}
    block = payload.get("speaker")
    block = block if isinstance(block, dict) else {}
    if "model_id" in block:
        model_id = speaker_models.model_id_field(block, "model_id")
    else:
        model_id = speaker_models.model_id_field(payload, "voice_model_id")
    speech = block.get("speech_s", payload.get("voice_speech_s"))
    # an explicitly blank / non-string model id is MALFORMED (""), never the legacy model: the claim is then refused as unknown
    return (model_id if model_id is not None else ""), speech


def _note_panel_speaker_state(payload: dict, caller: dict, panel_id: str) -> None:
    """Track the panel's ``speaker_model_state`` (every audio turn carries it): a panel that cannot score voices at all raises an
    owner ALARM after ``ZOE_PANEL_SPEAKER_ALARM_MIN`` (``panel_speaker_health``) instead of a silent all-guest night (2026-11-07).
    Device callers only - a browser cannot report a panel's model. Never raises."""
    if (caller or {}).get("source") != "device":
        return
    try:
        import panel_speaker_health as _psh

        _psh.note_turn(panel_id, (payload or {}).get("speaker_model_state"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("panel speaker health note failed (non-fatal): %s", exc)


def _speaker_verdict(payload: dict, caller: dict, *, identified_by_claim: bool) -> Optional[bool]:
    """What the speaker gate said about this turn, as the memory layer needs it
    (``MemoryService.ingest(speaker_verified=...)``; docs/knowledge/memory-authority.md).

    * ``True``  - the panel's claim PASSED the server's own gate (threshold + the member's
      consent): ``identified_by_claim``. The panel's word alone never produces this;
      a ``speaker.verified: true`` on the wire is ignored.
    * ``False`` - the gate ran and did not confirm a member: a scored claim the server
      refused (below ``ZOE_SPEAKER_ID_THRESHOLD``, a revoked profile), or the daemon's
      ``speaker.verified: false`` (it scored the turn and nobody matched).
    * ``None``  - no verdict: not a device caller, no ``speaker`` block / claim at all (the
      gate is off or in shadow mode), or the caller named the speaker itself
      (``identified_user_id``, a legacy / HA path). Today's behaviour, exactly.
    """
    if (caller or {}).get("source") != "device":
        return None
    if identified_by_claim:
        return True
    payload = payload or {}
    user, raw_score = _claim_fields(payload)
    if user:
        try:
            float(raw_score)
        except (TypeError, ValueError):
            return None      # a malformed claim is no evidence either way
        return False
    block = payload.get("speaker")
    if isinstance(block, dict) and block.get("verified") is False:
        return False
    return None


def _accept_panel_voice_claim(payload: dict, caller: dict) -> Optional[str]:
    """Gate a panel-computed speaker-ID claim (voice_user_id + voice_score).

    The panel matches embeddings against its synced profile cache and sends
    only a claim; acceptance is decided HERE against the server's threshold,
    so a panel cannot make itself more trusted than the server allows. Claims
    are honoured from DEVICE-TOKEN callers only — a logged-in browser session
    must not be able to assert an arbitrary speaker identity. A missing/
    unparseable score or a below-threshold claim is ignored (the turn
    proceeds with the panel-binding fallbacks, exactly as with no claim).
    """
    if (caller or {}).get("source") != "device":
        return None
    payload = payload or {}
    user, raw_score = _claim_fields(payload)
    if not user:
        return None
    if (caller or {}).get("via_relay") or (caller or {}).get("via_tunnel"):
        # The score was computed on the panel, so the server's gate here trusts the device for it. On the LAN that device
        # is the panel on the wall; over the relay (2026-10-18) or the Cloudflare tunnel (2026-10-19: a copied token from
        # the internet, which the panel never uses) it may be anywhere: no claim, a PIN instead.
        logger.info("voice claim rejected: the request came through the relay or the tunnel (a member needs a fresh PIN session)")
        return None
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        return None
    model_id, speech_s = _claim_model(payload)
    if not speaker_models.is_known(model_id) or model_id != speaker_models.acting_model():
        # A score computed in another model's space means nothing to this server's gate (and would face the wrong
        # threshold): never honoured, whatever its value. The flag is flipped on BOTH hosts (docs/knowledge/speaker-resnet34-switch.md).
        logger.info("voice claim rejected: model %r is not the acting model %r", model_id[:48], speaker_models.acting_model())
        return None
    # A no-wake-word window turn (follow-up / conversation) clears a STRICTER bar than a wake turn: nobody said the wake word, so
    # whatever the room is playing (a television) is also a candidate speaker (2026-11-01).
    threshold = speaker_models.claim_threshold(model_id, speech_s, str(payload.get("window") or ""))
    if threshold is not None and score >= threshold:
        import named_guests as _ng_claim

        if _ng_claim.member_claim_beaten(payload):
            # The same voice scored closer to a NAMED GUEST than to this member (ZOE_NAMED_GUESTS=on): it is not the member.
            logger.info("voice claim rejected: a named guest outscored the member claim")
            return None
        return user
    logger.info(
        "voice claim rejected: user=%s score=%.4f < threshold=%.3f", user, score, threshold or 0.0
    )
    return None


async def _voice_claim_consented(user_id: str, model_id: Optional[str] = None) -> bool:
    """True iff the user still has a consented speaker profile (of ``model_id`` when given: a claim made in one model's
    space needs a consent row of THAT model).

    Guards the panel-claim path against a stale panel cache: consent
    revocation drops the row from /profiles/sync and /identify, and this
    check closes the third door. Fails CLOSED — if the DB can't answer,
    the claim is dropped (the turn falls back to panel-binding identity,
    which is the same outcome as no claim).
    """
    try:
        from db_compat import get_compat_db as _get_compat_db
        async with _get_compat_db() as db:
            sql = "SELECT 1 FROM speaker_profiles WHERE user_id=? AND consent_at IS NOT NULL"
            params: tuple = (user_id,)
            if model_id is not None:
                sql += " AND " + speaker_models.MODEL_SQL + " = ?"
                params = (user_id, model_id)
            async with db.execute(sql + " LIMIT 1", params) as cur:
                row = await cur.fetchone()
        return row is not None
    except Exception as exc:
        logger.warning("voice claim consent check failed for %s (dropping claim): %s", user_id, exc)
        return False


async def _accepted_voice_claim(payload: dict, caller: dict) -> Optional[str]:
    """The member a panel's speaker claim identifies, once it passes BOTH server gates -
    the threshold (``_accept_panel_voice_claim``, device-token callers only) and the
    member's live consent (``_voice_claim_consented``) - else None. The one claim gate
    for every lane that takes a claim (``voice_command``, ``/ambient``)."""
    claimed = _accept_panel_voice_claim(payload, caller)
    # consent is checked in the claim's OWN model (speaker_models): a ResNet34 claim needs a consented ResNet34 row
    if claimed and await _voice_claim_consented(claimed, _claim_model(payload)[0]):
        return claimed
    return None


@router.post("/enroll")
async def voice_enroll(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Enroll a speaker voice profile. ONE ``speaker_profiles`` row per (member, ``model_id``); profiles of different
    models never mix (``speaker_models.py``).

    Two request shapes:

    ``embedding_base64`` + ``model_id`` (+ ``user_id``, ``display_name``, ``panel_id``, ``consent``, ``sample_count``) - a
    finished 256-float PROFILE built ON THE PANEL (device token only: the audio never leaves the panel). It REPLACES the
    member's profile of that model - a fresh 5-clip enrolment is not blended with an old session - and drops that row's
    adapted profile. The server no longer embeds uploaded audio (Resemblyzer was retired): ``audio_base64`` is refused.
    """
    from database import get_db
    import uuid as _uuid
    from db_compat import get_compat_db as _get_compat_db

    from biometric_scope import resolve_enroll_target

    payload = payload or dict()
    if caller.get("via_relay"):
        # A voiceprint is a password (2026-10-13): never written by a panel the server cannot see is at home (2026-10-18).
        raise HTTPException(status_code=403, detail="voice enrolment is not available through the relay")
    b64 = str(payload.get("audio_base64", "")).strip()
    emb_b64 = str(payload.get("embedding_base64", "")).strip()
    if b64:
        # The server has no audio encoder (Resemblyzer was retired): a profile from uploaded audio would be stored yet never
        # recognise anyone. Refuse before anything else, and say where to go.
        raise HTTPException(status_code=409, detail="Voice profiles are now built at the panel: say \"Zoe, learn my voice\" "
                                                    "to the panel (nothing was stored).")
    model_id = speaker_models.model_id_field(payload, "model_id")
    if model_id is None:
        raise HTTPException(status_code=400, detail="model_id must be a non-empty string")
    if not speaker_models.is_known(model_id):
        raise HTTPException(status_code=400, detail="unknown model_id")
    # A session caller may only enrol ITSELF (admins excepted). A device token only the member the SERVER verified at its
    # panel - the enrolment grant Zoe minted when she queued the command, or a fresh PIN sign-in (2026-10-19) - never the
    # payload's user_id: a voiceprint is a password, and a copied panel token used to enrol any voice onto any member.
    _target = await resolve_enroll_target(payload.get("user_id"), caller, kind="voice")
    user_id = str(_target or caller.get("user_id", "unknown"))
    display_name = str(payload.get("display_name", user_id)).strip() or user_id
    panel_id = "" if not (payload.get("panel_id") or caller.get("panel_id")) else _lane_panel_id(payload, caller, "enroll")
    # Biometric enrollment is opt-in (W6): the enroll UI sends consent=true after
    # an explicit checkbox. Without recorded consent the profile is stored but
    # never matched against or synced to a panel (identify/sync filter on it).
    # Tri-state: True stamps consent_at, False REVOKES it (SET NULL — the user
    # changed their mind), absent leaves the existing consent untouched.
    _consent_raw = payload.get("consent")
    consent: Optional[bool] = None if _consent_raw is None else bool(_consent_raw)

    if not emb_b64:
        raise HTTPException(status_code=400, detail="embedding_base64 is required")
    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="a finished voice profile may only be uploaded by a panel (device token)")
    # A finished profile says which space it lives in; it is never assumed.
    _raw_model = payload.get("model_id")
    if not isinstance(_raw_model, str) or not _raw_model.strip():
        raise HTTPException(status_code=400, detail="model_id is required with embedding_base64")
    try:
        vec = speaker_models.validate_embedding(base64.b64decode(emb_b64, validate=True), model_id)
    except Exception:
        vec = None
    if vec is None:
        raise HTTPException(status_code=400, detail="invalid embedding for this model")
    finished_profile = vec.astype("float32").tobytes()
    try:
        clips = max(1, min(int(payload.get("sample_count") or 1), 16))
    except (TypeError, ValueError):
        clips = 1
    embedding_bytes = finished_profile

    profile_id = str(_uuid.uuid4())
    try:
        async with _get_compat_db() as db:
            # Check if the user already has a profile OF THIS MODEL — update it, never touch another model's row.
            async with db.execute(
                "SELECT id FROM speaker_profiles WHERE user_id=? AND "
                + speaker_models.MODEL_SQL + " = ?",
                (user_id, model_id)
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                old_id = existing[0]
                # A finished panel-built profile REPLACES the old one. Its adapted profile started from the old anchor,
                # so it goes too (the sample_count may be unchanged, which alone would not invalidate it).
                await db.execute(
                    """UPDATE speaker_profiles SET embedding_blob=?, sample_count=?, display_name=?,
                       enrolled_at=CURRENT_TIMESTAMP, adapted_blob=NULL, adapted_from_count=NULL, adapt_count=0,
                       adapted_at=NULL WHERE id=?""",
                    (finished_profile, clips, display_name, old_id),
                )
                if consent is True:
                    await db.execute(
                        "UPDATE speaker_profiles SET consent_at=CURRENT_TIMESTAMP WHERE id=?",
                        (old_id,),
                    )
                elif consent is False:
                    # Explicit revocation: drop out of the match pool + sync feed.
                    await db.execute(
                        "UPDATE speaker_profiles SET consent_at=NULL WHERE id=?",
                        (old_id,),
                    )
                profile_id = old_id
            else:
                if consent:
                    await db.execute(
                        """INSERT INTO speaker_profiles (id, user_id, display_name, embedding_blob, panel_id, consent_at, sample_count, model_id)
                           VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)""",
                        (profile_id, user_id, display_name, embedding_bytes, panel_id or None, clips, model_id),
                    )
                else:
                    await db.execute(
                        """INSERT INTO speaker_profiles (id, user_id, display_name, embedding_blob, panel_id, sample_count, model_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (profile_id, user_id, display_name, embedding_bytes, panel_id or None, clips, model_id),
                    )
            await db.commit()
    except Exception as exc:
        logger.error("voice/enroll DB error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to store profile") from exc

    if consent is False:
        # A revoked consent closes any open panel voice session of this member now, not at its TTL (no-op when
        # ZOE_VOICE_SESSION is off: nothing is open).
        import voice_session as _vs_revoke

        await _vs_revoke.revoke_member(user_id, "consent_revoked")
    return dict(ok=True, profile_id=profile_id, user_id=user_id, display_name=display_name, model_id=model_id)


@router.post("/guests/enroll")
async def voice_guest_enroll(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """A NAMED GUEST's finished panel profile (``named_guests.store_profile``): device token on the LAN only, and only under the
    single-use ticket the server issued when a verified member asked "learn Quinn's voice" at THIS panel. A profile without a
    ticket is refused: an unverified voice can never write or overwrite a guest (or a member)."""
    import named_guest_enrol as _nge

    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="device token required")
    from biometric_scope import require_local_panel

    require_local_panel(caller, "guest voice enrolment")
    try:
        return await _nge.store_profile(payload or {}, caller)
    except _nge.GuestError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/guests")
async def voice_guests(caller: dict = Depends(_require_voice_auth)):
    """The signed-in member's named guests (an admin: the household's). Names and dates only, never a voice signature."""
    import named_guest_memory as _ngm
    from biometric_scope import require_person_scope

    caller_id, is_admin = require_person_scope(caller)
    return dict(guests=await _ngm.list_for(caller_id, admin=is_admin))


@router.delete("/guests/{guest_id}")
async def voice_guest_forget(guest_id: str, owner_user_id: Optional[str] = None, caller: dict = Depends(_require_voice_auth)):
    """Erase a named guest: their panel voice signature AND every conversation Zoe kept with them (the contact stays). A member
    erases their own; an admin may name another member's guest with ``owner_user_id``. 404 when there was nothing to erase."""
    import named_guest_memory as _ngm
    from biometric_scope import require_person_scope

    caller_id, is_admin = require_person_scope(caller)
    owner = owner_user_id if (is_admin and owner_user_id) else caller_id
    try:
        gone = await _ngm.erase(owner, guest_id)
    except Exception as exc:  # noqa: BLE001 - fail closed: never report a forget that did not happen
        logger.warning("voice/guests forget failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="could not forget that guest; nothing was reported as gone") from exc
    if not gone:
        raise HTTPException(status_code=404, detail="no such guest")
    return dict(ok=True)


@router.post("/clip-playback")
async def voice_clip_playback(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """The panel daemon redeems a ``voice_clip_play`` token for the few seconds of audio it plays (named_guest_clips.py): device token on
    the LAN only, single use, this panel only. 404 for anything else (no hint which)."""
    import named_guest_clips as _ngc

    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="device token required")
    from biometric_scope import require_local_panel

    require_local_panel(caller, "clip playback")
    out = _ngc.redeem(str((payload or {}).get("token") or ""), str(caller.get("panel_id") or ""))
    if out is None:
        raise HTTPException(status_code=404, detail="no such clip")
    return out


@router.get("/unknown-voices")
async def voice_unknown_voices(caller: dict = Depends(_require_voice_auth)):
    """Unknown voices Zoe has heard addressing her at the panel (an admin's view): counts and dates only, never a voice."""
    import named_guest_learning as _ngl
    from biometric_scope import require_person_scope

    _uid, is_admin = require_person_scope(caller)
    if not is_admin:
        raise HTTPException(status_code=403, detail="unknown voices are the household owner's to review")
    return dict(voices=await _ngl.list_unknown())


@router.post("/unknown-voices/{voice_id}/name")
async def voice_unknown_name(voice_id: str, payload: dict, caller: dict = Depends(_require_voice_auth)):
    """"That was Quinn this morning": a member names an unknown voice; it becomes a named guest in THEIR layer. 409 when the name is
    a member's or an existing guest's (a name is never claimed), 404 when the voice is gone."""
    import named_guest_learning as _ngl
    from biometric_scope import require_person_scope

    uid, _admin = require_person_scope(caller)
    out = await _ngl.name_unknown(voice_id, str((payload or {}).get("name") or ""), uid)
    if out is None:
        raise HTTPException(status_code=409, detail="that voice cannot take that name (gone, a member's name, or already a guest's)")
    return dict(ok=True, **out)


@router.delete("/unknown-voices/{voice_id}")
async def voice_unknown_forget(voice_id: str, caller: dict = Depends(_require_voice_auth)):
    """Erase one unknown voice (``all`` erases every one): its samples and its row. Admin only; fails closed."""
    import named_guest_learning as _ngl
    from biometric_scope import require_person_scope

    _uid, is_admin = require_person_scope(caller)
    if not is_admin:
        raise HTTPException(status_code=403, detail="unknown voices are the household owner's to erase")
    try:
        n = await _ngl.erase_unknown(None if voice_id == "all" else voice_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="could not erase; nothing was reported as gone") from exc
    return dict(ok=True, erased=n)


@router.post("/identify")
async def voice_identify(payload: dict, caller: dict = Depends(_require_voice_auth)):
    """Identify speaker by comparing to enrolled profiles.

    Accepts two request formats:
    - { "embedding_base64": "...", "panel_id": "..." }  — pre-computed float32 embedding bytes
      (sent by zoe_voice_daemon.py which computes the embedding locally on the panel). ``model_id`` names the embedding
      space it was computed in and ``speech_s`` its clip length; ONLY profiles of that same model are compared, and the
      threshold is that model's (``speaker_models.claim_threshold``). The server embeds no audio (Resemblyzer was retired).
    Returns best-match profile with confidence score.
    """
    from db_compat import get_compat_db as _get_compat_db

    payload = payload or dict()
    model_id = speaker_models.model_id_field(payload, "model_id")
    if model_id is None:
        raise HTTPException(status_code=400, detail="model_id must be a non-empty string")
    if not speaker_models.is_known(model_id):
        raise HTTPException(status_code=400, detail="unknown model_id")

    emb_b64 = str(payload.get("embedding_base64", "")).strip()
    if not emb_b64:
        raise HTTPException(status_code=400, detail="embedding_base64 is required (the server no longer embeds audio)")
    try:
        query_emb = base64.b64decode(emb_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid base64 embedding") from exc

    if model_id not in speaker_models.visible_models():
        return dict(ok=True, identified=False, reason="model_not_served")

    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT id, user_id, display_name, embedding_blob, " + speaker_models.MODEL_SQL
                + " FROM speaker_profiles WHERE consent_at IS NOT NULL"
            ) as cur:
                profiles = await cur.fetchall()
    except Exception as exc:
        raise HTTPException(status_code=500, detail="DB error") from exc

    # Profiles of any OTHER model are in a different embedding space: they are never scored against this query.
    profiles = [r for r in profiles if speaker_models.row_model_id(r, 4) == model_id]
    if not profiles:
        return dict(ok=True, identified=False, reason="no_profiles")

    profiles = await speaker_adaptation.serve_adapted_profiles(profiles, user_idx=1, blob_idx=3, model_idx=4)

    best_id = None
    best_user_id = None
    best_name = None
    best_score = -1.0
    for row in profiles:
        pid, uid, dname, emb_blob = row[:4]
        score = _cosine_similarity(query_emb, emb_blob)
        if score > best_score:
            best_score = score
            best_id = pid
            best_user_id = uid
            best_name = dname

    threshold = speaker_models.claim_threshold(model_id, payload.get("speech_s"))
    if threshold is not None and best_score >= threshold:
        return dict(ok=True, identified=True, profile_id=best_id, user_id=best_user_id, display_name=best_name,
                    confidence=round(best_score, 4), model_id=model_id)
    return dict(ok=True, identified=False, best_confidence=round(best_score, 4), threshold=threshold, model_id=model_id)


def _parse_models_param(models: Optional[str]) -> frozenset:
    """The model ids a panel says it can match (``?models=a,b``). A panel that says nothing is a legacy one (Resemblyzer, retired)
    and so is served nothing - it must never be handed a vector from a space it does not know about."""
    wanted = frozenset(m.strip() for m in (models or "").split(",") if m.strip())
    return wanted or frozenset([speaker_models.LEGACY_MODEL_ID])


@router.get("/profiles/sync")
async def voice_profiles_sync(models: Optional[str] = None, caller: dict = Depends(_require_voice_auth)):
    """Panel-facing profile feed for ON-DEVICE speaker matching.

    Returns consented profiles (embedding + user_id + ``model_id``) plus the server's acceptance thresholds so the panel
    daemon can cosine-match locally and send back only {voice_user_id, voice_score} per turn. Device-token
    callers only: this hands out biometric embeddings and must never be
    reachable from a browser session.

    Profiles are served per MODEL: only those the server's ``ZOE_SPEAKER_MODEL`` mode exposes AND the panel asked for with
    ``?models=`` (no parameter = legacy Resemblyzer only), so an older panel is never given a ResNet34 vector to
    mis-compare, and with the flag at its default the feed carries nothing new.
    """
    if caller.get("source") != "device":
        raise HTTPException(status_code=403, detail="device token required")
    # A copied panel token must not export every member's voiceprint from the internet (2026-10-19). Over the relay the
    # panel's own claims are refused anyway, so the feed would serve nothing it could use.
    from biometric_scope import require_local_panel

    require_local_panel(caller, "the voice profile feed")
    from db_compat import get_compat_db as _get_compat_db

    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT user_id, display_name, embedding_blob, sample_count, " + speaker_models.MODEL_SQL
                + " FROM speaker_profiles WHERE consent_at IS NOT NULL ORDER BY user_id"
            ) as cur:
                rows = await cur.fetchall()
    except Exception as exc:
        logger.error("voice/profiles/sync DB error: %s", exc)
        raise HTTPException(status_code=500, detail="DB error") from exc

    served = speaker_models.visible_models() & _parse_models_param(models)
    rows = [r for r in rows if speaker_models.row_model_id(r, 4) in served]
    rows = await speaker_adaptation.serve_adapted_profiles(rows, user_idx=0, blob_idx=2, model_idx=4)  # ZOE_SPEAKER_ADAPT=on only

    import named_guests as _ng_sync

    try:
        guests = await _ng_sync.sync_entries(served)    # [] with ZOE_NAMED_GUESTS off: the feed is byte-identical
    except Exception as exc:  # noqa: BLE001 - a guest feed failure never costs the members' feed
        logger.warning("voice/profiles/sync: guest feed failed: %s", type(exc).__name__)
        guests = []
    extra = dict(guests=guests) if guests else dict()
    import named_guest_learning as _ngl_sync

    if _ngl_sync.mode() != "off":
        extra["learn_unknown"] = True      # the panel then attaches an unmatched turn's embedding (never audio) for learning
    return dict(
        **extra,
        ok=True,
        threshold=_speaker_id_threshold(),
        mode=speaker_models.speaker_mode(),
        models=dict((m, dict(dim=speaker_models.MODELS[m].dim, thresholds=speaker_models.thresholds_public(m)))
                    for m in sorted(served)),
        profiles=[
            dict(
                user_id=r[0],
                display_name=r[1],
                embedding_base64=base64.b64encode(bytes(r[2])).decode("ascii"),
                sample_count=r[3] or 1,
                model_id=speaker_models.row_model_id(r, 4),
            )
            for r in rows
        ],
    )


@router.get("/profiles")
async def voice_profiles(caller: dict = Depends(_require_voice_auth)):
    """List the CALLER'S OWN enrolled speaker profiles (never embeddings).

    Used by the settings page Voice Identity section to show the signed-in
    member what they have enrolled. Household-wide only for an admin: who is
    enrolled, and whether they consented, is itself biometric metadata, so the
    scope filter is in the SQL rather than a post-filter.
    """
    from db_compat import get_compat_db as _get_compat_db
    from biometric_scope import require_person_scope

    caller_id, is_admin = require_person_scope(caller)
    if is_admin:
        sql = (
            "SELECT id, user_id, display_name, sample_count, panel_id, consent_at, " + speaker_models.MODEL_SQL
            + " FROM speaker_profiles ORDER BY display_name"
        )
        params: tuple = ()
    else:
        sql = (
            "SELECT id, user_id, display_name, sample_count, panel_id, consent_at, " + speaker_models.MODEL_SQL
            + " FROM speaker_profiles WHERE user_id=? ORDER BY display_name"
        )
        params = (caller_id,)

    try:
        async with _get_compat_db() as db:
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
        profiles = []
        for r in rows:
            mid = speaker_models.row_model_id(r, 6)
            profiles.append(dict(id=r[0], user_id=r[1], display_name=r[2], sample_count=r[3] or 1, panel_id=r[4],
                                 consented=r[5] is not None, model_id=mid,
                                 acting=mid == speaker_models.acting_model(),
                                 model_label=speaker_models.model_label(mid)))
        # deterministic: per member, the profile that recognises them first, then the others by model id
        profiles.sort(key=lambda p: (str(p["display_name"] or ""), str(p["user_id"] or ""), 0 if p["acting"] else 1,
                                     p["model_id"]))
        return dict(ok=True, profiles=profiles)
    except Exception as exc:
        logger.error("voice/profiles DB error: %s", exc)
        raise HTTPException(status_code=500, detail="DB error") from exc


@router.delete("/profiles/{profile_id}")
async def voice_profile_delete(profile_id: str, caller: dict = Depends(_require_voice_auth)):
    """Delete an enrolled speaker profile — the caller's own, or any for an admin.

    Ownership is checked against the row BEFORE the delete. `_require_voice_auth`
    only proves the caller may reach the voice surface, so an unscoped
    `DELETE ... WHERE id=?` let any signed-in household member wipe anyone
    else's voiceprint.
    """
    from db_compat import get_compat_db as _get_compat_db
    from biometric_scope import authorize_profile_access, require_person_scope

    caller_id, is_admin = require_person_scope(caller)
    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT user_id FROM speaker_profiles WHERE id=?", (profile_id,)
            ) as cur:
                row = await cur.fetchone()
            authorize_profile_access(
                row[0] if row else None, caller_id, is_admin, kind="speaker"
            )
            await db.execute("DELETE FROM speaker_profiles WHERE id=?", (profile_id,))
            await db.commit()
        # Forgetting reaches the box: tell every panel to drop its copy now instead of waiting up to an hour for the next sync.
        # Best effort and flag-independent (a deletion must always propagate); a failure here never undoes the delete.
        try:
            import voice_enrollment

            await voice_enrollment.push_forget_to_panels(str(row[0]))
        except Exception as _push_exc:  # noqa: BLE001
            logger.warning("voice profile delete: panel purge not queued: %s", type(_push_exc).__name__)
        return {"ok": True, "deleted": profile_id}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("voice/profiles delete error: %s", exc)
        raise HTTPException(status_code=500, detail="DB error") from exc


@router.get("/chatgpt-auth-status")
async def chatgpt_auth_status():
    """Stub: ChatGPT voice auth status (not connected)."""
    return {"status": "not_connected"}


@router.get("/livekit-token")
async def get_livekit_token(request: Request, caller: dict = Depends(_require_livekit_auth)):
    """Mint a LiveKit join token for the voice page.

    Gated by `_require_livekit_auth`: a device token, a signed-in user, or a
    validated (kiosk-guest) session. An anonymous caller gets 401 and no token —
    the room-join grant below is not something a bare LAN client may mint.

    Returns {"token": "<jwt>", "url": "<ws url>"}.  The token is a standard
    HS256 JWT with LiveKit video-grant claims — no livekit-api package required.

    The LiveKit URL is derived from the browser's request origin so LAN clients
    get ws(s)://<lan-host>/livekit/ and remote clients get the configured LIVEKIT_URL.
    Nginx proxies /livekit/ → host.docker.internal:7880 on both HTTP and HTTPS.
    """
    import time as _time
    import uuid as _uuid
    import jwt as _jwt

    api_key = env_str("LIVEKIT_API_KEY")
    api_secret = env_str("LIVEKIT_API_SECRET")

    if not api_key or not api_secret:
        raise HTTPException(status_code=503, detail="LiveKit credentials not configured")

    # On-demand: spin up the LiveKit container + agent before handing back a token,
    # so the browser's WebRTC connect succeeds.  Best-effort and bounded — never
    # blocks token issuance if the container is slow or docker is unavailable.
    #
    # ONE ROOM PER SESSION (A10, 2026-10-18): this token's room is fresh and unguessable, and the agent joins exactly
    # it. Every token used to name the fixed room "zoe-voice" with publish + subscribe - a party line where two open
    # sessions heard each other and the agent's replies reached everyone. The panel id is only a label in the name
    # (the device token's own panel, else the page's ?panel_id=, else "web"); the random half is what isolates.
    from routers.voice_livekit import ensure_livekit_started, new_session_room

    room_name = new_session_room(caller.get("panel_id") or request.query_params.get("panel_id") or "web")
    livekit_ready: bool = True
    try:
        livekit_ready = await ensure_livekit_started(room_name=room_name)
    except Exception as _lk_exc:  # pragma: no cover - defensive
        logger.warning("livekit on-demand start failed (non-fatal): %s", _lk_exc)

    # Derive the LiveKit URL from the browser's request host.
    # nginx passes the original Host header and X-Forwarded-Proto so we can reconstruct
    # the correct ws(s)://<browser-host>/livekit/ URL.  This works for LAN IPs, the
    # Cloudflare domain, and any other hostname without extra config.
    env_url = env_str("LIVEKIT_URL")
    # Prefer Origin header (sent by browsers on cross-origin fetches; not sent same-origin)
    origin = request.headers.get("origin", "")
    if origin:
        ws_scheme = "wss" if origin.startswith("https") else "ws"
        host = origin.split("://", 1)[-1].rstrip("/")
        livekit_url = f"{ws_scheme}://{host}/livekit/"
    else:
        # For same-origin fetches use the Host + X-Forwarded-Proto headers that
        # nginx forwards from the browser.  Falls back to env_url if no Host.
        fwd_proto = request.headers.get("x-forwarded-proto", "")
        host_hdr = request.headers.get("host", "")
        if host_hdr and host_hdr not in ("localhost:8000", "127.0.0.1:8000"):
            ws_scheme = "wss" if fwd_proto == "https" else "ws"
            livekit_url = f"{ws_scheme}://{host_hdr}/livekit/"
        elif env_url:
            livekit_url = env_url.rstrip("/") + "/"
        else:
            scheme = "wss" if request.url.scheme == "https" else "ws"
            livekit_url = f"{scheme}://{request.url.netloc}/livekit/"

    # The participant identity is taken from the SERVER-RESOLVED principal only —
    # never from a query/body argument — so a caller cannot mint a token that
    # joins the room as somebody else.
    user_id = caller.get("user_id") or "voice-guest"
    now = int(_time.time())
    payload = {
        "exp": now + 3600,
        "iss": api_key,
        "sub": user_id,
        "jti": _uuid.uuid4().hex,
        "video": {
            "roomJoin": True,
            "room": room_name,  # this session only - a LiveKit grant is valid for the one room it names
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True,
        },
    }
    token = _jwt.encode(payload, api_secret, algorithm="HS256")

    # Tell the client whether LiveKit WebRTC is likely reachable.
    # Without a TURN server, only LAN clients can connect. We detect "LAN" as
    # requests coming from a private-range IP in the X-Forwarded-For chain.
    import ipaddress as _ip
    _cf_ip = (
        request.headers.get("cf-connecting-ip", "")
        or (request.headers.get("x-forwarded-for", "").split(",")[0].strip())
        or (request.client.host if request.client else "")
    )
    def _is_private(addr: str) -> bool:
        try:
            return _ip.ip_address(addr).is_private
        except Exception:
            return False
    livekit_lan_only = not bool(os.environ.get("LIVEKIT_TURN_URL", ""))
    livekit_available = ((not livekit_lan_only) or _is_private(_cf_ip)) and livekit_ready

    logger.debug("livekit-token: user=%s url=%s origin=%s lan_ip=%s lk_avail=%s",
                 user_id, livekit_url, origin, _cf_ip, livekit_available)
    return {"token": token, "url": livekit_url, "livekit_available": livekit_available, "room": room_name}


# ── Voice confirmation state ───────────────────────────────────────────────
# Track pending confirmations per panel: panel_id → {intent_name, slots, expire_at, session_id, user_id, speaker}
# ``speaker`` is the identity the asking turn was attributed to (see ``_confirm_speaker``); only a turn attributed to the same
# speaker may answer it.
_PENDING_CONFIRMATIONS: dict[str, dict] = {}
_CONFIRM_TIMEOUT_S = 30  # seconds to wait for "yes/confirm" before expiring


def _cc_confirm_create(name: str, relationship: Optional[str]) -> str:
    """Spoken confirm prompt for a contact-create (names the relation the user said)."""
    import contacts_conversation as _cc
    return _cc.confirm_create_phrase(name, relationship)

# Intents that require confirmation before execution (irreversible writes).
_CONFIRM_INTENTS = frozenset({
    "note_create", "journal_create",
    "transaction_create", "people_create",
})

_CONFIRM_KEYWORDS = frozenset({
    "yes", "yeah", "yep", "confirm", "do it", "go ahead", "sure", "ok", "okay",
    "correct", "that's right", "sounds good", "proceed",
})
_CANCEL_KEYWORDS = frozenset({
    "no", "nope", "cancel", "stop", "don't", "abort", "never mind", "nevermind",
})
