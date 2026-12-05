"""Pre-rendered acknowledgement audio: the short lines Zoe says while a slow answer is on its way, rendered ONCE.

``ZOE_ACK_CACHED`` (default OFF). The tool acknowledgement used to be synthesized by the Kokoro sidecar at the moment it was
needed (``_emit_sentence(_ack_line)``), after the brain context was built, so even when it fired it landed at ~2.5 s
(deep dive 2026-12-05: 7 of 60 brain turns, first sound p50 2.54 s). Here every line of the spacer pools (the tool / family
lines, the soft chat starters and the "Sorry?" repair lines, all from ``lexicons_data/<lang>.json`` "spacer") is rendered
once with the SAME voice the live replies use and kept:

* in memory (bytes per line), and
* on disk under ``ZOE_ACK_CACHE_DIR`` (default ``~/.zoe/voice-ack-cache``), one WAV per (voice, text), written atomically.

The key includes the resolved Kokoro voice (``voice_settings.resolve_tts_voice``), so a voice change in Settings simply
misses the old files and renders the new voice's (``warm`` re-renders the whole bank for the current voice and prunes the
files of voices no longer in use). A miss on the hot path NEVER synthesizes inline: ``get`` returns None (the caller stays
silent or falls back to its old behaviour) and schedules the render in the background, so the next turn has it.

No word of any language lives here; the lines are the lexicon's. NEVER raises into a turn.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

_KEY_VERSION = "v1"
_MEM: dict[str, bytes] = {}
_MEM_MAX = 512
_PENDING: set[str] = set()
_BG: set = set()
#: the voice the whole bank was last rendered for; a miss in ANOTHER voice (Settings changed it) re-renders the bank once
_warmed_voice: Optional[str] = None
_warming: set[str] = set()


def enabled() -> bool:
    """``ZOE_ACK_CACHED`` (default OFF)."""
    try:
        from typed_env import flag

        return bool(flag("ZOE_ACK_CACHED"))
    except Exception:  # noqa: BLE001 - unreadable = the declared default
        return False


def cache_dir() -> Path:
    try:
        from typed_env import flag

        raw = str(flag("ZOE_ACK_CACHE_DIR") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    return Path(raw).expanduser() if raw else Path.home() / ".zoe" / "voice-ack-cache"


def _key(voice: str, text: str) -> str:
    return hashlib.sha256(f"{_KEY_VERSION}|{voice}|{text}".encode("utf-8")).hexdigest()[:32]


async def _voice() -> str:
    try:
        import voice_settings

        return str(await voice_settings.resolve_tts_voice(None))
    except Exception:  # noqa: BLE001 - the env default is what the sidecar would use anyway
        try:
            from typed_env import flag

            return str(flag("ZOE_KOKORO_VOICE") or "af_sky")
        except Exception:  # noqa: BLE001
            return "af_sky"


def _default_synth() -> Callable[..., Awaitable[Optional[bytes]]]:
    from tts_waterfall import _synthesize_kokoro_sidecar

    return _synthesize_kokoro_sidecar


def _remember(key: str, audio: bytes) -> None:
    _MEM[key] = audio
    while len(_MEM) > _MEM_MAX:
        _MEM.pop(next(iter(_MEM)))


def _read_disk(key: str) -> Optional[bytes]:
    path = cache_dir() / f"{key}.wav"
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if data[:4] == b"RIFF" else None


def _write_disk(key: str, audio: bytes) -> None:
    d = cache_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{key}.{os.getpid()}.tmp"
        tmp.write_bytes(audio)
        os.replace(tmp, d / f"{key}.wav")
    except OSError as exc:
        logger.debug("ack bank: disk write failed (%s) - memory copy only", type(exc).__name__)


def _prune(keep: set) -> None:
    """Delete the cached WAVs of voices no longer in use (runs in a worker thread)."""
    try:
        for f in cache_dir().glob("*.wav"):
            if f.name not in keep:
                f.unlink(missing_ok=True)
    except OSError:
        pass


async def render(text: str, *, voice: Optional[str] = None, synth=None) -> Optional[bytes]:
    """Render ``text`` in ``voice`` (default: the live voice) and store it. Returns the WAV or None."""
    voice = voice or await _voice()
    key = _key(voice, text)
    synth = synth or _default_synth()
    try:
        audio = await synth(text, voice=voice)
    except Exception as exc:  # noqa: BLE001
        logger.debug("ack bank: render failed (%s)", type(exc).__name__)
        return None
    if not audio or audio[:4] != b"RIFF":
        return None
    _remember(key, audio)
    await asyncio.to_thread(_write_disk, key, audio)   # mkdir + write + replace: never on the event loop
    return audio


async def get(text: str, *, synth=None) -> Optional[bytes]:
    """The pre-rendered WAV for ``text`` in the live voice, or None (never synthesizes inline; a miss is rendered in the
    background for next time)."""
    text = (text or "").strip()
    if not text:
        return None
    voice = await _voice()
    key = _key(voice, text)
    hit = _MEM.get(key)
    if hit is not None:
        return hit
    disk = await asyncio.to_thread(_read_disk, key)   # a memory miss reads the WAV in a worker thread, not on the voice turn
    if disk is not None:
        _remember(key, disk)
        return disk
    if voice != _warmed_voice and voice not in _warming:
        # the live voice changed since the bank was rendered: re-render all of it (paced, background) for the new voice
        _warming.add(voice)
        _spawn(warm(synth=synth))
    elif key not in _PENDING:
        _PENDING.add(key)

        async def _bg() -> None:
            try:
                await render(text, voice=voice, synth=synth)
            finally:
                _PENDING.discard(key)
        if not _spawn(_bg()):
            _PENDING.discard(key)
    logger.info("ACK_BANK miss (rendering in the background)")
    return None


def _spawn(coro) -> bool:
    try:
        task = asyncio.ensure_future(coro)
    except RuntimeError:  # no running loop
        coro.close()
        return False
    _BG.add(task)
    task.add_done_callback(_BG.discard)
    return True


def bank_lines(lang: str = "en") -> list[str]:
    """Every line the bank serves: the spacer families, the per-domain tool acknowledgements and the repair lines."""
    try:
        import lexicons

        sec = lexicons.load(lang).get("spacer") or {}
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for pool in (sec.get("families") or {}).values():
        out += [p for p in pool or [] if isinstance(p, str)]
    for pool in (sec.get("tool_ack") or {}).values():
        if isinstance(pool, list):
            out += [p for p in pool if isinstance(p, str)]
    out += [p for p in sec.get("repair") or [] if isinstance(p, str)]
    seen: set[str] = set()
    return [p for p in out if p.strip() and not (p in seen or seen.add(p))]


async def warm(lang: str = "en", *, synth=None, pace_s: float = 0.05) -> int:
    """Render every bank line missing for the live voice (paced, best effort) and prune other voices' files.
    Returns how many lines were rendered now. Never raises."""
    global _warmed_voice
    voice = await _voice()
    _warming.add(voice)
    rendered = 0
    try:
        lines = bank_lines(lang)
        keep = {f"{_key(voice, t)}.wav" for t in lines}
        for text in lines:
            key = _key(voice, text)
            if key in _MEM:
                continue
            disk = await asyncio.to_thread(_read_disk, key)
            if disk is not None:
                _remember(key, disk)
                continue
            if await render(text, voice=voice, synth=synth) is not None:
                rendered += 1
            if pace_s > 0:
                await asyncio.sleep(pace_s)   # the sidecar also serves live turns: never hog it
        await asyncio.to_thread(_prune, keep)
        _warmed_voice = voice
        logger.info("ACK_BANK warm voice=%s lines=%d rendered=%d", voice, len(lines), rendered)
    except Exception as exc:  # noqa: BLE001 - a cold bank only means the old (synthesized / silent) behaviour
        logger.warning("ACK_BANK warm failed (%s)", type(exc).__name__)
    finally:
        _warming.discard(voice)
    return rendered


def reset() -> None:
    global _warmed_voice
    _MEM.clear()
    _PENDING.clear()
    _warming.clear()
    _warmed_voice = None
