"""Panel voice session: "an identified voice is a password" (flag-dark, ``ZOE_VOICE_SESSION``).

Owner requirement (2026-10-13): a member the speaker gate has VERIFIED gets their own private data on the panel they are
talking to - calendar, lists, reminders, ordinary writes, memory recall - with no PIN, for as long as they keep talking.
Record + operator steps + security model: ``docs/knowledge/voice-verified-session.md``.

What a session is. One per panel, in process memory (never persisted, never synced): ``member_id``, when it opened,
and when the member was last VERIFIED. It opens on a spoken turn whose panel claim the SERVER accepted (its threshold, a
consent row, ``speaker_verified is True``) and whose speaker model meets the minimum, and it is renewed by every
verified turn of the same member. It CLOSES:

* when an unverified voice speaks on that panel (``speaker_verified is False``), or a device turn carries no verdict at
  all (the gate is off, in shadow or errored: unknown is not the member);
* when a DIFFERENT member's verified voice speaks (that member's own session replaces it);
* ``ZOE_VOICE_SESSION_TTL_S`` (default 120) after the last verified turn;
* on a lock / close phrase (``lexicons_data/<lang>.json`` ``voice_session``);
* when the member's voice consent is revoked or their voice profile is deleted (``close_member``).

What it never does: grant admin (it confers the MEMBER scope a PIN sign-in confers, nothing more); override a fresh PIN
sign-in of a different member (a verified voice of B on a panel A signed into with a PIN gets neither A's data nor a
session); skip the STEP-UP tier (``lexicons_data/voice_session_policy.json`` + the lexicon's ``step_up`` classes):
payments, security / admin / settings, biometrics, forgetting a person, anything for another member still ask for the
PIN, reusing the existing panel PIN challenge.

Model gate. A session opens only when the panel's claim names the ACTING speaker model (``speaker_models.acting_model``:
WeSpeaker ResNet34, ~0.3 % owner miss at FAR 1 %; Resemblyzer, ~11 %, was retired and its override flag removed). The model gate
is what makes a voice a password: with the flag ON and the gate unmet, the claimed member is not recognised for the turn
(scope and attribution alike, ``routers/voice_tts._settle_voice_principal``): only their own fresh PIN sign-in, else a guest.

Audit: every open / renew / close / refusal is one ``zoe.voice_session`` log line with the member id, the panel and the
reason - never audio, never a score.

Flag OFF (default) = nothing here runs and ``routers/voice_tts.voice_command`` is byte-for-byte today's behaviour.
Stdlib + ``lexicons`` + ``typed_env`` at import time (hot voice path; nothing heavy, no DB at import).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import lexicons
from typed_env import env_bool, env_int

logger = logging.getLogger(__name__)
audit = logging.getLogger("zoe.voice_session")

LEGACY_MODEL_ID = "resemblyzer"
RESNET34_MODEL_ID = "wespeaker_resnet34+i8qdq-u8s8+c1"   # mirrors ``speaker_models.RESNET34_MODEL_ID`` (a test pins it)

_POLICY_PATH = Path(__file__).with_name("lexicons_data") / "voice_session_policy.json"
_SENTINELS = frozenset({"", "guest", "voice-guest", "voice-daemon", "family-admin"})

# Monkeypatchable clock (tests drive TTL expiry without sleeping).
_clock = time.monotonic


def enabled() -> bool:
    """``ZOE_VOICE_SESSION`` (default OFF), read per call."""
    return env_bool("ZOE_VOICE_SESSION", default=False)


def ttl_s() -> int:
    """Seconds a session stays open after the LAST verified turn (``ZOE_VOICE_SESSION_TTL_S``, default 120, 10..900)."""
    return max(10, min(900, env_int("ZOE_VOICE_SESSION_TTL_S", 120)))


# -- the model gate --------------------------------------------------------------------------------------------------

def acting_model() -> str:
    """The speaker model whose claims the server honours (``speaker_models.acting_model()``: ResNet34, the only one)."""
    import speaker_models

    return str(speaker_models.acting_model())


def claim_model(payload: Optional[dict]) -> str:
    """The embedding space the panel computed its claim in: ``speaker.model_id`` / ``voice_model_id``; a claim that
    names none is the legacy Resemblyzer one (every daemon that predates ``ZOE_SPEAKER_MODEL``)."""
    payload = payload or {}
    block = payload.get("speaker")
    raw = (block.get("model_id") if isinstance(block, dict) else None) or payload.get("voice_model_id")
    s = raw.strip() if isinstance(raw, str) else ""
    return s or LEGACY_MODEL_ID


def model_gate(payload: Optional[dict]) -> tuple[bool, str]:
    """``(ok, reason)``: may a verified claim in this turn open / renew a session?

    The claim must be in the ACTING model's space (ResNet34; a score from any other space is meaningless)."""
    claimed, acting = claim_model(payload), acting_model()
    if claimed != acting:
        return False, "claim_not_acting_model"
    return True, "resnet34"


# -- language data ----------------------------------------------------------------------------------------------------

@lru_cache(maxsize=None)
def policy() -> dict:
    """``lexicons_data/voice_session_policy.json`` (``{}`` when unreadable: the step-up then falls back to phrases)."""
    try:
        return json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # pragma: no cover - a broken data file is loud, never fatal
        logger.warning("voice_session policy unreadable (%s); intent/skybridge step-up tiers are empty", exc)
        return {}


def _section(lang: str) -> dict:
    sec = lexicons.load(lang).get("voice_session")
    return sec if isinstance(sec, dict) else {}


def _langs(text: str) -> list[str]:
    first = lexicons.detect(text or "")
    order = [first] + [c for c in lexicons.LANGS if c != first]
    return [c for c in order if _section(c)]


def text_for(key: str, *, lang: str = "en", default: str = "") -> Any:
    """A panel / spoken text from the lexicon (``lang`` first, then English); ``default`` when neither has it."""
    for code in (lang, "en"):
        val = _section(code).get(key)
        if val not in (None, ""):
            return val
    return default


def _norm(text: str) -> str:
    t = (text or "").replace("’", "'").strip().lower()
    t = re.sub(r"[\s]+", " ", t)
    return t.strip(" .,!?;:")


@lru_cache(maxsize=None)
def _compiled(lang: str, key: str, whole: bool) -> tuple:
    out = []
    for frag in _section(lang).get(key) or []:
        try:
            out.append(re.compile(rf"(?:{frag})" if whole else rf"(?<!\w)(?:{frag})(?!\w)", re.IGNORECASE))
        except re.error:
            continue
    return tuple(out)


def _strip_fillers(t: str, lang: str) -> str:
    prev = None
    while prev != t:
        prev = t
        for rx in _compiled(lang, "strip", True):
            t = re.sub(rf"^(?:{rx.pattern})\b[\s,]*", "", t, flags=re.IGNORECASE)
            t = re.sub(rf"[\s,]*\b(?:{rx.pattern})$", "", t, flags=re.IGNORECASE)
        t = t.strip(" .,!?;:")
    return t


def phrase_kind(text: str) -> Optional[str]:
    """``"lock"`` | ``"close"`` | None. The WHOLE utterance must be the phrase (fillers at either end removed), so a
    request that merely contains the words ("lock the front door", "that's all the milk") is neither."""
    base = _norm(text)
    if not base:
        return None
    for lang in _langs(base):
        t = _strip_fillers(base, lang)
        if not t:
            continue
        for kind in ("lock", "close"):
            if any(rx.fullmatch(t) for rx in _compiled(lang, kind, True)):
                return kind
    return None


# -- the step-up tier --------------------------------------------------------------------------------------------------

def step_up_reason(
    text: str,
    *,
    intent_name: Optional[str] = None,
    skybridge: Optional[tuple] = None,
    other_member_names: tuple = (),
) -> Optional[str]:
    """Why this turn still needs the PIN inside a voice session, or None. Data-driven (see module docstring)."""
    pol = policy()
    if intent_name and intent_name in set(pol.get("step_up_intents") or ()):
        return f"intent:{intent_name}"
    if skybridge:
        dom, act = str(skybridge[0] or ""), str(skybridge[1] or "")
        tiers = set(pol.get("step_up_skybridge") or ())
        if f"{dom}:{act}" in tiers or f"{dom}:*" in tiers:
            return f"skybridge:{dom}:{act}"
    t = _norm(text)
    if not t:
        return None
    classes = list(pol.get("step_up_phrase_classes") or ())
    for lang in _langs(t):
        groups = _section(lang).get("step_up") or {}
        for cls in classes:
            for frag in groups.get(cls) or []:
                try:
                    if re.search(rf"(?<!\w)(?:{frag})(?!\w)", t, re.IGNORECASE):
                        return f"phrase:{cls}"
                except re.error:
                    continue
    if pol.get("other_member", True) and other_member_names:
        for lang in _langs(t):
            for tpl in _section(lang).get("other_member") or []:
                for name in other_member_names:
                    try:
                        if re.search(rf"(?<!\w)(?:{tpl.replace('{name}', re.escape(name))})(?!\w)", t, re.IGNORECASE):
                            return "other_member"
                    except re.error:
                        continue
    return None


def pin_window_strict() -> bool:
    """``ZOE_PIN_WINDOW_STRICT`` (default OFF, read per call): a PIN sign-in does not vouch for a voice the gate did not verify."""
    return env_bool("ZOE_PIN_WINDOW_STRICT", default=False)


def pin_window_borrowed(*, caller_source: Optional[str], own_identity: Optional[str], pin_user: Optional[str],
                        verdict: Optional[bool]) -> bool:
    """With ``ZOE_PIN_WINDOW_STRICT`` on: a panel device's turn whose only member is the panel's fresh PIN sign-in
    (``pin_user``), from a voice the gate did not verify (``verdict`` False or None). Never a turn that named its own
    member (an accepted claim, the PIN replay), never a non-device caller. Flag off = always False."""
    return bool(pin_window_strict() and caller_source == "device" and pin_user and not own_identity and verdict is not True)


def private_read_kind(*, intent_name: Optional[str] = None, skybridge: Optional[tuple] = None) -> Optional[str]:
    """``calendar`` | ``lists`` | ``reminders`` when the turn READS a member's private domain (the card kinds)."""
    pol = policy()
    if intent_name:
        kind = (pol.get("private_read_intents") or {}).get(intent_name)
        if kind:
            return str(kind)
    if skybridge:
        dom, act = str(skybridge[0] or ""), str(skybridge[1] or "")
        if act in set((pol.get("private_read_skybridge") or {}).get(dom) or ()):
            return dom
    return None


_NAMES_CACHE: dict[str, Any] = {"at": -1e9, "rows": ()}


async def other_member_names(member_id: str) -> tuple:
    """Lower-cased display names (and first names) of every OTHER member in ``users``; cached 60 s. A failed read is
    ``()`` - the phrase and intent tiers still apply; this tier then cannot fire (documented limit)."""
    now = _clock()
    if now - float(_NAMES_CACHE["at"]) > 60.0:
        rows: list = []
        try:
            from db_pool import get_db_ctx

            async with get_db_ctx() as db:
                from user_filters import real_member_rows

                rows = [(str(r["id"]), str(r["name"] or "")) for r in real_member_rows(
                    await db.fetch("SELECT id, name FROM users"), id_of=lambda r: r["id"], keep_guests=True)]
        except Exception as exc:
            logger.debug("voice_session member names unavailable: %s", exc)
            rows = []
        _NAMES_CACHE.update(at=now, rows=tuple(rows))
    out: set = set()
    for uid, name in _NAMES_CACHE["rows"]:
        if uid == member_id or uid in _SENTINELS:
            continue
        for cand in (name.strip().lower(), name.strip().lower().split(" ")[0] if name.strip() else ""):
            if len(cand) >= 2:
                out.add(cand)
    return tuple(sorted(out))


# -- the session state machine ----------------------------------------------------------------------------------------

@dataclass
class _Session:
    member_id: str
    panel_id: str
    opened_at: float
    last_verified_at: float
    generation: int
    # The screens grant (``ZOE_VOICE_SESSION_SCREENS``, ``voice_grant.py``): minted once for an ADULT member's session, resent
    # unchanged on renew, gone the instant this record is dropped (every close goes through ``_close``). Never persisted.
    grant: str = ""
    grant_generation: int = 0
    # This session's own id (the generation it OPENED at; not the grant). Sent as ``session`` on its frames only with
    # ``ZOE_VOICE_SESSION_SCREENS`` on, so the page can ignore a ``closed`` for a session it is not showing.
    sid: int = 0


@dataclass
class TurnDecision:
    """What one spoken turn did to its panel's session, and the member scope the turn gets.

    ``scope_user``: the member whose private data this turn may use (None = guest unless the turn already named its
    speaker another way). ``by_session``: that scope came from the VOICE (the step-up tier applies). ``lock``: the turn
    WAS a lock phrase - the caller answers it and stops. ``events``: what to publish to the panel.
    """

    scope_user: Optional[str] = None
    by_session: bool = False
    lock: bool = False
    events: list = field(default_factory=list)


_SESSIONS: dict[str, _Session] = {}
_GEN = [0]


def reset() -> None:
    """Tests only: forget every session."""
    _SESSIONS.clear()
    _PANEL_LOCKS.clear()
    _OUTBOX.clear()
    _NAMES_CACHE.update(at=-1e9, rows=())


def _audit(event: str, member: str, panel: str, reason: str, **extra: Any) -> None:
    tail = "".join(f" {k}={v}" for k, v in extra.items())
    audit.info("VOICE_SESSION event=%s member=%s panel=%s reason=%s%s", event, member or "-", panel or "-", reason, tail)


def _screens_on() -> bool:
    """``ZOE_VOICE_SESSION_SCREENS`` (``voice_grant.enabled``). Off = every line it guards here is main's behaviour."""
    try:
        import voice_grant

        return voice_grant.enabled()
    except Exception:  # noqa: BLE001
        return False


def _close(panel_id: str, reason: str) -> Optional[dict]:
    s = _SESSIONS.pop(panel_id, None)
    if s is None:
        return None
    _audit("close", s.member_id, panel_id, reason)
    ev = {"panel_id": panel_id, "state": "closed", "member_id": s.member_id, "reason": reason}
    if _screens_on():
        ev["session"] = s.sid
    return ev


def _expired(s: _Session, now: float) -> bool:
    return now - s.last_verified_at >= ttl_s()


def _expire(panel_id: str, now: float, *, announce: bool = True) -> Optional[dict]:
    s = _SESSIONS.get(panel_id)
    if s is not None and _expired(s, now):
        ev = _close(panel_id, "timeout")
        if ev is not None and announce and _screens_on():
            # ZOE_VOICE_SESSION_SCREENS: whoever noticed the expiry (a grant read, a scan of every panel, a status read, the
            # timer), the panel is told, so the page drops the grant and the private screen. Exactly once per session: the
            # record is popped once, and the queued event is marked so ``publish`` never sends it again. ORDER: the close is put
            # in the panel's outbox right here, synchronously, and every later frame queues behind it (``_drain``), so it
            # leaves before any later open. A turn passes ``announce=False``: its own events go out in order with its open.
            try:
                asyncio.get_running_loop()
                _OUTBOX.setdefault(panel_id, []).append(dict(ev))   # queued NOW, so it leaves before anything queued later
                asyncio.ensure_future(_drain(panel_id))
                ev["_published"] = True
            except RuntimeError:
                pass
        return ev
    return None


def _open_or_renew(panel_id: str, member: str, now: float, model_reason: str) -> dict:
    s = _SESSIONS.get(panel_id)
    _GEN[0] += 1
    if s is not None and s.member_id == member:
        s.last_verified_at, s.generation = now, _GEN[0]
        _audit("renew", member, panel_id, "verified_voice", ttl_s=ttl_s())
        state = "renewed"
    else:
        s = _Session(member_id=member, panel_id=panel_id, opened_at=now, last_verified_at=now, generation=_GEN[0], sid=_GEN[0])
        _SESSIONS[panel_id] = s
        _audit("open", member, panel_id, "verified_voice", model=model_reason, ttl_s=ttl_s())
        state = "open"
    _arm_timer(panel_id, s.generation)
    ev = {"panel_id": panel_id, "state": state, "member_id": member, "ttl_s": ttl_s()}
    if _screens_on():
        ev["session"] = s.sid
    return ev


def _arm_timer(panel_id: str, generation: int) -> None:
    """Close + tell the panel at TTL even when nobody speaks again (lazy expiry alone would leave the badge up)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.call_later(ttl_s() + 0.25, _on_timer, panel_id, generation)


def _on_timer(panel_id: str, generation: int) -> None:
    s = _SESSIONS.get(panel_id)
    if s is None or s.generation != generation:
        return
    if _screens_on():
        _expire(panel_id, _clock())      # ZOE_VOICE_SESSION_SCREENS: ``_expire`` publishes the close itself, in order
        return
    ev = _expire(panel_id, _clock())
    if ev is not None:
        try:
            asyncio.ensure_future(publish([ev]))
        except Exception:  # pragma: no cover
            pass


def seconds_left(panel_id: str) -> Optional[float]:
    """Seconds until the open voice session on ``panel_id`` lapses (it renews on each verified turn), or None when none is open."""
    if not enabled():
        return None
    now = _clock()
    _expire(panel_id, now)
    s = _SESSIONS.get(panel_id)
    return max(0.0, ttl_s() - (now - s.last_verified_at)) if s else None


def active_member(panel_id: str) -> Optional[str]:
    """The member whose voice session is open on ``panel_id`` now (expiring it lazily), else None."""
    if not enabled():
        return None
    _expire(panel_id, _clock())
    s = _SESSIONS.get(panel_id)
    return s.member_id if s else None


def session_id(panel_id: str) -> Optional[int]:
    """The id of the voice session open on ``panel_id`` now (the generation it OPENED at; a renew keeps it, a new session gets a
    new one), else None. Read-only: for a token bound to the exact session it was minted in (``routines_card``)."""
    if not enabled():
        return None
    _expire(panel_id, _clock())
    s = _SESSIONS.get(panel_id)
    return s.sid if s else None


def grant_for(panel_id: str, member_id: str) -> str:
    """The screens grant of the OPEN session of ``member_id`` on ``panel_id`` (minted on first ask), or "" when that member's
    session is not open there. The caller decides eligibility (flag on, adult) before asking."""
    panel_id = str(panel_id or "")
    _expire(panel_id, _clock())
    s = _SESSIONS.get(panel_id)
    if s is None or not member_id or s.member_id != member_id or member_id in _SENTINELS:
        return ""
    if not s.grant:
        import secrets

        s.grant, s.grant_generation = secrets.token_urlsafe(32), s.generation
    return s.grant


def member_for_grant(grant: str) -> Optional[tuple]:
    """``(panel_id, member_id)`` of the OPEN, unexpired session holding ``grant``, else None. Read-only: it never renews the
    session (only a verified voice turn does). Needs ``ZOE_VOICE_SESSION`` on, like every other read here."""
    import hmac

    g = str(grant or "")
    if not g or not enabled():
        return None
    now = _clock()
    for pid in list(_SESSIONS):
        _expire(pid, now)
        s = _SESSIONS.get(pid)
        if s is not None and s.grant and hmac.compare_digest(s.grant, g):
            return (pid, s.member_id)
    return None


def observe_turn(
    *,
    panel_id: str,
    caller_source: Optional[str],
    verdict: Optional[bool],
    claimed: Optional[str],
    pin_user: Optional[str],
    model_ok: bool,
    model_reason: str,
    text: str,
) -> Optional[TurnDecision]:
    """Apply one spoken turn to its panel's session and decide the member scope for the turn.

    Returns None (= the caller keeps today's identity logic) when the flag is off or the caller is not a panel device:
    only a panel's voice daemon carries a speaker verdict, and a turn that named its speaker itself
    (``identified_user_id`` from a trusted caller, a PIN-resumed replay) is outside this mechanism.
    ``claimed`` is the member of a claim the server ACCEPTED (threshold + consent); ``pin_user`` is the panel's FRESH
    PIN sign-in (the freshness-gated ``ui_panel_sessions`` owner), never a stale one.
    """
    if not enabled() or caller_source != "device":
        return None
    panel_id = str(panel_id or "")
    now = _clock()
    d = TurnDecision()
    ev = _expire(panel_id, now, announce=False)    # the turn publishes it, in order, before its own open
    if ev:
        d.events.append(ev)
    cur = _SESSIONS.get(panel_id)
    kind = phrase_kind(text)
    if kind and cur is not None:
        d.events.append(_close(panel_id, kind))
        cur = None
        if kind == "lock":
            # Answered by the caller ("Locked.") only when a voice session was really closed: with none open the words
            # take the ordinary path - a reply must never claim a lock that did not happen.
            d.lock = True
            d.scope_user = pin_user
            return d

    member = claimed if (verdict is True and claimed and claimed not in _SENTINELS) else None
    if member is None:
        # An unverified voice, or a device turn with no verdict at all: unknown is not the member.
        if cur is not None:
            d.events.append(_close(panel_id, "unverified_voice" if verdict is False else "no_verdict"))
        d.scope_user = pin_user
        return d

    if cur is not None and cur.member_id != member:
        d.events.append(_close(panel_id, "different_voice"))
        cur = None
    # A fresh PIN sign-in of ANOTHER member does not stop a voice the gate positively recognised: the turn is the speaker's
    # (owner decision 2026-12-22, "pick the voice and log that person in"), under the same rules as with no PIN in play - the
    # model gate below, then the speaker's own voice session opens. The PIN sign-in itself is not read, consumed or closed.
    if not model_ok:
        _audit("refused", member, panel_id, f"model_gate:{model_reason}")
        d.scope_user = member if pin_user == member else None
        return d
    if kind == "close":
        # "that's all": the session ends here; the turn itself is still the verified member's.
        d.scope_user, d.by_session = member, pin_user != member
        return d
    d.events.append(_open_or_renew(panel_id, member, now, model_reason))
    d.scope_user, d.by_session = member, pin_user != member
    return d


def close_member(member_id: str, reason: str) -> list:
    """Close every panel session of ``member_id`` (consent revoked, voice profile deleted). Returns the events."""
    out = []
    for pid in [p for p, s in list(_SESSIONS.items()) if s.member_id == member_id]:
        ev = _close(pid, reason)
        if ev:
            out.append(ev)
    return out


async def revoke_member(member_id: str, reason: str = "consent_revoked") -> None:
    """``close_member`` + tell the panels. Safe to call with the flag off (nothing is open then). Never raises.
    Also drops the member from the wake-warm speaker memo (consent revoked / voice profile deleted).

    ORDER MATTERS: (1) access is removed FIRST, in memory, synchronously - a slow disk or a stalled panel socket can
    never keep a revoked member's sessions (and private cards) open; (2) the memo cleanup is STARTED next, on a worker
    thread that runs to completion even if this coroutine is cancelled or a panel socket never answers; (3) only then
    are the panels told."""
    evs = []
    try:
        evs = close_member(str(member_id or ""), reason) or []
    except Exception as exc:  # pragma: no cover
        logger.warning("voice_session revoke failed for %s: %s", member_id, exc)
    forget = None
    try:
        import warm_speaker

        forget = asyncio.ensure_future(asyncio.to_thread(warm_speaker.forget_user, str(member_id or "")))
        forget.add_done_callback(lambda t: t.cancelled() or t.exception())   # never an unretrieved exception
    except Exception:  # noqa: BLE001
        forget = None
    try:
        if evs:
            await publish(evs)
    except Exception as exc:  # pragma: no cover
        logger.warning("voice_session revoke publish failed for %s: %s", member_id, exc)
    if forget is not None:
        try:
            await asyncio.shield(forget)
        except Exception:  # noqa: BLE001
            pass


# -- the panel side ---------------------------------------------------------------------------------------------------

_DISPLAY_CACHE: dict[str, str] = {}


async def display_name(member_id: str) -> str:
    """The member's name from ``users`` (identity, not a memory fact); the id itself when unreadable."""
    if member_id in _DISPLAY_CACHE:
        return _DISPLAY_CACHE[member_id]
    name = ""
    try:
        from db_pool import get_db_ctx

        async with get_db_ctx() as db:
            row = await db.fetchrow("SELECT name FROM users WHERE id = $1", member_id)
        name = ((row["name"] if row else "") or "").strip()
    except Exception as exc:
        logger.debug("voice_session display name unavailable for %s: %s", member_id, exc)
    if name and name.islower():
        name = name.title()
    name = name or member_id
    _DISPLAY_CACHE[member_id] = name
    return name


async def send_to_panel(panel_id: str, event_type: str, data: dict) -> int:
    """Deliver to THAT panel's own push channel only - never the "all" channel, which
    would put one member's private data on every screen. Returns the number of sockets reached (0 = not delivered)."""
    try:
        from push import broadcaster

        return int(await broadcaster.broadcast(f"panel_{panel_id}", event_type, data) or 0)
    except Exception as exc:
        logger.debug("voice_session push %s to panel=%s failed: %s", event_type, panel_id, exc)
        return 0


def _seconds_left_for(panel_id: str, member_id: str) -> float:
    """Seconds THIS member's session on ``panel_id`` has left, as the panel's own deadline (``expires_in_s``, flag on only):
    relative, so no clock comparison between server and panel. 0 when that session is no longer open (the page drops it)."""
    s = _SESSIONS.get(panel_id)
    if s is None or s.member_id != member_id:
        return 0.0
    return round(max(0.0, ttl_s() - (_clock() - s.last_verified_at)), 1)


async def _screens_grant(panel_id: str, member_id: str) -> str:
    """The grant for an open / renewed frame: only with ``ZOE_VOICE_SESSION_SCREENS`` on and for a positively ADULT member
    (``voice_grant.adult``). "" otherwise - flag off mints nothing and sends nothing. Never raises."""
    try:
        import voice_grant

        if not voice_grant.enabled() or not await voice_grant.adult(member_id):
            return ""
        return grant_for(panel_id, member_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_session screens grant unavailable: %s", exc)
        return ""


_PANEL_LOCKS: dict = {}
_OUTBOX: dict = {}


async def _drain(panel_id: str) -> None:
    """Send ``panel_id``'s queued frames, oldest first, one sender at a time (ZOE_VOICE_SESSION_SCREENS only)."""
    lock = _PANEL_LOCKS.get(panel_id)
    if lock is None:
        lock = _PANEL_LOCKS[panel_id] = asyncio.Lock()
    async with lock:
        q = _OUTBOX.get(panel_id) or []
        while q:
            await _publish_one(q.pop(0))


async def publish(events: list) -> None:
    """Tell each event's panel (``voice_session`` frames: open / renewed / closed). Never raises.

    With ``ZOE_VOICE_SESSION_SCREENS`` on, each panel's frames go through a per-panel outbox and leave oldest first, one sender
    at a time, so a close noticed by a read (queued synchronously by ``_expire``) can never arrive after the next session's open.
    Off = main's loop."""
    for ev in events or []:
        if not ev or ev.get("_published"):
            continue                      # already sent by ``_expire`` (flag on only: one closed frame per session)
        if _screens_on():
            pid = str(ev.get("panel_id") or "")
            _OUTBOX.setdefault(pid, []).append(ev)       # behind anything already queued for this panel (an expiry close)
            await _drain(pid)
        else:
            await _publish_one(ev)


async def _publish_one(ev: dict) -> None:
    try:
        data = dict(ev)
        if data.get("state") in {"open", "renewed"}:
            data["display_name"] = await display_name(str(data.get("member_id") or ""))
            data["badge"] = text_for("badge_suffix", default="voice")
            grant = await _screens_grant(str(data.get("panel_id") or ""), str(data.get("member_id") or ""))
            if grant:
                data["grant"] = grant
            if _screens_on():
                data["expires_in_s"] = _seconds_left_for(str(data.get("panel_id") or ""), str(data.get("member_id") or ""))
        await send_to_panel(str(data.get("panel_id") or ""), "voice_session", data)
    except Exception as exc:  # pragma: no cover
        logger.debug("voice_session publish failed: %s", exc)
