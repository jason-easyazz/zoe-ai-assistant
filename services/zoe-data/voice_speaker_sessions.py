"""One panel voice conversation PER SPEAKER, not per panel (``ZOE_VOICE_SESSION_PER_SPEAKER``, default OFF).

THE FAULT: ``routers/voice_tts._VOICE_SESSIONS`` keeps one conversation per PANEL. A different voice inside five minutes
continues the first person's session: their history, their "it / that", their pending topic.

THE RULE (flag on): a panel holds up to ``MAX_SLOTS`` conversations, one per SPEAKER KEY, chosen only once the turn's speaker
is final (after the claim, the voice-session decision, the PIN and the named-guest override):

  ``m:<member>``  a member the server accepts for this turn (an accepted claim, the voice session, a fresh PIN with no verdict,
                  the PIN replay, the member's own signed-in session). Children are members; their restricted level is the
                  principal's business, not this module's.
  ``g:<person>``  a NAMED GUEST (``named_guests``): served only to that guest.
  ``u:<member>``  a voice the gate did NOT confirm (or whose member scope was withheld) on a turn the existing attribution rules
                  still file under a member (a fresh PIN sign-in). Never that member's ``m:`` slot, and never the shared one:
                  rows attributed to a member are only ever read back in a conversation attributed to the same member.
  ``anon``        everything else: ONE shared slot per panel.

A turn is keyed ONCE, from what its own request carried, and never migrates. The key lives in memory only: session ids keep
the ``voice-panel-<panel>-<hex>`` shape and carry no speaker; nothing here logs a key.

THE CLOCK: only a committed human utterance (``commit``) touches a slot's ``last_at``, and only its own slot's. ``peek`` and
``reserve`` never write a clock and never create a slot: a wake with no utterance creates and extends nothing.

TWO CONTEXTS: the "it / that" context (``conversation_context.ConversationContext``) is per slot. Beside it the panel keeps
ONE "household just-now" item (``HouseholdNow``): the intent class and a few structured slots of the last allowlisted household
action (lights, volume, music, a timer, a household-list item), never words and never who. It feeds the coreference resolver
only (``TurnContext.resolve_coreference``) and is exposed to nothing else, so it cannot reach the brain prompt.

Off = nothing here is called on the hot path and ``voice_command`` is main's, byte for byte. Stdlib + ``typed_env`` at import.
SSOT: docs/knowledge/voice-speaker-sessions.md.
"""
from __future__ import annotations

import logging
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from typed_env import env_bool

logger = logging.getLogger(__name__)

# ── Owner decisions PENDING (design 2026-11-28, "Owner decisions" 1-3). The values below are the design's RECOMMENDED answers,
#    shipped as the defaults until the owner answers; each is one constant so the answer is a one-line change. ──────────────────
# OWNER DECISION 1 (pending): do unknown voices share one conversation per panel? Recommended: yes (the single ``anon`` key
# below), with a SHORTER idle than a member's. Per-voice sessions for unknown voices wait for guest voice learning. If the
# answer is no, False here gives every unknown-voice turn a conversation of its own (no shared history at all).
UNKNOWN_VOICES_SHARE_ONE_SLOT = True
UNKNOWN_IDLE_S = 2 * 60
# OWNER DECISION 2 (pending): may anyone act on a household action someone else just made ("turn it back on")? Recommended:
# yes, for the allowlisted household classes below, within this window, never for personal items, and never naming who.
HOUSEHOLD_NOW_S = 120
# OWNER DECISION 3 (pending): after someone else speaks, may a member pick their own thread back up? Recommended: yes, within
# this long of THEIR OWN last utterance (nobody else's turn moves the clock).
MEMBER_RESUME_S = 5 * 60

MAX_SLOTS = 4                 # conversations one panel holds; the least recently used goes first
RESERVE_S = 30                # how long an id handed out before a commit (wake warm, speculative turn) waits to be adopted

ANON = "anon"
_SENTINELS = frozenset({"", "guest", "voice-guest", "voice-daemon", "anonymous", "family-admin"})

# The household just-now allowlist: intent class -> the slot names kept (structure a device action needs, nothing else).
# ``None`` = keep the intent's slots as they are (smart-home slots are device structure: action, entity, room).
HOUSEHOLD_NOW_INTENTS: "dict[str, Optional[tuple[str, ...]]]" = {
    "smart_home": None,
    "set_volume": (),
    "music_play": (),
    "music_control": (),
    "music_volume": (),
    "timer_create": (),
    "timer_set": (),
    "list_add": ("item", "list_name", "list_type"),
    "list_add_item": ("item", "list_name", "list_type"),
}
# What a household item may RESOLVE to for another voice. A personal class (a reminder, the calendar) is never in here, so a
# resolver branch added later cannot hand one person's item to another through the household item.
HOUSEHOLD_NOW_RESULTS = frozenset({
    "smart_home", "set_volume", "music_volume", "music_stop", "timer_create", "timer_set", "list_remove_item", "list_get_items",
})
_HOUSEHOLD_LISTS = frozenset({"", "shopping"})     # a NAMED or personal list is not a household just-now item

# Monkeypatchable clocks (tests drive idle expiry without sleeping).
_clock = time.monotonic
_wall = time.time


def enabled() -> bool:
    """``ZOE_VOICE_SESSION_PER_SPEAKER`` (default OFF), read per call."""
    return env_bool("ZOE_VOICE_SESSION_PER_SPEAKER", default=False)


def _real(value: Any) -> str:
    v = value.strip() if isinstance(value, str) else ""
    return "" if v in _SENTINELS else v


# ── the key ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def speaker_key(*, scope_user: Any, guest: Any, verdict: Optional[bool], attributed_user: Any) -> str:
    """The slot this turn belongs to. ``scope_user`` = the final member scope of the turn; ``guest`` = the named guest the
    server matched (an object with ``person_id``) or None; ``verdict`` = the speaker gate's verdict (False = it ran and did not
    confirm); ``attributed_user`` = who the turn's rows are filed under (``effective_user``)."""
    person = str(getattr(guest, "person_id", "") or "").strip() if guest is not None else ""
    if person:
        return f"g:{person}"
    member = _real(scope_user)
    if member and verdict is not False:
        return f"m:{member}"
    filed = _real(attributed_user) or member
    if filed:
        return f"u:{filed}"
    return ANON if UNKNOWN_VOICES_SHARE_ONE_SLOT else f"{ANON}:{uuid.uuid4().hex[:8]}"


def _unverified(key: str) -> bool:
    return not (key.startswith("m:") or key.startswith("g:"))


def idle_s(key: str) -> float:
    """How long a slot stays resumable after ITS OWN last committed utterance."""
    return float(UNKNOWN_IDLE_S if _unverified(key) else MEMBER_RESUME_S)


# ── the store (lives inside the router's ``_VOICE_SESSIONS[panel]`` entry, as ``slots`` / ``reserved`` / ``household``) ────────

def ensure_panel(sessions: dict, panel_id: str) -> dict:
    """The panel's entry, created EMPTY when absent: no session, an already-expired clock (so the flag-off path would simply
    mint over it). Panel-level fields (``bound_user_id``) need somewhere to live before any speaker has committed a turn."""
    entry = sessions.get(panel_id)
    if entry is None:
        entry = sessions[panel_id] = {"session_id": "", "last_at": -1e9}
    entry.setdefault("slots", {})
    entry.setdefault("reserved", {})
    return entry


def takes_turn(sessions: dict, panel_id: str, explicit_session: str, caller_source: Optional[str]) -> bool:
    """Does this module choose the turn's session? Flag off: never. An explicit payload ``session_id`` still wins, except on the
    internal PIN replay of a session THIS store minted: that turn is the PIN member's, so it is re-keyed to their slot instead
    of landing in whatever conversation was open when the PIN was asked for."""
    if not enabled():
        return False
    if explicit_session and not (caller_source == "pin_resume"
                                 and explicit_session.startswith(f"voice-panel-{panel_id}-")):
        return False
    ensure_panel(sessions, panel_id)
    return True


def _mint(panel_id: str) -> str:
    return f"voice-panel-{panel_id}-{uuid.uuid4().hex[:8]}"


def _live(slot: Optional[dict], key: str, now: float) -> bool:
    return bool(slot) and (now - float(slot.get("last_at", -1e9))) < idle_s(key)


def peek(sessions: dict, panel_id: str, key: str, *, now: Optional[float] = None) -> Optional[str]:
    """The key's LIVE session id, or None. Writes nothing: no clock, no slot, no panel entry."""
    slot = ((sessions.get(panel_id) or {}).get("slots") or {}).get(key)
    return slot["session_id"] if _live(slot, key, _clock() if now is None else now) else None


def reserve(sessions: dict, panel_id: str, key: str, *, now: Optional[float] = None) -> str:
    """A session id for work that runs BEFORE the utterance is committed (the wake warm, a speculative turn): the key's live
    session, else an id held for ``RESERVE_S`` that only the SAME key's next commit adopts. No slot, no clock: if no commit
    follows, it was a throwaway."""
    t = _clock() if now is None else now
    live = peek(sessions, panel_id, key, now=t)
    if live:
        return live
    reserved = ensure_panel(sessions, panel_id)["reserved"]
    held = reserved.get(key)
    if held and (t - held[1]) < RESERVE_S:
        return held[0]
    for stale in [k for k, (_sid, at) in reserved.items() if (t - at) >= RESERVE_S]:
        reserved.pop(stale, None)
    sid = _mint(panel_id)
    reserved[key] = (sid, t)
    return sid


def commit(sessions: dict, panel_id: str, key: str, *, now: Optional[float] = None, session_id: Optional[str] = None) -> str:
    """A committed human utterance from ``key`` on this panel: its session id. The ONLY writer of a slot's clock, and only of
    this key's. A lapsed slot of the same key is replaced by a new session chained to it (the bridge never crosses slots);
    past ``MAX_SLOTS`` the least recently used OTHER slot is dropped whole."""
    t = _clock() if now is None else now
    entry = ensure_panel(sessions, panel_id)
    slots: dict = entry["slots"]
    old = slots.get(key)
    held = entry["reserved"].pop(key, None)
    if _live(old, key, t):
        old["last_at"] = t
        sid = old["session_id"]
    else:
        sid = session_id or (held[0] if held and (t - held[1]) < RESERVE_S else _mint(panel_id))
        slot: dict = {"session_id": sid, "last_at": t}
        ctx = (old or {}).get("context")
        if ctx is not None and ctx.is_fresh():
            slot["context"] = ctx
        slots[key] = slot
        if old and old.get("session_id") and old["session_id"] != sid:
            try:    # ZOE_VOICE_SESSION_BRIDGE: "where we left off" chains through ONE speaker's own sessions only
                import voice_session_bridge

                voice_session_bridge.note_rollover(old["session_id"], sid)
            except Exception:  # noqa: BLE001 - a bridge must never cost a turn its session
                pass
        while len(slots) > MAX_SLOTS:
            victim = min((k for k in slots if k != key), key=lambda k: float(slots[k].get("last_at", -1e9)))
            slots.pop(victim, None)
    # The panel-level mirror other readers use (the quiet-box voice age): the newest committed turn on the panel.
    entry["session_id"], entry["last_at"] = sid, t
    return sid


async def session_for_turn(sessions: dict, panel_id: str, key: str, *, spawn: Callable[[Any], None]) -> str:
    """The session of a turn whose speaker is now final. A normal turn commits here. A SPECULATIVE turn (its utterance not yet
    confirmed by the panel) must not move a clock before its verdict: an unverified voice waits for the commit before any slot
    is chosen; a member / named guest runs on a reserved id that is committed only when the turn is (``spawn`` = the router's
    ``_spawn_bg``, which queues until the verdict and drops on cancel)."""
    import voice_speculation

    gate = voice_speculation.bound_gate()
    if gate is None or gate.resolved:
        if gate is not None:
            await voice_speculation.await_commit("turn:speaker_session")     # raises when the verdict was a cancel
        return commit(sessions, panel_id, key)
    if _unverified(key):
        await voice_speculation.await_commit("turn:speaker_session")
        return commit(sessions, panel_id, key)
    sid = reserve(sessions, panel_id, key)

    async def _confirm() -> None:
        commit(sessions, panel_id, key, session_id=sid)

    spawn(_confirm())
    return sid


def warm_session(sessions: dict, panel_id: str, member: Any) -> str:
    """The wake warm's session id for the panel's likely speaker (a member, else the shared slot): their live session, else a
    reserved id. A wake is not an utterance: nothing is created or extended."""
    who = _real(member)
    return reserve(sessions, panel_id, f"m:{who}" if who else ANON)


# ── the two contexts ─────────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class HouseholdNow:
    """The panel's last allowlisted household action. Structure only: there is no field for words, and none for who."""
    intent: str
    slots: dict = field(default_factory=dict)
    at: float = 0.0

    def is_fresh(self) -> bool:
        return (_wall() - self.at) < HOUSEHOLD_NOW_S


def _household_item(intent_name: str, slots: Any) -> Optional[HouseholdNow]:
    if intent_name not in HOUSEHOLD_NOW_INTENTS:
        return None
    raw = dict(slots or {})
    if intent_name.startswith("list_add"):
        # The router gives a NAMED list as {"list_type": "", "list_name": name}: the empty type alone would pass, so any
        # named or phrased list stays in the speaker's own slot and never reaches the panel-wide context.
        if (str(raw.get("list_phrase") or "").strip() or str(raw.get("list_name") or "").strip()
                or str(raw.get("list_type") or "").strip().lower() not in _HOUSEHOLD_LISTS):
            return None
    keep = HOUSEHOLD_NOW_INTENTS[intent_name]
    kept = raw if keep is None else {k: raw[k] for k in keep if k in raw}
    return HouseholdNow(intent_name, kept, _wall())


class TurnContext:
    """What one turn's intent detection sees: the speaker's OWN context, with the panel's household just-now item as a fallback
    for the coreference resolver ONLY. ``last_text`` / ``last_intent`` are the speaker's own (they are sent to the intent
    classifier as "the previous turn"); the household item never shows through them."""

    def __init__(self, own, entry: Optional[dict]):
        self._own = own
        self._entry = entry

    def _household(self) -> Optional[HouseholdNow]:
        item = (self._entry or {}).get("household")
        return item if isinstance(item, HouseholdNow) and item.is_fresh() else None

    @property
    def last_text(self) -> Optional[str]:
        return self._own.last_text if self._own.is_fresh() else None

    @property
    def last_intent(self) -> Optional[str]:
        return self._own.last_intent if self._own.is_fresh() else None

    @property
    def last_slots(self) -> dict:
        return self._own.last_slots if self._own.is_fresh() else {}

    def is_fresh(self) -> bool:
        return self._own.is_fresh() or self._household() is not None

    def resolve_coreference(self, text: str):
        name, slots = self._own.resolve_coreference(text)
        if name:
            return name, slots
        item = self._household()
        if item is None:
            return None, None
        from conversation_context import ConversationContext

        # The same resolver, over the structure alone. Its own freshness window applies as well (the shorter one wins).
        name, slots = ConversationContext(last_intent=item.intent, last_slots=dict(item.slots), last_text=None,
                                          updated_at=item.at).resolve_coreference(text)
        if name in HOUSEHOLD_NOW_RESULTS:
            return name, slots
        return None, None

    def activate(self, intent_name: str, slots: dict, text: str) -> None:
        self._own.activate(intent_name, slots, text)
        if self._entry is not None:
            item = _household_item(intent_name, slots)
            if item is not None:
                self._entry["household"] = item

    def invalidate(self) -> None:
        self._own.invalidate()


def turn_context(sessions: dict, panel_id: str, key: str) -> TurnContext:
    """The context for a turn keyed ``key``. With no slot yet (a speculative turn before its commit) the speaker's context is a
    detached empty one and nothing it learns is kept."""
    from conversation_context import ConversationContext

    entry = sessions.get(panel_id)
    slot = ((entry or {}).get("slots") or {}).get(key)
    if slot is None:
        return TurnContext(ConversationContext(), None)
    own = slot.get("context")
    if own is None:
        own = slot["context"] = ConversationContext()
    return TurnContext(own, entry)


def sky_context(sessions: dict, panel_id: str, key: Optional[str]):
    """The Skybridge follow-up context this turn may read: the speaker's own slot's (``key``), or the panel's when this module
    did not choose the turn's session (``key`` None = main's expression, unchanged)."""
    entry = sessions.get(panel_id) or {}
    if key is None:
        return entry.get("skybridge_context")
    return ((entry.get("slots") or {}).get(key) or {}).get("skybridge_context")


def set_sky_context(sessions: dict, panel_id: str, key: Optional[str], value: Any) -> None:
    if key is None:
        sessions.setdefault(panel_id, {})["skybridge_context"] = value
        return
    slot = ((sessions.get(panel_id) or {}).get("slots") or {}).get(key)
    if slot is not None:
        slot["skybridge_context"] = value


# ── forget ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def drop_member(user_id: Any, sessions: Optional[dict] = None) -> int:
    """A forget by ``user_id``: every slot filed under that member (``m:`` and ``u:``, on every panel) goes whole - session,
    context, Skybridge context, reservation - so their next turn starts a new conversation. The household item holds no words
    and no member, so it stays. Returns how many slots went. Never raises; nothing to drop when the flag was never on."""
    n = 0
    try:
        who = _real(user_id)
        if not who:
            return 0
        if sessions is None:
            mod = sys.modules.get("routers.voice_tts")
            sessions = getattr(mod, "_VOICE_SESSIONS", None) if mod else None
        for entry in list((sessions or {}).values()):
            if not isinstance(entry, dict):
                continue
            for key in (f"m:{who}", f"u:{who}"):
                if (entry.get("slots") or {}).pop(key, None) is not None:
                    n += 1
                (entry.get("reserved") or {}).pop(key, None)
    except Exception:  # noqa: BLE001
        logger.warning("voice_speaker_sessions: a forget could not drop the member's conversation slots")
    return n
