"""An interrupted spoken reply is remembered as what was HEARD, and a bare "stop" over a reply just stops it.

Two faults on the panel's streamed voice lane (``routers/voice_tts.py`` ``/turn_stream``), both read from the code 2026-11-28:

1. The stream saved every sentence it had SYNTHESISED as "what the user heard". Synthesis runs ahead of the speaker, and a barge-in
   kills playback on the panel, so after an interruption ``chat_messages`` (and the Flue sidecar's own history, which holds the
   whole generated reply) said Zoe had told the person things that never left the speaker.
2. Conversation enders ("stop", "that's enough") count only inside conversation mode, so "stop" said over a one-shot reply became
   a turn of its own (the music-stop fast path, or the brain) and drew a spoken answer.

How it works (``ZOE_VOICE_HEARD_ONLY``, default OFF: nothing below runs and the wire is byte-identical):

* The stream tags each spoken, recorded sentence's chunk header with ``rid`` (this reply) and ``seq`` (its index). An old panel
  daemon ignores unknown header keys.
* A daemon that knows the tags reports, on the NEXT turn it sends after a barge-in (the barge "seed": the words said over Zoe),
  ``"barge": {"v": 1, "rid": ..., "played": N, "part_seq": k, "part_ms": a, "part_total_ms": b, "played_ms": ...}``: N recorded
  sentences were played to their end, and sentence k was a of b ms in when playback was killed. An old server ignores the key.
* ``on_barge_turn`` then (a) rewrites the saved assistant row to the sentences that were played plus the heard part of the
  one in flight, ending in " …" and flagged ``interrupted`` in its metadata, and (b) leaves ONE plain line for the session's next
  brain turn (``take_note``; the same slot and reasoning as ``claim_correction``: not a delimited block, so the sidecar keeps it
  beside the reply it corrects, and it rides in the latest user message so the cached prompt prefix is untouched).
* The barge turn's transcript is classified ``stop | words | noise`` and logged (``VOICE_BARGE``). A whole-utterance stop phrase
  (the conversation enders plus a few quiet-down words) is answered with a ``skipped`` done frame: no brain, no speech, and the
  daemon's existing ``skipped`` handling closes the follow-up chain. "stop the music" is not a whole-utterance stop.

No report (an old daemon, a lost message, a reply that was not streamed): nothing is rewritten and no turn is treated as a barge.
Stdlib only at import; nothing here raises into a turn. The reply's words are held in memory only and never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ENV_FLAG = "ZOE_VOICE_HEARD_ONLY"
CUT_MARK = "…"
_REPLY_TTL_S = 600.0        # a barge report older than this names a reply nobody is still listening to
_NOTE_TTL_S = 1800.0
_MAX_PANELS = 64
_MAX_SESSIONS = 256
_NOTE_HEARD_CHARS = 240
_MIN_PART_FRACTION = 0.15   # under this, the sentence in flight had barely started: nothing of it is counted as heard
_SAVE_RETRY_S = (0.0, 0.5, 2.0)   # the reply's own save is a background task: wait for its row rather than miss it

# Whole-utterance quiet-down words beside the conversation enders (conversation_opener._ENDER_PHRASES), in its normal form.
_EXTRA_STOP_PHRASES = frozenset({
    "be quiet", "quiet", "shh", "shush", "hush", "enough", "stop it", "stop stop", "shut up", "zip it",
})
_WAKE_EDGE_TOKENS = frozenset({"zoe", "zoey", "zoie", "hey", "hi"})
_SHH_RE = re.compile(r"^s+h+$")


def enabled() -> bool:
    try:
        from typed_env import env_bool

        return env_bool("ZOE_VOICE_HEARD_ONLY", False)
    except Exception:  # noqa: BLE001
        return False


class Reply:
    """One streamed reply: the recorded sentences in the order they were sent to the panel."""

    def __init__(self, panel_id: str, session_id: str, user_id: str):
        self.rid = uuid.uuid4().hex[:12]
        self.panel_id, self.session_id, self.user_id = panel_id, session_id, user_id
        self.parts: list[str] = []
        self.at = time.monotonic()
        self.settled = False     # a barge report was applied (or found nothing to trim): never applied twice

    def sentence(self, text: str, record: bool = True) -> dict:
        """The extra chunk-header keys for one spoken sentence ({} for a filler / ack that is not part of the saved reply)."""
        if not record:
            return {}
        self.parts.append(text)
        return {"rid": self.rid, "seq": len(self.parts) - 1}

    def full_text(self) -> str:
        return " ".join(p.strip() for p in self.parts if p.strip()).strip()


# panel id -> the newest streamed reply on that panel
_REPLIES: "OrderedDict[str, Reply]" = OrderedDict()
# session id -> (line, noted at): the note for that session's next brain turn
_NOTES: "OrderedDict[str, tuple[str, float]]" = OrderedDict()


def begin(panel_id: str, session_id: str, user_id: str) -> Optional[Reply]:
    """Start tracking a streamed reply, or None with the flag off. Never raises."""
    try:
        if not enabled() or not panel_id:
            return None
        rep = Reply(str(panel_id), str(session_id or ""), str(user_id or ""))
        _REPLIES.pop(rep.panel_id, None)
        _REPLIES[rep.panel_id] = rep
        while len(_REPLIES) > _MAX_PANELS:
            _REPLIES.popitem(last=False)
        return rep
    except Exception:  # noqa: BLE001
        return None


def _int(value: Any, default: int = -1) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(value)
    except Exception:  # noqa: BLE001
        return default


def _part_prefix(sentence: str, part_ms: int, total_ms: int) -> str:
    """The words of ``sentence`` that were out of the speaker ``part_ms`` into its ``total_ms`` (by character share, cut back
    to a word boundary). Conservative: a sentence that had barely started counts as not heard."""
    s = (sentence or "").strip()
    if not s or total_ms <= 0 or part_ms <= 0:
        return ""
    frac = min(1.0, part_ms / float(total_ms))
    if frac < _MIN_PART_FRACTION:
        return ""
    if frac >= 1.0:
        return s
    cut = int(len(s) * frac)
    if cut < len(s) and not s[cut].isspace():
        cut = s.rfind(" ", 0, cut)     # the word in flight was not finished
    return s[:max(cut, 0)].rstrip(" ,;:-")


def heard_text(parts: list, report: dict) -> Optional[str]:
    """What was heard of ``parts`` per the daemon's ``report``, or None when the report does not cut the reply (everything was
    played, or the report is unusable). '' = nothing was heard. Pure."""
    played = _int(report.get("played"))
    if played < 0 or played >= len(parts):
        return None
    out = [p.strip() for p in parts[:played] if p and p.strip()]
    if _int(report.get("part_seq")) == played:
        part = _part_prefix(parts[played], _int(report.get("part_ms"), 0), _int(report.get("part_total_ms"), 0))
        if part:
            out.append(part)
    return " ".join(out).strip()


def saved_form(heard: str) -> str:
    """The assistant row's content for an interrupted reply: what was heard, then the cut mark."""
    return f"{heard} {CUT_MARK}" if heard else CUT_MARK


def note_line(heard: str) -> str:
    """The one neutral line the next brain turn opens with."""
    h = " ".join((heard or "").split())
    if not h:
        return "(Your previous spoken reply was interrupted before any of it was heard.)"
    if len(h) > _NOTE_HEARD_CHARS:
        h = CUT_MARK + h[-_NOTE_HEARD_CHARS:].lstrip()
    h = h.replace('"', "'")
    return f'(Your previous spoken reply was interrupted. Only this much of it was heard: "{h}")'


def take_note(session_id: str) -> str:
    """The interrupted-reply line for this session's next brain turn (once: it is cleared), or ''. Never raises."""
    try:
        sid = (session_id or "").strip()
        if not sid or not _NOTES or not enabled():
            return ""
        val = _NOTES.pop(sid, None)
        if not val or time.monotonic() - val[1] > _NOTE_TTL_S:
            return ""
        return val[0]
    except Exception:  # noqa: BLE001
        return ""


def _normalize(text: str) -> str:
    from conversation_opener import _normalize as _norm

    return _norm(text)


def is_stop(text: Optional[str]) -> bool:
    """True when the WHOLE utterance is a stop phrase: a conversation ender or a quiet-down word, with the wake name and
    courtesy words at the edges ignored. "stop the music" and anything longer is not."""
    try:
        from conversation_opener import _COURTESY_TOKENS, _ENDER_PHRASES

        words = _normalize(text or "").split()
        edge = _WAKE_EDGE_TOKENS.union(_COURTESY_TOKENS)
        while words and words[0] in edge:
            words.pop(0)
        while words and words[-1] in edge:
            words.pop()
        if not words:
            return False
        words = ["shh" if _SHH_RE.match(w) else w for w in words]
        if all(w == "shh" for w in words):
            return True
        phrase = " ".join(words)
        return phrase in _ENDER_PHRASES or phrase in _EXTRA_STOP_PHRASES
    except Exception:  # noqa: BLE001
        return False


def stop_frame(payload: Optional[dict]) -> dict:
    """The done frame for a stop barge: no reply, and ``skipped`` so the daemon plays nothing and opens no follow-up window
    (an open conversation is closed, as an ender would close it)."""
    frame: dict = {"done": True, "reply": "", "skipped": "barge_stop", "reason": "stop"}
    if bool((payload or {}).get("conversation")):
        frame["conversation_end"] = True
    return frame


async def _rewrite_saved_reply(rep: Reply, report: dict) -> bool:
    """Rewrite the reply's saved assistant row to what was heard. True when a row was rewritten. Never raises."""
    for delay in _SAVE_RETRY_S:
        if delay:
            await asyncio.sleep(delay)
        try:
            heard = heard_text(rep.parts, report)
            full = rep.full_text()
            if heard is None or not full:
                return False
            from db_pool import get_db_ctx

            async with get_db_ctx() as db:
                cur = await db.execute(
                    "SELECT id, content, metadata FROM chat_messages WHERE session_id = ? AND role = 'assistant' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (rep.session_id,),
                )
                row = await cur.fetchone()
                if row is None or (str(row[1] or "")).strip() != full:
                    continue      # the reply's own save has not landed yet (or this is not its row): look again
                meta = row[2]
                if not isinstance(meta, dict):
                    try:
                        meta = json.loads(meta) if meta else {}
                    except Exception:  # noqa: BLE001
                        meta = {}
                    if not isinstance(meta, dict):
                        meta = {}
                meta = {**meta, "interrupted": True}
                await db.execute(
                    "UPDATE chat_messages SET content = ?, metadata = ? WHERE id = ?",
                    (saved_form(heard), json.dumps(meta), row[0]),
                )
                await db.commit()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("VOICE_HEARD saved reply not rewritten (%s)", type(exc).__name__)
            return False
    return False


def _apply_report(panel_id: str, report: dict, spawn: Optional[Callable]) -> str:
    """Apply a barge report to the panel's newest streamed reply -> ``played/sent`` for the log ('-' = nothing applied)."""
    rep = _REPLIES.get(str(panel_id or ""))
    rid = str(report.get("rid") or "")
    if rep is None or not rid or rid != rep.rid or time.monotonic() - rep.at > _REPLY_TTL_S:
        return "-"
    sent = len(rep.parts)
    if rep.settled:
        return f"{_int(report.get('played'))}/{sent}"
    heard = heard_text(rep.parts, report)
    rep.settled = True
    if heard is None:
        return f"{_int(report.get('played'))}/{sent}"      # everything sent was played: the saved reply is already true
    if rep.session_id:
        _NOTES.pop(rep.session_id, None)
        _NOTES[rep.session_id] = (note_line(heard), time.monotonic())
        while len(_NOTES) > _MAX_SESSIONS:
            _NOTES.popitem(last=False)
        coro = _rewrite_saved_reply(rep, dict(report))
        try:
            if spawn is not None:
                spawn(coro)
            else:
                asyncio.ensure_future(coro)
        except Exception:  # noqa: BLE001 - no loop: the note still stands
            coro.close()
    return f"{_int(report.get('played'))}/{sent} cut=1"


def on_barge_turn(payload: Optional[dict], panel_id: str, transcript: str, *, speculative: bool = False,
                  spawn: Optional[Callable] = None) -> Optional[str]:
    """A turn arrived on ``/turn_stream``. When the daemon marked it as the turn after a barge-in (``payload["barge"]``) and the
    flag is on: apply its played-so-far report to the reply it interrupted, log ONE ``VOICE_BARGE`` line and return the barge
    kind (``stop`` / ``words`` / ``noise``). Otherwise None, with no work done. Never raises."""
    try:
        report = (payload or {}).get("barge")
        if not isinstance(report, dict) or speculative or not enabled():
            return None
        applied = _apply_report(panel_id, report, spawn)
        text = (transcript or "").strip()
        kind = "noise" if not text else ("stop" if is_stop(text) else "words")
        logger.info("VOICE_BARGE kind=%s panel=%s played=%s played_ms=%d", kind, panel_id, applied,
                    _int(report.get("played_ms")))
        return kind
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_heard.on_barge_turn failed (non-fatal): %s", type(exc).__name__)
        return None


def reset() -> None:
    """Forget everything (tests)."""
    _REPLIES.clear()
    _NOTES.clear()
