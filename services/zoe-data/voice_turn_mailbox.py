"""Small facts that follow a voice turn on their own request: a mailbox per (panel, utterance id).

Two use it (both flag-dark, 2026-12-05):

* ``speaker_claims`` (``ZOE_SPEAKER_LATE_CLAIM``): the panel daemon (``SPEAKER_ID_ASYNC``) POSTs the turn without waiting for its
  speaker embedding and sends the claim a moment later (``POST /api/voice/turn_stream/speaker``). The turn waits for it - bounded -
  before ANY identity, window-gate or permission decision; a claim that never comes is "the gate ran, nobody matched" (fail
  closed: an unverified voice, never the member).
* ``played_reports`` (``ZOE_VOICE_SAVE_HEARD``): after a barge-in the daemon (``VOICE_PLAYED_REPORT``) says which chunks of the
  reply were fully played (``POST /api/voice/turn_stream/played``); the reply's history row keeps only those.

Keyed by the panel the device token names (``_lane_panel_id``) AND the daemon's per-turn ``utt_id``, so a panel can only ever
fill its own slots. A value can arrive before its waiter (the small POST can overtake the turn's upload): it is kept until the
waiter comes or the slot ages out. Pure asyncio + stdlib, single event loop; never raises.
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from collections import OrderedDict
from typing import Any, Optional

_UTT_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_TTL_S = 120.0
_MAX = 256


def valid_utt(utt_id: object) -> bool:
    return isinstance(utt_id, str) and bool(_UTT_RE.match(utt_id))


class _Slot:
    __slots__ = ("value", "event", "created")

    def __init__(self) -> None:
        self.value: Any = None
        self.event = asyncio.Event()
        self.created = time.monotonic()


class Mailbox:
    def __init__(self, name: str) -> None:
        self.name = name
        self._slots: "OrderedDict[str, _Slot]" = OrderedDict()

    @staticmethod
    def _key(panel_id: str, utt_id: str) -> str:
        return f"{(panel_id or '-')[:80]}|{utt_id}"

    def _expire_old(self) -> None:
        now = time.monotonic()
        while self._slots:
            k, slot = next(iter(self._slots.items()))
            if now - slot.created < _TTL_S and len(self._slots) <= _MAX:
                break
            self._slots.pop(k, None)

    def _slot(self, key: str) -> _Slot:
        self._expire_old()
        slot = self._slots.get(key)
        if slot is None:
            slot = self._slots[key] = _Slot()
        return slot

    def deliver(self, panel_id: str, utt_id: str, value: Any) -> bool:
        """Put ``value`` in the slot (first delivery wins). False for a malformed id or a slot already filled."""
        if not valid_utt(utt_id):
            return False
        slot = self._slot(self._key(panel_id, utt_id))
        if slot.event.is_set():
            return False
        slot.value = value
        slot.event.set()
        return True

    async def wait_for(self, panel_id: str, utt_id: str, timeout: float) -> Optional[Any]:
        """The delivered value, or None when nothing came within ``timeout`` seconds (or the id is malformed)."""
        if not valid_utt(utt_id):
            return None
        key = self._key(panel_id, utt_id)
        slot = self._slot(key)
        try:
            await asyncio.wait_for(slot.event.wait(), timeout=max(0.0, float(timeout)))
        except asyncio.TimeoutError:
            pass
        except Exception:  # noqa: BLE001
            return None
        self._slots.pop(key, None)
        return slot.value if slot.event.is_set() else None

    def reset(self) -> None:
        self._slots.clear()


speaker_claims = Mailbox("speaker_claims")
played_reports = Mailbox("played_reports")

#: what a late claim may carry: the same keys the turn payload uses for a claim (anything else is dropped)
CLAIM_KEYS = ("voice_user_id", "voice_score", "speaker")


def _scored(member: Any, score: Any) -> bool:
    """A member named and a finite numeric score: a claim the turn's own gate can judge."""
    return (isinstance(member, str) and bool(member.strip()) and isinstance(score, (int, float))
            and not isinstance(score, bool) and math.isfinite(score))


def _usable_block(block: Any) -> bool:
    """A ``speaker`` block that carries a verdict the turn's gate reads (``voice_tts._speaker_verdict``): a scored member claim,
    or the daemon's explicit ``verified: false`` (it scored the turn and nobody matched). Anything else - a model id alone, a
    bare ``verified: true``, a member with no usable score - carries no verdict."""
    return isinstance(block, dict) and (_scored(block.get("member"), block.get("score")) or block.get("verified") is False)


def claim_fields(body: dict) -> dict:
    """The claim keys of a late-claim POST, type-checked; never more than a turn payload could have carried itself.

    ``{}`` unless the POST carries a USABLE claim (a scored flat ``voice_user_id`` / ``voice_score`` pair, or a ``speaker`` block
    :func:`_usable_block` accepts): a report with no verdict must never fill the slot, or it would stand in for "nothing came" and
    defeat the fail-closed unverified fallback (:func:`apply_claim`). The block rides along with a usable flat pair (it names the
    model the score was computed in)."""
    out: dict = {}
    if not isinstance(body, dict):
        return out
    uid, score = body.get("voice_user_id"), body.get("voice_score")
    flat = _scored(uid, score)
    if flat:
        out["voice_user_id"], out["voice_score"] = uid[:128], float(score)
    block = body.get("speaker")
    if isinstance(block, dict) and block and (flat or _usable_block(block)):
        out["speaker"] = dict(block)
    return out


def deliver_claim(panel_id: str, utt_id: str, body: dict) -> bool:
    """Deliver a late speaker claim. A POST with no valid claim fields ({} after ``claim_fields``) is REJECTED: it never fills the slot,
    so the waiting turn sees no claim at all and treats the voice as unverified (fail closed), exactly as when nothing arrives."""
    fields = claim_fields(body)
    if not fields:
        return False
    return speaker_claims.deliver(panel_id, utt_id, fields)


#: the speaker block for a claim that never arrived: "the gate ran and nobody matched" - an unverified voice, never the member
UNVERIFIED = {"verified": False, "member": None, "score": None}


def apply_claim(payload: dict, fields: Optional[dict]) -> dict:
    """A copy of the turn ``payload`` with the late claim merged in, exactly as if it had ridden inline (a late POST with no
    claim keys = what an inline turn with no verdict sends: nothing) - or, when nothing came at all (``None``), marked
    unverified (fail closed). Any claim keys the turn itself carried are replaced, never mixed. The copy is marked
    ``speaker_late`` (the turn's verdict came by this path): an unverified verdict then also stops the borrow of a fresh panel
    sign-in (``routers.voice_tts.voice_command``), whatever ``ZOE_PIN_WINDOW_STRICT`` says."""
    out = {k: v for k, v in (payload or {}).items() if k not in CLAIM_KEYS}
    out.pop("speaker_pending", None)
    out["speaker_late"] = True
    if fields is None:
        out["speaker"] = dict(UNVERIFIED)
        return out
    out.update(fields)
    return out


def played_chunks(body: dict) -> Optional[frozenset]:
    """The chunk indexes a played report names, or None for a malformed report."""
    chunks = (body or {}).get("played_chunks") if isinstance(body, dict) else None
    if not isinstance(chunks, list) or len(chunks) > 4096:
        return None
    out = {int(c) for c in chunks if isinstance(c, int) and not isinstance(c, bool)}
    return frozenset(out)
