#!/usr/bin/env python3
"""
Zoe voice daemon — runs on Raspberry Pi.
Listens for an openWakeWord model (default: hey_jarvis), then records and sends STT to Jetson.
Place hey_zoe.onnx next to this file to use a custom "Hey Zoe" model instead.

Capabilities:
  - Wake word detection (openWakeWord ONNX)
  - Command recording + STT (Whisper on Jetson)
  - Barge-in: Silero VAD runs during TTS playback; detected speech interrupts playback
  - Ambient memory: always-on VAD captures room speech for Jetson transcription
  - Speaker ID: resemblyzer embeddings identify the speaker (W5 shadow mode, the
    default, scores on a background thread so the upload never waits for it)
"""
from __future__ import annotations

import base64
import copy
import datetime
import random
import hashlib
import io
import itertools
import uuid
import json
import logging
import math
import os
import platform
import re
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import wave
import math

import http.server
import numpy as np
from collections import deque
import pyaudio
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [voice-daemon] %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)


def utterance_tag(text: object) -> str:
    """``len=N utt=<12 hex>``: what voice.log carries INSTEAD of what someone said (2026-11-03).

    voice.log lives on the panel's SD card with no forget path, so it gets the length and an equality key only. Same
    digest as zoe-data's ``log_redaction.utterance_tag`` (sha256, first 12 hex), so a panel line joins to the box's line
    for the same turn. Parsed by ``scripts/lib/panel_voice_log.py``."""
    t = text if isinstance(text, str) else ("" if text is None else str(text))
    return f"len={len(t)} utt={hashlib.sha256(t.encode('utf-8')).hexdigest()[:12]}"


def _env(name: str, default: str, *legacy_names: str) -> str:
    """Read an environment value, accepting documented legacy aliases."""
    value = os.environ.get(name)
    if value not in (None, ""):
        return value
    for legacy_name in legacy_names:
        value = os.environ.get(legacy_name)
        if value not in (None, ""):
            log.warning("Using deprecated env %s; prefer %s", legacy_name, name)
            return value
    return default


def _int_env(name: str, default: int) -> int:
    """Read an int env var, falling back to the default on a missing or malformed
    value instead of crashing the daemon at import (e.g. ZOE_TTS_KEEP_TAIL_MS=off)."""
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("Env %s=%r is not an integer; using default %d", name, raw, default)
        return default


def _float_env(name: str, default: float) -> float:
    """Float twin of _int_env: a malformed or non-finite value (nan, inf) logs
    and keeps the default — float() accepts "nan", and every comparison against
    NaN is False, which silently disables whatever the value gates."""
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        log.warning("Env %s=%r is not a finite number; using default %s", name, raw, default)
        return default
    return value


def _prob_env(name: str, default: float, *, allow_zero: bool = True) -> float:
    """A probability knob: finite and within [0, 1] ((0, 1] when ``allow_zero`` is
    False). Anything else logs a WARNING naming the value and keeps the default —
    e.g. BARGE_FAST_PROB=1.5 or nan would silently switch the fast path off."""
    value = _float_env(name, default)
    if not ((0.0 <= value if allow_zero else 0.0 < value) and value <= 1.0):
        log.warning("Env %s=%r is outside %s0, 1]; using default %s", name,
                    os.environ.get(name), "[" if allow_zero else "(", default)
        return default
    return value


def _count_env(name: str, default: int, *, minimum: int) -> int:
    """An int knob with a floor (a count or a duration). Malformed or below
    ``minimum`` logs a WARNING naming the value and keeps the default."""
    value = _int_env(name, default)
    if value < minimum:
        log.warning("Env %s=%r is below %d; using default %d", name,
                    os.environ.get(name), minimum, default)
        return default
    return value


# Optional persistent log file (e.g. ZOE_VOICE_LOG=/home/zoe/.zoe-voice/voice.log)
_voice_log = os.environ.get("ZOE_VOICE_LOG", "").strip()
if _voice_log:
    try:
        _fh = logging.FileHandler(_voice_log)
        _fh.setFormatter(logging.Formatter("%(asctime)s [voice-daemon] %(levelname)s %(message)s"))
        logging.getLogger().addHandler(_fh)
        log.info("Logging to %s", _voice_log)
    except OSError as exc:
        log.warning("Could not open ZOE_VOICE_LOG %s: %s", _voice_log, exc)

ZOE_URL = os.environ.get("ZOE_URL", "https://zoe.local").rstrip("/")
HA_BRIDGE_URL = os.environ.get("HA_BRIDGE_URL", "").rstrip("/")
VOICE_ROUTE_MODE = (os.environ.get("VOICE_ROUTE_MODE", "direct").strip().lower() or "direct")
PANEL_ID = os.environ.get("PANEL_ID", "zoe-touch-pi")
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "")
AUDIO_DEVICE = _env("AUDIO_DEVICE", "default", "MIC_DEVICE_INDEX")
SAMPLE_RATE = int(os.environ.get("SAMPLE_RATE", "16000"))
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1280"))
# 12s, was 8: 2 of 10 real panel turns on 2026-09-28 hit the 8s cap mid-sentence
# (stop=max_duration) and were answered from a truncated transcript. STT costs
# ~0.25s per second of clip, so only turns that are genuinely long pay for it.
RECORD_SECONDS = _count_env("RECORD_SECONDS_MAX", 12, minimum=1)
# ── Long speech is ONE turn: soft cap, hard cap, snap to a pause ─────────────
# RECORD_SECONDS_MAX (12 s) is now the SOFT cap: past it a recording stays open only while
# the speaker is demonstrably still talking (Silero speech in at least
# RECORD_STILL_SPEAKING_RATIO of the last 2 s), up to the HARD cap. Live 2026-10-12: four
# follow-up recordings hit the old 12.32 s cap mid-sentence; Zoe answered the first half
# and the leftover second half became a separate garbage turn. At the hard cap the
# recording runs on up to RECORD_SNAP_S more, to the first non-speech chunk, so the cut
# lands in a pause and not inside a word. A recording that STILL ends on the hard cap with
# the speaker mid-speech is not sent: the daemon listens ZOE_CONTINUE_WINDOW_S for the
# continuation and sends one merged clip (_gather_capped_continuation).
# Conversation windows ("let's talk") get the higher CONV hard cap. Rollback to the old
# behaviour: RECORD_SECONDS_HARD_MAX=12 CONV_RECORD_SECONDS_HARD_MAX=12 RECORD_SNAP_S=0
# ZOE_CONTINUE_WINDOW_S=0.
RECORD_SECONDS_HARD = max(RECORD_SECONDS, _count_env("RECORD_SECONDS_HARD_MAX", 30, minimum=1))
CONV_RECORD_SECONDS_HARD = max(RECORD_SECONDS_HARD, _count_env("CONV_RECORD_SECONDS_HARD_MAX", 60, minimum=1))
RECORD_SNAP_S = max(0.0, _float_env("RECORD_SNAP_S", 3.0))
RECORD_STILL_SPEAKING_RATIO = _prob_env("RECORD_STILL_SPEAKING_RATIO", 0.5, allow_zero=False)
# ── Trailing-conjunction guard: wait once for the rest of an unfinished clause ──
# The daemon has no transcript at endpoint time (STT runs on the Jetson; a per-turn STT
# just to peek would slow every fast turn), so it asks the SERVER: every non-speculative
# streamed turn carries can_continue, and when the transcript ends on a continuation word
# ("...we could walk to the market and", docs/knowledge/voice-pipeline.md) the server answers with an
# `incomplete` done frame INSTEAD of running the brain. The daemon then listens this many
# seconds for the speaker to resume and re-sends ONE merged clip (continued=true, never
# held again) — or the original clip if nobody resumes. Only turns ending on such a word
# pay (the wait plus one more STT pass); every other turn is byte-identical. 0 = never
# asks (rollback). The server also has a kill switch: ZOE_VOICE_CONTINUATION_HOLD=off.
ZOE_CONTINUE_WINDOW_S = max(0.0, _float_env("ZOE_CONTINUE_WINDOW_S", 2.0))
# A monologue keeps merging while the speaker keeps going, but never without end.
_CAP_MERGE_MAX = 3
_CONTINUE_GAP_S = 0.2  # silence inserted between the two halves of a merged clip
SILENCE_TIMEOUT_S = float(os.environ.get("SILENCE_TIMEOUT_S", "1.5"))
RECORD_SILENCE_AMPLITUDE = int(os.environ.get("RECORD_SILENCE_AMPLITUDE", "300"))
# ── VAD endpointing: close the turn on Silero speech-absence, not amplitude ──
# Amplitude endpointing waits SILENCE_TIMEOUT_S (1.5s) of raw quiet after every
# utterance — a fixed tail on every single turn. Silero already runs on this Pi
# (barge-in/ambient), so when enabled the recorder stops after
# VAD_ENDPOINT_SILENCE_S of speech-absence once speech has been heard; before
# any speech the longer SILENCE_TIMEOUT_S still applies (slow starters aren't
# cut off). Falls back to amplitude mode automatically if Silero is unavailable.
VAD_ENDPOINT_ENABLED = os.environ.get("VAD_ENDPOINT_ENABLED", "false").lower() in ("1", "true", "yes")
VAD_ENDPOINT_SILENCE_S = float(os.environ.get("VAD_ENDPOINT_SILENCE_S", "0.8"))
VAD_ENDPOINT_THRESHOLD = float(os.environ.get("VAD_ENDPOINT_THRESHOLD", "0.35"))
# ── Deep-quiet fast tail: cut the endpoint wait when silence is unambiguous ──
# The 800ms VAD tail is the largest controllable block in the panel latency
# budget, but corpus measurement (2026-07-27, 889 utterances) showed a plain
# shorter tail is not safe: ~17% of real commands contain a mid-utterance
# VAD-quiet pause >= 480ms, so lowering the single tail cuts people off
# mid-sentence. The same measurement found a usable signal: true end-of-turn
# silence scores DEEP on Silero (p90 prob median 0.062) while mid-utterance
# pauses hover higher (median 0.179 — breath, mouth noise, trailing voicing).
# So when ZOE_VAD_TAIL_MS > 0, the endpointer closes after that many ms of
# consecutive DEEP quiet (prob < ZOE_VAD_TAIL_DEEP_PROB); pauses that are
# merely below the speech threshold still get the full VAD_ENDPOINT_SILENCE_S.
# Measured on the corpus: at the same tail length the deep gate halves the
# false-cut risk vs a fixed reduction (480ms: 8.3% vs 17.4%; 640ms: 3.6% vs
# 8.3% — upper bounds, the corpus mixes in non-panel lanes whose endpointing
# tolerates longer pauses). 0 (the default) disables the fast tail entirely:
# behaviour is byte-identical to before the flag existed, so deploying this
# code is a no-op until the operator stages the flag on the Pi.
# _int_env, not int(): a malformed value (ZOE_VAD_TAIL_MS=off) must fall back
# to disabled, never crash the daemon at import and take the panel's voice down.
ZOE_VAD_TAIL_MS = _int_env("ZOE_VAD_TAIL_MS", 0)
# ── Adaptive tail: a CLEAN stop closes sooner, a HESITATION waits longer ──
# Both flag-dark (0 = off, behaviour unchanged). Measured 2026-09-28 on the live
# 640/800 panel config: speech end -> recording closed is 720-880ms, because
# Silero decays through the ambiguous band for 1-2 chunks before the 640ms of
# deep quiet starts counting (docs/knowledge/voice-pipeline.md -> Panel per-turn
# dead time).
#  * ZOE_VAD_CLEAN_TAIL_MS: when the quiet since the last speech chunk is a
#    CLEAN fall — at most ZOE_VAD_CLEAN_FALL_CHUNKS ambiguous decay chunks, then
#    nothing but deep quiet — close once the whole quiet run reaches this many ms,
#    provided the turn has at least ZOE_VAD_CLEAN_MIN_SPEECH_MS of speech. Never
#    below _CLEAN_TAIL_FLOOR_MS. It cannot tell a finished sentence from a clean
#    mid-sentence pause, so it trades a cut risk for speed: on 246 corpus turns
#    560ms ended 124 earlier (median 160ms) and cut 5 mid-sentence (2%).
#  * ZOE_VAD_HESITATION_TAIL_MS: when the quiet run went deep and then came back
#    up into the ambiguous band (breath, "um", trailing voicing), the any-quiet
#    limit becomes this (capped at _HESITATION_TAIL_CAP_MS) instead of
#    VAD_ENDPOINT_SILENCE_S. A long deep run still closes on the deep tail.
_CLEAN_TAIL_FLOOR_MS = 500
_HESITATION_TAIL_CAP_MS = 1500
ZOE_VAD_CLEAN_TAIL_MS = _int_env("ZOE_VAD_CLEAN_TAIL_MS", 0)
ZOE_VAD_CLEAN_FALL_CHUNKS = max(0, _int_env("ZOE_VAD_CLEAN_FALL_CHUNKS", 2))
ZOE_VAD_CLEAN_MIN_SPEECH_MS = max(0, _int_env("ZOE_VAD_CLEAN_MIN_SPEECH_MS", 480))
ZOE_VAD_HESITATION_TAIL_MS = _int_env("ZOE_VAD_HESITATION_TAIL_MS", 0)
# ── B1.1 speculative turn-start (flag-dark, default OFF) ─────────────────
# With ZOE_SPECULATIVE_TURN on, the recorder fires the turn at its FIRST
# end-of-turn verdict — ZOE_SPECULATIVE_TAIL_MS of consecutive DEEP quiet after
# confirmed speech — and keeps recording. The server holds everything audible
# until this daemon sends the verdict (commit / resolve / cancel) after the
# real endpoint closes. Needs VAD mode and the streaming turn; off (the
# default) the endpointer never fires and the payload never carries the
# fields — byte-identical to today. Design + protocol:
# docs/architecture/b1-speculative-turn-start.md
# ``windows`` (Pi only; the server reads the same flag as a plain bool and needs ``1``) also
# speculates in the follow-up / conversation windows - see ZOE_SPECULATIVE_WINDOWS below.
_SPECULATIVE_TURN_RAW = os.environ.get("ZOE_SPECULATIVE_TURN", "false").strip().lower()
ZOE_SPECULATIVE_TURN = _SPECULATIVE_TURN_RAW in ("1", "true", "yes", "on", "windows")
ZOE_SPECULATIVE_TAIL_MS = _int_env("ZOE_SPECULATIVE_TAIL_MS", 320)
# ── Post-wake no-speech window (2026-11-06, cut-off fix, ON by default) ──
# The wake recording used to give up after SILENCE_TIMEOUT_S (1.5 s) of no speech
# counted from RECORDING START, and that span includes the wake chime (~0.27 s) and
# the speakerphone's echo suppression after it (~0.9 s of near-zero samples). A
# natural ~1.5 s pause after the chime closed the recording on the wake word alone
# and Zoe then greeted the user over the command they had started. Now the
# no-speech window (POST_WAKE_NO_SPEECH_S - an endpoint knob beside SILENCE_TIMEOUT_S,
# unprefixed like it) only starts counting once the chime has finished AND the muted
# run after it is over: chunks whose mean |amplitude| is below _POST_WAKE_MUTED_AMP
# (room noise is ~8-18, echo suppression 0-5), skipped for at most
# _POST_WAKE_ECHO_MAX_MS so a dead-quiet room still closes. Wake recording only
# (record_command); follow-up windows keep FOLLOW_UP_LISTEN_S / SILENCE_TIMEOUT_S.
# 0 = rollback of the whole cut-off fix: the old rule (SILENCE_TIMEOUT_S from start)
# AND the wake-only greeting plays again (WAKE_ONLY_LISTEN below).
POST_WAKE_NO_SPEECH_S = max(0.0, _float_env("POST_WAKE_NO_SPEECH_S", 3.0))
_POST_WAKE_MUTED_AMP = 6.0
_POST_WAKE_ECHO_MAX_MS = 1200
# Never wait longer than this for the chime thread to report it finished (a hung
# aplay must not hold the window open): past it the window counts as if it had.
_POST_WAKE_CHIME_WAIT_MAX_S = 1.5
# Set while no wake chime is playing. on_wake() clears it before starting the chime
# thread; play_wake_beep() sets it when the chime is over (or never played).
_wake_chime_done = threading.Event()
_wake_chime_done.set()
# ── Wake-only transcript -> listen, don't greet (2026-11-06, ON by default) ──
# A wake recording whose transcript is ONLY the wake word ("Hey Zoe.") usually
# means the user paused before the command. The server answers it as a greeting
# ("Good evening. What can I do for you?") which then plays over the command. With
# this on, the daemon drops that reply before any audio plays (the transcript frame
# leads the stream; closing the stream cancels the server's work, as for junk),
# plays the short follow-up cue and opens one follow-up listen instead. Rolled back
# with the window above (POST_WAKE_NO_SPEECH_S=0): the two halves of one fix.
WAKE_ONLY_LISTEN = POST_WAKE_NO_SPEECH_S > 0
_WAKE_ONLY_RE = re.compile(
    r"^\s*(?:(?:a|ah|uh|um+|hey|hi|hello|ok|okay|oi)[\s,.!]+)?(?:zoe|zoey|zoie|zowie|zoë)[\s,.!?…:;-]*$",
    re.IGNORECASE)
# B1.1 in the no-wake-word windows (follow-up / conversation), flag-dark: the
# owner's 2026-11-05 cut-off was a follow-up turn that paused 1.19 s between two
# sentences, and the recorder closed (0.8 s any-quiet) before the second one.
# With ZOE_SPECULATIVE_TURN=windows on the Pi, a window recording fires its turn at the
# first verdict too and keeps recording, so the real close can be long
# (recommended: ZOE_SPECULATIVE_TAIL_MS=640, ZOE_VAD_TAIL_MS=1400,
# VAD_ENDPOINT_SILENCE_S=1.5) without adding that wait to the answer: a
# continuation inside it is recorded, the verdict becomes ``resolve`` and the
# merged recording is answered instead. NEEDS the zoe-data side of the same PR
# (it applies the window speaker gate to speculative window turns); an older
# server would skip that gate. Off: windows never speculate (unchanged).
ZOE_SPECULATIVE_WINDOWS = _SPECULATIVE_TURN_RAW == "windows"
# Process-wide fail-closed latch: set the moment a speculative stream proves
# the server is NOT gating (audio arrived before this daemon sent its verdict —
# daemon flag on, server flag off, e.g. a server rollback). No further turn
# speculates until the daemon restarts; the ERROR log names the cause.
_speculation_disabled = threading.Event()
_speculation_warned: set = set()

# ── Under-speech STT upload (flag-dark, default OFF) ─────────────────────
# With ZOE_STT_STREAM_UPLOAD on, record_command uploads the mic audio to
# /api/voice/stt_stream/chunk WHILE the user speaks (0.32 s batches, a sender
# thread, never blocks the mic read) so the server's Moonshine has already
# transcribed it when the turn is POSTed (docs/knowledge/prefill-under-speech-2026-10-10.md).
# The WAV is still sent with the turn and the server falls back to batch STT on
# any gap or mismatch, so a failed upload costs only the saving. A 409 (server
# flag off) latches the uploader off for the process. Off: nothing below runs.
ZOE_STT_STREAM_UPLOAD = os.environ.get("ZOE_STT_STREAM_UPLOAD", "false").lower() in ("1", "true", "yes", "on")
_stt_stream_disabled = threading.Event()
_STT_STREAM_BATCH_S = 0.32
_pending_stt_stream: dict = {}


def _stt_stream_available() -> bool:
    # Only the streaming turn (/turn_stream) consumes a stream id: with ZOE_VOICE_STREAM=0 the blocking /turn never
    # would, so uploading there is pure cost (and an abandoned server session until its TTL).
    return ZOE_STT_STREAM_UPLOAD and VOICE_STREAM_ENABLED and not _stt_stream_disabled.is_set()


class _SttStreamUploader:
    """Daemon half of the under-speech STT lane: ``push`` mic chunks, ``close`` -> (stream_id, samples) or None."""

    def __init__(self, post=None):
        self.stream_id = uuid.uuid4().hex
        self._post = post if post is not None else _api_post
        self._buf = bytearray()
        self._seq = 0
        self.samples = 0
        self._sha = hashlib.sha256()  # over every byte pushed: binds the stream to THIS recording's exact audio
        self.ok = True
        self._q = _queue_module.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True, name="stt-stream-upload")
        self._thread.start()

    def push(self, data: bytes) -> None:
        self._buf += data
        self._sha.update(data)
        self.samples += len(data) // 2
        if len(self._buf) >= int(2 * SAMPLE_RATE * _STT_STREAM_BATCH_S):
            self._flush()

    def _flush(self) -> None:
        if self._buf:
            self._q.put(bytes(self._buf))
            self._buf = bytearray()

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            if not self.ok:
                continue
            try:
                resp = self._post("/api/voice/stt_stream/chunk", {
                    "stream_id": self.stream_id, "seq": self._seq,
                    "pcm_base64": base64.b64encode(item).decode()}, timeout=5, retries=0)
                self._seq += 1
                if not (isinstance(resp, dict) and resp.get("ok") is True):
                    self.ok = False
                    if isinstance(resp, dict) and resp.get("error") == "HTTP 409":
                        _stt_stream_disabled.set()
                        log.warning("stt stream: server flag is off - uploader latched off for this process")
            except Exception as exc:
                self.ok = False
                log.debug("stt stream upload failed (%s) - turn will use batch STT", exc)

    def close(self, wait_s: float = 2.0):
        self._flush()
        self._q.put(None)
        self._thread.join(wait_s)
        if self._thread.is_alive():
            # Deadline passed: the turn is going to batch STT. Cancel, so the worker discards every queued batch
            # (it skips work once ``ok`` is False) instead of finishing an abandoned upload against the server.
            self.ok = False
            return None
        if not self.ok or self.samples <= 0:
            return None
        return self.stream_id, self.samples

    def digest(self) -> str:
        return self._sha.hexdigest()


def _attach_stt_stream(payload: dict, wav: bytes, speculation) -> None:
    """Name the finished upload on the turn payload iff it provably covers THIS wav (single-use, never speculative)."""
    info = dict(_pending_stt_stream)
    if speculation is not None or not info:
        return
    _pending_stt_stream.clear()
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            frames = w.getnframes()
            pcm = w.readframes(frames)
    except Exception:
        return
    # Same length is not enough: a stale upload (e.g. left over after a committed speculative turn) could match a
    # later clip's length. The stream is named only for the exact audio it carried.
    if frames == info.get("samples") and hashlib.sha256(pcm).hexdigest() == info.get("digest"):
        payload["stt_stream_id"] = info["stream_id"]
        payload["stt_stream_samples"] = frames


def _start_stt_stream(frames) -> "_SttStreamUploader | None":
    """Open an uploader for a recording and feed it the audio already captured (pre-roll / VAD lookback), in order, so
    the stream carries exactly the bytes the WAV will. None when the lane is off, latched off, or cannot start - the
    recording itself must never depend on it."""
    _pending_stt_stream.clear()
    if not _stt_stream_available():
        return None
    try:
        uploader = _SttStreamUploader()
        for _f in frames:
            uploader.push(_f)
        return uploader
    except Exception as exc:
        log.debug("stt stream could not start (%s) - turn will use batch STT", exc)
        return None


def _finish_stt_stream(uploader: "_SttStreamUploader | None", *, keep: bool = True) -> None:
    """Join the uploader and, when it covered the whole recording, leave its id for the turn POST (``_attach_stt_stream``).
    ``keep=False`` (recording discarded / errored) abandons it. Never raises."""
    if uploader is None:
        return
    try:
        closed = uploader.close()
        if keep and closed is not None:
            _pending_stt_stream.update(stream_id=closed[0], samples=closed[1], digest=uploader.digest())
        else:
            _pending_stt_stream.clear()
    except Exception as exc:
        _pending_stt_stream.clear()
        log.debug("stt stream close failed (%s) - turn will use batch STT", exc)


def _speculation_available() -> bool:
    return ZOE_SPECULATIVE_TURN and VOICE_STREAM_ENABLED and not _speculation_disabled.is_set()


def _reset_speculation_warnings() -> None:
    _speculation_warned.clear()
try:
    # The default lives INSIDE environ.get so the flag-inventory scanner records
    # it ("or 0.10" outside the call reads as no-default in the committed table).
    ZOE_VAD_TAIL_DEEP_PROB = float(os.environ.get("ZOE_VAD_TAIL_DEEP_PROB", "0.10") or "0.10")
except ValueError:
    ZOE_VAD_TAIL_DEEP_PROB = 0.10
# Clamp: the whole safety design is deep < ambiguous < speech. A value at or
# above VAD_ENDPOINT_THRESHOLD makes EVERY quiet chunk "deep" (borderline
# pauses take the fast exit — the exact cut-people-off failure the gate
# prevents), and NaN/inf comparisons are silently False. Misconfiguration
# degrades to the safe default, never to a sharper knife.
if not (0.0 < ZOE_VAD_TAIL_DEEP_PROB < VAD_ENDPOINT_THRESHOLD):
    # The fallback itself must satisfy deep < speech-threshold: with a speech
    # threshold configured below 0.10, a bare 0.10 fallback would make ALL
    # post-speech quiet "deep" (Bugbot). Half the threshold keeps the invariant
    # at any configuration.
    _fallback = min(0.10, VAD_ENDPOINT_THRESHOLD / 2)
    log.warning("ZOE_VAD_TAIL_DEEP_PROB=%r outside (0, %s); using %s",
                ZOE_VAD_TAIL_DEEP_PROB, VAD_ENDPOINT_THRESHOLD, _fallback)
    ZOE_VAD_TAIL_DEEP_PROB = _fallback
# Default 0.28 — 0.35 misses many real mics/rooms; tune via WAKEWORD_THRESHOLD.
WAKEWORD_THRESHOLD = float(_env("WAKEWORD_THRESHOLD", "0.28", "OWW_THRESHOLD"))
VERIFY_SSL = os.environ.get("VERIFY_SSL", "true").lower() not in ("false", "0", "no")


def _silence_insecure_request_warnings(verify: bool) -> bool:
    """Say ONCE that TLS verification is off, instead of once per request.

    With VERIFY_SSL=false (the panel's self-signed Jetson cert) every
    ``requests`` call raises urllib3's InsecureRequestWarning, and urllib3
    registers SecurityWarning as "always" - so the 5 s announce poll alone wrote
    ~17,000 two-line tracebacks a day to stderr/journald (3,343 in the 4h45m
    reviewed on 2026-10-04: 82 % of everything the unit logged), burying the
    real lines. The operator's choice is respected - verification stays off -
    and one INFO line states it. Returns True when the warning was silenced.
    """
    if verify:
        return False
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception as exc:  # a missing/odd urllib3 must never cost the daemon
        log.debug("could not silence InsecureRequestWarning: %s", exc)
        return False
    log.info("TLS certificate verification is OFF (VERIFY_SSL=false) - "
             "the per-request InsecureRequestWarning is silenced; this is the one notice")
    return True


_TLS_WARNINGS_SILENCED = _silence_insecure_request_warnings(VERIFY_SSL)
WAKEWORD_DEBUG = os.environ.get("WAKEWORD_DEBUG", "").lower() in ("1", "true", "yes")
# ── Barge-in: Silero VAD during TTS playback ─────────────────────────────
BARGE_IN_ENABLED = os.environ.get("BARGE_IN_ENABLED", "true").lower() in ("1", "true", "yes")
# Speaker identification via resemblyzer (disable until profiles are enrolled).
SPEAKER_ID_ENABLED = os.environ.get("SPEAKER_ID_ENABLED", "false").lower() in ("1", "true", "yes")
# W5 shadow mode (default ON): identify + LOG each turn's speaker claim, but
# never attach it to the turn payload — the server must not act on identity
# until the shadow week's false-accept/false-reject numbers are reviewed with
# the operator (docs/architecture/samantha-evolution-plan.md §W5,
# docs/architecture/panel-identity-plan.md ops-enable). Metrics rows hold
# {boot, seq, ts, panel_id, user_id, score, n_profiles, source, truth} — metadata ONLY, no audio, no embeddings
# (docs/knowledge/biometric-retention-policy.md).
# Parsed as a default-ON SAFETY gate, not an ordinary feature flag: only an
# EXPLICIT false-y value lifts it. The usual `in ("1","true","yes")` shape would
# read an EMPTY `SPEAKER_ID_SHADOW=` in .env.voice as off — so a typo or a
# half-edited line would silently start attaching voice_user_id/voice_score to
# live turns with no shadow metrics, which is precisely the ungated state the W5
# gate exists to prevent. Unset, empty and unparseable all stay ON.
SPEAKER_ID_SHADOW = os.environ.get("SPEAKER_ID_SHADOW", "").strip().lower() not in (
    "0", "false", "no", "off",
)
SPEAKER_ID_SHADOW_LOG = os.environ.get(
    "SPEAKER_ID_SHADOW_LOG",
    os.path.expanduser("~/.zoe-voice/speaker_shadow_metrics.jsonl"),
)
# VAD probability threshold for barge-in detection, in (0, 1]; 0 would call
# every chunk speech. The live panel overrides it (0.75) in .env.voice.
BARGE_IN_THRESHOLD = _prob_env("BARGE_IN_THRESHOLD", 0.5, allow_zero=False)
# Barge-in decision (_BargeDetector), anchored to the moment playback STARTS.
# Self-interruption 2026-09-28 (docs/knowledge/incident-runbook.md): the old
# trigger (2 of 5 chunks, window live since the monitor opened at turn START)
# fired 0.43-0.81s after the first write in three consecutive replies with a
# quiet room — Zoe's own onset reaching the mic before the Jabra's echo
# canceller settles — and once at t+11ms on the user's own speech from BEFORE
# playback began. Guards:
#  1. only audio captured AFTER playback starts counts: the rolling window is
#     cleared and any buffered mic backlog discarded when playback begins;
#  2. the first BARGE_GRACE_MS after the first write is ignored outright
#     (aplay + the Pulse sink add ~70-90ms before the first sound, so 800ms
#     covers ~0.7s of audible onset — past all three measured false fires);
#  3. sustained speech: >= BARGE_MIN_CHUNKS speech chunks (80ms each) within
#     the last BARGE_WINDOW_CHUNKS (~240ms of speech in ~480ms) ...
#  4. ... or the fast path: BARGE_FAST_CHUNKS CONSECUTIVE chunks scoring
#     >= BARGE_FAST_PROB (a loud, unambiguous interruption, ~160ms).
# Every knob is validated at import: out-of-range values log a WARNING and keep
# the default, never a silently disabled guard. 0 is meaningful for the grace
# (none) and the fast path (off); the window counts must be >= 1.
BARGE_MIN_CHUNKS = _count_env("BARGE_MIN_CHUNKS", 3, minimum=1)
BARGE_WINDOW_CHUNKS = _count_env("BARGE_WINDOW_CHUNKS", 6, minimum=1)
BARGE_GRACE_MS = _count_env("BARGE_GRACE_MS", 800, minimum=0)
BARGE_FAST_PROB = _prob_env("BARGE_FAST_PROB", 0.95)
BARGE_FAST_CHUNKS = _count_env("BARGE_FAST_CHUNKS", 2, minimum=0)  # 0 disables the fast path
# ── Barge-in phase 1: duck → decide → resume (flag-dark) ──────────────────
# docs/research/barge-in-duck-decide-resume-2026-10-04.md §4.1, mechanics in
# docs/knowledge/voice-pipeline.md → "Panel barge-in". OFF = today's hard stop,
# byte for byte (pinned by tests/unit/test_voice_daemon_barge_in.py). ON: the
# detector's fire ducks the player's PulseAudio sink-input (never the sink),
# then _BargeDecider commits (sustained speech), resumes (quiet) or hits the
# ceiling (resume) on the same Silero probabilities; the VAD-failure sentinel
# can never commit. BARGE_SEED_NEXT_TURN is only read when the duck is on.
BARGE_DUCK_ENABLED = os.environ.get("BARGE_DUCK_ENABLED", "false").lower() in ("1", "true", "yes")
BARGE_DUCK_DB = _float_env("BARGE_DUCK_DB", -15.0)
if not (-60.0 <= BARGE_DUCK_DB < 0.0):  # a duck is a negative, bounded gain change
    log.warning("Env BARGE_DUCK_DB=%r is outside [-60, 0); using default -15",
                os.environ.get("BARGE_DUCK_DB"))
    BARGE_DUCK_DB = -15.0
BARGE_DUCK_RAMP_MS = _count_env("BARGE_DUCK_RAMP_MS", 0, minimum=0)  # 0 = single step
BARGE_COMMIT_SPEECH_MS = _count_env("BARGE_COMMIT_SPEECH_MS", 900, minimum=1)
BARGE_RESUME_SILENCE_MS = _count_env("BARGE_RESUME_SILENCE_MS", 400, minimum=1)
BARGE_DECIDE_MAX_MS = _count_env("BARGE_DECIDE_MAX_MS", 2000, minimum=1)
BARGE_PLAYOUT_LATENCY_MS = _count_env("BARGE_PLAYOUT_LATENCY_MS", 100, minimum=0)
BARGE_SEED_NEXT_TURN = os.environ.get("BARGE_SEED_NEXT_TURN", "true").lower() in ("1", "true", "yes")
# ── Talking-to-a-human pack (2026-12-05, all flag-dark, default OFF) ──────
# Switch-on + ear tests: docs/knowledge/voice-feel-switch-on.md ("2026-12-05 pack"). Each flag is independent; off = today.
#  * BARGE_SEED_HARD_STOP: on the HARD-STOP barge path (duck off), keep recording the words the user interrupted
#    with and run the next turn on them (the duck path already does this with BARGE_SEED_NEXT_TURN). Live: 2 of 4
#    hard-stop barges ended with the person not answered, because the follow-up window waited for NEW speech.
#  * VOICE_PLAYED_REPORT: after a barge-in, tell zoe-data which reply chunks were actually PLAYED (POST
#    /api/voice/turn_stream/played), so history keeps only what was heard (server flag ZOE_VOICE_SAVE_HEARD).
#  * FOLLOW_UP_HANDOFF: the barge monitor's mic stream is handed straight to the follow-up window when the reply
#    ends (the Jabra holds one input stream), instead of closing it, beeping, re-opening and draining 150 ms: a
#    person who answers the moment Zoe stops keeps their first word.
#  * SPEAKER_ID_ASYNC: score the speaker on a thread and POST the turn without waiting for it; the claim follows on
#    POST /api/voice/turn_stream/speaker (server flag ZOE_SPEAKER_LATE_CLAIM, which waits for it before any identity,
#    window-gate or permission decision and fails closed to "unverified" on a timeout). SERVER FIRST.
#  * VAD_TAIL_AB: off | day | turn - the patient-tail A/B. Arm B uses the configured ZOE_VAD_CLEAN_TAIL_MS /
#    ZOE_VAD_HESITATION_TAIL_MS, arm A switches both off (today's 640/800). ``day`` alternates by local date, ``turn``
#    flips a coin per recording. Every streamed turn logs one TAIL_AB line (arm + the cut-off metric).
BARGE_SEED_HARD_STOP = os.environ.get("BARGE_SEED_HARD_STOP", "false").strip().lower() in ("1", "true", "yes", "on")
VOICE_PLAYED_REPORT = os.environ.get("VOICE_PLAYED_REPORT", "false").strip().lower() in ("1", "true", "yes", "on")
FOLLOW_UP_HANDOFF = os.environ.get("FOLLOW_UP_HANDOFF", "false").strip().lower() in ("1", "true", "yes", "on")
SPEAKER_ID_ASYNC = os.environ.get("SPEAKER_ID_ASYNC", "false").strip().lower() in ("1", "true", "yes", "on")
VAD_TAIL_AB = os.environ.get("VAD_TAIL_AB", "off").strip().lower()
if VAD_TAIL_AB not in ("off", "day", "turn"):
    log.warning("Env VAD_TAIL_AB=%r is not off|day|turn; using off", VAD_TAIL_AB)
    VAD_TAIL_AB = "off"
# ── Ambient memory: always-on VAD captures room speech ────────────────────
AMBIENT_CAPTURE_ENABLED = os.environ.get("AMBIENT_CAPTURE_ENABLED", "false").lower() in ("1", "true", "yes")
AMBIENT_VAD_THRESHOLD = float(os.environ.get("AMBIENT_VAD_THRESHOLD", "0.4"))
AMBIENT_MIN_SPEECH_MS = int(os.environ.get("AMBIENT_MIN_SPEECH_MS", "500"))
AMBIENT_SILENCE_PAD_MS = int(os.environ.get("AMBIENT_SILENCE_PAD_MS", "800"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "7777"))
MIN_WAKE_INTERVAL_S = float(os.environ.get("MIN_WAKE_INTERVAL_S", "3.0"))
WAKE_CONFIRM_COUNT = int(os.environ.get("WAKE_CONFIRM_COUNT", "2"))
WAKE_CONFIRM_WINDOW_S = float(os.environ.get("WAKE_CONFIRM_WINDOW_S", "0.8"))
# ── Wake fire log + wake-time energy gate + silent drop (2026-11-28) ──────
# The wake model sometimes confirms on a room where nothing was said (measured on the panel's saved
# wake recordings: the 1.6 s it had just scored held nothing above the room's noise floor). Each such
# wake lit the screen, recorded 4.6 s of silence and played the retry chime. Three parts:
#   1. WAKE_FIRE (only with the gate on; gate off runs none of this code): the score at the fire, the highest score of the confirming
#      chunks, and the level of the audio the detector just scored (peak, RMS, loudest 80 ms chunk).
#   2. WAKE_ENERGY_GATE: the wake goes ahead only when the LOUDEST 80 ms chunk of that audio is at
#      or above WAKE_ENERGY_FLOOR (int16 RMS, mean removed). A blocked wake logs its WAKE_FIRE
#      line with gate=block and does nothing else: no screen, no recording, no sound. Orb taps are
#      never gated. Numbers behind the floor: docs/knowledge/wake-and-speaker-fa-instruments.md.
#   3. WAKE_SILENT_DROP: a wake whose scored audio was that quiet and that still runs its turn (only possible
#      with the gate off) plays NO retry chime on an empty transcript (logged as false_wake). It DEFAULTS TO
#      THE GATE'S VALUE, so WAKE_ENERGY_GATE=0 alone gives main's behaviour back: every wake runs and the
#      retry chime plays as before. With the gate off NONE of it runs: no ring, no level maths, no log line, no thread.
#      The gate DEFAULTS OFF until the six unlabelled quiet wakes (docs/knowledge/wake-and-speaker-fa-instruments.md)
#      are labelled; the owner turns it on with WAKE_ENERGY_GATE=1. WAKE_SILENT_DROP needs the gate on to do anything.
#   The gate reads its own 20-chunk ring (_WAKE_GATE_RING), never the pre-roll, so PREROLL_CHUNKS cannot shrink
#   the window it decides on; a blocked wake's evidence is written off the audio loop (_BLOCKED_WAKE_QUEUE).
# Unprefixed names, like WAKE_CHIME_ON_WAKE: they are panel-only settings read from .env.voice.
WAKE_ENERGY_GATE = os.environ.get("WAKE_ENERGY_GATE", "false").strip().lower() in ("1", "true", "yes", "on")
WAKE_ENERGY_FLOOR = max(0.0, _float_env("WAKE_ENERGY_FLOOR", 550.0))
WAKE_SILENT_DROP = os.environ.get("WAKE_SILENT_DROP", "true" if WAKE_ENERGY_GATE else "false").strip().lower() in (
    "1", "true", "yes", "on")
_WAKE_GATE_CHUNKS = 20   # 1.6 s at 1280/16 k: the wake model's whole input window, whatever PREROLL_CHUNKS says
# A blocked wake keeps the 1.6 s it fired on, on the panel only (never uploaded), so the floor can be re-checked
# later: the newest WAKE_GATE_KEEP files in WAKE_GATE_KEEP_DIR, mode 600. 0 keeps nothing.
WAKE_GATE_KEEP = max(0, _int_env("WAKE_GATE_KEEP", 50))
WAKE_GATE_KEEP_DIR = os.path.expanduser(os.environ.get("WAKE_GATE_KEEP_DIR", "~/.zoe-voice/false-wakes"))
# Local wake beep (plays immediately on wake, independent of backend).
WAKE_BEEP_ENABLED = os.environ.get("WAKE_BEEP_ENABLED", "true").lower() in ("1", "true", "yes")
WAKE_BEEP_FREQ_HZ = int(os.environ.get("WAKE_BEEP_FREQ_HZ", "1046"))  # C6
WAKE_BEEP_DURATION_MS = int(os.environ.get("WAKE_BEEP_DURATION_MS", "120"))
WAKE_BEEP_VOLUME = float(os.environ.get("WAKE_BEEP_VOLUME", "0.22"))  # 0..1
# Whether the chime plays ON WAKE (2026-11-09, default OFF). The Jabra speakerphone mutes its own mic (digital
# zeros, 0.25-0.8 s) whenever it plays anything, and the wake chime lands ~0.5 s after "Zoe" - exactly when
# people start the command. Whatever is said under that mute is gone before STT ("turn on the lights" reached
# the brain as "...the lights"; the brain then answered "I'm Zoe."). Only the first turn after a wake has a
# chime, so only first turns lost words. WAKE_BEEP_ENABLED keeps governing the OTHER beeps (enrolment cue,
# retry cue) unchanged. true = the old behaviour, no redeploy.
WAKE_CHIME_ON_WAKE = os.environ.get("WAKE_CHIME_ON_WAKE", "false").lower() in ("1", "true", "yes")
# Route playback explicitly (default to same ALSA device family as mic).
AUDIO_OUTPUT_DEVICE = os.environ.get("AUDIO_OUTPUT_DEVICE", AUDIO_DEVICE).strip() or "default"


# ── Platform backend: PANEL_PLATFORM=pi|mac|auto (default pi) ────────────────
# Everything the daemon asks of the OS - the player process, the duck, the local
# TTS fallback, the on-box panel agent - goes through ONE object so the same
# daemon can run as a "virtual panel" on a Mac (docs/knowledge/mac-virtual-panel.md).
# `pi` is the live panel's behaviour, command for command: _PiBackend builds the
# exact aplay / mpg123 / pactl / espeak-ng argv the call sites used to inline
# (pinned byte for byte by tests/unit/test_voice_daemon_platform.py). `mac` loads
# scripts/setup/mac_panel/mac_backend.py BY PATH, only when asked for - the Pi
# never imports it, so deploy-pi-voice.sh ships nothing new.
def _resolve_panel_platform(raw: "str | None", system: str) -> str:
    """PANEL_PLATFORM -> "pi" | "mac". Unset/empty/unknown is "pi" (an unknown
    value is logged, never guessed); "auto" follows platform.system()."""
    value = (raw or "").strip().lower()
    if value == "mac":
        return "mac"
    if value == "auto":
        return "mac" if system == "Darwin" else "pi"
    if value not in ("", "pi"):
        log.warning("Env PANEL_PLATFORM=%r is not pi|mac|auto; using pi", raw)
    elif value == "" and system == "Darwin":
        log.warning("Running on macOS with PANEL_PLATFORM unset: the Pi backend needs "
                    "aplay/pactl and will not play anything. Set PANEL_PLATFORM=mac.")
    return "pi"


class _PiBackend:
    """The live panel: ALSA aplay/mpg123, PulseAudio sink-input duck, espeak-ng."""

    name = "pi"
    has_panel_agent = True      # the on-box agent on 127.0.0.1:8765 (screen wake)
    default_health_bind = ""    # every interface, as the Pi has always done

    @staticmethod
    def _aplay_cmd(fpath: str) -> list:
        cmd = ["aplay", "-q"]
        if AUDIO_OUTPUT_DEVICE != "default":
            cmd += ["-D", AUDIO_OUTPUT_DEVICE]
        cmd.append(fpath)
        return cmd

    def start_file_player(self, fpath: str, ext: str):
        """Start playing a file without blocking: (Popen-like, player name)."""
        if ext == "mp3":
            if AUDIO_OUTPUT_DEVICE != "default":
                cmd = ["mpg123", "-q", "-a", AUDIO_OUTPUT_DEVICE, fpath]
            else:
                cmd = ["mpg123", "-q", fpath]
        else:
            cmd = self._aplay_cmd(fpath)
        return subprocess.Popen(cmd), cmd[0]

    def play_file_blocking(self, fpath: str, timeout: "float | None" = None) -> None:
        """Play a short WAV (the chimes) and wait for it."""
        cmd = self._aplay_cmd(fpath)
        if timeout is None:
            subprocess.run(cmd, check=False)
        else:
            subprocess.run(cmd, check=False, timeout=timeout)

    def start_buffer_player(self, fpath: str):
        return subprocess.Popen(self._aplay_cmd(fpath), stderr=subprocess.DEVNULL)

    def start_pcm_stream(self, rate: int, ch: int, width: int):
        """One persistent player fed raw PCM on stdin (gapless sentence chunks)."""
        fmt = {1: "U8", 2: "S16_LE", 3: "S24_3LE", 4: "S32_LE"}.get(width, "S16_LE")
        cmd = ["aplay", "-q", "-t", "raw", "-f", fmt, "-c", str(ch), "-r", str(rate)]
        if AUDIO_OUTPUT_DEVICE != "default":
            cmd += ["-D", AUDIO_OUTPUT_DEVICE]
        return subprocess.Popen(cmd, stdin=subprocess.PIPE)

    def local_tts_cmd(self, text: str) -> list:
        return ["espeak-ng", "-s", "140", "-p", "44", text]

    def wakeword_framework(self) -> str:
        return "onnx"

    def make_ducker(self, proc):
        return _SinkInputDucker(proc.pid)


def _make_platform_backend(name: str):
    if name != "mac":
        return _PiBackend()
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mac_panel", "mac_backend.py")
    if not os.path.isfile(path):
        raise RuntimeError(f"PANEL_PLATFORM=mac needs {path} (run from a full repo checkout)")
    spec = importlib.util.spec_from_file_location("zoe_mac_panel_backend", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.MacBackend(
        pyaudio_module=pyaudio,
        output_device=AUDIO_OUTPUT_DEVICE,
        duck_params=lambda: (BARGE_DUCK_DB, BARGE_DUCK_RAMP_MS),
        log=log,
    )


PANEL_PLATFORM = _resolve_panel_platform(os.environ.get("PANEL_PLATFORM"), platform.system())
_PLATFORM = _make_platform_backend(PANEL_PLATFORM)
# The health server also serves POST /activate (it starts a recording), POST /pull (the orb tap with the dot showing: a "what's up" turn, no recording) and POST /enroll/cancel. The Pi binds every
# interface (GET /health is read from the Jetson), so those POSTs answer only a loopback peer with a loopback Host and the
# Zoe page's Origin (_activate_request_allowed, 2026-10-18); the Mac backend also defaults to loopback, because a laptop
# leaves the house.
HEALTH_BIND = os.environ.get("HEALTH_BIND", _PLATFORM.default_health_bind)
if os.environ.get("ACTIVATE_GUARD", "on").strip().lower() == "off" and PANEL_PLATFORM != "mac":
    log.warning("ACTIVATE_GUARD=off: POST /activate and /enroll/cancel answer ANY caller that reaches port %s", os.environ.get("HEALTH_PORT", "7777"))
if PANEL_PLATFORM != "pi":
    log.info("Platform backend: %s", PANEL_PLATFORM)
# After a voice cycle or an announcement, ignore wake scores for this long.
# It guards the WAKE detector (not barge-in): the speakerphone hears Zoe's own
# TTS, and the 1.5s it used to be dates from the Whisper era, when echo of a
# reply re-woke the panel and was transcribed as "yes" in a loop. What protects
# that now: voice_command() ends with oww.reset() (wake model state cleared),
# a reply is followed by POST_PLAY_TAIL_S, and the main loop sleeps 0.5s before
# reopening the wake stream — so the wake word is scored no sooner than
# ~0.75s + this after Zoe's last sample. 0.4s keeps ~1.15s of margin.
# Conversation mode never reads it until the conversation has closed.
POST_PLAY_COOLDOWN_S = max(0.0, _float_env("POST_PLAY_COOLDOWN_S", 0.4))
# Extra settle time after playback before arming wake again (room reverb).
POST_PLAY_TAIL_S = float(os.environ.get("POST_PLAY_TAIL_S", "0.4"))
# ── Follow-up listening: after TTS, wait for speech without requiring wake word ──
FOLLOW_UP_LISTEN_S = float(os.environ.get("FOLLOW_UP_LISTEN_S", "5.0"))
_FOLLOW_UP_MAX_TURNS_RAW = int(os.environ.get("FOLLOW_UP_MAX_TURNS", "5"))
# FOLLOW_UP_MAX_TURNS counts turns AFTER the initial response.
FOLLOW_UP_MAX_TURNS = max(0, _FOLLOW_UP_MAX_TURNS_RAW)
FOLLOW_UP_VAD_THRESHOLD = float(os.environ.get("FOLLOW_UP_VAD_THRESHOLD", "0.35"))

# ── Conversation mode: "hey zoe, let's talk" ─────────────────────────────
# The server's turn_stream fast-path answers an opener phrase with
# {"conversation_mode": true} on the done frame; the daemon then holds an OPEN
# conversation: long no-wake-word listen windows, unlimited-ish turns, until an
# ender phrase ({"conversation_end": true}), sustained silence, or the caps.
CONV_WINDOW_S = float(os.environ.get("CONV_WINDOW_S", "12.0"))
CONV_MAX_TURNS = int(os.environ.get("CONV_MAX_TURNS", "40"))
CONV_MAX_S = float(os.environ.get("CONV_MAX_S", "300"))
CONV_SILENT_WINDOWS = int(os.environ.get("CONV_SILENT_WINDOWS", "2"))
# "first" = beep only when the conversation opens; "every" = each window; "off".
CONV_BEEP = os.environ.get("CONV_BEEP", "first").strip().lower()

# Flags from the LAST turn's done frame (conversation_mode / conversation_end).
# Set by the turn functions, read by voice_command right after the turn —
# avoids changing every bool return path in the turn functions.
_last_turn_flags: dict = {}
# Note: debounce_time on oww.predict() requires a matching `threshold` dict in some openwakeword versions
# and was crashing the daemon — post-play cooldown + oww.reset() handle repeats instead.
# Transcripts (usually Whisper hallucinations on silence or TTS bleed) — do not send to chat.
_junk_raw = os.environ.get(
    "VOICE_IGNORE_TRANSCRIPTS",
    "yes,yeah,yep,yup,no,ok,okay,thank you,thanks,hi,hello,hmm,um",
)
VOICE_IGNORE_TRANSCRIPTS = frozenset(x.strip().lower() for x in _junk_raw.split(",") if x.strip())

_headers = {"X-Device-Token": DEVICE_TOKEN, "Content-Type": "application/json"}
# Cloudflare Access service token (flag-dark). Only the virtual panel reaching zoe-data
# through the tunnel sets these (docs/knowledge/mac-virtual-panel.md): Access answers a
# credential-less API call with a 302 to its login page. Unset (the Pi, on the LAN) the
# dict above is untouched. Both halves or neither - a lone half is logged and ignored.
CF_ACCESS_CLIENT_ID = os.environ.get("CF_ACCESS_CLIENT_ID", "").strip()
CF_ACCESS_CLIENT_SECRET = os.environ.get("CF_ACCESS_CLIENT_SECRET", "").strip()


def _zoe_url_may_carry_access_secret(url: str) -> bool:
    """True only for an https URL whose host is a public name or address.

    The Access secret is a bearer credential for the tunnel. Copying the Pi's LAN
    ZOE_URL (http://192.168.x.x, https://zoe.local) into the env that holds it would
    send the secret to a LAN host - in the clear for http - so anything private,
    loopback, link-local, ``.local``/``.lan``/``.internal`` or a bare single-label
    name is refused. (A public name that resolves privately via split DNS cannot be
    seen from here.)"""
    import ipaddress
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host and not host.endswith((".local", ".localhost", ".lan", ".internal", ".home.arpa"))
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
                or ip.is_multicast or ip.is_reserved)


_CF_ACCESS_REFUSED = False
if CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET:
    if _zoe_url_may_carry_access_secret(ZOE_URL):
        _headers["CF-Access-Client-Id"] = CF_ACCESS_CLIENT_ID
        _headers["CF-Access-Client-Secret"] = CF_ACCESS_CLIENT_SECRET
    else:
        _CF_ACCESS_REFUSED = True
        log.error("CF_ACCESS_CLIENT_ID/SECRET are set but ZOE_URL=%s is not a public https URL; "
                  "the Access secret would be sent to a LAN host (in the clear for http). "
                  "No Access headers are attached and main() will refuse to start.", ZOE_URL)
elif CF_ACCESS_CLIENT_ID or CF_ACCESS_CLIENT_SECRET:
    log.warning("CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET must both be set; "
                "sending no Cloudflare Access headers")
_shutdown = threading.Event()
# Retry transient backend errors so voice turns are less flaky on brief network
# hiccups without masking persistent auth/configuration problems.
VOICE_API_MAX_RETRIES = max(0, int(os.environ.get("VOICE_API_MAX_RETRIES", "2")))
VOICE_API_RETRY_BACKOFF_S = max(0.0, float(os.environ.get("VOICE_API_RETRY_BACKOFF_S", "0.35")))
# Blocking-turn restart ride-through: how long to wait before the ONE retry after a
# restart-shaped failure (502 / connect refused). A zoe-data restart takes seconds, so the
# generic 0.35 s backoff above never outlasts one.
VOICE_TURN_RESTART_RETRY_S = max(0.0, float(os.environ.get("VOICE_TURN_RESTART_RETRY_S", "4.0")))
# Monotonic time: ignore wake-word triggers until this (acoustic echo / TTS tail).
_ignore_wake_until: float = 0.0
_last_wake_at: float = 0.0
# Set in main() after resolving ALSA / PyAudio device — must match wake + record streams.
_INPUT_DEVICE_INDEX: int | None = None

# ── Barge-in state ──────────────────────────────────────────────────────────
# Flag set by the barge-in thread to signal active TTS playback should stop.
_barge_in_requested = threading.Event()
# Current TTS subprocess (aplay/mpg123) so we can kill it on barge-in.
_tts_process: subprocess.Popen | None = None
_tts_process_lock = threading.Lock()
# time.monotonic() when the CURRENT _tts_process started (its first audio was
# handed to the player). Written with _tts_process under _tts_process_lock; the
# barge detectors anchor their grace period and stale-audio cut-off to it.
_tts_started_at: float | None = None
# The streaming turn's open HTTP response (BARGE_DUCK_ENABLED): a COMMIT closes
# it at the commit instant, because the stream loop can sit in iter_lines for
# seconds while the brain generates the next sentence.
_turn_response = None
_turn_response_lock = threading.Lock()
_barge_stream_closed = threading.Event()
# Last COMMIT's played-prefix estimate (phase 3 puts it on the wire).
_last_barge_commit: dict = {}


def _set_turn_response(r) -> None:
    global _turn_response
    with _turn_response_lock:
        _turn_response = r


def _close_turn_response() -> bool:
    """COMMIT: close the turn's response NOW so the server-side cancel (and A1's
    abort) lands at the commit instant, not at the next NDJSON line. Best
    effort: the stream loop treats the resulting read error as the barge."""
    global _turn_response
    with _turn_response_lock:
        r, _turn_response = _turn_response, None
    if r is None:
        return False
    _barge_stream_closed.set()
    try:
        r.close()
        return True
    except Exception as exc:
        log.debug("turn response close failed: %s", exc)
        return False


def _register_tts_process(proc: "subprocess.Popen") -> None:
    """Publish a newly started player as the active TTS process + its start time."""
    global _tts_process, _tts_started_at
    with _tts_process_lock:
        _tts_process = proc
        _tts_started_at = time.monotonic()


def _active_playback() -> "tuple[subprocess.Popen, float] | None":
    """(proc, started_at) while a player is running, else None."""
    with _tts_process_lock:
        proc, started = _tts_process, _tts_started_at
    if proc is None or started is None or proc.poll() is not None:
        return None
    return proc, started

def _playback_busy_nowait() -> "bool | None":
    """Whether a player is running, WITHOUT waiting: called from the recording thread at the close, which must never
    stall behind the speech lock. None (unknown) when the lock is held right now."""
    if not _tts_process_lock.acquire(blocking=False):
        return None
    try:
        proc, started = _tts_process, _tts_started_at
    finally:
        _tts_process_lock.release()
    return not (proc is None or started is None or proc.poll() is not None)


# ── Resemblyzer singleton (cached to avoid ~60s reload per call on Pi) ───────
_voice_encoder = None
_voice_encoder_lock = threading.Lock()


def _get_voice_encoder():
    global _voice_encoder
    if _voice_encoder is not None:
        return _voice_encoder
    with _voice_encoder_lock:
        if _voice_encoder is not None:
            return _voice_encoder
        try:
            from resemblyzer import VoiceEncoder  # type: ignore
            log.info("Loading resemblyzer VoiceEncoder (one-time, ~5s)...")
            _voice_encoder = VoiceEncoder()
            log.info("Resemblyzer VoiceEncoder ready.")
        except ImportError:
            log.debug("resemblyzer not installed; speaker ID disabled")
        except Exception as exc:
            log.warning("VoiceEncoder load failed: %s", exc)
    return _voice_encoder


# ── Speaker model: WeSpeaker ResNet34 INT8 (FLAG-DARK) ───────────────────────────────────────────────────────────
# ZOE_SPEAKER_MODEL = resemblyzer (DEFAULT: nothing below runs and the module is not even imported) | dual | resnet34.
#   dual      embed each turn with BOTH; Resemblyzer ACTS, ResNet34 is scored beside it and both decisions are logged on the
#             one shadow row (docs/knowledge/speaker-resnet34-switch.md). Enrolment builds BOTH profiles from the same clips.
#   resnet34  ResNet34 acts (Resemblyzer is not loaded at all). Flip only after a member re-enrolled and the shadow week agreed.
# Profiles of different models NEVER compare (the model_id on every profile; `zoe_speaker_resnet34.match_profiles`).
# The embedder pins its file, runs a start-up self-test and REFUSES on drift: then ResNet34 scores nothing and says why on /health.
_SPEAKER_MODEL_RAW = os.environ.get("ZOE_SPEAKER_MODEL", "").strip().lower()
SPEAKER_MODEL = _SPEAKER_MODEL_RAW if _SPEAKER_MODEL_RAW in ("dual", "resnet34") else "resemblyzer"
LEGACY_SPEAKER_MODEL_ID = "resemblyzer"
_rn34 = None
if SPEAKER_MODEL != "resemblyzer":
    try:
        import zoe_speaker_resnet34 as _rn34
    except ImportError:
        log.error("ZOE_SPEAKER_MODEL=%s but zoe_speaker_resnet34.py is not deployed next to the daemon - ResNet34 is OFF "
                  "(deploy-pi-voice.sh ships it)", SPEAKER_MODEL)
_rn34_embedder = None
_rn34_error = ""
_rn34_lock = threading.Lock()
# A refusal is RETRIED, never cached forever (2026-11-07 19:03: the boot-time self-test ran while the wake model, VAD and profile
# sync were still loading, one call took 357 ms against a 330 ms limit, and the "refused once: do not retry" cache left the
# panel with no speaker ID for ~8 h - the owner was a guest all night). Bounded backoff: the schedule's last step repeats.
_rn34_refusals = 0                   # consecutive refused loads (0 once one passes)
_rn34_retry_at = 0.0                 # time.monotonic() before which a refused load is not retried
_rn34_down_since = 0.0               # time.time() of the FIRST refusal of the current outage (0 = not down)


def _rn34_retry_schedule() -> list:
    """Seconds to wait before retry 1, 2, 3, ... (the last step repeats). ``SPEAKER_RESNET34_RETRY_S`` = comma list."""
    raw = os.environ.get("SPEAKER_RESNET34_RETRY_S", "60,300,900,3600")
    out = []
    for part in raw.split(","):
        try:
            v = float(part.strip())
        except ValueError:
            continue
        if math.isfinite(v) and v > 0:
            out.append(v)
    return out or [60.0, 300.0, 900.0, 3600.0]


def _rn34_settle_s() -> float:
    """Seconds the start-up self-test waits for the boot loads (wake model, VAD, profile sync) to settle before it times anything."""
    try:
        v = float(os.environ.get("SPEAKER_RESNET34_SELFTEST_DELAY_S", "20"))
    except ValueError:
        return 20.0
    return v if math.isfinite(v) and v >= 0 else 20.0


class _Claim(tuple):
    """A speaker claim ``(user_id, score)`` - it unpacks and truth-tests exactly like the 2-tuple every caller already handles -
    that also remembers WHICH model scored it and how long the clip was, so ``_speaker_field`` can tell the server (its threshold
    is per model and per length group)."""

    def __new__(cls, user_id, score, model_id=None, speech_s=None):
        obj = super().__new__(cls, (user_id, score))
        obj.model_id, obj.speech_s = model_id, speech_s
        return obj


def _acting_model_id() -> str:
    return _rn34.MODEL_ID if (SPEAKER_MODEL == "resnet34" and _rn34 is not None) else LEGACY_SPEAKER_MODEL_ID


def _get_rn34(*, retry_due: bool = False):
    """The pinned, self-tested ResNet34 embedder; None (reason in ``_rn34_error``) when it cannot be trusted.

    A refusal is not retried on the turn path (a turn must not pay a model load): ``retry_due=True`` is the background retry
    (``_rn34_retry_loop``) asking to try again once the backoff in ``_rn34_retry_at`` has passed."""
    global _rn34_embedder, _rn34_error, _rn34_refusals, _rn34_retry_at, _rn34_down_since
    if _rn34 is None:
        return None
    if _rn34_embedder is not None:
        return _rn34_embedder
    with _rn34_lock:
        if _rn34_embedder is not None:
            return _rn34_embedder
        if _rn34_error and not (retry_due and time.monotonic() >= _rn34_retry_at):
            return None                      # refused: the background retry owns the next attempt, never a turn
        try:
            log.info("Loading ResNet34 speaker embedder (INT8 QDQ, %s)%s...", _rn34.MODEL_ID,
                     " - retry %d after a refusal" % _rn34_refusals if _rn34_refusals else "")
            _rn34_embedder = _rn34.Resnet34Embedder.load()
            if _rn34_refusals:
                log.warning("ResNet34 speaker embedder ready after %d refused attempt(s) (down %.0f min): speaker ID is back.",
                            _rn34_refusals, (time.time() - _rn34_down_since) / 60.0 if _rn34_down_since else 0.0)
            else:
                log.info("ResNet34 speaker embedder ready (self-test passed).")
            _rn34_error, _rn34_refusals, _rn34_down_since = "", 0, 0.0
        except Exception as exc:  # noqa: BLE001 - never takes the daemon down
            if isinstance(exc, _rn34.Unavailable):
                _rn34_error = str(exc)[:300]
            else:
                _rn34_error = type(exc).__name__ + ": " + str(exc)[:200]
            sched = _rn34_retry_schedule()
            wait_s = sched[min(_rn34_refusals, len(sched) - 1)]
            _rn34_refusals += 1
            _rn34_retry_at = time.monotonic() + wait_s
            if not _rn34_down_since:
                _rn34_down_since = time.time()
            log.error("ResNet34 speaker embedder REFUSED (attempt %d) - every turn goes up with NO speaker claim until it loads; "
                      "retrying in %.0f s: %s", _rn34_refusals, wait_s, _rn34_error)
    return _rn34_embedder


def _rn34_retry_loop(sleep=time.sleep, max_attempts: "int | None" = None) -> None:
    """Retry a refused load on the backoff schedule until one passes. Runs in the start-up warm-up thread (never on a turn)."""
    tries = 0
    while _rn34_embedder is None and _rn34_error and (max_attempts is None or tries < max_attempts):
        sleep(max(1.0, _rn34_retry_at - time.monotonic()))
        _get_rn34(retry_due=True)
        tries += 1


def _rn34_status() -> str:
    if SPEAKER_MODEL == "resemblyzer":
        return "off"
    if _rn34_embedder is not None:
        return "ready"
    return ("refused: " + _rn34_error) if _rn34_error else ("not loaded" if _rn34 is not None else "module missing")


def _speaker_model_state() -> dict:
    """The ACTING speaker model's state, sent with EVERY turn (``speaker_model_state``) so the server can tell "nobody matched"
    from "the panel could not score at all" and raise an owner alarm on a long outage (``panel_speaker_health``).

        {"model": "<id>", "state": "ready" | "loading" | "refused" | "missing" | "off", ...}
        refused adds "down_s" (seconds since the first refusal of this outage), "attempts", "retry_in_s" and a short "reason".
    No household data: a model id, a state and the refusal's own text."""
    if not SPEAKER_ID_ENABLED:
        return dict(model=_acting_model_id(), state="off")
    if SPEAKER_MODEL != "resnet34":
        if _voice_encoder is not None:
            return dict(model=LEGACY_SPEAKER_MODEL_ID, state="ready")
        return dict(model=LEGACY_SPEAKER_MODEL_ID, state="loading")
    if _rn34 is None:
        return dict(model="wespeaker_resnet34", state="missing", reason="zoe_speaker_resnet34.py is not deployed")
    if _rn34_embedder is not None:
        return dict(model=_rn34.MODEL_ID, state="ready")
    if not _rn34_error:
        return dict(model=_rn34.MODEL_ID, state="loading")
    return dict(model=_rn34.MODEL_ID, state="refused", reason=_rn34_error[:160], attempts=_rn34_refusals,
                down_s=int(max(0.0, time.time() - _rn34_down_since)) if _rn34_down_since else 0,
                retry_in_s=int(max(0.0, _rn34_retry_at - time.monotonic())))


def _rn34_warmup() -> None:
    """Load + self-test the embedder in the background at start-up so the first turn does not pay for it. It first waits
    ``SPEAKER_RESNET34_SELFTEST_DELAY_S`` for the boot loads to settle: the self-test TIMES a call, and timed while the wake
    model, VAD and profile sync are loading it measures a starved CPU, not the model (2026-11-07)."""
    settle = _rn34_settle_s()
    if settle > 0:
        time.sleep(settle)
    emb = _get_rn34()
    if emb is None and _rn34_error:
        _rn34_retry_loop()                   # bounded backoff (1, 5, 15 min, then hourly) until the model passes its self-test
        emb = _rn34_embedder
    if emb is None:
        return
    try:
        emb.embed(_rn34.synthetic_clip(1.0))
    except Exception as exc:  # noqa: BLE001
        log.debug("ResNet34 warm-up embed failed: %s", exc)


# ── Recording-active flag (B14) ──────────────────────────────────────────────
# Set to True during the entire wake→record→STT cycle so ambient thread pauses.
_recording_active = threading.Event()
# Held for the whole restart-recovery path (local "one moment", backoff, retry) so the announcement poller
# cannot speak over it even though _recording_active is cleared there.
_restart_recovery_active = threading.Event()

# ── Shared audio fan-out queues (A6) ─────────────────────────────────────────
# Single PyAudio input stream; chunks distributed to consumers via queues.
_WAKE_QUEUE: "queue.Queue[bytes]" = None   # type: ignore  # set in main()
_BARGE_QUEUE: "queue.Queue[tuple[float, bytes]]" = None  # type: ignore  # set in main(); (captured_at, chunk)
_AMBIENT_QUEUE: "queue.Queue[bytes]" = None  # type: ignore  # set in main()
# Pre-roll ring buffer so the wake->record stream-open gap does not clip the
# START of the command (the "what's the" that went missing).
# ~1.6s @1280/16k. The window must reach back from the wake-fire instant (end of
# the wake word + the 2-confirm delay + openWakeWord's own lag) to BEFORE "Hey", or
# the capture opens mid-phrase: at 12 chunks (960ms) it landed inside the wake word
# and real captures began on "Zoe", losing the command onset behind it.
_PREROLL: deque = deque(maxlen=int(os.environ.get("PREROLL_CHUNKS", "20")))
# The energy gate's own history: the last 1.6 s the wake model scored, whatever PREROLL_CHUNKS says.
_WAKE_GATE_RING: deque = deque(maxlen=_WAKE_GATE_CHUNKS)
import queue as _queue_module


def _wake_window_levels(chunks) -> "tuple[int, float, float]":
    """(peak, rms, loudest-chunk rms) of raw int16 mic chunks, each chunk's own mean removed (the
    speakerphone carries a small DC offset). No audio at all is (0, 0.0, 0.0)."""
    peak, total, count, loud = 0, 0.0, 0, 0.0
    for chunk in list(chunks)[-_WAKE_GATE_CHUNKS:]:
        pcm = np.frombuffer(chunk, dtype=np.int16).astype(np.float64)
        if not pcm.size:
            continue
        pcm -= pcm.mean()
        energy = float(np.dot(pcm, pcm))
        peak = max(peak, int(np.abs(pcm).max()))
        loud = max(loud, math.sqrt(energy / pcm.size))
        total += energy
        count += pcm.size
    return peak, (math.sqrt(total / count) if count else 0.0), loud


# Was the audio behind the LAST wake-word fire under the energy floor? Written by _wake_fire_allowed
# (main loop), read by voice_command for the silent drop. An orb tap never sets it.
_wake_window_quiet = False


def _log_wake_fire(level: int, msg: str) -> None:
    """Hand a WAKE_FIRE line to the blocked-wake writer thread; the mic loop does no log I/O. A full queue
    DROPS the line and counts it (_wake_fire_log_dropped); this never blocks."""
    global _wake_fire_log_dropped
    try:
        _BLOCKED_WAKE_QUEUE.put_nowait(("log", level, msg))
    except _queue_module.Full:
        _wake_fire_log_dropped += 1


_wake_fire_log_dropped = 0


def _wake_fire_allowed(chunks, score: float, score_max: float) -> bool:
    """Log WAKE_FIRE for a confirmed wake and say whether it may go ahead (False = the energy gate
    blocked it). A failure to measure never blocks a wake."""
    global _wake_window_quiet
    try:
        peak, rms, loud = _wake_window_levels(chunks)
    except Exception as exc:
        _wake_window_quiet = False
        _log_wake_fire(logging.WARNING, "WAKE_FIRE score=%.4f score_max=%.4f levels unreadable (%s) gate=pass"
                       % (score, score_max, exc))
        return True
    quiet = loud < WAKE_ENERGY_FLOOR
    blocked = quiet and WAKE_ENERGY_GATE
    _wake_window_quiet = quiet
    _log_wake_fire(logging.INFO, "WAKE_FIRE score=%.4f score_max=%.4f peak=%d rms=%.1f loud_rms=%.1f floor=%.0f quiet=%d gate=%s"
                   % (score, score_max, peak, rms, loud, WAKE_ENERGY_FLOOR, int(quiet),
                      "block" if blocked else ("pass" if WAKE_ENERGY_GATE else "off")))
    return not blocked


def _write_blocked_wake(pcm: bytes) -> "str | None":
    """Write one blocked wake's window (int16 mono) to WAKE_GATE_KEEP_DIR and prune to the newest WAKE_GATE_KEEP,
    mode 600. Runs on the evidence thread only, never on the audio loop. Never raises."""
    try:
        os.makedirs(WAKE_GATE_KEEP_DIR, mode=0o700, exist_ok=True)
        name = "blocked_%s_%09d.wav" % (time.strftime("%Y%m%d-%H%M%S"), time.time_ns() % 1_000_000_000)
        path = os.path.join(WAKE_GATE_KEEP_DIR, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as fh, wave.open(fh, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm)
        kept = sorted(n for n in os.listdir(WAKE_GATE_KEEP_DIR) if n.startswith("blocked_") and n.endswith(".wav"))
        for old in kept[:-WAKE_GATE_KEEP]:
            os.unlink(os.path.join(WAKE_GATE_KEEP_DIR, old))
        return path
    except Exception as exc:
        log.warning("blocked wake not kept (%s)", exc)
        return None


# Blocked-wake evidence goes through a small bounded queue to one daemon thread: the audio loop only copies the
# window into memory and put_nowait()s it. A full queue DROPS the evidence; the loop never waits on the disk.
# The same queue carries WAKE_FIRE log lines (tuples ("log", level, msg)) so the mic loop never does log I/O.
_BLOCKED_WAKE_QUEUE: "_queue_module.Queue" = _queue_module.Queue(maxsize=8)
_blocked_wake_writer: "threading.Thread | None" = None
_blocked_wake_dropped = 0
_blocked_wake_writer_lock = threading.Lock()


def _blocked_wake_writer_loop() -> None:
    while True:
        item = _BLOCKED_WAKE_QUEUE.get()
        if item is None:   # stop sentinel: only tests put it (production queues bytes and ("log", ...) tuples)
            _BLOCKED_WAKE_QUEUE.task_done()
            return
        try:
            if _blocked_wake_dropped:
                log.debug("blocked wake evidence dropped so far: %d (writer queue was full)", _blocked_wake_dropped)
            if isinstance(item, tuple):
                log.log(item[1], "%s", item[2])
            else:
                _write_blocked_wake(item)
        finally:
            _BLOCKED_WAKE_QUEUE.task_done()


def _ensure_blocked_wake_writer() -> None:
    global _blocked_wake_writer
    with _blocked_wake_writer_lock:
        if _blocked_wake_writer is None or not _blocked_wake_writer.is_alive():
            _blocked_wake_writer = threading.Thread(target=_blocked_wake_writer_loop, name="blocked-wake-writer",
                                                    daemon=True)
            _blocked_wake_writer.start()


def _keep_blocked_wake(chunks) -> bool:
    """Audio-loop side: queue the blocked wake's 1.6 s for the evidence thread -> True if queued. No file I/O here;
    a full queue (or WAKE_GATE_KEEP=0) drops it at once."""
    if WAKE_GATE_KEEP <= 0:
        return False
    pcm = b"".join(list(chunks)[-_WAKE_GATE_CHUNKS:])
    try:
        _BLOCKED_WAKE_QUEUE.put_nowait(pcm)
    except _queue_module.Full:
        global _blocked_wake_dropped
        _blocked_wake_dropped += 1   # counted here, logged by the writer thread; no log I/O on the audio loop
        return False
    return True   # the writer thread is started once at daemon start (main), never here on the mic loop


# ── Silero VAD loader (lazy) ─────────────────────────────────────────────────
_silero_model = None
_silero_utils = None
_silero_lock = threading.Lock()


def _get_silero_vad():
    """Load Silero VAD model lazily — ~1MB, loads in <200ms on Pi."""
    global _silero_model, _silero_utils
    with _silero_lock:
        if _silero_model is not None:
            return _silero_model, _silero_utils
        try:
            import torch  # type: ignore
            model, utils = torch.hub.load(
                repo_or_dir="snakers4/silero-vad",
                model="silero_vad",
                force_reload=False,
                trust_repo=True,
            )
            _silero_model, _silero_utils = model, utils
            log.info("Silero VAD loaded.")
            return model, utils
        except Exception as exc:
            log.warning("Silero VAD not available (%s) — barge-in/ambient disabled", exc)
            return None, None


_SILERO_WINDOW = 512  # Silero VAD requires exactly 512 samples at 16kHz
_vad_copy_warned = False


class _VadStream:
    """Silero VAD for ONE contiguous audio stream (2026-10-19, deep dive 2 V-3/V-5).

    Silero is stateful: each call carries an RNN state AND the last 64 samples of the
    previous window into the next (silero-vad 6.x JIT ``forward``: ``x = cat([_context, x])``),
    so a model must be fed one contiguous stream per state. Until 2026-10-19 every consumer
    shared ONE global model, ``_vad_prob`` fed each 1,280-sample chunk as two 512-sample
    windows and DROPPED the remaining 256 samples (so the context jumped over a 16 ms gap
    every chunk), and nothing called ``reset_states()`` - each recording started on whatever
    the barge monitor or the previous turn left behind.

    Now each stream owns its own copy of the model, carries the remainder into the next
    chunk (1,280 = 2 windows + 256 carried, so every other chunk completes 3 windows), and
    ``reset()`` clears both at the points where the audio stops being contiguous: a new
    recording (after a wake fires), a new listen window (after a turn ends), a new playback
    (the barge listeners drop the backlog), an ambient pause."""

    def __init__(self, model):
        self._model = model
        self._pending = np.zeros(0, dtype=np.float32)
        self.last_prob = 0.0

    def reset(self) -> None:
        reset_states = getattr(self._model, "reset_states", None)
        if callable(reset_states):
            reset_states()
        self._pending = np.zeros(0, dtype=np.float32)
        self.last_prob = 0.0

    def feed(self, chunk_int16: np.ndarray, sample_rate: int = 16000) -> float:
        """Max speech probability over the windows this chunk completes; the leftover
        samples wait for the next chunk. A chunk that completes no window (shorter than
        512 with nothing carried) answers the last window's probability."""
        import torch  # type: ignore
        samples = chunk_int16.astype(np.float32) / 32768.0
        buf = np.concatenate([self._pending, samples]) if self._pending.size else samples
        n_full = (len(buf) // _SILERO_WINDOW) * _SILERO_WINDOW
        max_prob = None
        with torch.no_grad():
            for start in range(0, n_full, _SILERO_WINDOW):
                window = torch.from_numpy(np.ascontiguousarray(buf[start:start + _SILERO_WINDOW]))
                prob = float(self._model(window, sample_rate).item())
                self.last_prob = prob
                max_prob = prob if max_prob is None else max(max_prob, prob)
        self._pending = buf[n_full:].copy()
        return self.last_prob if max_prob is None else max_prob


def _new_vad_stream() -> "_VadStream | None":
    """A fresh, reset VAD stream with its OWN copy of the Silero model, or None when Silero
    is unavailable. The copy is what keeps two consumers (the endpointer and a barge listener,
    say) from writing into each other's state; ~8 ms per copy measured on the Jetson. If the
    model cannot be copied the stream shares the loaded model (the old sharing, but still
    contiguous and reset) and says so once."""
    global _vad_copy_warned
    model, _ = _get_silero_vad()
    if model is None:
        return None
    try:
        with _silero_lock:
            own = copy.deepcopy(model)
    except Exception as exc:  # noqa: BLE001
        own = model
        if not _vad_copy_warned:
            _vad_copy_warned = True
            log.warning("Silero VAD could not be copied per stream (%s) - streams share one model", exc)
    stream = _VadStream(own)
    stream.reset()
    return stream


def _vad_prob(vad, chunk_int16: np.ndarray, sample_rate: int = 16000) -> float:
    """Feed one chunk of a contiguous stream to its ``_VadStream``; return the max speech
    probability over the 512-sample windows it completes."""
    try:
        return vad.feed(chunk_int16, sample_rate)
    except Exception:
        try:
            vad.reset()  # the failed chunk broke the stream's continuity
        except Exception:  # noqa: BLE001
            pass
        # -1.0 sentinel, NOT 0.0: with the deep-quiet fast tail, 0.0 reads as the
        # strongest possible silence — a crashing Silero would fast-exit every
        # turn early on its own failures (Codex P2). Callers treat the sentinel
        # as quiet-but-AMBIGUOUS: it still counts toward the long 800ms tail
        # (so a permanently broken VAD degrades to the old timeout, never hangs)
        # but never toward the deep counter.
        return -1.0


class _PostWakeGate:
    """When does listening START after a wake word? (``_Endpointer`` ``listen_gate``.)

    Called once per pre-speech quiet chunk of the wake recording; returns True from the
    first chunk that is past (1) the wake chime (``_wake_chime_done``, waited on for at
    most _POST_WAKE_CHIME_WAIT_MAX_S of audio) and (2) the speakerphone's echo-suppressed
    run after it - chunks quieter than _POST_WAKE_MUTED_AMP, skipped for at most
    _POST_WAKE_ECHO_MAX_MS. Latches open. ``opened_ms`` (audio before listening
    started) is logged with a no_speech close."""

    def __init__(self, chime_done: "threading.Event | None" = None):
        self._chime_done = chime_done if chime_done is not None else _wake_chime_done
        per_s = SAMPLE_RATE / float(CHUNK_SIZE)
        self._chime_wait_max = int(math.ceil(_POST_WAKE_CHIME_WAIT_MAX_S * per_s))
        self._echo_max = -(-_POST_WAKE_ECHO_MAX_MS * SAMPLE_RATE // (1000 * CHUNK_SIZE))
        self._seen = 0
        self._muted = 0
        self.opened_ms: "int | None" = None

    def __call__(self, data: bytes) -> bool:
        if self.opened_ms is not None:
            return True
        self._seen += 1
        if not self._chime_done.is_set() and self._seen <= self._chime_wait_max:
            return False
        if self._muted < self._echo_max:
            amp = float(np.abs(np.frombuffer(data, dtype=np.int16)).mean()) if data else 0.0
            if amp < _POST_WAKE_MUTED_AMP:
                self._muted += 1
                return False
        self.opened_ms = int(round((self._seen - 1) * CHUNK_SIZE * 1000.0 / SAMPLE_RATE))
        return True


def _is_wake_only_transcript(text: str) -> bool:
    """The transcript is the wake word and nothing else ("Hey Zoe!", "Zoe.")."""
    return bool(text) and bool(_WAKE_ONLY_RE.match(text))


def _wake_only_listen(transcript: str, *, wake_turn: bool, played_any: bool, speculative: bool) -> bool:
    """True (and ``_last_turn_flags["wake_only"]`` set) when this wake turn's reply must be
    dropped because the user said only the wake word (WAKE_ONLY_LISTEN). Never once
    audio played, never on a speculative stream (its own verdict protocol owns it)."""
    if not (WAKE_ONLY_LISTEN and wake_turn and not played_any and not speculative):
        return False
    if not _is_wake_only_transcript(transcript):
        return False
    _last_turn_flags["wake_only"] = True
    log.info("Wake word only (%s) - no greeting over a possible command; listening instead",
             utterance_tag(transcript))
    return True


def _listen_after_wake_only(pa: "pyaudio.PyAudio", turn_fn) -> "tuple[bool, bytes | None]":
    """The wake turn was only the wake word: play the short listening cue, listen once
    (no wake word needed) and run what is heard as an ordinary WAKE turn (window "", the
    user just addressed Zoe). Nothing heard -> back to wake mode, silently."""
    follow = _follow_up_source(pa, None, window_s=max(FOLLOW_UP_LISTEN_S, 3.0))
    if follow is None:
        log.info("Wake word only, then no command - returning to wake mode.")
        return False, None
    return _turn_with_monitor(pa, follow, turn_fn)


def _tail_ab_arm(now: "float | None" = None, rng=None) -> str:
    """The patient-tail A/B arm for ONE recording (VAD_TAIL_AB): "" when the A/B is off, else "A" (control:
    clean + hesitation tails off) or "B" (the configured ZOE_VAD_CLEAN_TAIL_MS / ZOE_VAD_HESITATION_TAIL_MS).
    ``day`` alternates on the local date's ordinal (one arm per day, so a person's whole day is one experience);
    ``turn`` flips a coin per recording (balanced arms faster, but a mixed feel inside one conversation)."""
    if VAD_TAIL_AB == "day":
        day = datetime.date.fromtimestamp(time.time() if now is None else now).toordinal()
        return "B" if day % 2 == 0 else "A"
    if VAD_TAIL_AB == "turn":
        return "B" if (rng or random).random() < 0.5 else "A"
    return ""


class _Endpointer:
    """Decides when a command recording is finished.

    Amplitude mode (legacy): stop after SILENCE_TIMEOUT_S of mean-amplitude
    quiet. VAD mode (VAD_ENDPOINT_ENABLED): stop after VAD_ENDPOINT_SILENCE_S
    of Silero speech-absence once speech has been heard — a much shorter tail
    (0.8s vs 1.5s) that also doesn't stay open on background hum; until speech
    is heard the amplitude-mode timeout still applies so slow starters aren't
    cut off. Falls back to amplitude mode when Silero is unavailable.
    """

    def __init__(self, spoke: bool = False, vad: "_VadStream | None" = None, *,
                 no_speech_s: "float | None" = None, listen_gate=None):
        self.mode = "amplitude"
        self._model = None
        if VAD_ENDPOINT_ENABLED:
            # ``vad``: the caller's stream when this recording CONTINUES audio it was already
            # scoring (the follow-up trigger, the barge-in seed) - same state, no reset. Otherwise
            # a fresh stream: a new recording is a new contiguous stream (reset at wake).
            stream = vad if vad is not None else _new_vad_stream()
            if stream is not None:
                self._model = stream
                self.mode = "vad"
        self._quiet = 0
        self._deep_quiet = 0
        # spoke=True when the caller already confirmed speech (the follow-up
        # recorder's VAD trigger) so the fast tail applies from the first pause.
        self._spoke = spoke
        self._amp_max_silent = int(SILENCE_TIMEOUT_S * SAMPLE_RATE / CHUNK_SIZE)
        # Post-wake no-speech window (POST_WAKE_NO_SPEECH_S): None = the legacy rule
        # (SILENCE_TIMEOUT_S of quiet from the first chunk). Otherwise the pre-speech quiet
        # only counts once ``listen_gate(chunk)`` has said listening started (the chime and
        # the echo-suppressed run after it are over); ceil, never earlier than configured.
        self._pre_max_silent = (
            max(1, int(math.ceil(no_speech_s * SAMPLE_RATE / CHUNK_SIZE - 1e-9)))
            if no_speech_s is not None and no_speech_s > 0 else None
        )
        self._listen_gate = listen_gate
        self._pre_quiet = 0
        self._vad_max_silent = max(1, int(VAD_ENDPOINT_SILENCE_S * SAMPLE_RATE / CHUNK_SIZE))
        # Deep-quiet fast tail (see ZOE_VAD_TAIL_MS above): None = disabled,
        # i.e. exactly the pre-flag behaviour.
        # ceil, not floor: 639ms must mean 8 chunks (640ms), not 7 (560ms) —
        # flooring silently exits up to a full chunk EARLIER than configured,
        # which is the aggressive direction and invalidates ear-tuned values.
        self._deep_max_silent = (
            max(1, -(-ZOE_VAD_TAIL_MS * SAMPLE_RATE // (1000 * CHUNK_SIZE)))
            if self.mode == "vad" and ZOE_VAD_TAIL_MS > 0 else None
        )
        # B1.1 first-verdict tail (see ZOE_SPECULATIVE_TURN above): None = the
        # speculative hook never fires. Same ceil rule as the fast tail.
        self._spec_max_silent = (
            max(1, -(-ZOE_SPECULATIVE_TAIL_MS * SAMPLE_RATE // (1000 * CHUNK_SIZE)))
            if self.mode == "vad" and ZOE_SPECULATIVE_TURN and ZOE_SPECULATIVE_TAIL_MS > 0 else None
        )
        if (self._spec_max_silent is not None and self._deep_max_silent is not None
                and self._deep_max_silent <= self._spec_max_silent):
            # The fast tail closes the recording at or before the first verdict
            # could fire, so there is no dead time to reclaim: firing at the
            # close would only add a verdict round-trip. Inert — but LOUDLY,
            # once per process, so an inert flag is never mistaken for a live one.
            self._spec_max_silent = None
            if "inert_tail" not in _speculation_warned:
                _speculation_warned.add("inert_tail")
                log.warning(
                    "ZOE_SPECULATIVE_TURN is inert: ZOE_VAD_TAIL_MS=%d <= ZOE_SPECULATIVE_TAIL_MS=%d "
                    "closes the recording before the first verdict — raise the fast tail or lower the "
                    "speculative tail", ZOE_VAD_TAIL_MS, ZOE_SPECULATIVE_TAIL_MS)
        self.speculation_fired = False
        self.resumed_after_speculation = False
        self._min_frames = int(0.5 * SAMPLE_RATE / CHUNK_SIZE)
        # Adaptive tail (ZOE_VAD_CLEAN_TAIL_MS / ZOE_VAD_HESITATION_TAIL_MS):
        # None = off. ceil like the fast tail — never earlier than configured.
        def _ms_to_chunks(ms: int) -> int:
            return max(1, -(-ms * SAMPLE_RATE // (1000 * CHUNK_SIZE)))
        # Patient-tail A/B (VAD_TAIL_AB): arm A runs this recording with both adaptive tails off (the control),
        # arm B with the configured values; "" (A/B off) = the configured values, exactly as before.
        self.ab_arm = _tail_ab_arm()
        _adaptive = self.ab_arm != "A"
        self._clean_max_silent = (
            _ms_to_chunks(max(ZOE_VAD_CLEAN_TAIL_MS, _CLEAN_TAIL_FLOOR_MS))
            if self.mode == "vad" and ZOE_VAD_CLEAN_TAIL_MS > 0 and _adaptive else None
        )
        self._clean_min_speech = (
            -(-ZOE_VAD_CLEAN_MIN_SPEECH_MS * SAMPLE_RATE // (1000 * CHUNK_SIZE))
        )
        self._hes_max_silent = (
            _ms_to_chunks(min(ZOE_VAD_HESITATION_TAIL_MS, _HESITATION_TAIL_CAP_MS))
            if self.mode == "vad" and ZOE_VAD_HESITATION_TAIL_MS > 0 and _adaptive else None
        )
        self._speech_chunks = 0   # speech chunks heard so far this recording
        self._fall = 0            # ambiguous decay chunks leading the current quiet run
        self._hesitating = False  # the current quiet run went deep, then ambiguous again
        self.tail_rule = ""       # which rule closed the recording (logged)
        self.close_ms = 0         # the limit of that rule, in ms (logged: the REAL close rule)
        # Last _STILL_WINDOW chunks, 1 = speech / 0 = quiet: lets the recorders tell a
        # speaker still mid-flow from room noise when a recording reaches its soft cap.
        self._recent: list = []

    _STILL_WINDOW = 25  # chunks (~2 s at the default 80 ms)

    def _close(self, rule: str, chunks: int) -> bool:
        self.tail_rule = rule
        self.close_ms = int(round(chunks * CHUNK_SIZE * 1000.0 / SAMPLE_RATE))
        return True

    def _no_speech_due(self, data: bytes) -> bool:
        """Pre-speech quiet chunk under the post-wake window: True when the window is spent."""
        gate = self._listen_gate
        if gate is None or gate(data):
            self._pre_quiet += 1
        return self._pre_quiet >= self._pre_max_silent

    def close_rule(self) -> str:
        """The rule that actually closed the recording, for the ``Recorded ...`` line:
        ``deep=640ms``, ``quiet=800ms``, ``no_speech=3000ms+listen@1040ms``, or ``-``."""
        if not self.tail_rule:
            return "-"
        out = f"{self.tail_rule}={self.close_ms}ms"
        opened = getattr(self._listen_gate, "opened_ms", None)
        if self.tail_rule == "no_speech" and opened is not None:
            out += f"+listen@{opened}ms"
        return out

    def _note(self, speech: bool) -> None:
        self._recent.append(1 if speech else 0)
        if len(self._recent) > self._STILL_WINDOW:
            del self._recent[0]

    def still_speaking(self, ratio: float) -> bool:
        """Speech has been heard AND at least ``ratio`` of the last ~2 s was speech."""
        if not self._spoke or not self._recent:
            return False
        return sum(self._recent) / float(len(self._recent)) >= ratio

    def mid_speech(self) -> bool:
        """The latest chunk was speech: a stop now would land inside a word or phrase."""
        return self._spoke and self._quiet == 0

    def speculative_ready(self, n_frames: int) -> bool:
        """True exactly ONCE per recording: the first end-of-turn verdict
        (confirmed speech, then ZOE_SPECULATIVE_TAIL_MS of consecutive deep
        quiet). Call after ``push`` returned False. Never fires when the flag
        is off, in amplitude mode, or inside the minimum-recording guard."""
        if (self._spec_max_silent is None or self.speculation_fired
                or not self._spoke or n_frames <= self._min_frames):
            return False
        if self._deep_quiet >= self._spec_max_silent:
            self.speculation_fired = True
            return True
        return False

    def push(self, data: bytes, n_frames: int) -> bool:
        """Feed one recorded chunk; True when the recording should stop."""
        if self.mode == "vad":
            prob = _vad_prob(self._model, np.frombuffer(data, dtype=np.int16))
            if prob >= VAD_ENDPOINT_THRESHOLD:
                if self.speculation_fired:
                    # Speech after the first verdict: the speculative turn ran
                    # on a prefix. The verdict becomes ``resolve`` (server
                    # compares transcripts), never a blind commit.
                    self.resumed_after_speculation = True
                self._spoke = True
                self._quiet = 0
                self._deep_quiet = 0
                self._speech_chunks += 1
                self._fall = 0
                self._hesitating = False
                self._note(True)
                return False
            self._quiet += 1
            self._note(False)
            # Borderline chunks (deep prob <= prob < speech threshold) count as
            # quiet but RESET the deep counter: an ambiguous pause must never
            # take the fast exit, only unambiguous silence may. The same goes for
            # the inference-failure sentinel (prob < 0): a broken VAD is the
            # opposite of evidence of silence.
            deep = 0.0 <= prob < ZOE_VAD_TAIL_DEEP_PROB
            self._deep_quiet = self._deep_quiet + 1 if deep else 0
            if not deep:
                if self._fall == self._quiet - 1:
                    self._fall += 1          # still the decay straight after speech
                else:
                    self._hesitating = True  # back up after going quiet: not a clean stop
            if self.speculation_fired and not deep:
                # Quiet continuation (soft speech that never crosses the speech
                # threshold, or a VAD failure) after the first verdict: audio
                # the prefix did not contain. Force ``resolve`` — the server
                # compares transcripts and still releases when it was noise —
                # never a blind commit that skips transcribing it.
                self.resumed_after_speculation = True
            if not self._spoke and self._pre_max_silent is not None:
                # Post-wake window: counted from listen start, never from recording start.
                due = self._no_speech_due(data)
                if due and n_frames > self._min_frames:
                    return self._close("no_speech", self._pre_max_silent)
                return False
            if n_frames <= self._min_frames:
                return False
            if (self._spoke and self._clean_max_silent is not None
                    and not self._hesitating
                    and self._fall <= ZOE_VAD_CLEAN_FALL_CHUNKS
                    and self._speech_chunks >= self._clean_min_speech
                    and self._quiet >= self._clean_max_silent):
                return self._close("clean", self._clean_max_silent)
            if (self._spoke and self._deep_max_silent is not None
                    and self._deep_quiet >= self._deep_max_silent):
                return self._close("deep", self._deep_max_silent)
            limit = self._vad_max_silent if self._spoke else self._amp_max_silent
            if self._spoke and self._hesitating and self._hes_max_silent is not None:
                limit = max(limit, self._hes_max_silent)
            if self._quiet >= limit:
                return self._close("hesitation" if limit != self._vad_max_silent and self._spoke else (
                    "quiet" if self._spoke else "no_speech"), limit)
            return False
        amplitude = np.abs(np.frombuffer(data, dtype=np.int16)).mean()
        if amplitude >= RECORD_SILENCE_AMPLITUDE:
            if not self._spoke and self._pre_max_silent is not None and self._listen_gate is not None:
                # Post-wake window, amplitude mode: a LOUD chunk before the listen gate has opened is the wake chime (or its echo), not
                # the person - it must not count as speech, or the no-speech window is unreachable and the recording closes in the
                # pause after the chime. The gate is advanced by this chunk too (it counts time); the chunk is neither speech nor
                # quiet toward the window.
                if not self._listen_gate(data):
                    return False
            self._quiet = 0
            self._spoke = True
            self._note(True)
            return False
        self._quiet += 1
        self._note(False)
        if not self._spoke and self._pre_max_silent is not None:
            if self._no_speech_due(data) and n_frames > self._min_frames:
                return self._close("no_speech", self._pre_max_silent)
            return False
        if self._quiet >= self._amp_max_silent and n_frames > self._min_frames:
            return self._close("quiet" if self._spoke else "no_speech", self._amp_max_silent)
        return False


# ── Keep-alive to zoe-data (deep dive 2 V-3, 2026-10-19) ─────────────────────
# Every call to ZOE_URL used to be a module-level requests.post/get: a new TCP + TLS
# handshake per call (~17k a day for the 5 s announce poll alone, ~10-15 per turn for the
# under-speech STT upload). main() installs ONE pooled Session for the ZOE_URL calls.
# Cookies are refused so every request stays what it was (a fresh module call never sent
# a cookie a previous response set). Before main() runs (imports, tests) the module-level
# calls are used, exactly as before.
_HTTP_SESSION = None


def _make_http_session():
    import http.cookiejar
    session = requests.Session()
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    # pool_maxsize: the turn stream, the STT uploader, the announce poll, the wake POST and
    # the profile sync can overlap; past 8 a connection is simply not kept.
    adapter = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _zoe_http():
    """The pooled session for calls to ZOE_URL, or the ``requests`` module until main() installs it."""
    return _HTTP_SESSION if _HTTP_SESSION is not None else requests


def _close_quietly(response) -> None:
    """Close a (streamed) response if it can be closed; never raises."""
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


def _is_connect_failure(exc: BaseException) -> bool:
    """True only when the request provably never reached the server (refused / unreachable /
    connect timeout). A dropped connection mid-request ("Connection aborted", a read timeout)
    is NOT one: the server may have run the turn, and a retry could double-execute a write."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    text = str(exc)
    if "Connection aborted" in text or "Read timed out" in text:
        return False
    return ("Failed to establish a new connection" in text or "Connection refused" in text
            or "NewConnectionError" in text)


def _api_post(path: str, data: dict, timeout: int = 60, retries: int | None = None,
              restart_only: bool = False) -> dict:
    """POST to zoe-data; returns the JSON body or ``{"ok": False, "error": ...}``.

    ``restart_only`` (the blocking turn, which can execute a write): do NOT run the generic
    retry loop. Make one attempt and flag a restart-shaped failure (HTTP 502 or a connect
    failure - the request never ran) as ``"restartish": True`` so the caller can ride out a
    deploy restart. Any other failure, including a 500/503/504 or a dropped connection, is
    final and never retried.
    """
    if restart_only:
        try:
            r = _zoe_http().post(f"{ZOE_URL}{path}", json=data, headers=_headers, timeout=timeout, verify=VERIFY_SSL)
            r.raise_for_status()
            return r.json()
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            log.error("API error %s: HTTP %s", path, status)
            return {"ok": False, "error": f"HTTP {status}", "restartish": status == 502}
        except requests.exceptions.SSLError:
            raise
        except requests.exceptions.RequestException as exc:
            log.error("API error %s: %s", path, exc)
            return {"ok": False, "error": str(exc), "restartish": _is_connect_failure(exc)}
        except Exception as exc:
            log.error("API error %s: %s", path, exc)
            return {"ok": False, "error": str(exc)}
    url = f"{ZOE_URL}{path}"
    max_retries = VOICE_API_MAX_RETRIES if retries is None else max(0, int(retries))
    last_error = "unknown"
    for attempt in range(max_retries + 1):
        try:
            r = _zoe_http().post(url, json=data, headers=_headers, timeout=timeout, verify=VERIFY_SSL)
            r.raise_for_status()
            return r.json()
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            last_error = f"HTTP {status}"
            if status == 401:
                log.error(
                    "API auth failure %s (401). Verify DEVICE_TOKEN for panel=%s and token binding in zoe-data panel_auth.",
                    path,
                    PANEL_ID,
                )
                return {"ok": False, "error": last_error}
            retryable = status in (408, 429, 500, 502, 503, 504)
            if retryable and attempt < max_retries:
                sleep_s = VOICE_API_RETRY_BACKOFF_S * (2 ** attempt)
                log.warning(
                    "API transient HTTP %s on %s, retrying in %.2fs (%d/%d)",
                    status,
                    path,
                    sleep_s,
                    attempt + 1,
                    max_retries,
                )
                time.sleep(sleep_s)
                continue
            log.error("API error %s: HTTP %s", path, status)
            return {"ok": False, "error": last_error}
        except requests.exceptions.SSLError:
            log.warning("SSL error — set VERIFY_SSL=false if using self-signed cert")
            raise
        except requests.exceptions.RequestException as exc:
            last_error = str(exc)
            if attempt < max_retries:
                sleep_s = VOICE_API_RETRY_BACKOFF_S * (2 ** attempt)
                log.warning(
                    "API transport error on %s: %s (retry in %.2fs %d/%d)",
                    path,
                    exc,
                    sleep_s,
                    attempt + 1,
                    max_retries,
                )
                time.sleep(sleep_s)
                continue
            log.error("API error %s: %s", path, exc)
            return {"ok": False, "error": last_error}
        except Exception as exc:
            last_error = str(exc)
            log.error("API error %s: %s", path, exc)
            return {"ok": False, "error": last_error}
    return {"ok": False, "error": last_error}


def _bridge_post(path: str, data: dict, timeout: int = 60) -> dict:
    if not HA_BRIDGE_URL:
        return {"ok": False, "error": "HA_BRIDGE_URL not configured"}
    url = f"{HA_BRIDGE_URL}{path}"
    try:
        r = requests.post(url, json=data, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        log.error("Bridge API error %s: %s", path, exc)
        return {"ok": False, "error": str(exc)}


def play_audio_b64(audio_b64: str, content_type: str = "audio/wav") -> bool:
    """Decode and play base64 audio via the platform player (aplay/mpg123 on the Pi).

    Registers the subprocess in _tts_process so the barge-in thread can kill it.
    Checks _barge_in_requested before and during playback.

    Returns True when audio reached the speaker: the player exited 0, or a
    barge-in stopped it (the listener heard it and talked over it). False when
    there was nothing to play, the player could not start, or it exited
    non-zero (device busy/missing, bad audio) — callers that report playback
    (the announcement ACK) must not claim it was heard. Never raises.
    """
    global _tts_process
    if not audio_b64:
        return False
    _barge_in_requested.clear()
    played = False
    try:
        raw = base64.b64decode(audio_b64)
        ext = "mp3" if "mpeg" in content_type else "wav"
        with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as f:
            f.write(raw)
            fpath = f.name
        proc, player_name = _PLATFORM.start_file_player(fpath, ext)
        _register_tts_process(proc)
        # Poll for barge-in while playback runs.
        barged = False
        while proc.poll() is None:
            if _barge_in_requested.is_set():
                log.info("Barge-in: stopping TTS playback")
                barged = True
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(0.05)
        played = barged or proc.returncode == 0
        if not played:
            log.warning("Audio playback failed: %s exited %s", player_name, proc.returncode)
        with _tts_process_lock:
            _tts_process = None
        try:
            os.unlink(fpath)
        except OSError:
            pass
    except Exception as exc:
        log.warning("Audio playback failed: %s", exc)
        return False
    return played


_CHUNK_S = CHUNK_SIZE / float(SAMPLE_RATE)  # seconds of audio per mic read (80ms default)


class _BargeDetector:
    """Barge-in decision over per-chunk Silero probabilities, anchored to playback.

    Pure state machine (no I/O) shared by both barge paths — the per-turn
    _BargeMonitor and the queue-fed _barge_in_vad_thread — so the guards below
    cannot drift apart. Self-interruption 2026-09-28 (incident-runbook §12):

    * Only audio CAPTURED after playback started can count. ``new_playback``
      clears the window; ``feed`` rejects any chunk whose capture began before
      ``started_at + grace`` — so neither the user's own trailing words from
      before Zoe spoke nor a mic backlog read late can trip it.
    * Grace: the first ``grace_ms`` of playback is ignored (Zoe's onset while
      the speakerphone's echo canceller and the resumed output sink settle).
    * Sustained speech: ``min_chunks`` of the last ``window_chunks`` at
      ``threshold`` — or ``fast_chunks`` CONSECUTIVE chunks at ``fast_prob``
      (a loud, unambiguous interruption). ``fast_chunks <= 0`` disables it.
    * Fires at most once per playback.
    """

    def __init__(self, *, threshold: float | None = None, min_chunks: int | None = None,
                 window_chunks: int | None = None, grace_ms: int | None = None,
                 fast_prob: float | None = None, fast_chunks: int | None = None):
        self.threshold = BARGE_IN_THRESHOLD if threshold is None else float(threshold)
        self.min_chunks = max(1, BARGE_MIN_CHUNKS if min_chunks is None else int(min_chunks))
        window = BARGE_WINDOW_CHUNKS if window_chunks is None else int(window_chunks)
        self.window_chunks = max(self.min_chunks, window)
        self.grace_s = max(0, BARGE_GRACE_MS if grace_ms is None else int(grace_ms)) / 1000.0
        fast = BARGE_FAST_PROB if fast_prob is None else float(fast_prob)
        # The fast path may never be LESS strict than the ordinary threshold.
        self.fast_prob = max(fast, self.threshold)
        self.fast_chunks = BARGE_FAST_CHUNKS if fast_chunks is None else int(fast_chunks)
        self._probs: deque = deque(maxlen=self.window_chunks)
        self._run = 0
        self._anchor: float | None = None
        self._fired = False
        self.reason = ""
        # Evidence for a shorter grace (log-only, never read by a decision): the highest Silero probability seen in the
        # first and the second half of the grace window. If echo of Zoe's own onset never crosses the threshold in the
        # second half over a week of turns, a shorter grace is echo-safe on this hardware (BARGE_GRACE line).
        self.grace_max = [-1.0, -1.0]

    def grace_line(self) -> str:
        """``BARGE_GRACE`` row for the playback just scored, or "" when nothing landed inside its grace."""
        if max(self.grace_max) < 0.0:
            return ""
        half = int(self.grace_s * 500)
        return "BARGE_GRACE max_prob_0_%d=%.2f max_prob_%d_%d=%.2f th=%.2f" % (
            half, self.grace_max[0], half, int(self.grace_s * 1000), self.grace_max[1], self.threshold)

    def new_playback(self, started_at: float) -> bool:
        """Anchor to the playback that began at ``started_at``. True when it is a
        NEW playback (window cleared), False when already anchored to it."""
        if self._anchor == started_at:
            return False
        self._anchor = started_at
        self._probs.clear()
        self._run = 0
        self._fired = False
        self.reason = ""
        return True

    def idle(self) -> None:
        """Nothing is playing: nothing heard now may count toward a barge."""
        self._anchor = None
        self._probs.clear()
        self._run = 0

    def feed(self, prob: float, captured_at: float) -> bool:
        """Score one chunk whose capture BEGAN at ``captured_at`` (monotonic).
        Returns True exactly once per playback, when the barge-in should fire."""
        if self._anchor is None or self._fired:
            return False
        if captured_at < self._anchor + self.grace_s:
            if captured_at >= self._anchor and self.grace_s > 0:
                i = 0 if captured_at < self._anchor + self.grace_s / 2.0 else 1
                self.grace_max[i] = max(self.grace_max[i], float(prob))
            return False  # stale (pre-playback) or inside the onset grace
        self._probs.append(prob)
        self._run = self._run + 1 if prob >= self.fast_prob else 0
        if self.hits() >= self.min_chunks:
            self.reason = "window"
        elif self.fast_chunks > 0 and self._run >= self.fast_chunks:
            self.reason = "fast"
        else:
            return False
        self._fired = True
        return True

    def hits(self) -> int:
        return sum(1 for p in self._probs if p >= self.threshold)

    def onset_offset_chunks(self) -> int:
        """Chunks between the first speech chunk in the window and the last one."""
        for i, p in enumerate(self._probs):
            if p >= self.threshold:
                return len(self._probs) - 1 - i
        return 0

    def rearm(self) -> None:
        """After a RESUME: the same playback may be interrupted again."""
        self._probs.clear()
        self._run = 0
        self._fired = False
        self.reason = ""

    def elapsed_ms(self, now: float) -> int:
        return int(round((now - self._anchor) * 1000)) if self._anchor is not None else -1

    def window_repr(self) -> str:
        probs = " ".join(f"{p:.2f}" for p in self._probs)
        return f"{self.hits()}/{self.window_chunks}[{probs}]{'+' + self.reason if self.reason else ''}"


def _log_barge_detected(source: str, prob: float, det: _BargeDetector, suffix: str = "") -> None:
    log.info("Barge-in detected during playback (%s, prob=%.2f, th=%.2f, t+%dms, window=%s)%s",
             source, prob, det.threshold, det.elapsed_ms(time.monotonic()), det.window_repr(), suffix)


def _fire_barge_in(source: str, prob: float, det: _BargeDetector, proc: "subprocess.Popen") -> None:
    """Log the decision (diagnosable next time), raise the flag, kill the player."""
    _log_barge_detected(source, prob, det)
    _note_barge_at(time.monotonic())
    _barge_in_requested.set()
    # Kill the TTS subprocess DIRECTLY — the stream loop only polls the flag at
    # network-chunk boundaries, which can be seconds away while the brain
    # generates the next sentence.
    try:
        proc.terminate()
        log.info("Barge-in: TTS playback terminated immediately.")
    except Exception as exc:
        log.debug("Barge-in terminate failed: %s", exc)


def _pactl(*args: str) -> "str | None":
    """Run pactl; stdout on success, None on any failure. Replaced by tests."""
    try:
        res = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=2)
        return res.stdout if res.returncode == 0 else None
    except Exception as exc:
        log.debug("pactl %s failed: %s", " ".join(args[:2]), exc)
        return None


class _SinkInputDucker:
    """Duck / restore ONE player's PulseAudio sink-input (found by the player's
    pid). Applied at the mixer, so audio already queued is ducked too. Never
    the sink: the AirPlay-2 "Zoe Panel" output shares it."""

    def __init__(self, pid: int, *, db: float | None = None, ramp_ms: int | None = None):
        self.pid = int(pid)
        self.db = BARGE_DUCK_DB if db is None else float(db)
        self.ramp_ms = BARGE_DUCK_RAMP_MS if ramp_ms is None else int(ramp_ms)
        self.index: int | None = None
        self.baseline: int | None = None  # absolute volume before the duck
        self.ducked = False
        self._applied_db = 0.0

    def resolve(self) -> bool:
        if self.index is not None:
            return True
        idx, vol = None, None
        for line in (_pactl("list", "sink-inputs") or "").splitlines():
            m = re.match(r"\s*Sink Input #(\d+)", line)
            if m:
                idx, vol = int(m.group(1)), None
                continue
            if idx is None:
                continue
            m = re.search(r"Volume:.*?(\d+)\s*/", line)  # first channel, absolute
            if m and vol is None:
                vol = int(m.group(1))
            m = re.search(r'application\.process\.id\s*=\s*"(\d+)"', line)
            if m and int(m.group(1)) == self.pid:
                self.index, self.baseline = idx, vol
                return True
        return False

    def _step(self, db: float) -> None:
        _pactl("set-sink-input-volume", str(self.index), f"{db:+.1f}dB")  # signed = relative
        self._applied_db += db

    def duck(self) -> bool:
        if self.ducked or not self.resolve():
            return False
        self.ducked = True
        steps = min(3, max(1, self.ramp_ms // 150)) if self.ramp_ms > 0 else 1
        if steps == 1:
            self._step(self.db)
        else:
            threading.Thread(target=self._ramp, args=(steps,), daemon=True,
                             name="barge-duck-ramp").start()
        return True

    def _ramp(self, steps: int) -> None:
        for _ in range(steps):
            if not self.ducked:
                return
            self._step(self.db / steps)
            time.sleep(self.ramp_ms / steps / 1000.0)

    def restore(self) -> None:
        global _duck_leak
        if not self.ducked:
            return
        self.ducked = False
        if self.baseline is not None:
            if _pactl("set-sink-input-volume", str(self.index), str(self.baseline)) is None:
                _duck_leak = self.baseline  # stream-restore now holds the ducked value
        elif self._applied_db:
            self._step(-self._applied_db)
        self._applied_db = 0.0


class _BargeDecider:
    """The decide window after a duck (pure, fed from the detector's thread):
    COMMIT when speech since onset >= commit_ms, RESUME after resume_ms of
    quiet, CEILING (= resume) max_ms after onset. The -1.0 VAD-failure
    sentinel is neither speech nor quiet, so a broken VAD can never commit."""

    def __init__(self, *, threshold: float | None = None, commit_ms: int | None = None,
                 resume_ms: int | None = None, max_ms: int | None = None):
        self.threshold = BARGE_IN_THRESHOLD if threshold is None else float(threshold)
        self.commit_ms = BARGE_COMMIT_SPEECH_MS if commit_ms is None else int(commit_ms)
        self.resume_ms = BARGE_RESUME_SILENCE_MS if resume_ms is None else int(resume_ms)
        self.max_ms = BARGE_DECIDE_MAX_MS if max_ms is None else int(max_ms)
        self.onset_at: float | None = None
        self.speech_ms = 0.0
        self.quiet_ms = 0.0
        self.in_speech = False
        self.outcome = ""

    def start(self, onset_at: float, speech_ms: float = 0.0) -> None:
        self.onset_at, self.speech_ms, self.quiet_ms = onset_at, speech_ms, 0.0
        self.in_speech, self.outcome = True, ""

    def feed(self, prob: float, captured_at: float) -> str:
        """Score one chunk captured at ``captured_at``: "" while undecided, else
        "commit" | "resume" | "ceiling" exactly once."""
        if self.onset_at is None or self.outcome:
            return ""
        chunk_ms = _CHUNK_S * 1000.0
        if prob >= self.threshold:
            self.speech_ms, self.quiet_ms, self.in_speech = self.speech_ms + chunk_ms, 0.0, True
        elif prob >= 0.0:
            self.quiet_ms, self.in_speech = self.quiet_ms + chunk_ms, False
        if self.speech_ms >= self.commit_ms:
            self.outcome = "commit"
        elif self.quiet_ms >= self.resume_ms:
            self.outcome = "resume"
        elif (captured_at + _CHUNK_S - self.onset_at) * 1000.0 >= self.max_ms:
            self.outcome = "ceiling"
        return self.outcome

    def elapsed_ms(self, now: float) -> int:
        return int(round((now - self.onset_at) * 1000)) if self.onset_at is not None else -1


class _PlayoutLedger:
    """Sentence writes to the player (time + duration) → the played prefix at a
    COMMIT: sentence k starts at max(write_k, end_{k-1}), heard when
    end_k + playout latency <= now. ``tag`` is the server's chunk index for the
    write (the played report, VOICE_PLAYED_REPORT, names chunks, not ms)."""

    def __init__(self):
        self.ends: list[float] = []
        self.durs: list[float] = []
        self.tags: list = []

    def reset(self) -> None:
        self.ends, self.durs, self.tags = [], [], []

    def note(self, at: float, seconds: float, tag: object = None) -> None:
        start = max(at, self.ends[-1]) if self.ends else at
        self.ends.append(start + seconds)
        self.durs.append(seconds)
        self.tags.append(tag)

    def heard(self, at: float, latency_s: float) -> tuple[int, int]:
        n = sum(1 for e in self.ends if e + latency_s <= at)
        return n, int(round(sum(self.durs[:n]) * 1000))

    def played_tags(self, at: float, latency_s: float) -> list:
        """The chunk tags whose audio had FULLY played by ``at`` (a chunk cut mid-way is not heard)."""
        return [t for e, t in zip(self.ends, self.tags) if e + latency_s <= at and isinstance(t, int)]


_PLAYOUT = _PlayoutLedger()
# monotonic time of the last barge-in decision (hard stop or COMMIT): the played report's "heard up to" instant.
_last_barge_at: "float | None" = None


def _note_barge_at(at: "float | None") -> None:
    global _last_barge_at
    _last_barge_at = at


def _report_played(utt_id: str, played_any: bool) -> None:
    """VOICE_PLAYED_REPORT: after a barge-in, tell zoe-data which chunks of this reply were fully PLAYED, so the
    history row holds only what the person heard (server flag ZOE_VOICE_SAVE_HEARD). Fire-and-forget on a thread: the
    next turn never waits for it. Nothing is sent without a barge (a reply that played to the end was all heard)."""
    if not (VOICE_PLAYED_REPORT and played_any and utt_id and _barge_in_requested.is_set()):
        return
    at = _last_barge_at if _last_barge_at is not None else time.monotonic()
    tags = _PLAYOUT.played_tags(at, BARGE_PLAYOUT_LATENCY_MS / 1000.0)
    n, ms = _PLAYOUT.heard(at, BARGE_PLAYOUT_LATENCY_MS / 1000.0)
    body = {"utt_id": utt_id, "panel_id": PANEL_ID, "played_chunks": tags, "played_ms": ms,
            "written_chunks": len(_PLAYOUT.tags)}
    log.info("PLAYED_REPORT utt=%s played_chunks=%d of %d played_ms=%d", utt_id[:12], len(tags), len(_PLAYOUT.tags), ms)

    def _send() -> None:
        _api_post("/api/voice/turn_stream/played", body, timeout=5, retries=1)
    try:
        threading.Thread(target=_send, daemon=True, name="played-report").start()
    except Exception as exc:  # noqa: BLE001 - the report is best-effort: a thread that cannot start must never end the turn
        log.warning("PLAYED_REPORT skipped: could not start the report thread (%s)", type(exc).__name__)
# PulseAudio's module-stream-restore persists a stream's volume per application:
# a player that exits while ducked would leave EVERY later aplay stream (replies,
# beeps, announcements) at -15 dB. The leaked baseline is healed on the next player.
_duck_leak: int | None = None
_duck_heal_tried: int | None = None  # pid of the player the heal was attempted on


def _heal_duck_leak(proc: "subprocess.Popen") -> None:
    """Once per player: put the leaked baseline back on its sink-input."""
    global _duck_leak, _duck_heal_tried
    if _duck_leak is None or proc.pid == _duck_heal_tried:
        return
    d = _SinkInputDucker(proc.pid)
    if not d.resolve():  # the new player's sink-input may take a chunk or two to appear
        return
    _duck_heal_tried = proc.pid
    if _pactl("set-sink-input-volume", str(d.index), str(_duck_leak)) is not None:
        log.info("Barge-in duck: healed leaked stream volume (%d) on sink-input %d", _duck_leak, d.index)
        _duck_leak = None


class _BargeEpisode:
    """One duck → decide → commit/resume episode (BARGE_DUCK_ENABLED). Opened
    when the detector fires; ``feed`` returns the outcome once; ``finish``
    restores the volume, acts on a COMMIT and writes the BARGE_DECIDE line."""

    def __init__(self, source: str, proc: "subprocess.Popen", det: _BargeDetector,
                 captured_at: float):
        self.source, self.proc = source, proc
        self.ducker = _PLATFORM.make_ducker(proc)
        self.decider = _BargeDecider()
        self.decider.start(captured_at - det.onset_offset_chunks() * _CHUNK_S,
                           speech_ms=det.hits() * _CHUNK_S * 1000.0)
        self.done = False

    @classmethod
    def open(cls, source: str, proc: "subprocess.Popen", det: _BargeDetector, prob: float,
             captured_at: float) -> "_BargeEpisode | None":
        """None when the player cannot be ducked (no pactl / no sink-input for its
        pid): the caller falls back to today's hard stop."""
        ep = cls(source, proc, det, captured_at)
        if not ep.ducker.duck():
            log.info("Barge-in duck unavailable (no PulseAudio sink-input for pid %s) — hard stop",
                     getattr(proc, "pid", "?"))
            return None
        _log_barge_detected(source, prob, det, f" — ducked {ep.ducker.db:+.0f}dB, deciding")
        return ep

    def feed(self, prob: float, captured_at: float, now: float) -> str:
        outcome = self.decider.feed(prob, captured_at)
        if outcome:
            self.finish(outcome, now)
        return outcome

    def finish(self, outcome: str, now: float) -> None:
        global _duck_leak
        if self.done:
            return
        self.done = True
        if self.proc.poll() is None:
            self.ducker.restore()
        elif self.ducker.ducked and self.ducker.baseline is not None:
            _duck_leak = self.ducker.baseline  # exited ducked: no sink-input left to restore
        heard = (-1, -1)
        if outcome == "commit":
            _note_barge_at(now)
            _barge_in_requested.set()
            try:
                self.proc.terminate()
            except Exception as exc:
                log.debug("Barge-in terminate failed: %s", exc)
            _close_turn_response()
            heard = _PLAYOUT.heard(now, BARGE_PLAYOUT_LATENCY_MS / 1000.0)
            _last_barge_commit.clear()
            _last_barge_commit.update(at=now, heard_chunks=heard[0], heard_ms=heard[1])
        log.info("BARGE_DECIDE outcome=%s ms=%d speech_ms=%d duck_db=%.1f heard_chunks=%d "
                 "heard_ms=%d (%s)", outcome, self.decider.elapsed_ms(now),
                 int(self.decider.speech_ms), self.ducker.db, heard[0], heard[1], self.source)


def _drain_stream_backlog(stream) -> int:
    """Discard whole chunks already buffered on a PyAudio input stream (audio
    captured BEFORE now). Returns the number of chunks dropped."""
    try:
        avail = int(stream.get_read_available())
    except Exception:
        return 0
    n = max(0, avail // CHUNK_SIZE)
    for i in range(n):
        try:
            stream.read(CHUNK_SIZE, exception_on_overflow=False)
        except Exception:
            return i
    return n


# ── Follow-up mic hand-off (FOLLOW_UP_HANDOFF, default OFF) ──
# The Jabra holds ONE input stream, so the follow-up window used to: close the barge monitor's stream, beep, open a
# fresh stream and drain 150 ms. Every word said in that gap was lost - a person answering the moment Zoe stops (the
# normal 0-200 ms human overlap) lost their first syllable. With the flag on the monitor hands its open stream (and the
# chunks it heard after playback ended) to the next follow-up listen. Whatever opens the mic next and is NOT that listen
# releases a stale hand-off first, so the device is never held twice.
_HANDOFF_ECHO_GUARD_S = 0.15   # chunks captured this soon after the last playing chunk may hold Zoe's own tail
_mic_handoff_lock = threading.Lock()
_mic_handoff: "_MicHandoff | None" = None


class _MicHandoff:
    def __init__(self, stream, ring: list):
        self.stream = stream
        self.ring = list(ring)


def _stash_mic_handoff(h: "_MicHandoff") -> None:
    global _mic_handoff
    with _mic_handoff_lock:
        old, _mic_handoff = _mic_handoff, h
    if old is not None and old.stream is not h.stream:
        _close_stream_quietly(old.stream)


def _take_mic_handoff() -> "_MicHandoff | None":
    global _mic_handoff
    with _mic_handoff_lock:
        h, _mic_handoff = _mic_handoff, None
    return h


def _release_mic_handoff() -> None:
    """Close a hand-off nobody took (the next mic open is not a follow-up listen)."""
    h = _take_mic_handoff()
    if h is not None:
        _close_stream_quietly(h.stream)


def _close_stream_quietly(stream) -> None:
    try:
        stream.stop_stream()
        stream.close()
    except Exception:
        pass


class _BargeMonitor:
    """Dedicated mic reader for barge-in DURING TTS playback.

    The always-on wake stream is CLOSED for the whole command cycle (the Jabra
    cannot hold two input streams — PyAudio -9985), so the queue-fed barge
    thread hears nothing exactly when barge-in matters. This monitor opens its
    own short-lived stream for the turn (no other input stream is open then)
    and asks a _BargeDetector whether to stop Zoe. It opens at turn START, so it
    listens through the STT/brain wait; everything heard before playback begins
    is discarded when it does (window cleared, buffered backlog dropped).
    """

    def __init__(self, pa: "pyaudio.PyAudio"):
        self._pa = pa
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._capturing = False
        self.seed: bytes | None = None  # a COMMIT's interrupting utterance (WAV)
        # FOLLOW_UP_HANDOFF: chunks heard AFTER the reply stopped playing (bounded ring, with their capture times),
        # handed to the follow-up window with the open stream so an immediate answer keeps its first word.
        self._post_ring: "deque | None" = (   # allocated and filled ONLY with the flag on (off = the old monitor, untouched)
            deque(maxlen=max(1, int(os.environ.get("FOLLOWUP_LOOKBACK_CHUNKS", "4")))) if FOLLOW_UP_HANDOFF else None)
        self._saw_playback = False
        self._last_play_seen: "float | None" = None
        self._read_failed = False

    def _hand_off(self, stream, vad) -> bool:  # noqa: ARG002 - the follow-up scores with a FRESH VAD state
        """At monitor end: give the still-open stream to the follow-up window instead of closing it
        (FOLLOW_UP_HANDOFF). Never after a seed capture (the next turn runs on the seed), a read error, at
        shutdown, or when no reply played. True = handed off (the caller must NOT close it)."""
        if not (FOLLOW_UP_HANDOFF and self._saw_playback) or self._capturing or self._read_failed \
                or _shutdown.is_set():
            return False
        quiet_after = (self._last_play_seen or 0.0) + _HANDOFF_ECHO_GUARD_S
        ring = [c for (cap, c) in (self._post_ring or ()) if cap >= quiet_after]
        _stash_mic_handoff(_MicHandoff(stream, ring))
        return True

    def start(self) -> None:
        if not BARGE_IN_ENABLED or self._thread is not None:
            return
        try:  # the first-sound instrument only counts: absent or failing, it must never stop barge-in
            _TALK.begin()  # before the thread: a first sound can never land ahead of the reset
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run, daemon=True, name="barge-monitor")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            # A seed capture (BARGE_SEED_NEXT_TURN) records to the normal
            # endpoint, exactly where the follow-up listener would block.
            t.join(timeout=RECORD_SECONDS_HARD + RECORD_SNAP_S + 2.0 if self._capturing else 1.5)
        self._thread = None

    def take_seed(self) -> "bytes | None":
        seed, self.seed = self.seed, None
        return seed

    def _capture_seed(self, stream, frames: list, vad: "_VadStream | None" = None) -> None:
        """COMMIT: keep recording the interrupting utterance on the SAME stream to
        the normal endpoint; the next turn runs on it, no beep (LiveKit-lane shape).
        ``vad`` is the monitor's own stream: the seed continues the audio it scored."""
        self._capturing = True
        endpointer = _Endpointer(spoke=True, vad=vad)
        caps = _record_caps()
        stop_reason = "max_duration"
        t_close = None
        while len(frames) < caps[1] + caps[2] and not _shutdown.is_set():
            try:
                data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            except Exception:
                stop_reason = "stream"
                break
            frames.append(data)
            if endpointer.push(data, len(frames)):
                t_close = _fs_now()
                stop_reason = "silence"
                break
            if _record_cap_stop(len(frames), caps, endpointer):
                break
        _stamp_close(t_close, endpointer, stop_reason, frames)
        _note_capture_end(stop_reason, len(frames), caps, endpointer)
        self.seed = _frames_to_wav(self._pa, frames)
        log.info("Barge-in seed: %.2fs from onset (stop=%s) — next turn runs on it, no beep",
                 len(frames) * _CHUNK_S, stop_reason)

    def _run(self) -> None:
        vad = _new_vad_stream()  # this monitor's own mic stream: its own VAD state
        if vad is None:
            return
        kw: dict = dict(
            format=pyaudio.paInt16, channels=1, rate=SAMPLE_RATE,
            input=True, frames_per_buffer=CHUNK_SIZE,
        )
        if _INPUT_DEVICE_INDEX is not None:
            kw["input_device_index"] = _INPUT_DEVICE_INDEX
        _release_mic_handoff()   # the Jabra holds one input stream: a hand-off nobody took must not block this open
        try:
            stream = self._pa.open(**kw)
        except OSError as exc:
            log.debug("Barge monitor mic open failed: %s", exc)
            return
        det = _BargeDetector()
        try:  # same rule as begin(): counting only, never in the monitor's way
            _TALK.mic_open()
        except Exception:
            pass
        log.debug("Barge monitor listening (th=%.2f, %d/%d chunks, grace=%dms, fast=%d@%.2f)",
                  det.threshold, det.min_chunks, det.window_chunks, int(det.grace_s * 1000),
                  det.fast_chunks, det.fast_prob)
        episode: _BargeEpisode | None = None
        ring: deque | None = None  # FOLLOWUP_LOOKBACK_CHUNKS before onset ...
        seed_frames: list | None = None  # ... then everything in the decide window
        seed_cap = 0
        hard_seed = BARGE_SEED_HARD_STOP and not BARGE_DUCK_ENABLED
        if (BARGE_DUCK_ENABLED and BARGE_SEED_NEXT_TURN) or hard_seed:
            lookback = int(os.environ.get("FOLLOWUP_LOOKBACK_CHUNKS", "4"))
            ring = deque(maxlen=lookback)
            # Bounded by construction: lookback + the longest decide window
            # (~2.3 s, ~75 KB at 16 kHz), whatever the decider does.
            seed_cap = lookback + int(math.ceil(BARGE_DECIDE_MAX_MS / 1000.0 / _CHUNK_S)) + 1
        try:
            while not self._stop.is_set() and not _shutdown.is_set():
                try:
                    chunk = stream.read(CHUNK_SIZE, exception_on_overflow=False)
                except Exception:
                    self._read_failed = True
                    break
                read_at = time.monotonic()
                # Every chunk goes through Silero so its streaming state stays
                # continuous, but only audio heard DURING playback can count.
                prob = _vad_prob(vad, np.frombuffer(chunk, dtype=np.int16))
                if ring is not None:
                    ring.append(chunk)
                    if seed_frames is not None and len(seed_frames) < seed_cap:
                        seed_frames.append(chunk)
                playing = _active_playback()
                if playing is None:
                    if episode is not None:
                        # The reply finished while deciding: nothing to resume.
                        # Someone still talking becomes the next turn, no beep.
                        episode.finish("ended", read_at)
                        if seed_frames is not None and episode.decider.in_speech:
                            self._capture_seed(stream, seed_frames, vad)
                            break
                        episode, seed_frames = None, None
                    # Nothing is playing — the user STILL TALKING (e.g. the
                    # endpointer closed on a long pause) or the room during the
                    # STT/brain wait. Never an interruption of Zoe (live 22:28:10:
                    # a reply died before any audio played), and it must not
                    # carry into playback either (live 2026-09-28 18:24:50: a
                    # user still talking at playback start fired it at t+11ms).
                    try:
                        _TALK.feed(prob, read_at - _CHUNK_S)  # count only (first-sound instrument)
                    except Exception:
                        pass
                    if self._saw_playback and self._post_ring is not None:
                        self._post_ring.append((read_at - _CHUNK_S, chunk))
                    det.idle()
                    continue
                self._saw_playback = True
                self._last_play_seen = read_at
                if self._post_ring is not None:
                    self._post_ring.clear()
                proc, started_at = playing
                _heal_duck_leak(proc)
                if det.new_playback(started_at):
                    dropped = _drain_stream_backlog(stream)
                    if dropped:
                        log.info("barge monitor: dropped %d stale chunks (~%dms)",
                                 dropped, int(dropped * _CHUNK_S * 1000))
                        vad.reset()  # the dropped backlog is a gap: start the playback on a fresh state
                    # The chunk in hand was captured before playback began.
                    continue
                if episode is not None:
                    outcome = episode.feed(prob, read_at - _CHUNK_S, read_at)
                    if outcome == "commit":
                        if seed_frames is not None:
                            self._capture_seed(stream, seed_frames, vad)
                        break
                    if outcome:  # resume / ceiling: the same playback may be barged again
                        episode, seed_frames = None, None
                        det.rearm()
                    continue
                if det.feed(prob, read_at - _CHUNK_S):
                    if BARGE_DUCK_ENABLED:
                        episode = _BargeEpisode.open("monitor", proc, det, prob, read_at - _CHUNK_S)
                        if episode is not None:
                            if ring is not None:
                                seed_frames = list(ring)  # the onset the detector needed to see
                            continue
                    if hard_seed and ring is not None:
                        self._capturing = True   # BEFORE the stop: stop() picks its join timeout from this flag
                    _fire_barge_in("monitor", prob, det, proc)
                    if hard_seed and ring is not None:
                        # BARGE_SEED_HARD_STOP: the player is stopped; keep the words the user is saying (the onset the
                        # detector needed to see is in the ring) and record them to the normal endpoint - the next
                        # turn runs on them, no beep, instead of a fresh follow-up window waiting for NEW speech.
                        self._capture_seed(stream, list(ring), vad)
                    break
        finally:
            if episode is not None:
                episode.finish("ended", time.monotonic())  # monitor stopped mid-decide
            try:
                _gl = det.grace_line()
                if _gl:
                    log.info("%s", _gl)
            except Exception:
                pass
            if not self._hand_off(stream, vad):
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass


def _drain_barge_queue() -> list:
    """Take everything currently queued on _BARGE_QUEUE without blocking."""
    items = []
    while True:
        try:
            items.append(_BARGE_QUEUE.get_nowait())
        except _queue_module.Empty:
            return items


def _barge_in_vad_thread():
    """Background thread: runs Silero VAD during TTS playback to detect barge-in.

    Reads (captured_at, chunk) pairs from the shared _BARGE_QUEUE, fed by the
    always-on wake stream — so it only hears anything while that stream is
    open, i.e. for playback OUTSIDE a voice turn (announcements). Same
    _BargeDetector as the monitor: chunks queued before playback began are
    dropped, then grace + sustained speech.
    """
    vad = _new_vad_stream()
    if vad is None:
        log.info("Barge-in thread: Silero VAD unavailable, barge-in disabled.")
        return

    log.info("Barge-in VAD thread started (threshold=%.2f)", BARGE_IN_THRESHOLD)
    det = _BargeDetector()
    episode: _BargeEpisode | None = None
    while not _shutdown.is_set():
        try:
            item = _BARGE_QUEUE.get(timeout=0.1)
        except _queue_module.Empty:
            continue

        # Only do VAD inference when TTS is actually playing.
        playing = _active_playback()
        if playing is None:
            if episode is not None:
                episode.finish("ended", time.monotonic())
                episode = None
            det.idle()
            continue
        proc, started_at = playing
        _heal_duck_leak(proc)
        batch = [item]
        if det.new_playback(started_at):
            batch += _drain_barge_queue()
            stale = [b for b in batch if b[0] < started_at]
            if stale:
                log.info("barge queue: dropped %d stale chunks (~%dms)",
                         len(stale), int(len(stale) * _CHUNK_S * 1000))
            batch = [b for b in batch if b[0] >= started_at]
            # Chunks are only scored while something plays, so a new playback is a new
            # contiguous stream: never carry the last playback's state into it.
            vad.reset()
        for captured_at, chunk in batch:
            prob = _vad_prob(vad, np.frombuffer(chunk, dtype=np.int16))
            if episode is not None:
                outcome = episode.feed(prob, captured_at, time.monotonic())
                if outcome:
                    episode = None
                    if outcome == "commit":
                        break
                    det.rearm()
                continue
            if det.feed(prob, captured_at):
                if BARGE_DUCK_ENABLED:
                    episode = _BargeEpisode.open("queue", proc, det, prob, captured_at)
                    if episode is not None:
                        continue
                _fire_barge_in("queue", prob, det, proc)
                break
    log.info("Barge-in VAD thread stopped.")


def _ambient_capture_thread():
    """Background thread: always-on VAD captures room speech for ambient memory.

    Reads audio chunks from the shared _AMBIENT_QUEUE (fed by the single input stream).
    Speech segments are buffered and POSTed to Jetson /api/voice/ambient.
    Results are stored in the ambient_memory table on the Jetson.
    Raw audio is never stored — only transcripts are kept.
    Pauses during the full wake→record→STT cycle via _recording_active flag.
    """
    if not AMBIENT_CAPTURE_ENABLED:
        log.info("Ambient capture disabled (AMBIENT_CAPTURE_ENABLED=false)")
        return

    vad = _new_vad_stream()
    if vad is None:
        log.info("Ambient capture: Silero VAD unavailable, skipping.")
        return
    vad_fresh = True

    log.info("Ambient capture thread started (VAD threshold=%.2f)", AMBIENT_VAD_THRESHOLD)
    speech_frames: list[bytes] = []
    in_speech = False
    silence_chunks = 0
    silence_pad = int(AMBIENT_SILENCE_PAD_MS * SAMPLE_RATE / CHUNK_SIZE / 1000)
    min_speech_chunks = int(AMBIENT_MIN_SPEECH_MS * SAMPLE_RATE / CHUNK_SIZE / 1000)

    while not _shutdown.is_set():
        try:
            chunk = _AMBIENT_QUEUE.get(timeout=0.1)
        except _queue_module.Empty:
            continue

        # Don't capture during TTS playback, wake/record/STT cycle, or cooldown.
        if (_tts_process is not None
                or _recording_active.is_set()
                or time.monotonic() < _ignore_wake_until):
            speech_frames.clear()
            in_speech = False
            silence_chunks = 0
            if not vad_fresh:
                vad.reset()  # skipped chunks are a gap in the stream
                vad_fresh = True
            continue

        vad_fresh = False
        prob = _vad_prob(vad, np.frombuffer(chunk, dtype=np.int16))
        if prob >= AMBIENT_VAD_THRESHOLD:
            speech_frames.append(chunk)
            in_speech = True
            silence_chunks = 0
        elif in_speech:
            speech_frames.append(chunk)
            silence_chunks += 1
            if silence_chunks >= silence_pad:
                # Speech segment complete — submit for transcription if long enough.
                if len(speech_frames) >= min_speech_chunks:
                    frames_copy = speech_frames.copy()
                    threading.Thread(
                        target=_submit_ambient_segment,
                        args=(frames_copy,),
                        daemon=True,
                    ).start()
                speech_frames.clear()
                in_speech = False
                silence_chunks = 0
    log.info("Ambient capture thread stopped.")


def _submit_ambient_segment(frames: list[bytes]):
    """Encode captured ambient audio and POST to Jetson for transcription + storage."""
    try:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(b"".join(frames))
        wav_b64 = base64.b64encode(buf.getvalue()).decode()
        duration_s = len(frames) * CHUNK_SIZE / SAMPLE_RATE
        resp = _api_post(
            "/api/voice/ambient",
            {"audio_base64": wav_b64, "panel_id": PANEL_ID, "duration_seconds": duration_s},
            timeout=30,
        )
        if resp.get("ok"):
            log.debug("Ambient segment transcribed: %r", resp.get("transcript", "")[:80])
    except Exception as exc:
        log.debug("Ambient segment submit failed: %s", exc)


def play_wake_beep() -> None:
    """Play a premium short two-tone wake confirmation chime."""
    if not WAKE_BEEP_ENABLED:
        return
    try:
        # Premium earcon: short up-chirp feel using two tones + tiny pause.
        seg_ms = max(50, WAKE_BEEP_DURATION_MS)
        tones = [(WAKE_BEEP_FREQ_HZ, seg_ms), (0, 28), (int(WAKE_BEEP_FREQ_HZ * 1.33), int(seg_ms * 0.92))]
        amp = max(0.0, min(1.0, WAKE_BEEP_VOLUME))
        frames = bytearray()
        for freq, dur_ms in tones:
            n_frames = max(1, int(SAMPLE_RATE * (dur_ms / 1000.0)))
            for i in range(n_frames):
                if freq == 0:
                    sample = 0
                else:
                    # Gentle envelope to avoid click pops.
                    t = i / max(1, n_frames - 1)
                    env = min(1.0, t * 18.0) * min(1.0, (1.0 - t) * 22.0)
                    sample = int(32767.0 * amp * env * math.sin(2.0 * math.pi * freq * (i / SAMPLE_RATE)))
                # Stereo duplicate (L/R) for USB speakerphones that reject mono playback.
                b = sample.to_bytes(2, byteorder="little", signed=True)
                frames.extend(b)
                frames.extend(b)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            fpath = f.name
        with wave.open(fpath, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(bytes(frames))
        _PLATFORM.play_file_blocking(fpath)
        os.unlink(fpath)
    except Exception as exc:
        log.warning("Wake beep failed: %s", exc)


def _notify_wake_background():
    """Fire-and-forget: tell Jetson about the wake event (UI update only)."""
    try:
        if VOICE_ROUTE_MODE in {"ha_bridge", "hybrid"}:
            _bridge_post("/voice/wake", {"panel_id": PANEL_ID, "source": "satellite_pi"}, timeout=3)
        else:
            _api_post("/api/voice/wake", {"panel_id": PANEL_ID}, timeout=3, retries=0)
    except Exception as exc:
        log.debug("Background wake notify failed (non-critical): %s", exc)


def _wake_panel_agent() -> None:
    """Fire-and-forget POST to the local panel agent so the screen wakes up."""
    if not _PLATFORM.has_panel_agent:
        return  # a virtual panel has no on-box agent; its screen is a browser tab
    try:
        requests.post(
            "http://127.0.0.1:8765/wake",
            json={"hold_s": 20},
            timeout=1.0,
        )
    except Exception as exc:
        log.debug("panel-agent wake failed: %s", exc)


def on_wake():
    """Called when wake word is detected.

    Everything here is fire-and-forget: the command is already being recorded from
    the still-open wake stream, so any blocking work (the chime spawns aplay and
    opens the ALSA device — hundreds of ms) would just delay capture. The chime now
    overlaps the start of the recording; a quiet ~260ms two-tone is far cheaper than
    deleting the words the user is saying. The chime is OFF by default (WAKE_CHIME_ON_WAKE=true restores it;
    WAKE_BEEP_ENABLED=false silences every beep).
    """
    log.info("Wake word detected! Notifying Jetson and waking screen...")
    if WAKE_CHIME_ON_WAKE:   # play_wake_beep() itself still honours WAKE_BEEP_ENABLED=false (silent)
        _wake_chime_done.clear()  # set again the moment the chime is over (post-wake window)

        def _chime() -> None:
            try:
                play_wake_beep()
            finally:
                _wake_chime_done.set()
        threading.Thread(target=_chime, daemon=True, name="wake-beep").start()
    threading.Thread(target=_wake_panel_agent, daemon=True, name="wake-screen").start()
    threading.Thread(target=_notify_wake_background, daemon=True, name="wake-notify").start()


def play_follow_up_beep() -> None:
    """Play a soft single-tone beep to signal follow-up listening is active."""
    try:
        freq = int(WAKE_BEEP_FREQ_HZ * 1.5)
        dur_ms = max(30, WAKE_BEEP_DURATION_MS // 2)
        amp = max(0.0, min(1.0, WAKE_BEEP_VOLUME * 0.6))
        n_frames = max(1, int(SAMPLE_RATE * (dur_ms / 1000.0)))
        frames = bytearray()
        for i in range(n_frames):
            t = i / max(1, n_frames - 1)
            env = min(1.0, t * 20.0) * min(1.0, (1.0 - t) * 20.0)
            sample = int(32767.0 * amp * env * math.sin(2.0 * math.pi * freq * (i / SAMPLE_RATE)))
            b = sample.to_bytes(2, byteorder="little", signed=True)
            frames.extend(b)
            frames.extend(b)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            fpath = f.name
        with wave.open(fpath, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(bytes(frames))
        _PLATFORM.play_file_blocking(fpath, timeout=3)
        os.unlink(fpath)
    except Exception as exc:
        log.debug("Follow-up beep failed: %s", exc)


def _muted_ms(frames: "list[bytes]", skip: int = 0) -> int:
    """Milliseconds of digital silence in ``frames[skip:]``: chunks whose every sample is within +-1. Room noise is
    ~8-18 and echo suppression 0-5 but never this flat unless the speakerphone muted its mic while it played
    something - the signature of words lost to our own output. Whole chunks only (80 ms resolution). Logged on
    every ``Recorded command`` line as ``muted=``."""
    n = 0
    for data in frames[skip:]:
        if data and int(np.abs(np.frombuffer(data, dtype=np.int16).astype(np.int32)).max()) <= 1:
            n += 1
    return int(round(n * CHUNK_SIZE * 1000.0 / SAMPLE_RATE))


def _frames_to_wav(pa: pyaudio.PyAudio, frames: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(pa.get_sample_size(pyaudio.paInt16))
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"".join(frames))
    return buf.getvalue()


# ── Long speech is one turn (see RECORD_SECONDS_HARD above) ──────────────────
# True when the most recent recording ended on its HARD cap with the speaker still
# mid-speech (set by every recorder at its end; _follow_up_listen clears it on entry).
_last_record_capped = False
# True when Zoe's previous streamed reply ended in a question — sent with a follow-up
# window's turn so the server never mistakes the user's ANSWER for side speech.
_prev_reply_asked = False


def _record_caps(hard_s: "float | None" = None) -> "tuple[int, int, int]":
    """The (soft, hard, snap) caps of one recording, in chunks."""
    hard = RECORD_SECONDS_HARD if hard_s is None else max(RECORD_SECONDS, hard_s)
    per_s = SAMPLE_RATE / float(CHUNK_SIZE)
    return int(RECORD_SECONDS * per_s), int(hard * per_s), int(RECORD_SNAP_S * per_s)


def _record_cap_stop(n_chunks: int, caps: "tuple[int, int, int]", endpointer: "_Endpointer") -> bool:
    """Whether a recording the endpointer has NOT closed must stop at the cap.

    Before the soft cap never. Between soft and hard only when the speaker has stopped
    flowing (room noise / a stuck mic must not stretch to the hard cap) AND the current
    chunk is not speech: a speaker who paused and resumed just before the cap has a low
    2 s speech ratio but is mid-word, and stopping there cuts the word. From the hard cap
    to hard+snap only at the first chunk that is not speech, so the cut lands in a pause.
    At hard+snap always.
    """
    soft, hard, snap = caps
    if n_chunks < soft:
        return False
    if n_chunks < hard:
        return not (endpointer.still_speaking(RECORD_STILL_SPEAKING_RATIO) or endpointer.mid_speech())
    if n_chunks < hard + snap:
        return not endpointer.mid_speech()
    return True


def _note_capture_end(stop_reason: str, n_chunks: int, caps: "tuple[int, int, int]",
                      endpointer: "_Endpointer") -> None:
    """Record whether this recording ended on the hard cap mid-speech, and log an overrun."""
    global _last_record_capped
    _last_record_capped = (stop_reason == "max_duration" and n_chunks >= caps[1]
                           and endpointer.mid_speech())
    if n_chunks > caps[0]:
        log.info("Recording ran past the %ds soft cap to %.1fs (stop=%s%s) - speaker still talking",
                 RECORD_SECONDS, n_chunks * _CHUNK_S, stop_reason,
                 ", mid-speech at the hard cap" if _last_record_capped else "")


def _merge_wavs(first: bytes, second: bytes, gap_s: float = _CONTINUE_GAP_S) -> bytes:
    """One WAV of ``first`` + a short silence + ``second``. A format mismatch (it cannot
    happen with this daemon's own recordings) returns ``first`` unchanged."""
    try:
        with wave.open(io.BytesIO(first), "rb") as a, wave.open(io.BytesIO(second), "rb") as b:
            params = a.getparams()
            if params[:3] != b.getparams()[:3]:
                log.warning("continuation merge skipped: WAV formats differ")
                return first
            pcm_a = a.readframes(a.getnframes())
            pcm_b = b.readframes(b.getnframes())
    except (wave.Error, EOFError):
        log.warning("continuation merge skipped: unreadable WAV")
        return first
    gap = b"\x00" * (int(gap_s * params.framerate) * params.sampwidth * params.nchannels)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(pcm_a + gap + pcm_b)
    return out.getvalue()


def _reply_is_question(reply: str) -> bool:
    return (reply or "").rstrip(" \t\r\n\"'”’)").endswith(("?", "？"))


def _gather_capped_continuation(pa: "pyaudio.PyAudio", wav: bytes) -> bytes:
    """The recording hit its HARD cap with the speaker mid-speech: do not send half a
    thought. Listen ZOE_CONTINUE_WINDOW_S for the rest and merge it, so the brain gets ONE
    turn (at most _CAP_MERGE_MAX merges - a monologue is bounded, not endless)."""
    merges = 0
    while _last_record_capped and merges < _CAP_MERGE_MAX and ZOE_CONTINUE_WINDOW_S > 0:
        log.info("Recording ended on the hard cap mid-speech - listening %.1fs for the rest "
                 "(merge %d/%d)", ZOE_CONTINUE_WINDOW_S, merges + 1, _CAP_MERGE_MAX)
        _recording_active.set()
        extra = _follow_up_listen(pa, window_s=ZOE_CONTINUE_WINDOW_S)
        if extra is None:
            break
        wav = _merge_wavs(wav, extra)
        merges += 1
    return wav


def _turn_with_monitor(pa: "pyaudio.PyAudio", wav: bytes, turn_fn, *, window: str = "",
                       **kw) -> "tuple[bool, bytes | None]":
    """Run one turn under a barge monitor -> (played_audio, barge_seed).

    This (1) merges a hard-cap continuation first, on either turn function, and (2) on the streaming turn honours
    the server's ``incomplete`` frame: the transcript ended on a continuation word, so the
    brain did not run; listen ZOE_CONTINUE_WINDOW_S for the speaker to resume and send ONE
    merged clip (or the original, if nobody does) marked ``continued`` so it is never held
    twice. The monitor is stopped before that listen - the Jabra cannot hold two input
    streams. ``window`` is "followup" / "conversation" for a no-wake-word window, "" else.
    """
    streaming = turn_fn is _do_single_turn_stream
    hold_ok = streaming and ZOE_CONTINUE_WINDOW_S > 0
    # A hard-cap continuation is merged on BOTH turn functions (ZOE_VOICE_STREAM=0 must not recreate the split);
    # only the server-driven incomplete-frame retry below needs the streaming turn.
    wav = _gather_capped_continuation(pa, wav)
    if window:
        kw["window"] = window   # BOTH turn functions: the blocking one is the stream's fallback and the ZOE_VOICE_STREAM=0 path
    held = False
    while True:
        _monitor = _BargeMonitor(pa)
        _monitor.start()
        try:
            call_kw = dict(kw)
            if hold_ok and not held:
                call_kw["can_continue"] = True
            if held:
                call_kw["continued"] = True
            played = turn_fn(pa, wav, **call_kw)
        finally:
            _monitor.stop()
        seed = _monitor.take_seed()
        if held or not (hold_ok and _last_turn_flags.get("incomplete")):
            return played, seed
        held = True
        # The held half was already speaker-scored; the merged retry reuses that claim
        # (re-scoring would append a second shadow row for one spoken turn).
        if "voice_claim" not in kw and "voice_claim" in _last_turn_flags:
            kw["voice_claim"] = _last_turn_flags["voice_claim"]
        elif "voice_claim" not in kw and _last_turn_flags.get("speaker_job") is not None:
            kw["voice_claim"] = _last_turn_flags["speaker_job"].wait()   # the late claim (SPEAKER_ID_ASYNC)
        log.info("Turn held: transcript ends mid-clause - listening %.1fs for the rest",
                 ZOE_CONTINUE_WINDOW_S)
        _recording_active.set()
        extra = _follow_up_listen(pa, window_s=ZOE_CONTINUE_WINDOW_S)
        if extra is not None:
            wav = _merge_wavs(wav, extra)
            log.info("Continuation merged: one turn of %.1fs", (len(wav) - 44) / (2.0 * SAMPLE_RATE))
        else:
            log.info("No continuation - sending the held clip as is")


def record_command(pa: pyaudio.PyAudio, stream=None, speculation: "_SpeculativeTurn | None" = None) -> bytes | None:
    """Record audio until silence or max duration.

    ``speculation`` (B1.1, flag-gated) receives the audio-so-far at the
    endpointer's FIRST verdict via ``fire()`` while recording continues on the
    same stream; when the recording closes it learns whether speech resumed.

    When ``stream`` is given, record from that ALREADY-OPEN mic stream (the
    always-on wake stream) and leave closing it to the caller — the no-dead-air
    path. Closing the wake stream, playing the chime and opening a fresh stream
    took several hundred ms, and every word spoken in that window was silently
    dropped: "Hey Zoe, what's my name?" reached STT as "My name.". Recording
    straight from the open stream keeps the capture contiguous with the pre-roll,
    so a command spoken in one breath with the wake word survives intact.

    ``stream=None`` keeps the open-my-own-stream behaviour used by the follow-up
    windows, which run after the wake stream is closed for the turn.
    """
    log.info("Recording command (max %ds, up to %ds while still speaking)...",
             RECORD_SECONDS, RECORD_SECONDS_HARD)
    owns_stream = stream is None
    if owns_stream:
        kw: dict = dict(
            format=pyaudio.paInt16,
            channels=1,
            rate=SAMPLE_RATE,
            input=True,
            frames_per_buffer=CHUNK_SIZE,
        )
        if _INPUT_DEVICE_INDEX is not None:
            kw["input_device_index"] = _INPUT_DEVICE_INDEX
        _release_mic_handoff()
        for attempt in range(1, 6):
            try:
                stream = pa.open(**kw)
                break
            except OSError as exc:
                # USB speakerphones can report transient busy/unavailable right after wake playback.
                if attempt == 5:
                    log.error("Could not open mic stream for command recording: %s", exc)
                    return None
                wait_s = 0.15 * attempt
                log.warning("Mic open failed (%s), retrying in %.2fs [%d/5]...", exc, wait_s, attempt)
                time.sleep(wait_s)
    frames = list(_PREROLL)  # prepend pre-roll so the start of speech is kept
    n_pre = len(frames)
    uploader = _start_stt_stream(frames)
    # The wake recording's no-speech window starts when the chime + echo suppression
    # end (POST_WAKE_NO_SPEECH_S); 0 keeps the legacy SILENCE_TIMEOUT_S-from-start.
    if POST_WAKE_NO_SPEECH_S > 0:
        endpointer = _Endpointer(no_speech_s=POST_WAKE_NO_SPEECH_S, listen_gate=_PostWakeGate())
    else:
        endpointer = _Endpointer()
    stop_reason = "max_duration"
    caps = _record_caps()
    n_read = 0
    t_close = None
    for _ in range(caps[1] + caps[2]):
        data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
        frames.append(data)
        n_read += 1
        if uploader is not None:
            uploader.push(data)
        if endpointer.push(data, len(frames)):
            t_close = _fs_now()  # the committed close: the first-sound instrument's zero
            stop_reason = "silence"
            break
        if speculation is not None and endpointer.speculative_ready(len(frames)):
            speculation.fire(_frames_to_wav(pa, frames))
        if _record_cap_stop(n_read, caps, endpointer):
            break
    _stamp_close(t_close, endpointer, stop_reason, frames, n_pre)
    _note_capture_end(stop_reason, n_read, caps, endpointer)
    if owns_stream:
        stream.stop_stream()
        stream.close()
    if speculation is not None:
        speculation.recording_closed(resumed=endpointer.resumed_after_speculation)
    duration_s = len(frames) * CHUNK_SIZE / float(SAMPLE_RATE)
    log.info(
        "Recorded command: duration=%.2fs chunks=%d stop=%s endpoint=%s tail=%s close=%s muted=%dms",
        duration_s, len(frames), stop_reason, endpointer.mode, endpointer.tail_rule or "-",
        endpointer.close_rule(), _muted_ms(frames, n_pre),
    )
    too_short = len(frames) < int(0.3 * SAMPLE_RATE / CHUNK_SIZE)
    _finish_stt_stream(uploader, keep=not too_short)
    if too_short:
        log.info("Command too short, ignoring.")
        return None
    return _frames_to_wav(pa, frames)


def stt_on_jetson(wav_bytes: bytes) -> str:
    """Send WAV to Jetson Whisper endpoint; return transcript."""
    b64 = base64.b64encode(wav_bytes).decode()
    resp = _api_post("/api/voice/transcribe", {"audio_base64": b64, "panel_id": PANEL_ID})
    return str(resp.get("text", "")).strip()


# The only VOICE_IGNORE_TRANSCRIPTS entries still treated as junk while Zoe is waiting for an answer: sounds, not words.
_NON_WORD_FILLERS = frozenset({"hmm", "hm", "um", "uh", "er", "erm", "ah", "eh"})


def _answering_window(window: str = "") -> bool:
    """True when the user is replying to Zoe rather than waking her: a no-wake-word follow-up / conversation window, or
    Zoe's last spoken reply was a question ("Hey Zoe, yes" after the window closed)."""
    return window in ("followup", "conversation") or bool(_prev_reply_asked)


def _is_junk_transcript(text: str, *, answering: bool = False) -> bool:
    """Filter STT garbage common on silence or speakerphone TTS bleed.

    ``VOICE_IGNORE_TRANSCRIPTS`` (yes/no/okay/thanks...) is WAKE-TIME noise only. When ``answering`` (see
    ``_answering_window``) a short answer is the reply Zoe asked for - 2026-11-03: Zoe asked a question, the owner said
    "Yes.", and this filter ended the follow-up chain. Only non-word fillers and the structural checks still apply then.
    """
    s = text.strip().lower()
    if len(s) < 2:
        return True
    # Strip trailing punctuation from short single-word hallucinations
    s2 = s.rstrip(".!?…")
    if answering:
        if s2 in VOICE_IGNORE_TRANSCRIPTS and s2 in _NON_WORD_FILLERS:
            return True
    elif s in VOICE_IGNORE_TRANSCRIPTS or s2 in VOICE_IGNORE_TRANSCRIPTS:
        return True
    # Repeated short tokens ("you you you", "okay okay ...") are common noise hallucinations.
    toks = [t for t in re.findall(r"[a-z']+", s2) if t]
    if len(toks) >= 4 and len(set(toks)) == 1 and len(toks[0]) <= 5:
        return True
    return False


def _espeak_local(text: str) -> None:
    """Speak a short phrase locally (espeak-ng on the Pi, say on a Mac) as an emergency fallback."""
    try:
        cmd = _PLATFORM.local_tts_cmd(text)
        subprocess.run(cmd, check=False, timeout=10)
    except FileNotFoundError:
        log.debug("%s not installed; local TTS fallback unavailable", _PLATFORM.local_tts_cmd("")[0])
    except Exception as exc:
        log.debug("espeak-ng fallback failed: %s", exc)


# ── Speaker-ID profile cache (local matching) ────────────────────────────────
# The Jetson stays storage+policy only: this daemon pulls consented profile
# embeddings from GET /api/voice/profiles/sync, cosine-matches locally, and
# sends only a {voice_user_id, voice_score} CLAIM per turn — the server applies
# its own threshold (a panel can claim, never decide). Cache persists to disk
# (0600 — it holds biometric embeddings) so a server outage doesn't blind us.
_PROFILE_CACHE_PATH = os.path.expanduser("~/.zoe-voice/speaker_profiles.json")
_PROFILE_SYNC_TTL_S = float(os.environ.get("SPEAKER_ID_SYNC_TTL_S", "3600"))
_profile_cache: dict = {"fetched_at": 0.0, "profiles": [], "syncing": False}
_profile_cache_lock = threading.Lock()


def _load_profile_cache_from_disk() -> None:
    try:
        with open(_PROFILE_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("profiles"), list):
            with _profile_cache_lock:
                # fetched_at stays 0 so the first sync still refreshes.
                _profile_cache["profiles"] = data["profiles"]
                _profile_cache["guests"] = data.get("guests") if isinstance(data.get("guests"), list) else []
            log.info("Speaker profiles loaded from disk: %d", len(data["profiles"]))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.debug("speaker profile cache load failed: %s", exc)


def _sync_request_extras() -> dict:
    """Extra ``requests.get`` kwargs for the profile sync. Default mode: NONE - the request is byte-identical to what it always was.
    ``dual`` / ``resnet34``: ``?models=`` names the embedding spaces this panel can match, so the server never hands it a vector
    from a space it does not know (a panel that names nothing is served Resemblyzer profiles only)."""
    if SPEAKER_MODEL == "resemblyzer" or _rn34 is None:
        return dict()
    wanted = [_rn34.MODEL_ID] if SPEAKER_MODEL == "resnet34" else [LEGACY_SPEAKER_MODEL_ID, _rn34.MODEL_ID]
    return dict(params=dict(models=",".join(wanted)))


def _sync_speaker_profiles(force: bool = False) -> None:
    """Refresh the local profile cache from the server (TTL-gated).

    The `syncing` flag makes TTL expiry single-flight: when many concurrent
    turns cross the TTL together, only the first fetches — the rest keep
    matching against the (still valid) cached profiles.
    """
    with _profile_cache_lock:
        fresh = (time.time() - _profile_cache["fetched_at"]) < _PROFILE_SYNC_TTL_S
        if (fresh and not force) or _profile_cache["syncing"]:
            return
        _profile_cache["syncing"] = True
    try:
        r = _zoe_http().get(
            f"{ZOE_URL}/api/voice/profiles/sync",
            headers=_headers, timeout=10, verify=VERIFY_SSL, **_sync_request_extras(),
        )
        r.raise_for_status()
        data = r.json()
        profiles = data.get("profiles") or []
        # NAMED GUESTS (server ZOE_NAMED_GUESTS; absent = none): scored beside the members, sent as a SEPARATE guest field -
        # a guest is never a member claim (the server never gives a guest member scope).
        guests = data.get("guests") if isinstance(data.get("guests"), list) else []
        with _profile_cache_lock:
            _profile_cache["fetched_at"] = time.time()
            _profile_cache["profiles"] = profiles
            _profile_cache["guests"] = guests
            _profile_cache["learn_unknown"] = bool(data.get("learn_unknown"))
        try:
            os.makedirs(os.path.dirname(_PROFILE_CACHE_PATH), mode=0o700, exist_ok=True)
            fd = os.open(_PROFILE_CACHE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"profiles": profiles, "guests": guests} if guests else {"profiles": profiles}, f)
        except Exception as exc:
            log.debug("speaker profile cache persist failed: %s", exc)
        log.info("Speaker profiles synced: %d", len(profiles))
    except Exception as exc:
        with _profile_cache_lock:
            cached_count = len(_profile_cache["profiles"])
        log.debug("speaker profile sync failed (keeping cached %d): %s",
                  cached_count, exc)
    finally:
        with _profile_cache_lock:
            _profile_cache["syncing"] = False


# Where the last claim on THIS thread came from: "local" (cosine match against
# the synced profile cache) or "server" (the /api/voice/identify fallback).
# n_profiles describes the LOCAL cache, so it is meaningless — and actively
# misleading — for a server-derived claim, which is scored against a profile set
# this process never saw. Thread-local because turns can overlap.
_claim_ctx = threading.local()


def _match_speaker_local(embedding) -> tuple[str, float] | None:
    """Cosine-match an embedding against the cached profiles.

    Returns (user_id, score) for the best match, or None when no profiles are
    cached. The ACCEPTANCE decision is the server's — we always send the best
    claim with its raw score.
    """
    import base64 as _b64
    import numpy as _np

    with _profile_cache_lock:
        profiles = list(_profile_cache["profiles"])
    if not profiles:
        return None
    best_user, best_score = None, -1.0
    compared = 0
    for p in profiles:
        uid = p.get("user_id")
        if not uid:
            continue
        if (p.get("model_id") or "").strip() not in ("", LEGACY_SPEAKER_MODEL_ID):
            continue  # another model's space (ResNet34 is 256-d too): never scored against a Resemblyzer embedding
        try:
            ref = _np.frombuffer(_b64.b64decode(p["embedding_base64"]), dtype=_np.float32)
            if ref.shape != _np.shape(embedding):
                continue  # model-version mismatch — skip this row, keep the rest
            denom = float(_np.linalg.norm(embedding) * _np.linalg.norm(ref))
            if denom <= 0:
                continue
            score = float(_np.dot(embedding, ref) / denom)
        except Exception:
            continue  # one bad row must never cost the whole turn's speaker ID
        compared += 1
        if score > best_score:
            best_user, best_score = uid, score
    # Malformed/zero-norm/dimension-mismatched rows were SKIPPED above — the
    # shadow row must report how many profiles the score was actually chosen
    # from, not the raw cache length.
    _claim_ctx.n_compared = compared
    if best_user is None:
        return None
    return best_user, best_score


def _speaker_id_warmup() -> None:
    """Warm the FULL speaker-ID pipeline (encoder load + preprocess + embed).

    The first preprocess_wav call pays ~2.5s of librosa/numba JIT on the Pi,
    which otherwise lands on the user's first spoken turn. Runs one embed on
    1s of low-amplitude noise — not silence, which preprocess_wav VAD-trims
    to nothing so embed_utterance would raise before the embed JIT runs.
    Best-effort: never raises, never leaves a temp file behind.
    """
    encoder = _get_voice_encoder()
    if encoder is None:
        return
    warm_path = None
    try:
        import tempfile as _tmp, wave as _wave
        from resemblyzer import preprocess_wav  # type: ignore

        with _tmp.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            warm_path = f.name
        with _wave.open(warm_path, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            rng = np.random.default_rng(0)
            w.writeframes((rng.standard_normal(16000) * 300).astype(np.int16).tobytes())
        encoder.embed_utterance(preprocess_wav(warm_path))
        log.info("Speaker-ID pipeline warmed (JIT done).")
    except Exception as exc:
        log.debug("speaker-ID warmup embed failed: %s", exc)
    finally:
        if warm_path is not None:
            try:
                os.unlink(warm_path)
            except OSError:
                pass


def _score_resnet34(wav_bytes: bytes) -> dict:
    """Embed one turn with ResNet34 and match it against the synced ResNet34 profiles. NEVER raises, never touches the claim state.

    ``source``: ``local`` (scored) | ``no_profiles`` (nobody enrolled in this model yet - NOT a verdict) | ``encoder_unavailable``
    (refused / missing) | ``error``. Scored results carry the length ``group``, its ``threshold`` and the would-be ``accept``
    (informational on the panel: the server decides every claim), plus ``ms`` - the whole added cost of this model for the turn.
    ``_vec`` (the centred embedding, for the adaptation offer) is stripped before anything is logged."""
    out: dict = dict(model_id=getattr(_rn34, "MODEL_ID", "wespeaker_resnet34"), source=None, user_id=None, score=None)
    try:
        emb = _get_rn34()
        if emb is None:
            out["source"] = "encoder_unavailable"
            return out
        t0 = time.perf_counter()
        vec, seconds = emb.embed_wav(wav_bytes)
        out["seconds"] = round(float(seconds), 2)
        if vec is None:
            out["source"] = "error"
            return out
        _sync_speaker_profiles()
        with _profile_cache_lock:
            profiles = list(_profile_cache["profiles"])
        user, score, compared = _rn34.match_profiles(vec, profiles, _rn34.MODEL_ID)
        out.update(n_compared=compared, ms=round((time.perf_counter() - t0) * 1e3, 1))
        if user is None:
            out["source"] = "no_profiles"
            return out
        out.update(_rn34.decision(score, seconds))
        out.update(source="local", user_id=user, score=score, _vec=vec)
    except Exception as exc:  # noqa: BLE001
        out["source"] = "error"
        log.warning("ResNet34 speaker scoring failed: %s", exc)
    return out


def _public_score(result: dict) -> dict:
    """``_score_resnet34``'s result without the embedding, rounded for the JSONL row (metadata only - never a vector)."""
    out = dict((k, v) for k, v in result.items() if not k.startswith("_"))
    if isinstance(out.get("score"), float):
        out["score"] = round(out["score"], 4)
    return out


def _identify_speaker_resnet34(wav_bytes: bytes):
    """The ACTING path when ``ZOE_SPEAKER_MODEL=resnet34``: the same contract as ``_identify_speaker_from_wav`` (a claim, or None,
    with ``_claim_ctx.source`` saying why) but scored in ResNet34 space. No profile of this model cached = ``no_profiles`` = no
    claim and no verdict (today's behaviour for an unknown speaker), never a 'nobody matched' that would treat a member who has
    not re-enrolled as a guest."""
    _claim_ctx.source = None
    _claim_ctx.rn34 = None
    r = _score_resnet34(wav_bytes)
    _claim_ctx.source = r.get("source")
    _claim_ctx.n_compared = r.get("n_compared")
    _claim_ctx.rn34 = dict((k, r[k]) for k in ("seconds", "group", "threshold", "accept", "ms") if k in r)
    if r.get("source") != "local":
        return None
    claim = _Claim(r["user_id"], r["score"], r["model_id"], r["seconds"])
    claim.guest = _match_guest_local(r["_vec"], r["model_id"])
    with _profile_cache_lock:
        learn = bool(_profile_cache.get("learn_unknown"))
    claim.vec = r["_vec"] if learn else None    # the server asked for unmatched turns' embeddings (passive guests); never audio
    if claim.guest is not None and claim.guest[1] > r["score"]:
        # The voice is closer to a named guest than to the member: never offered to adapt the MEMBER's profile with it.
        return claim
    _adapt_offer(r["user_id"], r["score"], r["_vec"], r["seconds"], model_id=r["model_id"])
    return claim


def _match_guest_local(vec, model_id: str):
    """Best ``(guest_id, score)`` over the synced named-guest profiles of THIS model, or None (no guests / no match). Never raises."""
    try:
        with _profile_cache_lock:
            guests = list(_profile_cache.get("guests") or [])
        if not guests or _rn34 is None:
            return None
        rows = [dict(user_id=g.get("guest_id"), embedding_base64=g.get("embedding_base64"), model_id=g.get("model_id"))
                for g in guests if isinstance(g, dict)]
        gid, score, _n = _rn34.match_profiles(vec, rows, model_id)
        return (str(gid), float(score)) if gid and score is not None and math.isfinite(float(score)) else None
    except Exception as exc:  # noqa: BLE001 - a guest score must never cost the member claim
        log.debug("guest scoring failed: %s", exc)
        return None


def _identify_speaker_from_wav(wav_bytes: bytes) -> tuple[str, float] | None:
    """Compute a resemblyzer embedding and identify the speaker.

    Matches locally against the synced profile cache (preferred — keeps the
    Jetson model-free) and falls back to POST /api/voice/identify when no
    profiles are cached (older server / first run). Returns (user_id, score);
    the remote fallback reports the server's confidence. None when speaker ID
    is disabled, resemblyzer is unavailable, or nothing matched.
    """
    _claim_ctx.source = None
    if not SPEAKER_ID_ENABLED:
        return None
    if SPEAKER_MODEL == "resnet34":
        return _identify_speaker_resnet34(wav_bytes)
    encoder = _get_voice_encoder()
    if encoder is None:
        # NOT a no-match: nothing was scored. Recorded distinctly so a shadow
        # week run on a panel missing resemblyzer produces rows that say so,
        # instead of a file full of null user_ids that reads as "never matched".
        _claim_ctx.source = "encoder_unavailable"
        return None
    try:
        from resemblyzer import preprocess_wav  # type: ignore
        import tempfile as _tmp, os as _os, base64 as _b64, numpy as _np

        with _tmp.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav_bytes)
            wav_path = f.name
        try:
            wav = preprocess_wav(wav_path)
            embedding = encoder.embed_utterance(wav)
            speech_s = float(len(wav)) / 16000.0   # VAD-trimmed speech at resemblyzer's 16 kHz (adaptation offer)
        finally:
            try:
                _os.unlink(wav_path)
            except OSError:
                pass

        _sync_speaker_profiles()
        local = _match_speaker_local(embedding)
        if local is not None:
            _claim_ctx.source = "local"
            _adapt_offer(local[0], local[1], embedding, speech_s)   # flag-dark; never raises, never blocks
            return local

        emb_bytes = embedding.astype(_np.float32).tobytes()
        emb_b64 = _b64.b64encode(emb_bytes).decode()
        resp = _api_post("/api/voice/identify", {"embedding_base64": emb_b64}, timeout=5)
        # _api_post swallows transport/HTTP failures into {"ok": False, ...}
        # instead of raising, so "the call returned" does NOT mean "the server
        # scored the turn". Only a response carrying the identify shape earns
        # source='server'; a swallowed failure is an ERROR row, or the FA/FR
        # review would read a week of dead panel->server calls as no-matches.
        if "identified" not in resp:
            _claim_ctx.source = "error"
            log.warning("Speaker ID identify failed: %s", resp.get("error") or resp)
            return None
        _claim_ctx.source = "server"
        if resp.get("identified"):
            uid = resp.get("user_id")
            if not uid:
                return None  # legacy server echoed identified without a user
            try:
                conf = float(resp.get("confidence") or 1.0)
                if not math.isfinite(conf):
                    raise ValueError("non-finite confidence")
            except (TypeError, ValueError):
                # A malformed confidence is a MALFORMED RESPONSE, not a server
                # score — letting the generic handler keep source='server' here
                # would count it as a scored turn in the FA/FR review.
                _claim_ctx.source = "error"
                log.warning("Speaker ID identify returned malformed confidence: %r",
                            resp.get("confidence"))
                return None
            return uid, conf
        return None
    except ImportError:
        # resemblyzer import failed mid-path — same class as encoder_unavailable.
        _claim_ctx.source = "encoder_unavailable"
        return None
    except Exception as exc:
        # The attempt ERRORED (network to /api/voice/identify, a garbled server
        # response, ...). Recorded distinctly rather than as null: null means
        # "never attempted" (speaker ID disabled), and folding errors into it
        # would let a week of failing lookups read as ordinary unscored turns in
        # the FA/FR review. If the server had already answered, keep "server".
        if getattr(_claim_ctx, "source", None) != "server":
            _claim_ctx.source = "error"
        log.warning("Speaker ID failed: %s", exc)
        return None


# ── Speaker-profile adaptation offer (flag-dark; policy lives on the server) ─────────────────────────────────
# The daemon already holds each turn's embedding. When SPEAKER_ADAPT_SEND is on, a turn that looks high-certainty
# (cheap pre-filter below - the server re-checks EVERYTHING and is the authority) is offered to
# POST /api/voice/adapt as {voice_user_id, voice_score, embedding_base64, speech_s, corroboration}. The embedding
# is a 256-float vector; AUDIO NEVER LEAVES THE PANEL. The server decides (ZOE_SPEAKER_ADAPT=off|shadow|on) and the
# normal profile sync carries an adapted profile back. Off by default: with SPEAKER_ADAPT_SEND unset nothing is sent.
SPEAKER_ADAPT_SEND = os.environ.get("SPEAKER_ADAPT_SEND", "").strip().lower() in ("1", "true", "yes", "on")
SPEAKER_ADAPT_MIN_SCORE = float(os.environ.get("SPEAKER_ADAPT_MIN_SCORE", "0.85") or 0.85)
SPEAKER_ADAPT_MIN_SPEECH_S = float(os.environ.get("SPEAKER_ADAPT_MIN_SPEECH_S", "2.0") or 2.0)
SPEAKER_ADAPT_MIN_GAP_S = float(os.environ.get("SPEAKER_ADAPT_MIN_GAP_S", "60") or 60)
_adapt_last_sent = 0.0
_adapt_lock = threading.Lock()


def _adapt_should_offer(score: float, speech_s: float, now: float, last_sent: float, min_score: float | None = None) -> bool:
    """Cheap local pre-filter so the panel does not POST an embedding for every turn. ``min_score`` is the acting model's own
    bar (ResNet34's cosines live on a different scale from Resemblyzer's 0.85)."""
    return (
        math.isfinite(score) and score >= (SPEAKER_ADAPT_MIN_SCORE if min_score is None else min_score)
        and math.isfinite(speech_s) and speech_s >= SPEAKER_ADAPT_MIN_SPEECH_S
        and (now - last_sent) >= SPEAKER_ADAPT_MIN_GAP_S
    )


def _adapt_post(user_id: str, score: float, emb_b64: str, speech_s: float, model_id: str | None = None) -> None:
    try:
        body = dict(voice_user_id=user_id, voice_score=round(float(score), 4), embedding_base64=emb_b64,
                    speech_s=round(float(speech_s), 2), corroboration=dict())
        if model_id and model_id != LEGACY_SPEAKER_MODEL_ID:
            body["model_id"] = model_id      # the server adapts the profile of THAT model and no other
        resp = _api_post("/api/voice/adapt", body, timeout=5, retries=0)
        reason = resp.get("reason") if isinstance(resp, dict) else None
        if isinstance(resp, dict) and (resp.get("applied") or resp.get("would_apply")):
            log.info("Speaker adaptation: %s (mode=%s)", reason, resp.get("mode"))
        else:
            log.debug("Speaker adaptation offer not applied: %s", reason or resp)
    except Exception as exc:   # an offer must never cost a turn
        log.debug("Speaker adaptation offer failed: %s", exc)


def _adapt_offer(user_id: str, score: float, embedding, speech_s: float, model_id: str | None = None) -> None:
    """Offer one locally-matched turn for adaptation. Off-thread, fire-and-forget, never raises. Only the ACTING model is ever
    offered (a ResNet34 shadow score in ``dual`` is never adapted); its pre-filter bar is its own (``SPEAKER_ADAPT_RESNET34_MIN_SCORE``)."""
    global _adapt_last_sent
    if not SPEAKER_ADAPT_SEND:
        return
    try:
        now = time.time()
        min_score = None
        if model_id and model_id != LEGACY_SPEAKER_MODEL_ID:
            min_score = float(os.environ.get("SPEAKER_ADAPT_RESNET34_MIN_SCORE", "") or getattr(_rn34, "ADAPT_MIN_SCORE", 0.342))
        with _adapt_lock:
            if not _adapt_should_offer(float(score), float(speech_s), now, _adapt_last_sent, min_score):
                return
            _adapt_last_sent = now
        import base64 as _b64, numpy as _np
        emb_b64 = _b64.b64encode(_np.asarray(embedding, dtype=_np.float32).tobytes()).decode()
        args = (user_id, score, emb_b64, speech_s) + ((model_id,) if model_id and model_id != LEGACY_SPEAKER_MODEL_ID else ())
        threading.Thread(target=_adapt_post, args=args, daemon=True, name="speaker-adapt").start()
    except Exception as exc:
        log.debug("Speaker adaptation offer skipped: %s", exc)


# Distinguishes "caller did not score this turn" from a scored no-match (None).
_CLAIM_UNSET = object()

_shadow_log_lock = threading.Lock()

# The row handle is (boot, seq), NOT a global sequence recovered from the log.
#
# Deriving the handle by re-reading the file was the wrong shape: every failure
# mode of that read — a torn tail hiding its own seq, invalid UTF-8, a transient
# OSError — silently restarted the counter and reused handles that are already
# on disk, which is precisely the ambiguity the operator review cannot tolerate.
# A per-process token makes uniqueness structural instead of recovered: `boot`
# is fresh for each daemon start, `seq` counts within that start, so no read of
# the existing file is required and no read failure can cause a collision.
# Labelling is unaffected — the operator labels the (boot, seq) pair.
_SHADOW_BOOT_ID = uuid.uuid4().hex[:8]
_shadow_seq = itertools.count(1)



def _needs_leading_newline(path: str) -> bool:
    """True when `path` is non-empty and its last byte is not a newline.

    Signals a torn tail: the previous append never finished. Any error here
    answers False — a missing separator is recoverable, a crashed turn is not.
    """
    try:
        if os.path.getsize(path) == 0:
            return False
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except (OSError, ValueError):
        return False


def _record_speaker_shadow(claim: tuple[str, float] | None, secondary: dict | None = None, role: str | None = None) -> bool:
    """Append one W5 shadow-week metrics row (JSONL) for FA/FR analysis.

    Rows carry {boot, seq, ts, panel_id, user_id, score, n_profiles, source, truth} — metadata ONLY, never audio bytes or embeddings, per
    docs/knowledge/biometric-retention-policy.md. A write failure must never
    cost the turn.

    The daemon cannot know who ACTUALLY spoke, so a row is a prediction, not a
    labelled outcome: `truth` is an empty slot the operator fills during the
    shadow-week review (see docs/architecture/panel-identity-plan.md). Without
    it FA/FR cannot be computed — `(boot, seq)` gives each row a stable handle to
    label, and `n_profiles` pins how many enrolled voices the score was chosen
    from, so a mid-week enrollment doesn't silently change what the score means.
    """
    # n_profiles describes the LOCAL cache. A claim resolved by the server
    # fallback was scored against a profile set this process never saw, so
    # reporting the local count there would state something untrue about how the
    # score was reached. Record the source and leave the count null instead.
    source = getattr(_claim_ctx, "source", None)
    if source == "local":
        # Prefer the count of rows actually COMPARED (skips excluded); fall
        # back to cache length only if the matcher never ran.
        n_profiles = getattr(_claim_ctx, "n_compared", None)
        if n_profiles is None:
            with _profile_cache_lock:
                n_profiles = len(_profile_cache["profiles"])
    else:
        n_profiles = None
    try:
        parent = os.path.dirname(SPEAKER_ID_SHADOW_LOG)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # seq is allocated AND written inside one critical section: allocating
        # outside it would let two turns interleave and land out of order.
        with _shadow_log_lock:
            row = {
                "boot": _SHADOW_BOOT_ID,
                "seq": next(_shadow_seq),
                "ts": time.time(),
                "panel_id": PANEL_ID,
                "user_id": claim[0] if claim else None,
                "score": claim[1] if claim else None,   # RAW: rounding near the threshold can flip the reconstructed accept/reject
                "n_profiles": n_profiles,   # local cache size; null for server claims
                "source": source,           # "local" | "server" | "encoder_unavailable" | "error" | null (never attempted)
                "truth": None,  # operator-filled ground truth; null until reviewed
            }
            if SPEAKER_MODEL != "resemblyzer":
                # Default mode writes exactly the rows it always did. Otherwise the row names the model that ACTED
                # (``model_id``) and, in ``dual``, carries the other model's whole decision beside it - one row per turn,
                # so the operator labels ``truth`` once and compares both models on it.
                row["model_id"] = _acting_model_id()
                row.update(getattr(_claim_ctx, "rn34", None) or dict())
                if secondary:
                    row["secondary"] = secondary
                if role:
                    row["role"] = role
            # Heal a torn tail before appending. If a previous write was cut
            # short (power loss, SIGKILL) the file can end without a newline;
            # appending straight onto it would fuse the partial record and the
            # new one into a single malformed line, costing the analysis BOTH
            # rows. A leading newline keeps every row independently parseable —
            # the torn one stays skippable on its own line, the new one lands
            # clean. (Handle uniqueness no longer depends on this: see
            # _SHADOW_BOOT_ID.)
            # 0600, regardless of umask: rows are biometric PREDICTIONS
            # (who spoke, when, at what confidence) — no other local account
            # has any business reading them.
            def _open_private_append():
                fd = os.open(SPEAKER_ID_SHADOW_LOG,
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                # os.open's mode only applies at CREATION — a log left 0644 by
                # the earlier writer stays world-readable without this.
                os.fchmod(fd, 0o600)
                return os.fdopen(fd, "a", encoding="utf-8")
            if _needs_leading_newline(SPEAKER_ID_SHADOW_LOG):
                with _open_private_append() as f:
                    f.write("\n")
            with _open_private_append() as f:
                f.write(json.dumps(row) + "\n")
        return True
    except Exception as exc:
        # Still never costs the turn — but the caller must not then claim the
        # turn was logged. A journal line saying "logged" for a row that was
        # never written over-counts scored turns in the W5 review.
        log.warning("speaker shadow metrics write failed: %s", exc)
        return False


#: `_claim_ctx.source` values that mean the turn was actually SCORED against the
#: household profiles (as opposed to "error" / "encoder_unavailable" / never attempted).
_SCORED_SOURCES = frozenset({"local", "server"})
#: What a non-shadow, scored, nobody-matched turn hands back instead of None. Falsy
#: and empty, so a caller that only asks `if claim:` is unchanged; only
#: `_speaker_field` tells it apart from "the gate did not run".
SCORED_NO_MATCH: tuple = ()


def _start_secondary_only(wav_bytes: bytes) -> None:
    """``dual`` with shadow mode OFF: score ResNet34 on its own daemon thread and append a ``role=secondary`` row."""
    def _run() -> None:
        try:
            _record_speaker_shadow(None, secondary=_public_score(_score_resnet34(wav_bytes)), role="secondary")
        except Exception as exc:  # noqa: BLE001
            log.warning("Speaker ID (dual): secondary scoring failed: %s", exc)

    try:
        threading.Thread(target=_run, daemon=True, name="speaker-secondary").start()
    except Exception as exc:  # noqa: BLE001
        log.warning("Speaker ID (dual): secondary scorer failed to start: %s", exc)


def _speaker_claim_for_turn(wav_bytes: bytes) -> tuple[str, float] | None:
    """Identify the speaker for one turn, honouring W5 shadow mode.

    Returns the claim to ATTACH to the turn payload. While SPEAKER_ID_SHADOW is
    on (the default), identity is scored + logged — journal line + JSONL
    metrics row — but None is returned, so the server never receives (and can
    never act on) the claim: shadow-before-acting, the W5 gate.
    """
    if not SPEAKER_ID_ENABLED:
        return None
    claim = _identify_speaker_from_wav(wav_bytes)
    secondary = None
    if SPEAKER_MODEL == "dual":
        if SPEAKER_ID_SHADOW:
            # This runs on the background scorer thread already, so ResNet34 adds NOTHING to the turn's latency.
            secondary = _public_score(_score_resnet34(wav_bytes))
        else:
            # Acting inline: the claim must exist before the POST, so the shadow model is scored on its OWN thread and logged
            # as its own row - it never delays the reply.
            _start_secondary_only(wav_bytes)
    if SPEAKER_ID_SHADOW:
        source = getattr(_claim_ctx, "source", None)
        logged = _record_speaker_shadow(claim, secondary=secondary)
        # NOTHING below may raise. The row is already on disk, and the stream
        # path's `except: pass` would leave voice_claim at the sentinel — so its
        # fallback would re-score and write a SECOND row for one spoken turn,
        # breaking the one-turn-one-row contract. Journal formatting is not
        # worth that, so it is contained.
        try:
            # "logged" is a claim about the artifact, so only say it when the row
            # actually landed — otherwise the journal and the metrics file
            # disagree and the FA/FR review silently over-counts.
            state = "logged" if logged else "NOT logged (metrics write failed)"
            if claim:
                log.info("Speaker ID (shadow): %s (%.3f) — %s, not acted on",
                         claim[0], claim[1], state)
            elif source == "error":
                # The identify ATTEMPT failed (network/auth/malformed response)
                # — logging "no match" here would hide a broken panel<->server
                # path behind what reads as a scored result.
                log.warning(
                    "Speaker ID (shadow): identify ERROR — recorded as error, "
                    "not scored; %s, not acted on", state,
                )
            elif source == "encoder_unavailable":
                # NOT a scored non-match: nothing was embedded. Saying "no match"
                # here would read as a real result and undermine the whole point
                # of distinguishing the two during the shadow-week review.
                log.warning(
                    "Speaker ID (shadow): NOT SCORED — resemblyzer unavailable "
                    "(no encoder); %s, not acted on", state,
                )
            else:
                log.info("Speaker ID (shadow): no match — %s, not acted on", state)
            if secondary:
                log.info("Speaker ID (dual, ResNet34): %s score=%s accept=%s source=%s %sms — not acted on",
                         secondary.get("user_id"), secondary.get("score"), secondary.get("accept"),
                         secondary.get("source"), secondary.get("ms"))
        except Exception as exc:  # journal formatting must never cost a row
            log.debug("shadow journal line failed (row already written): %s", exc)
        return None
    if claim is None and getattr(_claim_ctx, "source", None) in _SCORED_SOURCES:
        # The gate RAN and nobody matched: a verdict ("not a household voice"), not
        # the absence of one. Falsy, so every `if voice_claim:` still reads "no
        # claim"; `_speaker_field` turns it into `verified: false`.
        return SCORED_NO_MATCH
    return claim


# Background shadow scoring (panel TTFA fix #1, 2026-09-28). In shadow mode the
# claim is scored and logged but NEVER attached, so nothing the server receives
# depends on it — yet it used to run before the upload POST, costing a median
# 0.54 s (max 1.12 s) of dead time before every reply
# (docs/knowledge/panel-ttfa-breakdown-2026-09-28.md). Each turn's scoring now
# runs on its own daemon thread, started just before the POST.
#
# Serialised + FIFO: each scorer joins its predecessor before touching the
# encoder, so there is only ever ONE resemblyzer inference in flight (one model
# copy, flat memory, no concurrent use of a model that was never meant to be
# shared across threads) and the metrics rows still land in turn order.
_shadow_score_state_lock = threading.Lock()
_shadow_score_last: threading.Thread | None = None


# Orderly shutdown waits this long for the last pending scorer (and, through
# its predecessor join, every earlier one) so a restart right after a turn does
# not drop that turn's row + journal line. Bounded: a stop must never hang.
_SHADOW_DRAIN_TIMEOUT_S = 3.0
# A failed thread start falls back to scoring inline; it waits at most this long
# for the in-flight scorer first. If that scorer is STILL running, the turn is
# skipped (WARNING) instead of overlapping it: one inference at a time and
# in-order rows outrank one turn's row, and a stuck predecessor never holds
# the turn forever.
_SHADOW_INLINE_WAIT_S = 10.0


def _start_shadow_scoring(wav_bytes: bytes) -> threading.Thread | None:
    """Score + log one turn's shadow claim off the caller's thread.

    Same one-turn-one-row contract as the synchronous path: this calls
    `_speaker_claim_for_turn` exactly once, which writes the metrics row and
    the `Speaker ID (shadow): …` journal line. Returns the started thread
    (tests join it), or None when the thread could not start and the turn was
    scored inline instead.
    """
    global _shadow_score_last

    with _shadow_score_state_lock:
        prev = _shadow_score_last

        def _run() -> None:
            if prev is not None:
                prev.join()
            try:
                _speaker_claim_for_turn(wav_bytes)
            except Exception as exc:  # never escapes a daemon thread silently
                log.warning("Speaker ID (shadow): background scoring failed: %s", exc)

        t = threading.Thread(target=_run, daemon=True, name="speaker-shadow")
        try:
            t.start()
        except Exception as exc:  # e.g. RuntimeError: can't start new thread
            start_error: Exception | None = exc
        else:
            # Published only AFTER a successful start: later scorers join this
            # thread, and joining one that never started raises — which would
            # silently cost every later turn its row.
            _shadow_score_last = t
            return t

    # The background thread could not start. Score this turn inline (the old,
    # pre-upload behaviour) so it still gets its one row; later turns are
    # unaffected because nothing unstarted was published.
    log.warning("Speaker ID (shadow): background scorer failed to start (%s) — scoring this turn inline",
                start_error)
    if prev is not None:
        prev.join(timeout=_SHADOW_INLINE_WAIT_S)
        if prev.is_alive():
            # Scoring anyway would put two inferences on the one encoder and
            # land this row ahead of its predecessor's. Skip this turn's row,
            # loudly, rather than overlap; later turns chain onto `prev` as normal.
            log.warning("speaker shadow: skipped (predecessor still running) — no row for this turn")
            return None
    try:
        _speaker_claim_for_turn(wav_bytes)
    except Exception as exc:
        log.warning("Speaker ID (shadow): inline scoring failed: %s", exc)
    return None


def _drain_shadow_scoring(timeout: float = _SHADOW_DRAIN_TIMEOUT_S) -> bool:
    """Wait (bounded) for pending shadow scorers; True when none is left running.

    Joining the LAST scorer drains all of them, since each joins its
    predecessor before scoring.
    """
    with _shadow_score_state_lock:
        last = _shadow_score_last
    if last is None:
        return True
    last.join(timeout=timeout)
    if last.is_alive():
        log.warning("Speaker ID (shadow): scorer still running after %.1fs at shutdown — "
                    "that turn's metrics row may be lost", timeout)
        return False
    return True


def _speaker_claim_to_attach(wav_bytes: bytes) -> tuple[str, float] | None:
    """The claim to put in the turn payload, without delaying the upload.

    Shadow mode (the default) always attaches nothing, so the score is handed
    to a background thread and None comes back at once — the POST no longer
    waits on resemblyzer. Only when shadow mode is OFF does the claim ride in
    the payload; then it must exist before the POST, so it is scored inline
    (there is no follow-up path to deliver a late claim).
    """
    if SPEAKER_ID_ENABLED and SPEAKER_ID_SHADOW:
        _start_shadow_scoring(wav_bytes)
        return None
    return _speaker_claim_for_turn(wav_bytes)


def _claim_payload_fields(claim: object) -> dict:
    """The payload keys one scored claim adds to a turn (the legacy flat pair + the ``speaker`` block): shared by the
    turn POST and the late claim POST (SPEAKER_ID_ASYNC), so the two can never describe a claim differently."""
    out: dict = {}
    scored = None if claim is _CLAIM_UNSET else claim
    if scored:
        out["voice_user_id"], out["voice_score"] = scored
    block = _speaker_field(scored)
    if block is not None:
        out["speaker"] = block
    return out


def _speaker_async_ok(speculation: "object | None") -> bool:
    """SPEAKER_ID_ASYNC applies to a turn whose claim is ACTED on (gate on, shadow off - in shadow mode nothing is
    attached and the POST never waited) and that is not speculative (B1.1 keeps its own claim hand-over)."""
    return bool(SPEAKER_ID_ASYNC and SPEAKER_ID_ENABLED and not SPEAKER_ID_SHADOW and speculation is None)


class _SpeakerJob:
    """Speaker ID off the critical path (SPEAKER_ID_ASYNC). Scores one turn's claim on its own thread while the turn
    is POSTed. ``attach_or_defer(utt_id)`` is the one decision point, under a lock: a claim that is ALREADY scored rides
    inline in the turn payload exactly as today; otherwise the turn says ``speaker_pending`` and the scorer POSTs the
    claim to /api/voice/turn_stream/speaker the moment it is ready. The server waits for it (bounded) before any
    identity, window-gate or permission decision and treats a claim that never comes as unverified (fail closed).
    ``wait()`` gives the claim to the callers that need it locally (the held-turn retry, the blocking fallback)."""

    def __init__(self, wav: bytes):
        self._lock = threading.Lock()
        self._done = threading.Event()
        self.claim: object = _CLAIM_UNSET
        self.deferred_utt: "str | None" = None
        self.posted = False
        self.done_at: "float | None" = None
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, args=(wav,), daemon=True, name="speaker-async")
        self._thread.start()

    def _run(self, wav: bytes) -> None:
        claim: object = _CLAIM_UNSET
        try:
            claim = _speaker_claim_to_attach(wav)
        except Exception as exc:  # a failed score is "no claim", never a crash; the server's timeout fails closed anyway
            log.debug("speaker-async: scoring failed (%s)", type(exc).__name__)
            claim = None
        with self._lock:
            self.claim = claim
            if REFLEX_MODE != "off":   # reflex-only: with REFLEX_MODE off the scorer is main's (no clock read under the lock)
                self.done_at = time.monotonic()   # when the claim was ready (read by the reflex shadow only)
            self._done.set()
            utt = self.deferred_utt
        if utt:
            self._post(utt, claim)

    def _post(self, utt: str, claim: object) -> None:
        body = {"utt_id": utt, "panel_id": PANEL_ID}
        body.update(_claim_payload_fields(claim))
        body["scored"] = claim is not _CLAIM_UNSET and claim is not None
        resp = _api_post("/api/voice/turn_stream/speaker", body, timeout=5, retries=1)
        self.posted = bool(resp.get("ok", False))
        log.info("speaker-async: claim posted utt=%s ok=%s", utt[:12], self.posted)

    def age_ms(self) -> int:
        """Milliseconds since scoring started (timing only: no member, no score, ever goes in a log line)."""
        return int((time.monotonic() - self._t0) * 1000)

    def attach_or_defer(self, utt_id: str) -> object:
        """The claim when it is already scored (attach inline), else ``_CLAIM_UNSET`` after arranging the late POST."""
        with self._lock:
            if self._done.is_set():
                return self.claim
            self.deferred_utt = utt_id
            return _CLAIM_UNSET

    def wait(self, timeout: float = 10.0) -> object:
        self._done.wait(timeout)
        return self.claim


def _speaker_field(claim: object) -> dict | None:
    """The turn payload's ``speaker`` block: what the speaker gate said about THIS turn,
    for memory provenance on the server (memory_authority: a self-fact spoken by a voice
    the gate did not confirm is `user_unverified`, never the owner's own statement).

        {"verified": null,  "member": "<id>", "score": 0.8123}   a candidate; the SERVER
                                                                 judges it (its own threshold
                                                                 + the member's consent)
        {"verified": false, "member": null,   "score": null}     the gate ran, nobody matched
        (absent)                                                 the gate is off, in shadow
                                                                 mode, errored, or was not run

    The daemon never sends ``verified: true`` - acceptance is the server's call, so a panel
    cannot make itself more trusted than the server allows. The legacy flat
    ``voice_user_id`` / ``voice_score`` pair still rides beside it (older servers). Absent
    = ``speaker_verified=None`` downstream = today's behaviour exactly.
    """
    if claim is _CLAIM_UNSET or claim is None or not isinstance(claim, tuple):
        return None
    if not claim:
        return {"verified": False, "member": None, "score": None}
    if len(claim) == 2:
        member, score = claim
        try:
            score = float(score)
        except (TypeError, ValueError):
            return None
        if not member or not math.isfinite(score):
            return None
        block = dict(verified=None, member=str(member), score=round(score, 4))
        model_id = getattr(claim, "model_id", None)
        if model_id and model_id != LEGACY_SPEAKER_MODEL_ID:
            # Which embedding space the score lives in, and the clip length that picks its threshold: the server's gate is per
            # model and per length group, and refuses a claim made in a space other than the one it acts on.
            block["model_id"] = model_id
            speech_s = getattr(claim, "speech_s", None)
            if isinstance(speech_s, (int, float)) and math.isfinite(speech_s):
                block["speech_s"] = round(float(speech_s), 2)
            vec = getattr(claim, "vec", None)
            if vec is not None:
                # Only while the server's ZOE_GUEST_VOICE_LEARN is on (sync ``learn_unknown``): the server keeps it ONLY when no member
                # and no named guest matched. A signature, never audio.
                block["embedding"] = base64.b64encode(np.asarray(vec, dtype=np.float32).tobytes()).decode()
            guest = getattr(claim, "guest", None)
            if guest:
                # A named guest candidate rides BESIDE the member candidate; the server judges both (a guest is never a member).
                block["guest"], block["guest_score"] = str(guest[0]), round(float(guest[1]), 4)
        return block
    return None


_BUFFER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "buffers")
_BUFFER_ENABLED = os.environ.get("ZOE_BUFFER_PHRASES", "1").strip().lower() not in {"0", "false", "no", "off"}
# Only speak a buffer phrase if the answer hasn't come back within this many
# seconds — so fast/cached turns (~0.5s) play the answer directly with no filler
# and no added latency, and only genuinely-slow turns get a "thinking" phrase.
_BUFFER_DELAY_S = float(os.environ.get("ZOE_BUFFER_DELAY_S", "0.8"))


def _play_buffer_phrase():
    """Play a random pre-rendered 'thinking' phrase (non-blocking) to fill the
    gap while the server computes the answer. Returns the Popen (or None).

    These WAVs are pre-synthesised in Zoe's af_sky voice and staged in
    ~/.zoe-voice/buffers/ — playback is local + instant, no round-trip."""
    if not _BUFFER_ENABLED:
        return None
    try:
        import glob
        import random
        files = glob.glob(os.path.join(_BUFFER_DIR, "buf_*.wav"))
        if not files:
            return None
        chosen = random.choice(files)
        log.info("Buffer phrase playing: %s", os.path.basename(chosen))
        return _PLATFORM.start_buffer_player(chosen)
    except Exception as exc:
        log.debug("buffer phrase skipped: %s", exc)
        return None


# ── Streaming turn: play TTS sentence chunks the instant they arrive ──────────
# When enabled, the panel hits /api/voice/turn_stream and plays each sentence as
# Kokoro finishes it (first audio ~1.3s) instead of waiting for the whole reply
# to synthesize. This makes the "thinking" buffer phrase unnecessary on most
# turns. Any failure falls back to the blocking _do_single_turn.
VOICE_STREAM_ENABLED = os.environ.get("ZOE_VOICE_STREAM", "1").strip().lower() in ("1", "true", "yes", "on")


def _pcm_from_wav(wav_bytes: bytes):
    """Return (pcm_frames, rate, channels, sampwidth) from one WAV chunk."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.readframes(wf.getnframes()), wf.getframerate(), wf.getnchannels(), wf.getsampwidth()


# The reply is streamed one sentence per TTS chunk, and Kokoro bakes ~0.4-0.5s of
# silence onto the front AND back of every utterance. Concatenated back-to-back that
# is ~0.9s of dead air at every sentence boundary — the reply plays "in pieces". Trim
# each chunk's leading/trailing near-silence before feeding aplay, keeping a short tail
# so sentences don't slur together. Set ZOE_TTS_TRIM_SILENCE=false to disable.
_TTS_TRIM_SILENCE = os.environ.get("ZOE_TTS_TRIM_SILENCE", "true").lower() in ("1", "true", "yes")
_TTS_KEEP_TAIL_MS = _int_env("ZOE_TTS_KEEP_TAIL_MS", 130)
_TTS_LEAD_GUARD_MS = _int_env("ZOE_TTS_LEAD_GUARD_MS", 20)


def _trim_chunk_silence(pcm: bytes, rate: int, ch: int, width: int) -> bytes:
    """Trim baked-in leading/trailing silence from one 16-bit PCM chunk, keeping a
    short natural tail. Non-16-bit or all-silent chunks pass through untouched, so a
    mis-detection can never drop real speech."""
    if not _TTS_TRIM_SILENCE or width != 2 or not pcm:
        return pcm
    try:
        a = np.frombuffer(pcm, dtype=np.int16)
        frames = a.reshape(-1, ch) if ch > 1 else a
        env = np.abs(frames).max(axis=1) if ch > 1 else np.abs(a)
        if env.size == 0:
            return pcm
        peak = int(env.max())
        if peak == 0:
            return pcm
        thr = max(int(peak * 0.02), 96)  # 2% of this chunk's peak, with a floor
        loud = np.where(env > thr)[0]
        if loud.size == 0:
            return pcm  # no clear speech detected — leave the chunk intact
        lead_guard = int(rate * _TTS_LEAD_GUARD_MS / 1000)
        keep_tail = int(rate * _TTS_KEEP_TAIL_MS / 1000)
        start = max(0, int(loud[0]) - lead_guard)
        end = min(env.size, int(loud[-1]) + 1 + keep_tail)
        trimmed = frames[start:end]
        return (trimmed.reshape(-1) if ch > 1 else trimmed).astype(np.int16).tobytes()
    except Exception as exc:
        log.debug("silence trim failed (%s) — feeding chunk untrimmed", exc)
        return pcm


# ── Media watch (LOG-ONLY, flag MEDIA_WATCH_ENABLED, default off) ──────────
# Is anything that is NOT this daemon playing into the panel's PulseAudio server (AirPlay via shairport-sync, the
# kiosk browser, ...)? The voice reflex's ``media`` input (design: voice-reflex-prereqs note, section 1.2). A watcher
# thread keeps a cached snapshot; the close only READS it (a lock and four floats) and never runs pactl. Today the
# answer is only logged on FIRST_SOUND (``media=`` / ``media_age_ms=``); nothing acts on it.
#   * re-reads ``pactl list sink-inputs`` on a ``pactl subscribe`` sink-input event (coalesced to at most one read per
#     _MEDIA_MIN_GAP_S, so a ducker's volume ramp cannot storm it) and on a _MEDIA_HEARTBEAT_S heartbeat, so a missed
#     event or a dead subscribe child can never leave the snapshot stale;
#   * FOREIGN = an uncorked sink-input whose application.process.id is neither this process nor a direct child of it
#     (its aplay / mpg123 players; checked by the parent pid in /proc/<pid>/stat, never by a binary name); a stream that
#     cannot be attributed counts as foreign;
#   * media_active: None (unknown) when the flag is off, the watcher thread is dead, the last read failed, no read has
#     completed, the snapshot is older than _MEDIA_FRESH_MS, or fewer than _MEDIA_HOLD_MS of clean reads exist (just
#     started / just recovered); True when a foreign stream was seen at the last read or went away under
#     _MEDIA_HOLD_MS ago; False only otherwise. Unknown is always silence for the reflex.
#   * bounded: one thread + one reader thread + one long-lived ``pactl subscribe`` child (respawned with a 1 s -> 60 s
#     backoff when it dies or pactl is absent); the subscribe lines are read 512 bytes at most and discarded; a listing
#     is parsed from at most _MEDIA_MAX_LIST_BYTES; the state is five scalars. CPU: at most one ``pactl list`` per
#     _MEDIA_MIN_GAP_S on events, else one per second.
MEDIA_WATCH_ENABLED = os.environ.get("MEDIA_WATCH_ENABLED", "false").lower() in ("1", "true", "yes")
_MEDIA_FRESH_MS = 2000
_MEDIA_HOLD_MS = 1000
_MEDIA_HEARTBEAT_S = 1.0
_MEDIA_MIN_GAP_S = 0.2
_MEDIA_MAX_LIST_BYTES = 256 * 1024
_MEDIA_BACKOFF_S = (1.0, 60.0)


def _media_list_sink_inputs(timeout_s: float = 1.5) -> "str | None":
    """``pactl list sink-inputs`` in the C locale (so "Corked:" is never translated); None on any failure. BOUNDED while it
    is read: stdout is pulled in pieces and a listing longer than ``_MEDIA_MAX_LIST_BYTES`` is abandoned (the child is
    killed) and reported UNKNOWN, never buffered whole and never cut short (a cut listing could hide a foreign stream)."""
    import select

    proc = None
    try:
        proc = subprocess.Popen(["pactl", "list", "sink-inputs"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
        deadline = time.monotonic() + float(timeout_s)
        fd = proc.stdout.fileno()
        buf = bytearray()
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                return None                        # too slow: unknown
            piece = os.read(fd, 65536)
            if not piece:
                break
            buf += piece
            if len(buf) > _MEDIA_MAX_LIST_BYTES:
                return None                        # over the bound: unknown (never a truncated parse)
        rc = proc.wait(timeout=max(0.05, deadline - time.monotonic()))
        return buf.decode("utf-8", "replace") if rc == 0 else None
    except Exception:
        return None
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=1.0)
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass


def _media_spawn_subscribe():
    """The long-lived ``pactl subscribe`` child (stdout piped, bytes). Raises when pactl cannot start."""
    return subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})


def _proc_ppid(pid: int) -> "int | None":
    """The parent pid of ``pid`` from /proc/<pid>/stat (the comm may contain spaces and parens: split at the LAST ')')."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            raw = fh.read(1024).decode("ascii", "replace")
        return int(raw[raw.rindex(")") + 2:].split()[1])
    except Exception:
        return None


def _parse_sink_inputs(text: str) -> "list[tuple[bool, int | None]]":
    """[(corked, pid or None)] per sink-input. A block with no Corked line counts as playing (uncorked). A listing over
    ``_MEDIA_MAX_LIST_BYTES`` raises ValueError (the caller's unknown): parsing only its head could miss a foreign stream."""
    if len(text) > _MEDIA_MAX_LIST_BYTES:
        raise ValueError("sink-input listing over the bound")
    out: list = []
    for line in text.splitlines():
        if re.match(r"\s*Sink Input #\d+", line):
            out.append([False, None])
            continue
        if not out:
            continue
        m = re.match(r"\s*Corked:\s*(\S+)", line)
        if m:
            out[-1][0] = m.group(1).lower() == "yes"
            continue
        m = re.search(r'application\.process\.id\s*=\s*"(\d+)"', line)
        if m:
            out[-1][1] = int(m.group(1))
    return [(bool(c), p) for c, p in out]


class _MediaWatch:
    """The cached "is foreign media playing on this panel" snapshot. Every seam is injectable for tests (which NEVER
    run real pactl): ``list_inputs`` -> listing text or None, ``spawn_subscribe`` -> a Popen-like with ``stdout``,
    ``clock`` (monotonic), ``own_pid``, ``parent_of``."""

    def __init__(self, *, list_inputs=None, spawn_subscribe=None, clock=None, own_pid=None, parent_of=None,
                 heartbeat_s: float = _MEDIA_HEARTBEAT_S, min_gap_s: float = _MEDIA_MIN_GAP_S,
                 backoff_s: "tuple[float, float]" = _MEDIA_BACKOFF_S):
        self._list = list_inputs or _media_list_sink_inputs
        self._spawn = spawn_subscribe or _media_spawn_subscribe
        self._clock = clock or time.monotonic
        self._own = int(own_pid if own_pid is not None else os.getpid())
        self._parent_of = parent_of or _proc_ppid
        self._heartbeat_s, self._min_gap_s, self._backoff = float(heartbeat_s), float(min_gap_s), backoff_s
        self._lock = threading.Lock()
        self._ok = False
        self._refreshed_at: "float | None" = None
        self._foreign = False
        self._gone_at: "float | None" = None      # when a foreign stream was first seen gone
        self._clean_since: "float | None" = None  # start of the current run of ok, foreign-free reads
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None
        self._reader: "threading.Thread | None" = None
        self._child = None

    # -- the watcher side ------------------------------------------------------
    def _is_ours(self, pid: "int | None") -> bool:
        if pid is None:
            return False
        if pid == self._own:
            return True
        return self._parent_of(pid) == self._own

    def refresh(self) -> None:
        """One read of the sink-inputs; the parse runs OUTSIDE the lock, which is held only to store the result. The result is
        stamped when the read COMPLETES: stamped before a slow listing, a first read already looked a second old, so the clean
        hold and the gone hold were counted from before anything was known."""
        try:
            text = self._list()
            foreign = None if text is None else any(not corked and not self._is_ours(pid)
                                                    for corked, pid in _parse_sink_inputs(text))
        except Exception:
            foreign = None
        now = self._clock()
        with self._lock:
            if foreign is None:
                self._ok, self._clean_since = False, None
            else:
                if foreign:
                    self._clean_since, self._gone_at = None, None
                else:
                    if self._foreign:
                        self._gone_at = now
                    if self._clean_since is None:
                        self._clean_since = now
                self._ok, self._foreign = True, bool(foreign)
            self._refreshed_at = now

    def _run(self) -> None:
        last = None
        while not self._stop.is_set():
            self._dirty.wait(self._heartbeat_s)
            self._dirty.clear()
            if self._stop.is_set():
                break
            if last is not None:
                gap = self._min_gap_s - (time.monotonic() - last)
                if gap > 0:
                    self._stop.wait(gap)  # coalesce an event storm into one read
                    self._dirty.clear()
            last = time.monotonic()
            try:
                self.refresh()
            except Exception:
                with self._lock:
                    self._ok = False

    def _read_events(self) -> None:
        delay = self._backoff[0]
        while not self._stop.is_set():
            try:
                child = self._spawn()
                self._child = child
                started = time.monotonic()
                while not self._stop.is_set():
                    line = child.stdout.readline(512)
                    if not line:
                        break  # the child died (or pulse restarted): respawn after the backoff
                    if b"sink-input" in line:
                        self._dirty.set()
                if time.monotonic() - started > 30.0:
                    delay = self._backoff[0]  # it ran a good while: a fresh failure starts the backoff again
            except Exception:
                pass
            finally:
                self._kill_child()
            self._dirty.set()
            self._stop.wait(delay)
            delay = min(self._backoff[1], delay * 2)

    def _kill_child(self) -> None:
        child, self._child = self._child, None
        if child is None:
            return
        try:
            child.kill()
            child.wait(timeout=1)
        except Exception:
            pass

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="media-watch")
        self._reader = threading.Thread(target=self._read_events, daemon=True, name="media-watch-events")
        self._thread.start()
        self._reader.start()
        self._dirty.set()

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()
        self._kill_child()

    # -- the close side: READ ONLY ----------------------------------------------
    def snapshot(self, now: "float | None" = None) -> "tuple[bool | None, int]":
        """(media_active, snapshot age ms); (None, -1) when no read ever completed. Never blocks beyond the lock."""
        now = self._clock() if now is None else now
        with self._lock:
            ok, at, foreign, gone, clean = self._ok, self._refreshed_at, self._foreign, self._gone_at, self._clean_since
        if at is None:
            return None, -1
        age = max(0, int(round((now - at) * 1000.0)))
        if self._thread is None or not self._thread.is_alive() or not ok or age > _MEDIA_FRESH_MS:
            return None, age
        if foreign or (gone is not None and (now - gone) * 1000.0 < _MEDIA_HOLD_MS):
            return True, age
        if clean is None or (now - clean) * 1000.0 < _MEDIA_HOLD_MS:
            return None, age
        return False, age


_MEDIA: "_MediaWatch | None" = None   # started in main() only when MEDIA_WATCH_ENABLED


def _media_at_close(now: float) -> "tuple[bool | None, int]":
    """The media snapshot at the close; (None, -1) with no watcher. Never raises."""
    try:
        w = _MEDIA
        return (None, -1) if w is None else w.snapshot(now)
    except Exception:
        return None, -1


# ── First-sound instrument (S0, LOG-ONLY, 2026-11-14) ───────────────────────
# Measures, changes nothing: two log lines per turn, both written AFTER the stream ends (never inside the per-chunk
# playback loop: a slow log handler must not stall audio; the per-chunk data lives in plain ints on _FirstSound).
# Integers and fixed enums ONLY (never a transcript, a name or any
# text from the person or the reply). All ms are relative to t_close, the monotonic stamp taken where the
# recording's capture loop ends (the chunk where _Endpointer.push returned True, or the cap). It travels like
# _pending_stt_stream: the recorder writes _turn_close, the next streamed turn reads it.
#   PCM_WRITE n=<writes> first_ms=<close->first write OFFERED (t_start)> last_ms=<close->last write offered> dur_ms=<pcm ms>
#     gap_max_ms=<longest gap between landings> starved=<writes that landed after the previous chunk ended>
#     underrun_max_ms=.. underrun_sum_ms=.. first_end_ms=<close->first write RETURNED>   (stamps: t_start before write(),
#     t_end after write()+flush(); first_ms is t_start, a lower bound; neither includes the player's device-open latency)
#   FIRST_SOUND close=<rule>=<ms>ms post_ms=.. reflex=none skip=- reflex_at_ms=-1 reflex_dur_ms=-1 reflex_cut=0
#     reflex_wait_ms=0 server_first_ms=.. server_kind=<enum> gap_ms=-1 still_talking=<0|1> talk_chunks=..
#     chunks=.. underrun_max_ms=.. underrun_sum_ms=.. obs_ms=.. win=<wake|followup|conversation|barge> quiet_ms=..
#     fall=<clean|hesitating|none> muted_ms=.. first_end_ms=.. media=<1|0|-1> media_age_ms=<n|-1>
#     [spk=<1|0|-1> spk_ms=<n|-1>]   (the bracketed pair only with REFLEX_MODE shadow / on)
# skip= is the SHADOW reflex decision (see _shadow_reflex_skip), REFLEX_MODE shadow / on only (off: skip=- and no spk pair,
# the line byte-equal to the pre-reflex line): what decide() would have said; nothing ever plays.
# The reflex fields are constants until a reflex exists, so a parser written now never changes. -1 = unknown.
_turn_close: dict = {}
try:  # the reflex's pure logic, used ONLY for the shadow decide() below (stdlib-only; shipped by panel_care.py)
    import zoe_voice_reflex as _reflex
except Exception:  # noqa: BLE001  # not deployed: the shadow decision is simply not made (skip=-)
    _reflex = None
# ONE switch, read at import: REFLEX_MODE = off (default; anything else is off) | shadow | on. With ``off`` NOTHING reflex-
# related runs on a turn: no decide(), no pre-roll RMS, and ``skip=-`` on the line (pinned by
# tests/unit/test_voice_daemon_shadow_reflex.py). ``shadow`` makes the decision and logs it; ``on`` is BLOCKED (below:
# ``_REFLEX_ON_ALLOWED``) and runs exactly as ``shadow`` until an at-close crisis / medical / refusal gate exists.
REFLEX_MODE = (os.environ.get("REFLEX_MODE") or "off").strip().lower()
if REFLEX_MODE not in ("off", "shadow", "on"):
    REFLEX_MODE = "off"
_CLOSE_RULES = ("deep", "quiet", "clean", "hesitation", "no_speech")
_SPEECH_CLOSE_RULES = ("deep", "quiet", "clean", "hesitation")  # the recording closed after real speech
_SERVER_KINDS = ("content", "filler", "tool_ack", "greeting", "canned")
_OBS_MS = 1500               # the FIXED post-close observation window for the talk count (ms from the close)
_STILL_TALKING_CHUNKS = 3    # this many speech chunks inside it make still_talking=1
_FS_WINS = ("wake", "followup", "conversation", "barge")
_fs_local = threading.local()  # .turn = the _FirstSound of the streamed turn running on this thread


def _fs_now() -> float:
    return time.monotonic()


def _close_hour() -> "int | None":
    """The local hour at the close, for the reflex only: REFLEX_MODE off reads no clock, and a clock that cannot be read is None
    (the decision then uses its midday default) - the close itself never fails on it."""
    if REFLEX_MODE == "off":
        return None
    try:
        return int(time.localtime().tm_hour)
    except Exception:  # noqa: BLE001
        return None


def _stamp_reflex_inputs(t: float, endpointer: "_Endpointer", stop_reason: str, t_close: "float | None") -> None:
    """The extra close-time inputs the shadow reflex decision needs (REFLEX_MODE shadow / on only): committed, another
    player at the close (a non-blocking lock try and a poll(); unknown when the lock is held), the speech length, the idle time since the previous close, whether the
    previous reply asked a question, the local hour. Never raises into the close."""
    prev_t = _turn_close.get("t")
    try:
        busy = _playback_busy_nowait()
    except Exception:  # noqa: BLE001
        busy = None
    speech = getattr(endpointer, "_speech_chunks", None)
    _turn_close.update(committed=t_close is not None and stop_reason == "silence", busy=busy,
                       speech_ms=int(round(int(speech) * CHUNK_SIZE * 1000.0 / SAMPLE_RATE))
                       if isinstance(speech, int) and not isinstance(speech, bool) else None,
                       idle_s=(t - prev_t) if isinstance(prev_t, (int, float)) else None,
                       prev_q=bool(_prev_reply_asked), hour=_close_hour())


def _stamp_close(t_close: "float | None", endpointer: "_Endpointer", stop_reason: str, frames: "list | None" = None,
                 skip: int = 0) -> None:
    """The recording just closed: remember when, by which rule, the endpointer's own quiet run and fall type at the
    commit (read, never recomputed) and the recording's frames (its muted ms is summed later, at the turn's end, off
    the path to the first sound), for the turn that follows."""
    rule = endpointer.tail_rule if stop_reason == "silence" else ""
    if rule not in _CLOSE_RULES:
        rule = "cap" if stop_reason == "max_duration" else "other"
    closed = rule in _CLOSE_RULES
    t = _fs_now() if t_close is None else t_close
    media, media_age = _media_at_close(t)  # a READ of the watcher's cached snapshot: no pactl at the close
    if REFLEX_MODE != "off":
        _stamp_reflex_inputs(t, endpointer, stop_reason, t_close)  # reflex-only: with REFLEX_MODE off the close is main's
    _turn_close.update(t=t, rule=rule, media=media, media_age_ms=int(media_age),
                       ms=int(endpointer.close_ms) if closed else 0,
                       quiet_ms=int(round(int(endpointer._quiet) * CHUNK_SIZE * 1000.0 / SAMPLE_RATE)) if closed else -1,
                       fall=("hesitating" if endpointer._hesitating else "clean") if closed else "none",
                       frames=frames, skip=int(skip), ab=str(getattr(endpointer, "ab_arm", "") or ""),
                       seq=int(_turn_close.get("seq", 0)) + 1)


def _server_kind(header: dict) -> str:
    """What a stream audio header says the sound is, from fields the server sends TODAY; ``unknown`` when it
    cannot tell (a kokoro-sidecar sentence is content OR a tool ack). Never returns header text."""
    kind = header.get("kind")
    if isinstance(kind, str) and kind in _SERVER_KINDS:
        return kind  # a server that names it (additive follow-up field)
    if header.get("processing_ack"):
        return "filler"
    chunk, provider = header.get("chunk"), header.get("provider")
    if chunk == -2 or provider == "greeting":
        return "greeting"
    if chunk == -1 or provider == "filler":
        return "filler"
    if provider == "kokoro":
        return "canned"   # only _canned_turn_response sends this provider on /turn_stream
    if provider == "stitch":
        return "content"
    return "unknown"


class _PostCloseTalk:
    """Speech the barge monitor hears after the close, in its idle branch, inside a FIXED window: from the close
    to _OBS_MS after it, or until the first server sound if that is earlier (playback registering ends the idle
    branch anyway; a reply that finished inside the window must not feed its own echo back in). ``obs_ms`` is the
    window actually observed (from the monitor's first idle chunk, which is after the close), so a short window is
    visible and never read as "nobody spoke". Counts only; the monitor's decisions never read it."""

    def __init__(self):
        self.armed = self.opened = self.stopped = False
        self.chunks = 0
        self.first_cap: "float | None" = None
        self.last_end: "float | None" = None

    def begin(self) -> None:
        self.armed, self.opened, self.stopped = True, False, False
        self.chunks = 0
        self.first_cap = self.last_end = None

    def mic_open(self) -> None:
        self.opened = True

    def first_sound(self) -> None:
        self.stopped = True

    def feed(self, prob: float, captured_at: float) -> None:
        t = _turn_close.get("t")
        if not self.armed or self.stopped or t is None:
            return
        if REFLEX_MODE == "off":     # main's feed, unchanged: the reflex-only changes below never touch an off turn
            rel = captured_at - t
            if rel < 0.0 or rel >= _OBS_MS / 1000.0:
                return
            if self.first_cap is None:
                self.first_cap = captured_at
            self.last_end = captured_at + _CHUNK_S
            if prob >= VAD_ENDPOINT_THRESHOLD:
                self.chunks += 1
            return
        if prob < 0.0:               # reflex only: the VAD could not read this chunk (-1.0 sentinel): unobserved, never "silence"
            return
        rel = captured_at - t
        if rel < 0.0 or rel >= _OBS_MS / 1000.0:
            return
        if self.first_cap is None:
            self.first_cap = captured_at
        if prob >= VAD_ENDPOINT_THRESHOLD:     # the speech count first: a reader that sees the new last_end sees this chunk too
            self.chunks += 1
        self.last_end = captured_at + _CHUNK_S

    def peek(self, now: float) -> "tuple[bool | None, int]":
        """(talking, observed_ms) RIGHT NOW, for the reflex: True = at least one speech chunk since the close (never talk
        over it); False = the monitor's mic has covered >= _REFLEX_TALK_MIN_OBS_MS after the close and its newest chunk is
        recent (<= _REFLEX_TALK_STALE_MS old) with none of them speech; None = nobody listened yet (no monitor, mic still
        opening, no close, already stopped by a first sound). Read-only; the monitor thread owns the counters."""
        t = _turn_close.get("t")
        if not (self.armed and self.opened) or self.stopped or t is None:
            return None, 0
        first, last = self.first_cap, self.last_end
        chunks = self.chunks            # read AFTER last_end (``feed`` writes them in the opposite order)
        if first is None or last is None:
            return None, 0
        obs = max(0, int(round((last - max(first, t)) * 1000.0)))
        if chunks >= 1:
            return True, obs
        if obs < _REFLEX_TALK_MIN_OBS_MS or (now - last) * 1000.0 > _REFLEX_TALK_STALE_MS:
            return None, obs
        return False, obs

    def take(self) -> "tuple[int, int, int]":
        """(talk_chunks, still_talking, obs_ms); (-1, 0, 0) when no monitor listened for this turn or no close is known."""
        t = _turn_close.get("t")
        heard = self.armed and self.opened and t is not None
        self.armed = False
        if not heard:
            return -1, 0, 0
        obs = 0
        if self.first_cap is not None and self.last_end is not None:
            end = min(self.last_end, t + _OBS_MS / 1000.0)
            obs = max(0, int(round((end - max(self.first_cap, t)) * 1000.0)))
        return self.chunks, 1 if self.chunks >= _STILL_TALKING_CHUNKS else 0, obs


_TALK = _PostCloseTalk()


class _FirstSound:
    """One streamed turn's first-sound record. Holds numbers only."""

    # The real-time reflex controller (REFLEX_MODE shadow / on), else None. A CLASS default, set on the instance only by
    # ``_reflex_begin``: with REFLEX_MODE off a turn never assigns it.
    reflex: "_ReflexTurn | None" = None
    # The server's done-frame ``safety`` class (_REFLEX_SAFETY_CLASSES); None = not stated. Also a CLASS default, set on the
    # instance only by ``_reflex_note_safety`` (REFLEX_MODE shadow / on): an off turn never assigns it.
    safety: "str | None" = None

    def __init__(self, *, speculative: bool, win: str = "barge"):
        self.win = win if win in _FS_WINS else "barge"
        self._speculative = speculative
        self._seq0 = int(_turn_close.get("seq", 0))
        self._close: "dict | None" = None
        if not speculative:
            self._take_close()
        self.post_at: "float | None" = None
        self.first_at: "float | None" = None
        self.kind = "none"
        self._pending_kind = "unknown"
        self.writes = 0
        self._play_end: "float | None" = None
        self.underrun_max = 0
        self.underrun_sum = 0
        self.starved = 0
        self.pcm_s = 0.0
        self.first_write: "float | None" = None
        self.first_end: "float | None" = None
        self.last_write: "float | None" = None
        self.gap_max = 0
        self.spk: "bool | None" = None       # the at-close speaker verdict (_spk_verdict), None = not scored
        self.spk_at: "float | None" = None   # when it was ready (monotonic)
        self.spk_guest: "bool | None" = None  # who the speaker is (_spk_guest): False member, True guest, None unknown
        self.spk_user: "str | None" = None   # the claimed member id: used ONLY to match REFLEX_SILENT_MEMBERS, never logged
        self.skip = "-"                       # the SHADOW reflex decision's skip (never acted on)
        self.speaker_job = None               # SPEAKER_ID_ASYNC: the turn's scorer, read at the turn's end (shadow only)

    def speaker(self, claim: object, at: "float | None") -> None:
        """The turn's speaker claim came back at ``at`` (None = the claim was not scored on this turn)."""
        # A claim carried in from an earlier step (``at`` None) was not scored this turn: its verdict stays UNKNOWN (-1), never
        # accepted or refused, and the reflex decision treats unknown as silence (decide(): speaker_accept is not True).
        self.spk = _spk_verdict(claim) if at is not None else None
        self.spk_at = at if self.spk is not None else None
        self.spk_guest = _spk_guest(claim)
        self.spk_user = claim[0] if self.spk_guest is False and isinstance(claim[0], str) else None

    def shadow_reflex(self) -> None:
        """Fill ``skip``. REFLEX_MODE off: nothing runs and ``skip`` stays ``-``. Shadow / on: the real-time controller's
        decision when one ran for this turn, else the post-hoc SHADOW decide() on this turn's real inputs (a turn the
        controller does not take, e.g. a speculative stream). Neither plays anything here."""
        if REFLEX_MODE == "off":
            self.skip = "-"
            return
        if self.reflex is not None:
            self.skip = "-" if self.reflex.pending else self.reflex.skip
            return
        self.take_speaker_job()
        if self._close is None and self._speculative:
            self._take_close()   # a speculative stream started before its recording closed: take that close now, as the log line does
        self.skip = _shadow_reflex_skip(self)

    def take_speaker_job(self) -> None:
        """SPEAKER_ID_ASYNC (REFLEX_MODE shadow / on only): the async scorer's claim, timed when it was READY; a claim not
        ready yet stays unknown (silence). A no-op once a verdict is held or with no async scorer this turn."""
        job = self.speaker_job
        if job is not None and self.spk is None:
            done_at = getattr(job, "done_at", None)
            if done_at is not None:
                self.speaker(job.claim, done_at)

    def _take_close(self) -> None:
        c = dict(_turn_close)
        # A speculative stream starts BEFORE its recording closes: only a close stamped after it started is its own.
        if c.get("t") is not None and (not self._speculative or int(c.get("seq", 0)) > self._seq0):
            self._close = c

    def rel_ms(self, at: "float | None") -> int:
        if self._close is None and self._speculative:
            self._take_close()
        if self._close is None or at is None:
            return -1
        return int(round((at - self._close["t"]) * 1000.0))

    def header(self, header: dict) -> None:
        try:
            self._pending_kind = _server_kind(header)
        except Exception:
            self._pending_kind = "unknown"

    def sound(self, at: float) -> None:
        """The first PCM write was OFFERED to the player (``at`` is its t_start, taken just before write())."""
        if self.first_at is None:
            self.first_at = at
            if self.kind == "none":
                self.kind = self._pending_kind
            _TALK.first_sound()

    def blob(self) -> None:
        """A whole-blob player was dispatched. Nothing observable says when its first sample plays, so no
        first-sound time is recorded (server_first_ms stays -1); only the talk window stops and the kind is kept."""
        if self.kind == "none":
            self.kind = self._pending_kind
        _TALK.first_sound()

    def write(self, t_start: float, t_end: float, dur_s: float) -> None:
        """One PCM write: ``t_start`` just before write(), ``t_end`` after write()+flush() returned. A chunk bigger
        than the pipe makes write() BLOCK while the player is already playing its start, so the honest first-sound
        stamp is t_start (the pipe accepts the first bytes at once and the player reads them); t_end only says when
        the whole chunk was accepted. Playback is modelled as chunk_start = max(t_start, prev_end), prev_end =
        chunk_start + dur; a write is starved when t_start > prev_end. Plain arithmetic: no I/O, no logging."""
        under = 0 if self._play_end is None else max(0, int(round((t_start - self._play_end) * 1000.0)))
        self._play_end = max(t_start, self._play_end if self._play_end is not None else t_start) + dur_s
        if self.last_write is not None:
            self.gap_max = max(self.gap_max, int(round((t_start - self.last_write) * 1000.0)))
        self.last_write = t_start
        if self.first_write is None:
            self.first_write = t_start
            self.first_end = t_end
        self.sound(t_start)
        self.writes += 1
        self.pcm_s += dur_s
        if under > 0:
            self.starved += 1
        self.underrun_max = max(self.underrun_max, under)
        self.underrun_sum += under

    def pcm_line(self) -> str:
        """The turn's PCM summary, one line (-1 = unknown, 0 writes = nothing was streamed)."""
        return ("PCM_WRITE n=%d first_ms=%d last_ms=%d dur_ms=%d gap_max_ms=%d starved=%d underrun_max_ms=%d "
                "underrun_sum_ms=%d first_end_ms=%d") % (
            self.writes, self.rel_ms(self.first_write), self.rel_ms(self.last_write),
            int(round(self.pcm_s * 1000.0)), self.gap_max, self.starved, self.underrun_max, self.underrun_sum,
            self.rel_ms(self.first_end))

    @staticmethod
    def _muted(c: "dict | None") -> int:
        """Digital-silence ms of the recording behind this turn, as the ``Recorded command`` line's ``muted=``;
        -1 when no recording is known. Summed here (turn end), not at the close."""
        if c is None or c.get("frames") is None:
            return -1
        try:
            return int(_muted_ms(c["frames"], int(c.get("skip", 0))))
        except Exception:
            return -1

    def line(self, talk: "tuple[int, int, int]", reflex_on: "bool | None" = None) -> str:
        """The FIRST_SOUND row. ``reflex_on`` is the turn's ONE mode read (``_do_single_turn_stream``); None (a direct call)
        reads the mode here instead."""
        c = self._close
        if c is None and self._speculative:
            self._take_close()
            c = self._close
        rule = c["rule"] if c is not None and c.get("rule") in _CLOSE_RULES + ("cap", "other") else "none"
        kind = self.kind if self.kind in _SERVER_KINDS + ("unknown", "none") else "unknown"
        if reflex_on is None:
            reflex_on = REFLEX_MODE != "off"
        if not reflex_on:
            # Off: main's pre-reflex line, ONE format operation, byte-equal, no speaker pair and no reflex field read.
            skip = self.skip if _reflex is not None and self.skip in _reflex.SKIPS else "-"
            return ("FIRST_SOUND close=%s=%dms post_ms=%d reflex=none skip=%s reflex_at_ms=-1 reflex_dur_ms=-1 "
                    "reflex_cut=0 reflex_wait_ms=0 server_first_ms=%d server_kind=%s gap_ms=-1 still_talking=%d "
                    "talk_chunks=%d chunks=%d underrun_max_ms=%d underrun_sum_ms=%d obs_ms=%d win=%s quiet_ms=%d fall=%s "
                    "muted_ms=%d first_end_ms=%d media=%d media_age_ms=%d") % (
                rule, int(c["ms"]) if rule != "none" else 0, self.rel_ms(self.post_at), skip, self.rel_ms(self.first_at),
                kind, int(talk[1]), int(talk[0]), self.writes, self.underrun_max, self.underrun_sum, int(talk[2]),
                self.win, int(c.get("quiet_ms", -1)) if c is not None else -1,
                c["fall"] if c is not None and c.get("fall") in ("clean", "hesitating") else "none",
                self._muted(c), self.rel_ms(self.first_end), self._media(c),
                int(c.get("media_age_ms", -1)) if c is not None else -1)
        skip = self.skip if _reflex is not None and self.skip in _reflex.LOG_SKIPS else "-"
        spk_ms = self.rel_ms(self.spk_at) if self.spk is not None else -1
        ctl = self.reflex
        rf = ctl.fields(self) if ctl is not None else ("none", -1, -1, 0, -1)   # kind, at, dur, cut, gap
        head = ("FIRST_SOUND close=%s=%dms post_ms=%d reflex=%s skip=%s reflex_at_ms=%d reflex_dur_ms=%d "
                "reflex_cut=%d reflex_wait_ms=0 server_first_ms=%d server_kind=%s gap_ms=%d ") % (
            rule, int(c["ms"]) if rule != "none" else 0, self.rel_ms(self.post_at), rf[0], skip, rf[1], rf[2], rf[3],
            self.rel_ms(self.first_at), kind, rf[4])
        tail = " spk=%d spk_ms=%d" % (1 if self.spk is True else 0 if self.spk is False else -1,
                                      spk_ms if spk_ms >= 0 else -1) + (
            " reflex_pending=1" if ctl is not None and ctl.pending else "")
        return head + ("still_talking=%d talk_chunks=%d chunks=%d underrun_max_ms=%d underrun_sum_ms=%d obs_ms=%d win=%s "
                       "quiet_ms=%d fall=%s muted_ms=%d first_end_ms=%d media=%d media_age_ms=%d") % (
            int(talk[1]), int(talk[0]), self.writes, self.underrun_max, self.underrun_sum, int(talk[2]),
            self.win, int(c.get("quiet_ms", -1)) if c is not None else -1,
            c["fall"] if c is not None and c.get("fall") in ("clean", "hesitating") else "none",
            self._muted(c), self.rel_ms(self.first_end), self._media(c),
            int(c.get("media_age_ms", -1)) if c is not None else -1) + tail

    def ab_line(self, talk: "tuple[int, int, int]") -> str:
        """The patient-tail A/B row (VAD_TAIL_AB), or "" when the recording behind this turn had no arm.

        ``still_talking`` is the deep dive's cut-off metric: 3+ speech chunks inside the 1.5 s after the panel stopped
        listening (before Zoe's first sound). ``obs_ms`` is how much of that window was actually observed (a fast first
        sound - an acknowledgement - shortens it), so a judge can keep only rows with obs_ms >= 1000; the arms are
        affected alike. Numbers only."""
        c = self._close
        if c is None and self._speculative:
            self._take_close()
            c = self._close
        arm = (c or {}).get("ab") or ""
        if arm not in ("A", "B"):
            return ""
        rule = c["rule"] if c.get("rule") in _CLOSE_RULES + ("cap", "other") else "none"
        return ("TAIL_AB arm=%s close=%s=%dms quiet_ms=%d fall=%s still_talking=%d talk_chunks=%d obs_ms=%d win=%s "
                "server_first_ms=%d") % (
            arm, rule, int(c.get("ms", 0)) if rule != "none" else 0, int(c.get("quiet_ms", -1)),
            c["fall"] if c.get("fall") in ("clean", "hesitating") else "none",
            int(talk[1]), int(talk[0]), int(talk[2]), self.win, self.rel_ms(self.first_at))

    @staticmethod
    def _media(c: "dict | None") -> int:
        """1 / 0 for a stated media snapshot at the close, -1 for unknown (no watcher, stale, dead, or no close)."""
        v = None if c is None else c.get("media")
        return 1 if v is True else 0 if v is False else -1


def _spk_verdict(claim: object) -> "bool | None":
    """The speaker model's OWN accept for this turn's claim at the STRICTER window bar (FAR 0.1 %: 0.309 for 2 s or less,
    0.351 longer; an env override can only raise it), the reflex's speaker input. True = a household member cleared it and
    no named guest is closer; False = scored and not accepted (under the bar, a scored no-match, a closer guest); None = not
    scored here (shadow mode, no claim, encoder missing, an unknown model). Never raises."""
    try:
        if claim is _CLAIM_UNSET or claim is None or not isinstance(claim, tuple):
            return None
        if not claim:
            return False                          # SCORED_NO_MATCH: the gate ran and nobody matched
        if _rn34 is None or getattr(claim, "model_id", None) != _rn34.MODEL_ID or len(claim) != 2:
            return None
        score = float(claim[1])
        if not math.isfinite(score):
            return None
        group = _rn34.length_group(getattr(claim, "speech_s", None))
        bar = max(float(_rn34.THRESHOLDS["far01"][group]), float(_rn34.threshold_for(group, "far01")))
        if score < bar:
            return False
        guest = getattr(claim, "guest", None)
        if guest and float(guest[1]) > score:
            return False
        return True
    except Exception:  # noqa: BLE001
        return None


def _spk_guest(claim: object) -> "bool | None":
    """WHO is speaking, apart from whether the model accepted them (``_spk_verdict``): False = a household member's claim
    scored by the trusted model (accepted OR under the bar: an under-bar member is ``low_confidence``, not a guest); True = a
    guest (a named guest is closer, or the gate ran and matched nobody); None = not scored here (unknown = silent on the
    guest guard). Never raises."""
    try:
        if claim is _CLAIM_UNSET or claim is None or not isinstance(claim, tuple):
            return None
        if not claim:
            return True                           # SCORED_NO_MATCH: nobody in the household matched
        if _rn34 is None or getattr(claim, "model_id", None) != _rn34.MODEL_ID or len(claim) != 2:
            return None
        score = float(claim[1])
        if not math.isfinite(score):
            return None
        guest = getattr(claim, "guest", None)
        if guest and float(guest[1]) > score:
            return True                           # a named guest is closer than the member
        return False
    except Exception:  # noqa: BLE001
        return None


def _reflex_silent_members() -> "frozenset[str]":
    """Members the reflex never plays for (``REFLEX_SILENT_MEMBERS``, comma-separated ids in the panel's .env.voice, e.g. the
    children): treated as a guest, so silent - and the shadow counts them as ``guest``. The panel has no age or role for a
    member; this is the owner's explicit list."""
    raw = os.environ.get("REFLEX_SILENT_MEMBERS") or ""
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _reflex_guest(fs: "_FirstSound") -> "bool | None":
    """The reflex's ``guest`` input: a listed silent member is a guest; otherwise ``_spk_guest``."""
    if fs.spk_user is not None and fs.spk_user in _reflex_silent_members():
        return True
    return fs.spk_guest


def _rms_floor_dbfs(frames: "list | None", n: int) -> "float | None":
    """The QUIETEST 80 ms chunk (dBFS) among the first ``n`` frames (the pre-roll / lookback before the recording proper):
    an estimate of the room's floor. The whole-window RMS used before held the wake word itself, so ``noisy`` fired on
    nearly every wake turn (docs/knowledge/voice-reflex-noise-input.md); the minimum chunk is the pause around it. Steady
    music or TV keeps even the quietest chunk high, which is what ``noisy`` is for. All-zero chunks (the Jabra's mute) are
    skipped. None when there is no usable frame (then ``noisy``: unknown is silence)."""
    try:
        if not frames or n <= 0:
            return None
        best = None
        for f in frames[:n]:
            a = np.frombuffer(f, dtype=np.int16)
            if a.size == 0 or not a.any():
                continue                  # digital zeros are the Jabra's own playback mute, not a quiet room: no evidence
            rms = float(np.sqrt(np.mean(a.astype(np.float64) ** 2)))
            db = max(-120.0, min(0.0, 20.0 * math.log10(max(rms, 1e-9) / 32768.0)))
            best = db if best is None else min(best, db)
        return best
    except Exception:  # noqa: BLE001
        return None


def _reflex_ctx(fs: "_FirstSound", *, talking: "bool | None", verdict_ms: "float | None", bank=None, state=None):
    """The reflex's inputs for this turn from the close-time snapshot. An input the daemon cannot state maps to the SILENT
    side: unknown speech length -> 0 (short), unknown mute -> 80 ms (muted), unknown floor -> 0 dBFS (noisy), unknown idle ->
    1000 h (idle_greeting). ``bank`` None = no bank (``no_bank`` once every other guard passes)."""
    c = fs._close
    rule = c.get("rule")
    rule = "max_duration" if rule == "cap" else rule if rule in _reflex.RULES else "other"
    muted = fs._muted(c)
    noise = _rms_floor_dbfs(c.get("frames"), int(c.get("skip", 0) or 0))
    idle_s, speech_ms, hour = c.get("idle_s"), c.get("speech_ms"), c.get("hour")
    return _reflex.Ctx(
        rule=rule, speech_ms=speech_ms if isinstance(speech_ms, int) and speech_ms >= 0 else 0,
        muted_ms=muted if muted >= 0 else 80, turn_kind=fs.win, capped=c.get("rule") == "cap",
        other_player=c.get("busy"), noise_dbfs=noise if noise is not None else 0.0,
        local_hour=hour if isinstance(hour, int) and 0 <= hour <= 23 else 12,
        since_last_s=_reflex.since_last(state, _fs_now()) if state is not None else None,
        idle_h=(idle_s / 3600.0) if isinstance(idle_s, (int, float)) and idle_s >= 0 else 1000.0,
        prev_question=bool(c.get("prev_q")), chain_turns_since=None,
        bank_voice=bank.voice if bank is not None else None,
        current_voice=_reflex_current_voice() if bank is not None else None,
        takes=bank.take_ids if bank is not None else (),
        committed=c.get("committed") is True, media_active=c.get("media"), talking=talking,
        guest=_reflex_guest(fs),
        speaker_accept=fs.spk, speaker_model=_rn34.MODEL_ID if (fs.spk is not None and _rn34 is not None) else None,
        verdict_ms=verdict_ms)


def _reflex_verdict_ms(fs: "_FirstSound") -> "int | None":
    """When the speaker verdict was ready, relative to the close. Ready BEFORE the close (a speculative wake scored early)
    is available at once: 0, never "late". None only when there is no verdict, no ready time or no close to measure from."""
    if fs.spk is None or fs.spk_at is None:
        return None
    rel = fs.rel_ms(fs.spk_at)          # takes the committed close first when a speculative turn has not yet
    if fs._close is None:
        return None
    return max(0, rel)


def _shadow_reflex_skip(fs: "_FirstSound") -> str:
    """The POST-HOC shadow (REFLEX_MODE shadow / on, on a turn the real-time controller did not take): what decide() WOULD
    have said on the real close-time inputs, the master switch forced on IN THIS CALL ONLY. Plays nothing, loads no bank (no bank = ``no_bank`` once every other guard passes, i.e.
    "would have played"), runs at the turn's end after the stream. It does NOT evaluate the still-talking rule (that needs the
    live mic window): ``talking`` is passed as False here, so only REFLEX_MODE shadow / on states it."""
    if _reflex is None:
        return "-"
    try:
        import dataclasses
        if fs._close is None:
            return "not_committed"
        ctx = _reflex_ctx(fs, talking=False, verdict_ms=_reflex_verdict_ms(fs))
        d = _reflex.decide(ctx, None, s=dataclasses.replace(_reflex.settings(), enabled=True))
        return d.skip if d.skip in _reflex.SKIPS else "-"
    except Exception:  # noqa: BLE001  # the instrument never costs the line
        return "-"


# ── Panel reflex wiring (REFLEX_MODE = off | shadow | on, default OFF; docs/knowledge/voice-reflex.md) ─────────────────────
# The ONE switch REFLEX_MODE is read above:  off (default) = nothing runs (``skip=-``);  shadow = the real decision is made on
# every eligible turn, with the real bank, and LOGGED (``REFLEX_DECISION``), no sound;  on = it may play one take - but ONLY
# when ``_REFLEX_ON_ALLOWED`` is True, and it is False: see below.
# The env ``REFLEX_ENABLED`` the module reads is IGNORED here (modes force it per call), so there is no second switch.
# Nothing here runs on the audio path, and the window opens only once the turn is committed to its POST (``_reflex_begin`` is the last step before it): the decision and the player run on ONE long-lived reflex worker (started at daemon start; a turn only enqueues to it). The
# reply is never delayed: when its first audio arrives (``_reflex_note_reply`` in the first-chunk branch), a pending reflex is
# dropped (skip ``reply_first``) and a playing one is CUT (terminate), never waited for. The reflex player is NOT registered
# (``_register_tts_process``): a registered player would start the barge monitor's grace before the reply's onset.
# ``on`` IS BLOCKED. The contract: the reflex must not be able to play before a crisis / medical / refusal reply, and nothing
# at the close can know the turn is one (the panel has no transcript until the server's first frame, ~0.4 s after the POST,
# later than the reflex would play). Until a gate that CAN know exists, ``REFLEX_MODE=on`` runs as ``shadow`` (decides, logs
# ``mode=shadow``, plays nothing) and says so once at start. Flipping this constant is a reviewed code change, not a setting:
# it is pinned False by tests/unit/test_voice_daemon_reflex_wiring.py, and docs/knowledge/voice-reflex.md says "on" is not
# allowed. The tests that exercise the (gated) player set it True on their own module copy only.
_REFLEX_ON_ALLOWED = False


def _reflex_effective_mode(mode: str) -> str:
    """The mode a turn really runs in: ``on`` without ``_REFLEX_ON_ALLOWED`` is ``shadow`` (never a sound)."""
    if mode == "on" and not _REFLEX_ON_ALLOWED:
        return "shadow"
    return mode if mode in ("off", "shadow", "on") else "off"


_REFLEX_TALK_MIN_OBS_MS = 160    # the post-close mic must have covered this long before "nobody is talking" can be stated
_REFLEX_TALK_STALE_MS = 300      # ... and its newest chunk must be this fresh
_REFLEX_POLL_S = 0.02
# Playback of a take: written in small fixed chunks by a feeder thread, so a stalled or slow player pipe can never pin the
# reflex thread inside one blocking write. The cut is a poll on the reflex's own thread: the reply's first audio (or the turn's
# end) is seen within ``_REFLEX_CUT_POLL_S`` and the player is then SIGKILLed (a blocked feeder write then fails at once: the
# pipe's read end is gone). Worst case from "reply audio starts" to "the reflex stops being fed and the player is dead" is
# ``_REFLEX_CUT_BOUND_S`` (one poll + the kill + scheduling slack). Sound already inside the player's own ALSA buffer is not
# recallable [inferred]. The reply path only sets an Event, so it is never delayed by any of this.
_REFLEX_CHUNK_MS = 20
_REFLEX_CUT_POLL_S = 0.01
_REFLEX_CUT_BOUND_S = 0.05
_REFLEX_BANK = None              # the loaded Bank (zoe_voice_reflex.Bank) or None
_REFLEX_STATE: dict = {}         # {"recent": [<=2 take ids], "last_at": monotonic s}: in memory, reset by a restart
_REFLEX_SHADOW_STATE: dict = {}  # the same budget / rotation state for shadow would-plays only; never read or written by a real play
_REFLEX_LOCK: "threading.Lock | None" = None     # created with the worker (mode shadow / on); off creates nothing
_REFLEX_CUR: "_ReflexTurn | None" = None
_REFLEX_DONE_VOICE: "str | None" = None   # the household voice named by a done frame (additive key; absent on today's server)


def _reflex_current_voice() -> "str | None":
    """The household's current voice: a done frame's ``voice`` when the server sends one, else the panel's declared
    ``REFLEX_VOICE``. None = unknown = ``voice_mismatch`` = silence. A voice change needs a re-rendered bank AND this value."""
    v = _REFLEX_DONE_VOICE or (os.environ.get("REFLEX_VOICE") or "").strip()
    return v or None


# The shadow's SAFETY COUNT (the contract: shadow must COUNT the crisis / medical / refusal turns the reflex would have
# played on). Nothing at the close can know a turn's class, so the count is made at the turn's END, from the server's own
# classification: an ADDITIVE done-frame key ``safety`` in this closed enum. TODAY'S SERVER SENDS NO SUCH KEY, so every turn
# logs ``class=unknown`` - the count is unavailable, never zero - until a server PR adds it (docs/knowledge/voice-reflex.md).
_REFLEX_SAFETY_CLASSES = ("none", "distress", "medical", "child_floor", "refusal")


def _reflex_note_safety(fs: "_FirstSound", v: object) -> None:
    """Remember the done frame's ``safety`` class for this turn; anything outside the closed enum is not stated (None)."""
    try:
        fs.safety = v if isinstance(v, str) and v in _REFLEX_SAFETY_CLASSES else None
    except Exception:  # noqa: BLE001
        pass


def _reflex_safety_line(fs: "_FirstSound") -> "str | None":
    """``REFLEX_SAFETY mode=<shadow|on> would_play=<0|1|pending> class=<enum|unknown>`` for a decided or pending turn, else
    None. ``would_play=1`` with a class other than none/unknown is a turn the reflex would have played before a safety
    reply: the number the contract asks the shadow to count. A worker still running at turn end is ``pending``, never
    mistaken for a settled zero. Only the turn logs this snapshot; the worker never logs a second safety line."""
    ctl = fs.reflex
    if REFLEX_MODE == "off" or ctl is None or not (ctl.pending or ctl._decided):
        return None
    would_play = "pending" if ctl.pending else "1" if ctl.would_play else "0"
    return "REFLEX_SAFETY mode=%s would_play=%s class=%s" % (ctl.mode, would_play, fs.safety or "unknown")


def _reflex_note_voice(v: object) -> None:
    global _REFLEX_DONE_VOICE
    try:
        if _reflex is not None and isinstance(v, str) and _reflex.VOICE_RE.fullmatch(v):
            _REFLEX_DONE_VOICE = v
    except Exception:  # noqa: BLE001
        pass


def _reflex_init() -> None:
    """Load the bank once at start (mode shadow / on). Fail silent: no module, no voice, no valid bank = ``no_bank``."""
    global _REFLEX_BANK
    if REFLEX_MODE == "off":
        return
    log.info("REFLEX_MODE=%s", REFLEX_MODE)
    if _reflex_effective_mode(REFLEX_MODE) != REFLEX_MODE:
        log.warning("REFLEX_MODE=on is BLOCKED: no at-close crisis/medical/refusal gate exists; running as shadow, nothing "
                    "plays (docs/knowledge/voice-reflex.md)")
    if _reflex is None or PANEL_PLATFORM == "mac":
        log.warning("REFLEX_MODE=%s but %s: the reflex stays silent", REFLEX_MODE,
                    "zoe_voice_reflex.py is not deployed" if _reflex is None else "this is not a Pi panel")
        return
    try:
        _reflex_worker_start()
    except Exception as exc:  # noqa: BLE001  # no worker = no reflex; the daemon still starts
        log.warning("REFLEX worker could not start (%s): the reflex stays silent", type(exc).__name__)
        return
    try:
        import dataclasses
        voice = _reflex_current_voice()
        res = _reflex.load_bank(voice or "", None, dataclasses.replace(_reflex.settings(), enabled=True))
        _REFLEX_BANK = res.bank
        log.info("REFLEX_BANK result=%s voice=%s bank=%s takes=%d", res.reason, voice or "-",
                 res.bank.sha8 if res.bank else "-", len(res.bank.takes) if res.bank else 0)
    except Exception as exc:  # noqa: BLE001
        log.warning("REFLEX_BANK load failed (%s): the reflex stays silent", type(exc).__name__)


# ONE long-lived reflex worker, started once at daemon start (``_reflex_init``, mode shadow / on). A turn never starts a
# thread before its POST: ``_reflex_begin`` only hands the turn's controller to this worker (``SimpleQueue.put``, which never
# blocks), so a slow thread start can never delay the real reply. No worker running = no reflex for the turn.
_REFLEX_QUEUE: "_queue_module.SimpleQueue | None" = None   # created with the worker, never at import
_REFLEX_WORKER: "threading.Thread | None" = None


def _reflex_worker_loop(q: "_queue_module.SimpleQueue") -> None:
    while not _shutdown.is_set():
        ctl = q.get()
        if ctl is None:
            return
        try:
            ctl._run()
        except Exception:  # noqa: BLE001  # one turn's failure never stops the worker
            pass
        finally:
            ctl._job.finish()


def _reflex_worker_start() -> None:
    """Start the reflex worker (idempotent). Called at daemon start, never on a turn."""
    global _REFLEX_WORKER, _REFLEX_LOCK, _REFLEX_QUEUE
    if _REFLEX_WORKER is not None and _REFLEX_WORKER.is_alive():
        return
    if _REFLEX_LOCK is None:             # first use with the mode on: nothing is created at import or with the mode off
        _REFLEX_LOCK = threading.Lock()
    if _REFLEX_QUEUE is None:
        _REFLEX_QUEUE = _queue_module.SimpleQueue()
    t = threading.Thread(target=_reflex_worker_loop, args=(_REFLEX_QUEUE,), daemon=True, name="reflex-turn")
    t.start()
    _REFLEX_WORKER = t


class _ReflexJob:
    """A controller's run on the shared worker: alive from hand-off until the worker finished it."""

    def __init__(self) -> None:
        self._done = threading.Event()

    def finish(self) -> None:
        self._done.set()

    def is_alive(self) -> bool:
        return not self._done.is_set()

    def join(self, timeout: "float | None" = None) -> None:
        self._done.wait(timeout)


class _ReflexTurn:
    """One turn's reflex. Decides on the shared reflex worker (never on the audio path; handed over only once the POST is
    the next statement, so a turn dropped before it has no reflex), logs ONE ``REFLEX_DECISION`` line, and in mode ``on``
    plays at most one take. Numbers and fixed enums only."""

    def __init__(self, fs: "_FirstSound", mode: str, bank):
        self.fs, self.mode, self.bank = fs, mode, bank
        self.t_close = float(fs._close["t"])
        self.skip = "-"                  # the decision's skip, or a runtime skip; "-" = heard (or, in shadow, would have)
        self.kind = "none"               # "heard" only once a take was really written to a player
        self.take: "str | None" = None
        self.dur_ms = -1
        self.at_ms = -1
        self.cut = False
        self.started_at: "float | None" = None
        self._decided = False
        self.would_play = False          # decide() said "heard" (in shadow: would have played); read by the safety count
        self._logged = False             # a REFLEX_DECISION row was written for this turn
        self.pending = False            # FIRST_SOUND snapshot: worker had not finished at turn end
        self._reply = threading.Event()  # the reply's first audio arrived (set by the reply path: its ONLY reflex action)
        self._over = threading.Event()   # the turn ended
        self._stop = threading.Event()   # this take's feeder must write nothing more (cut, end of wait, or done)
        self._job = _ReflexJob()         # the run on the shared worker (no per-turn thread)

    def start(self) -> None:
        """Hand this turn to the already-running reflex worker: one non-blocking queue put, no thread start."""
        _REFLEX_QUEUE.put(self)

    def note_reply(self) -> None:
        """The reply's first audio is about to be written. Sets ONE event and returns: no lock, no subprocess call, no wait.
        The cut of a take still playing (poll, terminate, reap) happens on the reflex's OWN thread (``_play``)."""
        self._reply.set()

    def end(self) -> None:
        """Signal only. Unsettled FIRST_SOUND fields are unknown, marked by reflex_pending=1."""
        self.pending = self._job.is_alive()
        self._over.set()

    def fields(self, fs: "_FirstSound") -> tuple:
        """(reflex kind, at_ms, dur_ms, cut, gap_ms) for the FIRST_SOUND line."""
        if self.pending:
            return "none", -1, -1, -1, -1  # unknown, not a claim that nothing played or that a cut finished
        if self.kind != "heard" or self.started_at is None:
            return "none", -1, -1, 0, -1
        gap = 0 if self.cut else -1       # a cut reflex had no gap: the reply started over its tail
        if not self.cut and fs.first_at is not None:
            gap = max(0, int(round((fs.first_at - (self.started_at + self.dur_ms / 1000.0)) * 1000.0)))
        return "heard", self.at_ms, self.dur_ms, 1 if self.cut else 0, gap

    def _run(self) -> None:
        global _REFLEX_SHADOW_STATE
        try:
            import dataclasses
            s = dataclasses.replace(_reflex.settings(), enabled=True)
            deadline = s.score_deadline_ms / 1000.0
            talking, obs = None, 0
            while True:                  # wait (off the audio path) for the post-close mic to say whether anyone is talking
                now = _fs_now()
                talking, obs = _TALK.peek(now)
                if (talking is not None or now - self.t_close >= deadline or self._reply.is_set()
                        or self._over.is_set() or _shutdown.is_set()):
                    break
                time.sleep(_REFLEX_POLL_S)
            now = _fs_now()
            decided_ms = (now - self.t_close) * 1000.0
            self._decided = True
            if self._reply.is_set():
                self.skip = "reply_first"
                self._log(decided_ms, obs, "none")
                return
            if self._over.is_set() or _shutdown.is_set():
                self.skip = "late"
                self._log(decided_ms, obs, "none")
                return
            self.fs.take_speaker_job()   # SPEAKER_ID_ASYNC: a claim READY by now counts; one still scoring is unknown (silence)
            playing = self.mode == "on" and _REFLEX_ON_ALLOWED
            with _REFLEX_LOCK:
                state = dict(_REFLEX_STATE if playing else _REFLEX_SHADOW_STATE)
            # The speaker gate judges when the verdict was READY (stamped where it arrived: fs.spk_at), never when this
            # worker got round to deciding: a verdict on time stays on time however late the mic or the scheduler made us.
            d = _reflex.decide(_reflex_ctx(self.fs, talking=talking, verdict_ms=_reflex_verdict_ms(self.fs), bank=self.bank,
                                           state=state), state, s=s)
            self.skip, self.take = d.skip, d.take
            self.would_play = d.kind == "heard"
            self._log(decided_ms, obs, d.kind)
            if d.kind == "heard" and self.mode == "on" and _REFLEX_ON_ALLOWED:   # on is BLOCKED: see _REFLEX_ON_ALLOWED
                self._play(d)
            elif d.kind == "heard":             # shadow: a would-play spends the budget exactly as a real play would
                with _REFLEX_LOCK:
                    _REFLEX_SHADOW_STATE = _reflex.record(_REFLEX_SHADOW_STATE, d, _fs_now())
        except Exception as exc:  # noqa: BLE001  # a reflex failure never touches the turn
            self._decided = True
            if not self._logged:         # context or decision failed before any row: account for the turn (skip=error)
                self.skip = "error"
                try:
                    self._log((_fs_now() - self.t_close) * 1000.0, 0, "none")
                except Exception:  # noqa: BLE001
                    pass
            elif self.skip == "-":
                self.skip = "player_failed" if self.kind == "none" else self.skip
            log.debug("reflex: %s", type(exc).__name__)

    def _log(self, decided_ms: float, obs: int, kind: str) -> None:
        self._logged = True
        c = self.fs._close or {}
        noise = _rms_floor_dbfs(c.get("frames"), int(c.get("skip", 0) or 0))
        log.info("REFLEX_DECISION mode=%s kind=%s skip=%s take=%s decided_ms=%d talk_obs_ms=%d noise_db=%d spk=%d media=%d "
                 "win=%s bank=%s", self.mode, kind, self.skip, self.take or "-", int(round(decided_ms)), int(obs),
                 int(round(noise)) if noise is not None else -999,
                 1 if self.fs.spk is True else 0 if self.fs.spk is False else -1, self.fs._media(c), self.fs.win,
                 self.bank.sha8 if self.bank is not None else "-")

    def _play(self, d) -> None:
        take = self.bank.takes.get(d.take) if self.bank is not None else None
        if take is None:
            self.skip = "no_bank"
            return
        if self._reply.is_set() or self._over.is_set():
            self.skip = "reply_first"    # late-skip: the reply (or the end of the turn) came before the player could start
            return
        try:
            proc = _PLATFORM.start_pcm_stream(_reflex.BANK_RATE, _reflex.BANK_CHANNELS, _reflex.BANK_WIDTH)
        except Exception:  # noqa: BLE001
            self.skip = "player_failed"
            return
        if self._reply.is_set() or self._over.is_set():
            self.skip = "reply_first"    # the reply came while the player spawned: kill it unwritten
            self._reap(proc, kill=True)
            return
        chunk = max(2, int(_reflex.BANK_RATE * _reflex.BANK_CHANNELS * _reflex.BANK_WIDTH * _REFLEX_CHUNK_MS // 1000))
        chunk -= chunk % (_reflex.BANK_CHANNELS * _reflex.BANK_WIDTH)      # whole sample frames only
        pcm = take.pcm
        try:
            t0 = _fs_now()
            proc.stdin.write(pcm[:chunk])   # the first chunk, inline: a fresh pipe is empty so it cannot block, and a dead player fails here
            proc.stdin.flush()
        except Exception:  # noqa: BLE001
            self.skip = "player_failed"
            self._reap(proc, kill=True)
            return
        feeder = None
        if len(pcm) > chunk:
            feeder = threading.Thread(target=self._feed, args=(proc, pcm, chunk), daemon=True, name="reflex-feed")
            feeder.start()
        else:
            self._close_stdin(proc)
        self.started_at, self.dur_ms, self.kind = t0, int(take.dur_ms), "heard"
        self.at_ms = int(round((t0 - self.t_close) * 1000.0))
        global _REFLEX_STATE
        with _REFLEX_LOCK:               # the reflex thread's own state lock: the reply path never takes it
            _REFLEX_STATE = _reflex.record(_REFLEX_STATE, d, _fs_now())
        # The CUT lives here, on the reflex's own thread: wait (here, never on the reply path) for the take to end or the
        # reply's first audio; if the reply came while the take still plays, stop feeding and kill the player.
        deadline = time.monotonic() + take.dur_ms / 1000.0 + 2.0
        try:
            while proc.poll() is None and time.monotonic() < deadline:
                if self._reply.is_set() or self._over.wait(timeout=_REFLEX_CUT_POLL_S) or _shutdown.is_set():
                    if proc.poll() is None:
                        self.cut = True
                        self._stop.set()
                        self._reap(proc, kill=True)
                    return
            if feeder is not None:
                feeder.join(timeout=1.0)
            self._reap(proc, kill=False)
        finally:
            self._stop.set()             # whatever ended the wait, the feeder writes nothing more
            if feeder is not None:
                feeder.join(timeout=0.2)

    def _feed(self, proc, pcm: bytes, chunk: int) -> None:
        """Feeder thread: the rest of the take, one small chunk per write, checking the stop signal before each. Its blocking
        write is the only thing a stalled player can pin, and the cut (a kill from ``_play``) breaks it with a pipe error."""
        try:
            for i in range(chunk, len(pcm), chunk):
                if self._stop.is_set() or self._reply.is_set() or self._over.is_set() or _shutdown.is_set():
                    return
                proc.stdin.write(pcm[i:i + chunk])
                proc.stdin.flush()
        except Exception:  # noqa: BLE001  # a dead / killed player: the cut or the end of the take, never a turn error
            pass
        finally:
            self._close_stdin(proc)

    @staticmethod
    def _close_stdin(proc) -> None:
        try:
            proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _reap(proc, *, kill: bool, timeout: float = 1.0) -> None:
        try:
            if kill:
                proc.kill()
            proc.wait(timeout=timeout)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass


def _reflex_begin(fs: "_FirstSound") -> None:
    """Hand this turn's reflex controller to the running reflex worker (REFLEX_MODE shadow / on). Never raises, never waits,
    never starts a thread: with no live worker the turn simply has no reflex."""
    global _REFLEX_CUR
    try:
        if (REFLEX_MODE == "off" or _reflex is None or PANEL_PLATFORM == "mac" or fs._speculative
                or fs._close is None or _REFLEX_WORKER is None or not _REFLEX_WORKER.is_alive()):
            return
        ctl = _ReflexTurn(fs, _reflex_effective_mode(REFLEX_MODE), _REFLEX_BANK)
        fs.reflex = ctl
        _REFLEX_CUR = ctl
        ctl.start()
    except Exception:  # noqa: BLE001
        pass


def _reflex_end(fs: "_FirstSound") -> None:
    global _REFLEX_CUR
    ctl = fs.reflex
    if ctl is not None:
        ctl.end()
        if _REFLEX_CUR is ctl:
            _REFLEX_CUR = None


def _reflex_note_reply() -> None:
    """Called where the reply's first audio is about to be written (only when REFLEX_MODE is not off). Never raises, never
    waits: a global read and ``note_reply`` (one Event.set). A no-op with no reflex this turn."""
    ctl = _REFLEX_CUR
    if ctl is not None:
        try:
            ctl.note_reply()
        except Exception:  # noqa: BLE001
            pass


def _fs_note_write(t_start: float, t_end: float, dur_s: float) -> None:
    """Record one landed PCM write of the current streamed turn in memory. Never logs (see the block comment)."""
    fs = getattr(_fs_local, "turn", None)
    if fs is None:
        return
    try:
        fs.write(t_start, t_end, dur_s)
    except Exception:  # the instrument must never touch playback
        pass


def _feed_pcm_chunk(aplay, wav_bytes: bytes, tag: object = None):
    """Strip the WAV header and stream raw PCM into a single persistent aplay so
    sentence chunks play gaplessly. Starts aplay on the first chunk (format taken
    from that chunk's header) and registers it as the active TTS process so the
    barge-in thread can stop it."""
    try:
        pcm, rate, ch, width = _pcm_from_wav(wav_bytes)
    except Exception as exc:
        log.debug("bad wav chunk: %s", exc)
        return aplay
    pcm = _trim_chunk_silence(pcm, rate, ch, width)
    if tag is None:
        tag = getattr(_fs_local, "chunk_tag", None)   # set by the streamed turn from the chunk header
    if aplay is None:
        # A player that cannot start raises (Popen: FileNotFoundError; Mac: OSError /
        # NotImplementedError). _do_single_turn_stream treats that as "nothing played"
        # and falls back to the blocking turn, instead of counting the reply as heard.
        aplay = _PLATFORM.start_pcm_stream(rate, ch, width)
        _register_tts_process(aplay)
        if BARGE_DUCK_ENABLED or VOICE_PLAYED_REPORT:
            _PLAYOUT.reset()
    t_start = t_end = None
    try:
        if aplay.stdin:
            t_start = _fs_now()  # the bytes are offered NOW (the player is already reading its pipe)
            aplay.stdin.write(pcm)
            aplay.stdin.flush()
            t_end = _fs_now()    # the whole chunk is accepted (a chunk over the pipe size blocks until then)
            if (BARGE_DUCK_ENABLED or VOICE_PLAYED_REPORT) and rate and ch and width:
                _PLAYOUT.note(time.monotonic(), len(pcm) / float(rate * ch * width), tag)
    except (BrokenPipeError, ValueError, OSError):
        pass
    if t_end is not None and rate and ch and width:
        _fs_note_write(t_start, t_end, len(pcm) / float(rate * ch * width))
    return aplay


class _SpeculativeTurn:
    """Daemon side of the B1.1 protocol (docs/architecture/b1-speculative-turn-start.md).

    ``fire(wav)`` at the first verdict starts the speculative /turn_stream in a
    thread (the server holds the audio); ``recording_closed(resumed)`` is the
    recorder's hand-off; ``finish(final_wav)`` sends the verdict — ``commit``
    when nothing followed the first verdict, ``resolve`` + the final utterance
    when speech resumed — and joins the thread. ``cancelled`` afterwards means
    the server dropped the speculative turn and the caller must run the normal
    turn on the full recording (with the claim scored here, never re-scored).
    """

    def __init__(self, pa: pyaudio.PyAudio, *, window: str = "", conversation: bool = False):
        self.pa = pa
        # A follow-up / conversation window turn (ZOE_SPECULATIVE_TURN=windows): carried on the
        # speculative request so the server applies the window speaker gate to it.
        self.window = window
        self.conversation = conversation
        self.turn_id = uuid.uuid4().hex
        self.fired = False
        self.resumed = False
        self.cancelled = False
        # ``gated`` flips on the server's ``speculation: gated`` ack — the first
        # frame of every gated stream. Audio on this stream WITHOUT it proves the
        # server is not gating (its flag is off) → ``ungated``: play nothing.
        # Timing cannot prove this (a slow ungated server answers late).
        self.gated = False
        self.ungated = False
        self.voice_claim: object = _CLAIM_UNSET
        self.wait_delta_ms: float | None = None
        self._t_fire: float | None = None
        self._thread: threading.Thread | None = None
        self._played = False

    def fire(self, wav: bytes) -> None:
        self.fired = True
        self._t_fire = time.monotonic()

        def _run() -> None:
            try:
                kw: dict = {}
                if self.window:
                    kw["window"] = self.window
                if self.conversation:
                    kw["conversation"] = True
                self._played = _do_single_turn_stream(
                    self.pa, wav, prompt_on_empty=False, speculation=self, **kw)
            except Exception as exc:
                log.warning("speculation: stream thread failed (%s) — treating as cancelled", exc)
                self.cancelled = True
                self._played = False

        self._thread = threading.Thread(target=_run, daemon=True, name="spec-turn")
        self._thread.start()
        log.info("speculation: fired turn_id=%s (%.2fs of audio)", self.turn_id, len(wav) / (2.0 * SAMPLE_RATE))

    def recording_closed(self, *, resumed: bool) -> None:
        self.resumed = resumed
        if self._t_fire is not None:
            self.wait_delta_ms = (time.monotonic() - self._t_fire) * 1000.0

    def abandon(self) -> None:
        """The recording that fired this speculation was dropped (too short, mic error): tell
        the server to drop the prefix (``cancel``) and wait for the stream to end. Nothing plays."""
        if not self.fired:
            return
        self.cancelled = True
        if not self.ungated:
            resp = _api_post("/api/voice/turn_stream/speculation",
                             {"turn_id": self.turn_id, "action": "cancel"}, timeout=15, retries=0)
            log.info("speculation: cancel turn_id=%s (recording dropped) verdict=%s",
                     self.turn_id, resp.get("verdict", resp.get("error", "?")))
        if self._thread is not None:
            self._thread.join(timeout=90)

    def finish(self, final_wav: bytes) -> bool:
        """Send the verdict and wait for the speculative stream. Returns played."""
        if self._thread is not None and self.ungated:
            self._thread.join(timeout=90)
        if self.ungated:
            # The server ran the prefix as an ordinary turn (its flag is off):
            # there is no gate to post to (409) and nothing may be played or
            # re-POSTed — the prefix WAS processed. Silent turn; latched off.
            return False
        # A speculation this daemon already dropped (junk on a window stream) must never be
        # committed: a commit could release deferred writes the caller's re-run repeats.
        action = "cancel" if self.cancelled else ("resolve" if self.resumed else "commit")
        body: dict = {"turn_id": self.turn_id, "action": action}
        if action == "resolve":
            body["audio_base64"] = base64.b64encode(final_wav).decode()
        resp = _api_post("/api/voice/turn_stream/speculation", body, timeout=15, retries=0)
        if resp.get("error") == "HTTP 409":
            # Only an ungated server (flag off) answers 409 here (a max-hold
            # close is 404). Latch off; the stream thread plays nothing without
            # the ack anyway, and nothing may be re-POSTed (prefix processed).
            log.error("speculation: verdict refused (409) — server is NOT gating turn_id=%s; "
                      "speculation disabled until restart. Set ZOE_SPECULATIVE_TURN on the server "
                      "or off on this panel.", self.turn_id)
            self.ungated = True
            _speculation_disabled.set()
        log.info("speculation: %s turn_id=%s verdict=%s wait_delta=%.0fms",
                 action, self.turn_id, resp.get("verdict", resp.get("error", "?")),
                 self.wait_delta_ms or -1.0)
        # Whatever the verdict POST returned, the STREAM is the source of truth:
        # a lost verdict ends in the server's max-hold cancel, which the thread
        # sees as a cancelled done frame. Nothing plays without a commit.
        if self._thread is not None:
            self._thread.join(timeout=90)
            if self._thread.is_alive():
                log.warning("speculation: stream thread still alive after join — not re-POSTing")
                return False
        return self._played and not self.cancelled


def _do_single_turn_stream(pa: pyaudio.PyAudio, wav: bytes, *, prompt_on_empty: bool = True,
                           conversation: bool = False, voice_claim: object = _CLAIM_UNSET,
                           speculation: "_SpeculativeTurn | None" = None,
                           window: str = "", can_continue: bool = False,
                           continued: bool = False, wake_turn: bool = False) -> bool:
    """Streaming turn: POST audio to /api/voice/turn_stream and play each TTS
    sentence chunk as it arrives (no buffer phrase — first audio ~1.3s). Falls
    back to the blocking _do_single_turn on any error.

    ``voice_claim`` lets a caller hand over an already-scored claim (the B1.1
    normal-turn re-run after a cancelled speculation) — re-scoring would append
    a second shadow row for one spoken turn. ``speculation`` marks the request
    speculative (server holds audio until the verdict) and receives the outcome.

    ``window`` ("followup" / "conversation"; "" for a wake turn) and
    ``prev_reply_question`` tell the server which kind of no-wake-word window this
    was (ZOE_FOLLOWUP_ADDRESSED, default off server-side). ``can_continue`` says this
    daemon honours an ``incomplete`` done frame (the transcript ended mid-clause, no
    brain ran: ``_last_turn_flags["incomplete"]``); ``continued`` marks the merged
    retry so it is never held twice. A ``skipped`` frame (side speech, no brain)
    returns False. All three are additive payload keys an old server ignores.

    Every call logs ONE ``FIRST_SOUND`` line after the turn (log-only instrument, see _FirstSound).
    """
    fs = _FirstSound(speculative=speculation is not None,
                     win=("wake" if wake_turn or (speculation is not None and not window) else
                          window if window in ("followup", "conversation") else "barge"))
    prev = getattr(_fs_local, "turn", None)
    _fs_local.turn = fs
    # The turn's ONE read of REFLEX_MODE: every reflex branch below, in _stream_turn and in the FIRST_SOUND line, uses it.
    reflex_on = REFLEX_MODE != "off"
    try:
        return _stream_turn(pa, wav, fs, prompt_on_empty=prompt_on_empty, conversation=conversation,
                            voice_claim=voice_claim, speculation=speculation, window=window,
                            can_continue=can_continue, continued=continued, wake_turn=wake_turn,
                            reflex_on=reflex_on)
    finally:
        _fs_local.turn = prev
        if reflex_on:
            try:
                _reflex_end(fs)  # signal only: no turn-path wait for the daemon worker
            except Exception:  # noqa: BLE001
                pass
            try:
                fs.shadow_reflex()  # after the stream: a shadow decide(), logged as skip=, never acted on
            except Exception:  # noqa: BLE001
                pass
            try:
                safety_line = _reflex_safety_line(fs)  # one snapshot, never wait for the worker's decision
                if safety_line:
                    log.info("%s", safety_line)
            except Exception:  # noqa: BLE001
                pass
        _talk_box: list = []

        def _talk() -> "tuple[int, int, int]":
            if not _talk_box:
                _talk_box.append(_TALK.take())   # take() consumes: FIRST_SOUND and TAIL_AB read the same window
            return _talk_box[0]
        for make in (fs.pcm_line, lambda: fs.line(_talk(), reflex_on), lambda: fs.ab_line(_talk())):
            try:
                _row = make()
                if _row:
                    log.info("%s", _row)
            except Exception as exc:  # the instrument must never change the turn's outcome
                log.debug("first-sound instrument: %s", type(exc).__name__)


def _stream_turn(pa: pyaudio.PyAudio, wav: bytes, fs: "_FirstSound", *, prompt_on_empty: bool,
                 conversation: bool, voice_claim: object, speculation: "_SpeculativeTurn | None",
                 window: str, can_continue: bool, continued: bool, wake_turn: bool, reflex_on: bool = False) -> bool:
    """The body of _do_single_turn_stream (which owns the first-sound record ``fs``). ``reflex_on`` is the turn's ONE read of
    REFLEX_MODE (made by the caller); this body never reads the mode itself."""
    global _tts_process, _prev_reply_asked
    import time as _time

    audio_b64_wav = base64.b64encode(wav).decode()
    # One id per streamed turn: keys the late speaker claim (SPEAKER_ID_ASYNC) and the played report
    # (VOICE_PLAYED_REPORT). Additive payload key; an older server ignores it.
    utt_id = uuid.uuid4().hex
    speaker_job: "_SpeakerJob | None" = None
    speaker_pending = False
    # Sentinel, not None: if scoring RAISES, the fallback must re-score rather
    # than inherit a None that looks like a completed no-match. Only a scoring
    # call that actually returned replaces it. In shadow mode the call returns
    # None at once and the background scorer it started owns this turn's one
    # row, so that None is final too — the fallback must not score again.
    scored_here = voice_claim is _CLAIM_UNSET  # reflex instrument only: a claim carried in has no verdict time
    if voice_claim is _CLAIM_UNSET and _speaker_async_ok(speculation):
        # SPEAKER_ID_ASYNC: the embedding (~115-230 ms on the Pi) no longer holds the POST.
        try:
            speaker_job = _SpeakerJob(wav)
        except Exception as exc:  # noqa: BLE001 - a thread that cannot start (RuntimeError) must not end the turn: score inline
            log.warning("speaker-async: could not start the scorer thread (%s) - scoring inline", type(exc).__name__)
            speaker_job = None
        if speaker_job is not None:
            voice_claim = speaker_job.attach_or_defer(utt_id)
            speaker_pending = voice_claim is _CLAIM_UNSET
            if not speaker_pending and voice_claim:   # the sentinel is a truthy object(): test it first
                log.info("speaker-async: claim ready before the POST (%d ms after scoring started)", speaker_job.age_ms())
    if voice_claim is _CLAIM_UNSET and speaker_job is None:
        try:
            voice_claim = _speaker_claim_to_attach(wav)
            if voice_claim:
                log.info("Speaker claim: %s (%.3f)", voice_claim[0], voice_claim[1])
        except Exception:
            pass
    if reflex_on:
        try:  # reflex instrument: the at-close speaker verdict and when it was ready (a claim carried in has no time)
            if speaker_job is not None:
                fs.speaker_job = speaker_job   # SPEAKER_ID_ASYNC: read at the turn's end (_FirstSound.shadow_reflex)
            else:
                fs.speaker(voice_claim, _fs_now() if scored_here else None)
        except Exception:  # noqa: BLE001
            pass
    if speculation is not None:
        speculation.voice_claim = voice_claim
    _last_turn_flags.clear()
    if voice_claim is not _CLAIM_UNSET:
        _last_turn_flags["voice_claim"] = voice_claim  # a held turn's retry reuses it
    elif speaker_job is not None:
        _last_turn_flags["speaker_job"] = speaker_job  # ... or waits for the late one (SPEAKER_ID_ASYNC)
    payload: dict = {"audio_base64": audio_b64_wav, "panel_id": PANEL_ID, "utt_id": utt_id}
    if speaker_pending:
        payload["speaker_pending"] = True
    if prompt_on_empty and speculation is None and _turn_close.get("rule") in _SPEECH_CLOSE_RULES:
        # The recording closed on real SPEECH (not a no-speech wake) and this turn would chime on an empty transcript:
        # the server may answer an empty STT with a short spoken "Sorry?" instead (ZOE_STT_EMPTY_REPAIR, server side).
        payload["empty_repair_ok"] = True
    if speculation is not None:
        payload["speculative"] = True
        payload["turn_id"] = speculation.turn_id
    if window in ("followup", "conversation"):
        # A speculative window turn (ZOE_SPECULATIVE_TURN=windows) carries it too: the server applies the window
        # speaker gate to it. A wake turn's speculation has no window, so its payload is unchanged.
        payload["window"] = window
        if _prev_reply_asked:
            payload["prev_reply_question"] = True
    if can_continue and speculation is None:
        payload["can_continue"] = True
    if continued:
        payload["continued"] = True
    _attach_stt_stream(payload, wav, speculation)
    if conversation:
        # Tell the server we're inside an open conversation so ender phrases
        # ("that's all", "goodbye") are honoured; outside one they never fire.
        payload["conversation"] = True
    # The sentinel is a plain object() and therefore TRUTHY — it must never
    # reach the unpack below, so collapse "never scored" to "no claim" here.
    # The sentinel keeps its meaning for the fallback hand-off only.
    # A claim + raw score; the server applies its own threshold.
    payload.update(_claim_payload_fields(voice_claim))
    payload["speaker_model_state"] = _speaker_model_state()

    url = f"{ZOE_URL}/api/voice/turn_stream"
    _barge_in_requested.clear()
    _barge_stream_closed.clear()
    _note_barge_at(None)
    _fs_local.chunk_tag = None   # the server's chunk index of the audio line being fed (the played report names chunks)
    t0 = _time.monotonic()
    fs.post_at = _fs_now()
    # The reflex window opens only here: the payload is built and the POST is the very next statement, so a turn dropped
    # before this point (a raise while building it) never has a reflex. One queue put to the already-running worker: no
    # thread start before the POST.
    if reflex_on:
        _reflex_begin(fs)
    aplay = None
    ttfa = None
    transcript = ""
    reply = ""
    played_any = False
    expect_audio = False
    r = None
    # Read BEFORE this turn overwrites _prev_reply_asked: is the user answering Zoe (short answers are real) or waking her?
    answering = _answering_window(window)

    try:
        r = _zoe_http().post(url, json=payload, headers=_headers, timeout=60, stream=True, verify=VERIFY_SSL)
        r.raise_for_status()
        _set_turn_response(r)
        for raw_line in r.iter_lines(decode_unicode=False):
            if _barge_in_requested.is_set():
                log.info("Barge-in during streamed reply.")
                break
            if not raw_line:
                continue
            if expect_audio:
                expect_audio = False
                try:
                    wav_bytes = base64.b64decode(raw_line)
                except Exception:
                    continue
                if not played_any:
                    _recording_active.clear()
                    if reflex_on:
                        _reflex_note_reply()  # the reply's first audio: ONE event set; the reflex worker cuts its own take
                aplay = _feed_pcm_chunk(aplay, wav_bytes)
                if ttfa is None:
                    ttfa = _time.monotonic() - t0
                played_any = True
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8", "ignore"))
            except Exception:
                continue
            if obj.get("error"):
                log.warning("turn_stream server error: %s", obj["error"])
                break
            if speculation is not None and obj.get("speculation") == "gated":
                speculation.gated = True
                continue
            if speculation is not None and ("full_audio" in obj or "chunk" in obj) \
                    and not speculation.gated:
                # Audio on a speculative stream that never carried the gated
                # ack: the server's flag is off and it answered the prefix as an
                # ordinary turn (rollback / one-sided rollout), early or late.
                # Fail closed: play nothing (the user may still be talking),
                # never re-POST (the prefix was processed), stop speculating.
                log.error("speculation: server is NOT gating (audio without ack) turn_id=%s — "
                          "playing nothing; speculation disabled until restart. Set ZOE_SPECULATIVE_TURN "
                          "on the server or off on this panel.", speculation.turn_id)
                speculation.ungated = True
                _speculation_disabled.set()
                break
            if "full_audio" in obj:
                # Skybridge/confirmation path: voice_command returned one full
                # audio blob (wav or mp3). Play it via the robust player.
                if reflex_on:
                    _reflex_note_reply()
                if not played_any:
                    _recording_active.clear()
                if ttfa is None:
                    ttfa = _time.monotonic() - t0
                fs.header(obj)
                fs.blob()
                play_audio_b64(str(obj.get("full_audio") or ""), obj.get("content_type") or "audio/wav")
                played_any = True
                reply = obj.get("reply", "") or reply
                continue
            if obj.get("done"):
                if reflex_on:
                    _reflex_note_voice(obj.get("voice"))
                    _reflex_note_safety(fs, obj.get("safety"))
                reply = obj.get("reply", "") or reply
                if obj.get("cancelled") and speculation is not None:
                    # The server dropped the speculative turn: nothing was and
                    # nothing will be played on this stream. The caller runs
                    # the normal turn on the full recording.
                    speculation.cancelled = True
                for _k in ("conversation_mode", "conversation_end"):
                    if obj.get(_k):
                        _last_turn_flags[_k] = True
                if obj.get("incomplete"):
                    _last_turn_flags["incomplete"] = True
                if obj.get("skipped"):
                    _last_turn_flags["skipped"] = str(obj.get("skipped"))
                    _last_turn_flags["skipped_reason"] = str(obj.get("reason") or "")
                break
            if "transcript" in obj and "chunk" not in obj:
                transcript = obj.get("transcript", "") or transcript
                # Wake word only ("Hey Zoe."): the user is most likely pausing before the command. The server would
                # greet ("Good evening. What can I do for you?") over it - drop that before any audio plays; the
                # caller plays the listening cue and opens a follow-up listen (WAKE_ONLY_LISTEN).
                if _wake_only_listen(transcript, wake_turn=wake_turn, played_any=played_any,
                                     speculative=speculation is not None):
                    break
                # The server leads with the transcript, BEFORE any audio: wake-time junk is dropped HERE, so nothing is
                # played. Closing the stream (below) makes the server cancel the brain task it started for it. (STT runs
                # on the server, so this is the earliest the daemon can know.) A speculative stream keeps its own protocol.
                if speculation is None and not played_any and transcript \
                        and _is_junk_transcript(transcript, answering=answering):
                    log.info("Ignoring junk/hallucination transcript before playback: %s", utterance_tag(transcript))
                    break
                if speculation is not None and window and not played_any and transcript \
                        and _is_junk_transcript(transcript, answering=answering):
                    # A speculative WINDOW turn on junk: drop the prefix (closing the stream cancels it server-side);
                    # the caller runs the full recording as a normal window turn, which meets the junk filter there.
                    log.info("speculation: junk transcript on a window turn - cancelled %s", utterance_tag(transcript))
                    speculation.cancelled = True
                    break
                continue
            if "chunk" in obj:
                expect_audio = True
                _fs_local.chunk_tag = obj.get("chunk")
                fs.header(obj)
                continue
        _set_turn_response(None)
        # Hand the pooled connection back (or close it when the stream was left unfinished):
        # an unclosed streamed response would hold its keep-alive connection until GC.
        _close_quietly(r)
    except requests.exceptions.SSLError:
        _set_turn_response(None)
        _close_quietly(r)
        raise
    except Exception as exc:
        _set_turn_response(None)
        _close_quietly(r)
        # If we've already started speaking, re-running the blocking turn would
        # double-play (user hears a fragment, then the whole reply again). Only
        # fall back when nothing has played yet; otherwise let the partial reply
        # stand and finish draining what's queued.
        if played_any:
            if _barge_stream_closed.is_set():
                log.info("Barge-in committed: turn stream closed (%s).", type(exc).__name__)
            else:
                log.warning("turn_stream failed mid-reply (%s) — keeping partial, no re-play", exc)
            if aplay is not None:
                try:
                    if aplay.stdin:
                        aplay.stdin.close()
                except Exception:
                    pass
                while aplay.poll() is None:
                    if _barge_in_requested.is_set():
                        try:
                            aplay.terminate()
                        except Exception:
                            pass
                        break
                    time.sleep(0.05)
                with _tts_process_lock:
                    _tts_process = None
            _report_played(utt_id, played_any)
            return True
        if aplay is not None:
            try:
                aplay.kill()
            except Exception:
                pass
            with _tts_process_lock:
                _tts_process = None
        # If the server already sent the transcript, it PROCESSED this turn
        # (including any write — add to list, create event). Re-POSTing via the
        # blocking turn would execute it a SECOND time (the duplicate-writes bug).
        # Only re-POST when we got nothing back (connection died before any reply).
        if transcript:
            log.warning("turn_stream failed after server processed it (%s) — NOT re-POSTing (avoid duplicate write)", exc)
            return False
        if speculation is not None:
            # Died before the server acknowledged it: nothing was processed, so
            # the FULL recording may run as a normal turn — but from the caller,
            # never a blocking re-POST of this prefix from inside the thread.
            speculation.cancelled = True
            log.warning("turn_stream (speculative) failed with no server response (%s) — cancelled", exc)
            return False
        log.warning("turn_stream failed with no server response (%s) — falling back to blocking turn", exc)
        if speaker_job is not None and voice_claim is _CLAIM_UNSET:
            voice_claim = speaker_job.wait()   # the blocking turn carries its claim inline
        # Pass the claim we already scored: re-scoring here would append a
        # second shadow row + journal line for this one spoken turn.
        return _do_single_turn(pa, wav, prompt_on_empty=prompt_on_empty,
                               voice_claim=voice_claim, window=window, wake_turn=wake_turn,
                               utt_id=utt_id)   # same utterance: the same reminder request id if the stream was processed

    # The server answered WITHOUT running the brain (pre-brain utterance gate):
    #  * incomplete - the transcript ends mid-clause; _turn_with_monitor listens a
    #    short window and sends one merged clip. Nothing was played or written.
    #  * skipped - a follow-up window caught speech not meant for Zoe. Silence, no chime;
    #    returning False closes the 5 s follow-up loop (back to wake mode), while an open
    #    conversation keeps going.
    if _last_turn_flags.get("wake_only"):
        return False
    if _last_turn_flags.get("incomplete"):
        log.info("turn_stream: held by the server (transcript ends mid-clause) - not played")
        return False
    if _last_turn_flags.get("skipped"):
        log.info("turn_stream: not addressed to Zoe (%s) - no reply, no chime",
                 _last_turn_flags.get("skipped_reason") or "unspecified")
        return False
    _prev_reply_asked = bool(played_any) and _reply_is_question(reply)

    # Drain playback (respecting barge-in) once the stream ends.
    if aplay is not None:
        try:
            if aplay.stdin:
                aplay.stdin.close()
        except Exception:
            pass
        while aplay.poll() is None:
            if _barge_in_requested.is_set():
                try:
                    aplay.terminate()
                except Exception:
                    pass
                break
            _time.sleep(0.05)
        with _tts_process_lock:
            _tts_process = None
    _report_played(utt_id, played_any)

    if speculation is not None and speculation.ungated:
        return False
    if speculation is not None and speculation.cancelled:
        log.info("speculation: cancelled turn_id=%s %s — caller runs the normal turn",
                 speculation.turn_id, utterance_tag(transcript))
        return False
    if transcript and _is_junk_transcript(transcript, answering=answering):
        log.info("Ignoring junk/hallucination transcript: %s", utterance_tag(transcript))
        return False
    if played_any:
        log.info("turn_stream TTFA=%.2fs %s", ttfa if ttfa is not None else -1.0, utterance_tag(transcript))
        return True
    # Stream produced no audio.
    if not transcript:
        if prompt_on_empty:
            log.info("Empty transcript with no audio — retry chime.")
            _recording_active.clear()
            play_follow_up_beep()
        return False
    # Transcript present ⇒ the server PROCESSED this turn, writes included
    # (add-to-list, create-event). Re-POSTing the same wav via the blocking
    # turn executes it a SECOND time — live 2026-07-07: every barge-aborted
    # add landed twice ~1.5-2.5s apart (the duplicate-writes bug). Same rule
    # the exception path above already applies: never re-POST a processed turn.
    if _barge_in_requested.is_set():
        # User cut in before the first audio chunk — they don't want this
        # reply. Open the follow-up window for what they're saying instead.
        log.info("turn_stream: barged before first audio — not re-POSTing (reply=%r).", reply[:80])
        return True
    log.warning("turn_stream: transcript but no audio (reply=%r) — NOT re-POSTing (avoid duplicate write).", reply[:80])
    if prompt_on_empty:
        _recording_active.clear()
        play_follow_up_beep()
    return False


_FALLBACK_ONE_MOMENT = "One moment."
_FALLBACK_UNREACHABLE = "Sorry, I can't reach my brain right now. Try again in a minute."


def _post_turn_riding_restart(turn_payload: dict, on_restart=None, path: str = "/api/voice/turn") -> dict:
    """POST the blocking turn (``/api/voice/turn``, or ``/api/voice/command`` for a text turn); on a restart-shaped
    failure (502 / connect refused - the request provably did not run) say "One moment." locally and retry exactly
    once after a backoff. Everything else (500 with a body, 503/504, a dropped connection, the read timeout) is
    returned as is: a turn can execute a write, and the generic retry loop used to run one slow turn up to three
    times (2026-11-02)."""
    resp = _api_post(path, turn_payload, restart_only=True)
    if resp.get("ok", True) is not False or not resp.get("restartish"):
        return resp
    log.warning("%s: zoe-data unreachable (%s) - local 'one moment', one retry in %.1fs",
                path, resp.get("error"), VOICE_TURN_RESTART_RETRY_S)
    _restart_recovery_active.set()
    try:
        _recording_active.clear()
        if on_restart is not None:
            # Let the caller silence/finish its "thinking" buffer phrase so the two never overlap.
            try:
                on_restart()
            except Exception:
                log.debug("on_restart hook failed", exc_info=True)
        _espeak_local(_FALLBACK_ONE_MOMENT)
        time.sleep(VOICE_TURN_RESTART_RETRY_S)
        return _api_post(path, turn_payload, restart_only=True)
    finally:
        _restart_recovery_active.clear()


def _do_single_turn(pa: pyaudio.PyAudio, wav: bytes, *, prompt_on_empty: bool = True,
                    conversation: bool = False, voice_claim: object = _CLAIM_UNSET,
                    window: str = "", text: "str | None" = None, wake_turn: bool = False,
                    utt_id: str = "") -> bool:
    """Process one recorded WAV: combined STT+LLM+TTS via /api/voice/turn.

    ``wake_turn``: a wake-word turn whose transcript is only the wake word plays no reply
    (WAKE_ONLY_LISTEN; the caller listens instead). On this blocking path a slow turn's
    thinking phrase may already have played; the greeting itself never does.

    Returns True if audio was played (eligible for follow-up listening).
    Uses a single HTTP round-trip instead of separate transcribe + command calls.

    `voice_claim` lets a caller hand over a claim it already scored. The stream
    path falls back here on error, and re-scoring would append a SECOND shadow
    metrics row (and journal line) for one spoken turn — inflating the counts
    and giving one utterance two seqs, which breaks the per-seq FA/FR labelling.
    The sentinel distinguishes "not scored yet" from a scored no-match (None).

    `window` ("followup" / "conversation"; "" for a wake turn) is forwarded so the server applies the stricter no-wake-word speaker
    bar and drops an unconfirmed voice here too: the stream path's fallback used to omit it, which let a background clip clear only the
    wake bar.

    ``text`` runs the turn from a fixed transcript instead of a recording (the orb-tap pull,
    ``POST /pull``): no audio, no claim and no STT - it goes to ``/api/voice/command`` and
    the reply is played exactly as a spoken turn's is. No claim = no verdict, the same as any
    unidentified turn, so a tap never proves a voice.
    """
    _last_turn_flags.pop("wake_only", None)  # never a previous turn's, whatever path returns below
    import time as _time
    _t_pi_start = _time.monotonic()

    audio_b64_wav = "" if text else base64.b64encode(wav).decode()
    _t_encode = _time.monotonic() - _t_pi_start

    _t_vid_start = _time.monotonic()
    if text:
        voice_claim = None
    elif voice_claim is _CLAIM_UNSET:
        voice_claim = None
        try:
            voice_claim = _speaker_claim_to_attach(wav)
            if voice_claim:
                log.info("Speaker claim: %s (%.3f)", voice_claim[0], voice_claim[1])
        except Exception:
            pass
    _t_vid = _time.monotonic() - _t_vid_start

    turn_payload: dict = {"text": text, "panel_id": PANEL_ID} if text else {"audio_base64": audio_b64_wav, "panel_id": PANEL_ID}
    # One id per blocking turn, minted before the POST: a retry of this POST resends the same dict, so the server's reminder
    # request id (reminder_turn_id) is the same for the same utterance. Additive key; an older server ignores it.
    turn_payload["utt_id"] = utt_id or uuid.uuid4().hex   # a stream fallback passes the stream's id: one utterance, one id
    if voice_claim:
        # A claim + raw score; the server applies its own threshold.
        turn_payload["voice_user_id"], turn_payload["voice_score"] = voice_claim
    _speaker = None if text else _speaker_field(voice_claim)
    if _speaker is not None:
        turn_payload["speaker"] = _speaker
    if not text:
        turn_payload["speaker_model_state"] = _speaker_model_state()
    if window in ("followup", "conversation"):
        turn_payload["window"] = window

    # Run the turn in a thread so we can play a buffer phrase ONLY when the
    # answer is actually slow. Fast/cached turns (~0.5s) return before the delay
    # and play the answer directly — no filler, no added latency.
    _turn_result: dict = {}
    _restart_seen = threading.Event()
    _buf_lock = threading.Lock()
    _buf_holder: dict = {}

    def _on_restart():
        # Restart handling owns the speaker: no new buffer phrase, and wait out one already playing.
        with _buf_lock:
            _restart_seen.set()
            _bp = _buf_holder.get("proc")
        if _bp is not None:
            try:
                _bp.wait(timeout=4)
            except Exception:
                try:
                    _bp.terminate()
                except Exception:
                    pass

    def _run_turn():
        if text:
            _turn_result["resp"] = _post_turn_riding_restart(turn_payload, _on_restart, path="/api/voice/command")
        elif VOICE_ROUTE_MODE == "ha_bridge":
            _turn_result["resp"] = _bridge_post(
                "/voice/turn",
                {"panel_id": PANEL_ID, "source": "satellite_pi", "audio_base64": audio_b64_wav},
            )
        else:
            _turn_result["resp"] = _post_turn_riding_restart(turn_payload, _on_restart)

    _t_post_start = _time.monotonic()
    _turn_thread = threading.Thread(target=_run_turn, daemon=True)
    _turn_thread.start()
    _turn_thread.join(timeout=_BUFFER_DELAY_S)

    _buffer_proc = None
    if _turn_thread.is_alive():
        # Answer is taking a while → fill the gap with a "thinking" phrase.
        with _buf_lock:
            if not _restart_seen.is_set():
                _buf_holder["proc"] = _play_buffer_phrase()
        _turn_thread.join()
        _buffer_proc = _buf_holder.get("proc")

    resp = _turn_result.get("resp", {}) or {}
    ok = resp.get("ok", False)
    # The conversation loop reads the end flag from _last_turn_flags, as the stream path's done frame sets it: a blocking reply
    # (the stream's fallback) that dropped an unconfirmed voice carries it too, and must close the conversation the same way.
    _last_turn_flags.pop("conversation_end", None)
    if resp.get("conversation_end"):
        _last_turn_flags["conversation_end"] = True
    _t_server = _time.monotonic() - _t_post_start
    _t_total = _time.monotonic() - _t_pi_start
    log.info(
        "voice/turn Pi-side timing: encode=%.3fs vid=%.3fs server_rtt=%.3fs total=%.3fs buffered=%s",
        _t_encode, _t_vid, _t_server, _t_total, _buffer_proc is not None,
    )

    # If a buffer phrase is playing, let it finish before the reply so they
    # don't overlap (it's ~1.5s and the turn already took >0.8s, so usually done).
    if _buffer_proc is not None:
        try:
            _buffer_proc.wait(timeout=4)
        except Exception:
            try:
                _buffer_proc.terminate()
            except Exception:
                pass

    if not ok and not resp.get("audio_base64"):
        log.warning("Jetson voice turn failed (%s) — playing local espeak fallback", resp.get("error", "unknown_error"))
        _recording_active.clear()
        _espeak_local(_FALLBACK_UNREACHABLE)
        return False

    transcript = resp.get("text", "")
    if transcript and _wake_only_listen(transcript, wake_turn=wake_turn, played_any=False, speculative=False):
        return False  # the greeting is synthesised but never played
    if transcript:
        # The blocking turn's reply is already synthesised but NOT yet played: wake-time junk is dropped before playback.
        if _is_junk_transcript(transcript, answering=_answering_window(window)):
            log.info("Ignoring junk/hallucination transcript: %s", utterance_tag(transcript))
            return False
        log.info("Transcript: %s", utterance_tag(transcript))
    elif not resp.get("audio_base64"):
        # Avoid robot fallback speech on no-transcript turns; use a short earcon
        # and return to wake mode instead.
        if prompt_on_empty:
            log.info("Empty transcript with no audio response — playing retry chime.")
            _recording_active.clear()
            play_follow_up_beep()
        else:
            log.info("Empty follow-up transcript with no audio response — returning to wake mode.")
        return False

    audio_b64 = resp.get("audio_base64")
    if audio_b64:
        _recording_active.clear()
        play_audio_b64(audio_b64, resp.get("content_type", "audio/wav"))
        return True
    else:
        reply = resp.get("reply") or resp.get("response") or ""
        if reply:
            log.info("Reply (no audio): %s", reply)
        return False


def _follow_up_listen(pa: pyaudio.PyAudio, window_s: float | None = None,
                      hard_cap_s: float | None = None, stream_upload: bool = False,
                      speculation: "_SpeculativeTurn | None" = None, handoff_beep: bool = False) -> bytes | None:
    """Listen for speech without wake word for `window_s` (default
    FOLLOW_UP_LISTEN_S) seconds.

    Uses Silero VAD on a fresh mic stream. If speech is detected, continues
    recording on the SAME stream (no gap where words get lost) and returns
    the WAV bytes. Returns None if silence throughout the window.
    ``hard_cap_s`` raises the recording's hard cap (conversation windows).
    ``stream_upload`` (ZOE_STT_STREAM_UPLOAD) uploads the recording to the under-speech STT lane exactly as
    ``record_command`` does - set ONLY for a recording that becomes a turn of its own (follow-up / conversation
    window). The continuation listens (hard-cap merge, held-turn resume) leave it off: their audio is merged into an
    earlier clip, so a stream for it could never match the merged WAV and would clobber the earlier clip's id.
    ``speculation`` (ZOE_SPECULATIVE_TURN=windows) fires at the endpointer's first verdict exactly as in ``record_command``;
    a caller whose recording came back None must ``abandon()`` a fired one.
    """
    global _last_record_capped
    _last_record_capped = False
    uploader = None
    if stream_upload:
        _pending_stt_stream.clear()  # nothing left over from an earlier recording may name this one
    # A fresh state for a fresh window: the turn before it has ended (V-3/V-5 reset boundary).
    vad = _new_vad_stream()
    if vad is None:
        return None

    kw: dict = dict(
        format=pyaudio.paInt16, channels=1, rate=SAMPLE_RATE,
        input=True, frames_per_buffer=CHUNK_SIZE,
    )
    if _INPUT_DEVICE_INDEX is not None:
        kw["input_device_index"] = _INPUT_DEVICE_INDEX

    # Keep a short ring of the chunks scanned BEFORE VAD fires. Silero VAD only
    # crosses threshold a chunk or two into speech, so without this lookback the
    # first syllable of a follow-up ("That's" → "My") is discarded — the onset
    # clip that makes even Moonshine v2 Medium mishear. ~320ms by default.
    lookback: deque = deque(maxlen=int(os.environ.get("FOLLOWUP_LOOKBACK_CHUNKS", "4")))
    speech_detected = False
    max_prob_seen = 0.0
    chunk_count = 0
    handoff = _take_mic_handoff() if FOLLOW_UP_HANDOFF else None
    if handoff is not None:
        # FOLLOW_UP_HANDOFF: the barge monitor's stream, still open - no re-open, no 150 ms drain. Its ring (audio
        # heard after Zoe stopped, minus the echo guard) is scored first: a person who started answering already is
        # recording NOW, with their first word in the clip.
        try:
            stream = handoff.stream
            for data in handoff.ring:   # every ring chunk: the VAD state and the recording stay one contiguous stream
                lookback.append(data)
                prob = _vad_prob(vad, np.frombuffer(data, dtype=np.int16))
                chunk_count += 1
                max_prob_seen = max(max_prob_seen, prob)
                speech_detected = speech_detected or prob >= FOLLOW_UP_VAD_THRESHOLD
            if speech_detected:
                log.info("Follow-up speech already under way at hand-off (VAD max=%.2f), recording - no beep",
                         max_prob_seen)
            elif handoff_beep:
                # Nobody is talking yet: the cue as before, then drop what the open stream buffered DURING it (the beep
                # and its echo) plus one chunk of tail - the gap the old close/open/drain cost is gone either way.
                play_follow_up_beep()
                _drain_stream_backlog(stream)
                try:
                    stream.read(CHUNK_SIZE, exception_on_overflow=False)
                except Exception:
                    pass
                lookback.clear()
                vad = _new_vad_stream() or vad   # the beep was a gap in what we score: start fresh after it
        except Exception as exc:  # noqa: BLE001 - a VAD / cue error must not escape with the hand-off stream open
            log.warning("Follow-up hand-off scoring failed (%s) - closing the stream, normal listen", type(exc).__name__)
            try:
                handoff.stream.close()
            except Exception:
                pass
            handoff = None
            lookback.clear()
            speech_detected, max_prob_seen, chunk_count = False, 0.0, 0
            vad = _new_vad_stream() or vad
    if handoff is None:
        _release_mic_handoff()
        try:
            stream = pa.open(**kw)
        except OSError as exc:
            log.debug("Follow-up mic open failed: %s", exc)
            return None

        # Drain a few chunks to skip any residual beep/echo from the follow-up chime.
        drain_chunks = max(1, int(0.15 * SAMPLE_RATE / CHUNK_SIZE))
        for _ in range(drain_chunks):
            try:
                stream.read(CHUNK_SIZE, exception_on_overflow=False)
            except Exception:
                break

    deadline = time.monotonic() + (window_s if window_s is not None else FOLLOW_UP_LISTEN_S)
    try:
        while not speech_detected and time.monotonic() < deadline:
            data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            lookback.append(data)  # retain pre-trigger audio so VAD latency can't clip the onset
            prob = _vad_prob(vad, np.frombuffer(data, dtype=np.int16))
            chunk_count += 1
            if prob > max_prob_seen:
                max_prob_seen = prob
            if prob >= FOLLOW_UP_VAD_THRESHOLD:
                speech_detected = True
                log.info("Follow-up speech detected (VAD=%.2f), recording...", prob)
                break

        if not speech_detected:
            log.info("Follow-up VAD: no speech in %d chunks, max_prob=%.3f threshold=%.2f",
                     chunk_count, max_prob_seen, FOLLOW_UP_VAD_THRESHOLD)
            stream.stop_stream()
            stream.close()
            return None

        # Continue recording on the same stream — no mic close/reopen gap. Seed with
        # the lookback ring so the recording includes the pre-VAD onset (and the
        # trigger chunk, which is the last entry in the ring).
        caps = _record_caps(hard_cap_s)
        log.info("Recording follow-up command (max %ds, up to %.0fs while still speaking)...",
                 RECORD_SECONDS, caps[1] * _CHUNK_S)
        frames = list(lookback)
        n_lookback = len(frames)
        if stream_upload:
            uploader = _start_stt_stream(frames)  # same bytes, same order as the WAV below
        # The trigger chunk was already-detected speech — seed the endpointer so
        # the fast VAD tail applies from the first pause.
        endpointer = _Endpointer(spoke=True, vad=vad)  # same stream: the recording continues the scored audio
        stop_reason = "max_duration"
        n_read = 0
        t_close = None
        for _ in range(caps[1] + caps[2]):
            data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            frames.append(data)
            n_read += 1
            if uploader is not None:
                uploader.push(data)
            if endpointer.push(data, len(frames)):
                t_close = _fs_now()  # the committed close: the first-sound instrument's zero
                stop_reason = "silence"
                break
            if speculation is not None and endpointer.speculative_ready(len(frames)):
                speculation.fire(_frames_to_wav(pa, frames))
            if _record_cap_stop(n_read, caps, endpointer):
                break
        _stamp_close(t_close, endpointer, stop_reason, frames, n_lookback)
        _note_capture_end(stop_reason, n_read, caps, endpointer)
        stream.stop_stream()
        stream.close()
        if speculation is not None:
            speculation.recording_closed(resumed=endpointer.resumed_after_speculation)
        duration_s = len(frames) * CHUNK_SIZE / float(SAMPLE_RATE)
        log.info(
            "Recorded follow-up: duration=%.2fs chunks=%d stop=%s endpoint=%s tail=%s close=%s",
            duration_s, len(frames), stop_reason, endpointer.mode, endpointer.tail_rule or "-",
            endpointer.close_rule(),
        )

        too_short = len(frames) < int(0.3 * SAMPLE_RATE / CHUNK_SIZE)
        _finish_stt_stream(uploader, keep=not too_short)
        uploader = None
        if too_short:
            log.info("Follow-up too short, ignoring.")
            return None

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(pa.get_sample_size(pyaudio.paInt16))
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(b"".join(frames))
        return buf.getvalue()

    except Exception as exc:
        log.warning("Follow-up listen error: %s", exc)
        _finish_stt_stream(uploader, keep=False)  # the recording is dropped: abandon its upload too
        try:
            stream.stop_stream()
            stream.close()
        except Exception:
            pass
        return None


def _follow_up_source(pa: pyaudio.PyAudio, seed: "bytes | None", *, beep: bool = True,
                      window_s: float | None = None,
                      hard_cap_s: float | None = None,
                      speculation: "_SpeculativeTurn | None" = None) -> "bytes | None":
    """The next follow-up recording: a committed barge-in's seed (the words the
    user said over Zoe — no beep, no fresh listen), else beep + listen."""
    if seed is not None:
        log.info("Follow-up seeded by barge-in (%d bytes) — no beep", len(seed))
        _pending_stt_stream.clear()  # the seed was never uploaded
        _recording_active.set()
        return seed
    threading.Thread(target=_notify_wake_background, daemon=True, name="followup-notify").start()
    kw: dict = {}
    if FOLLOW_UP_HANDOFF and _mic_handoff is not None:
        # The open monitor stream is waiting (FOLLOW_UP_HANDOFF): the listen decides about the cue - none when the
        # person is already answering, else the cue on the open stream.
        kw["handoff_beep"] = beep
    elif beep:
        play_follow_up_beep()
    _recording_active.set()
    # This recording is a turn of its own (follow-up / conversation window): it streams to the STT lane like a wake turn.
    if hard_cap_s is not None:
        kw["hard_cap_s"] = hard_cap_s
    if speculation is not None:
        kw["speculation"] = speculation
    return _follow_up_listen(pa, window_s=window_s, stream_upload=True, **kw)


def _window_speculation(pa: "pyaudio.PyAudio", seed: "bytes | None", window: str,
                        conversation: bool = False) -> "_SpeculativeTurn | None":
    """A speculation for the next follow-up / conversation recording (ZOE_SPECULATIVE_TURN=windows
    + ZOE_SPECULATIVE_TURN), or None. Never for a barge seed: that audio is already recorded."""
    if seed is not None or not window or not ZOE_SPECULATIVE_WINDOWS or not _speculation_available():
        return None
    return _SpeculativeTurn(pa, window=window, conversation=conversation)


def _window_turn(pa: "pyaudio.PyAudio", wav: "bytes | None", turn_fn, spec: "_SpeculativeTurn | None", *,
                 window: str = "", **kw) -> "tuple[bool, bytes | None]":
    """Run a follow-up / conversation turn -> (played_audio, barge_seed). Without a fired
    speculation it is exactly ``_turn_with_monitor``. With one, the verdict is sent
    (``commit`` / ``resolve`` with the full recording, under a barge monitor); a cancelled
    speculation (the user went on speaking, a window gate, junk) runs the FULL recording as
    the normal window turn, reusing the claim scored for the prefix."""
    if spec is None or not spec.fired:
        return _turn_with_monitor(pa, wav, turn_fn, window=window, **kw)
    _monitor = _BargeMonitor(pa)
    _monitor.start()
    try:
        played = spec.finish(wav)
    finally:
        _monitor.stop()
    seed = _monitor.take_seed()
    if spec.cancelled and not spec.ungated:
        log.info("speculation: window turn re-run on the full recording (%.1fs)",
                 (len(wav) - 44) / (2.0 * SAMPLE_RATE))
        return _turn_with_monitor(pa, wav, turn_fn, window=window, voice_claim=spec.voice_claim, **kw)
    return played, seed


def voice_command(pa: pyaudio.PyAudio, oww, wake_stream=None) -> None:
    """Record, transcribe, send command, play response, then follow-up listen.

    ``wake_stream`` is the still-open always-on mic stream. The command is recorded
    from it so no audio is lost between wake and capture; it is then closed here,
    before the turn runs, because the Jabra rejects a second input stream and
    _BargeMonitor needs the device for the duration of playback.
    """
    global _ignore_wake_until
    _recording_active.set()
    follow_ups_done = 0
    # Silent drop: a wake-WORD turn (never an orb tap) whose scored audio was under the energy floor
    # plays no retry chime if nothing was heard. Only reachable with the energy gate off.
    quiet_wake = bool(WAKE_SILENT_DROP and wake_stream is not None and _wake_window_quiet)
    # B1.1: only the streaming turn has the server-side gate; the endpointer
    # itself never fires unless ZOE_SPECULATIVE_TURN is on and VAD mode is up.
    _spec = _SpeculativeTurn(pa) if _speculation_available() else None
    try:
        try:
            wav = record_command(pa, stream=wake_stream, speculation=_spec)
        finally:
            # Hand the mic device back before anything else opens it.
            if wake_stream is not None:
                try:
                    wake_stream.stop_stream()
                    wake_stream.close()
                except Exception as exc:
                    log.debug("wake stream close failed (non-fatal): %s", exc)
        if not wav:
            if _spec is not None:
                _spec.abandon()  # fired, then the recording was dropped: never leave the prefix held
            return

        _turn_fn = _do_single_turn_stream if VOICE_STREAM_ENABLED else _do_single_turn
        # Barge monitor: the wake stream is closed for this whole cycle, so
        # nothing else can hear the room while Zoe thinks/speaks. Run a
        # dedicated mic stream for the duration of the turn (record streams are
        # closed by now; follow-up windows open AFTER we stop it).
        if _spec is not None and _spec.fired:
            _monitor = _BargeMonitor(pa)
            _monitor.start()
            try:
                played_audio = _spec.finish(wav)
                if _spec.cancelled:
                    # Speculation dropped: run the FULL recording as a normal
                    # turn, handing over the claim the speculative pass scored.
                    played_audio = _turn_fn(pa, wav, voice_claim=_spec.voice_claim, prompt_on_empty=not quiet_wake)
            finally:
                _monitor.stop()
            seed_wav = _monitor.take_seed()
        else:
            # Under a barge monitor, with the long-speech / trailing-conjunction
            # guards (_turn_with_monitor): one spoken thought is one turn.
            played_audio, seed_wav = _turn_with_monitor(pa, wav, _turn_fn, wake_turn=True,
                                                        prompt_on_empty=not quiet_wake)
            if _last_turn_flags.get("wake_only"):
                played_audio, seed_wav = _listen_after_wake_only(pa, _turn_fn)
        if quiet_wake and not played_audio:
            log.info("false_wake: quiet wake window and nothing played - no retry chime.")

        # ── Conversation mode ("hey zoe, let's talk") ──
        # The server's opener fast-path marks the done frame with
        # conversation_mode; hold an open conversation: long no-wake-word
        # windows, many turns, until an ender / sustained silence / the caps.
        if _last_turn_flags.get("conversation_mode"):
            log.info("Conversation mode OPEN (window=%.0fs, max %ds/%d turns)",
                     CONV_WINDOW_S, int(CONV_MAX_S), CONV_MAX_TURNS)
            conv_deadline = time.monotonic() + CONV_MAX_S
            conv_turns = 0
            silent_windows = 0
            conv_beeped = False
            while (time.monotonic() < conv_deadline
                   and conv_turns < CONV_MAX_TURNS
                   and silent_windows < CONV_SILENT_WINDOWS):
                conv_beep = CONV_BEEP == "every" or (CONV_BEEP == "first" and not conv_beeped)
                # A barge-in seed is deliberate speech TO Zoe: no window hint, so the
                # server never judges it as side speech.
                conv_window = "" if seed_wav is not None else "conversation"
                conv_spec = _window_speculation(pa, seed_wav, conv_window, conversation=True)
                src_kw: dict = {"speculation": conv_spec} if conv_spec is not None else {}
                conv_wav = _follow_up_source(pa, seed_wav, beep=conv_beep, window_s=CONV_WINDOW_S,
                                             hard_cap_s=CONV_RECORD_SECONDS_HARD, **src_kw)
                conv_beeped = conv_beeped or (conv_beep and seed_wav is None)
                seed_wav = None
                if conv_wav is None:
                    if conv_spec is not None:
                        conv_spec.abandon()
                    silent_windows += 1
                    log.info("Conversation: silent window %d/%d",
                             silent_windows, CONV_SILENT_WINDOWS)
                    continue
                silent_windows = 0
                _, seed_wav = _window_turn(pa, conv_wav, _turn_fn, conv_spec, window=conv_window,
                                           prompt_on_empty=False, conversation=True)
                conv_turns += 1
                if _last_turn_flags.get("conversation_end"):
                    log.info("Conversation CLOSED by ender after %d turns", conv_turns)
                    break
            else:
                log.info("Conversation CLOSED (%s) after %d turns",
                         "silence" if silent_windows >= CONV_SILENT_WINDOWS else "cap",
                         conv_turns)
            return  # conversation supersedes the regular follow-up loop

        if FOLLOW_UP_LISTEN_S > 0 and FOLLOW_UP_MAX_TURNS <= 0:
            log.info("Follow-up disabled by config (FOLLOW_UP_MAX_TURNS=%d).", _FOLLOW_UP_MAX_TURNS_RAW)

        while played_audio and FOLLOW_UP_LISTEN_S > 0 and follow_ups_done < FOLLOW_UP_MAX_TURNS:
            # Re-arm the UI orb to "listening" right before follow-up capture opens.
            log.info("Follow-up listening (turn %d/%d, %.1fs window)...", follow_ups_done + 1, FOLLOW_UP_MAX_TURNS, FOLLOW_UP_LISTEN_S)
            follow_window = "" if seed_wav is not None else "followup"  # a barge seed is for Zoe
            follow_spec = _window_speculation(pa, seed_wav, follow_window)
            follow_wav = (_follow_up_source(pa, seed_wav, speculation=follow_spec) if follow_spec is not None
                          else _follow_up_source(pa, seed_wav))
            seed_wav = None
            if follow_wav is None:
                if follow_spec is not None:
                    follow_spec.abandon()
                log.info("No follow-up speech detected, returning to wake mode.")
                break
            # Follow-up misses should fall back silently to wake mode, not speak a
            # robotic retry prompt after a successful prior answer.
            played_audio, seed_wav = _window_turn(pa, follow_wav, _turn_fn, follow_spec,
                                                  window=follow_window, prompt_on_empty=False)
            follow_ups_done += 1

        if POST_PLAY_TAIL_S > 0:
            time.sleep(POST_PLAY_TAIL_S)
    finally:
        _release_mic_handoff()   # the wake loop re-opens the mic next: never leave a follow-up hand-off holding it
        _recording_active.clear()
        # NEVER SHORTEN an active wake guard (Greptile, PR #1423): an orb-tap
        # voice_command that completes while _speak_announcement's playback is
        # still pumping would otherwise cut the announcement's 600s guard down
        # to 1.5s — re-arming wake mid-announcement and inviting the echo
        # false-wake loop these cooldowns exist to prevent. max() keeps the
        # later deadline; the announcement's own finally releases it when
        # playback actually ends.
        _ignore_wake_until = max(_ignore_wake_until, time.monotonic() + POST_PLAY_COOLDOWN_S)
        try:
            oww.reset()
        except Exception as exc:
            log.debug("openWakeWord reset: %s", exc)


# ── Server-pushed spoken announcements (P-W2.3) ─────────────────────────────
# The daemon is the household SPEAKER: proactive spoken deliveries (the morning
# brief) are enqueued server-side and claimed here via GET /api/voice/announcements
# (device-token auth — the same DEVICE_TOKEN/_headers every other call uses).
# The kiosk browser was never a real audio path (guest session → /speak 401'd
# silently); this poll lane plays announces through the SAME playback machinery
# as replies, so barge-in, echo-suppression cooldown, and wake re-arm behave
# identically. Decision logic lives in zoe_voice_announce.py (same dir, pure
# stdlib) so it is unit-testable off-Pi; deploy both files together.
ANNOUNCE_POLL_ENABLED = os.environ.get("ZOE_ANNOUNCE_POLL_ENABLED", "true").lower() in ("1", "true", "yes")
ANNOUNCE_POLL_S = float(os.environ.get("ZOE_ANNOUNCE_POLL_S", "5.0"))
# While an announce is playing, hold wake detection closed (same reason as the
# post-reply cooldown: the speakerphone hears its own TTS). Ceiling only —
# playback normally ends well before this and resets the guard to the normal
# POST_PLAY_COOLDOWN_S.
_ANNOUNCE_WAKE_GUARD_MAX_S = 600.0

try:
    import zoe_voice_announce as _announce_logic
except ImportError:
    _announce_logic = None  # partial deploy: polling disabled, never a crash


def _daemon_busy() -> bool:
    """True while speaking an announce would overlap live voice activity:
    a wake→record→STT cycle, a reply's TTS playback, or the post-play cooldown
    (the tail of a turn, where follow-up windows may still open)."""
    if _recording_active.is_set() or _restart_recovery_active.is_set():
        return True
    with _tts_process_lock:
        if _tts_process is not None and _tts_process.poll() is None:
            return True
    return time.monotonic() < _ignore_wake_until


def _fetch_announcements() -> list[dict]:
    """Claim pending announcements (device-token auth). Raises on transport
    failure so the poller's backoff sees it — a restarting zoe-data (every
    deploy) must quiet the poll, not crash the daemon."""
    r = _zoe_http().get(
        f"{ZOE_URL}/api/voice/announcements",
        headers=_headers,
        timeout=10,
        verify=VERIFY_SSL,
    )
    r.raise_for_status()
    data = r.json()
    return list(data.get("announcements") or [])


def _speak_announcement(ann: dict) -> bool:
    """Synthesize + play one claimed announcement through the reply path.

    /api/voice/speak (device token) → play_audio_b64: the barge-in VAD thread
    watches _tts_process exactly as it does for replies, so the user can talk
    over an announce to stop it; wake stays suppressed while it plays and the
    normal post-play cooldown re-arms it afterwards.
    """
    global _ignore_wake_until
    text = str(ann.get("text") or "").strip()
    if not text:
        return False
    # one attempt: a 500/504 or the read timeout is final - the generic retry re-ran a slow synthesis up to three times
    resp = _api_post("/api/voice/speak", {"text": text[:1200], "panel_id": PANEL_ID}, timeout=30, retries=0)
    audio_b64 = resp.get("audio_base64")
    if not audio_b64:
        log.warning("announce %s: TTS fetch failed (%s)", ann.get("id", "?"), resp.get("error", "no audio"))
        return False
    log.info("announce %s: speaking (%d chars, trigger=%s)",
             ann.get("id", "?"), len(text), ann.get("trigger_type", ""))
    _recording_active.set()  # pause ambient capture, as during a reply
    _ignore_wake_until = time.monotonic() + _ANNOUNCE_WAKE_GUARD_MAX_S
    try:
        # The playback result, not "TTS arrived": a failed player must not be
        # ACKed as heard (the poller ACKs only a True here).
        played = play_audio_b64(audio_b64, resp.get("content_type", "audio/wav"))
    finally:
        _recording_active.clear()
        _ignore_wake_until = time.monotonic() + POST_PLAY_COOLDOWN_S
    if not played:
        log.warning("announce %s: playback failed — not acknowledged", ann.get("id", "?"))
    return played


def _post_played_ack(ann_id: str) -> bool:
    """One ACK attempt; True once the server has the ACK (or will never take it)."""
    resp = _api_post(f"/api/voice/announcements/{ann_id}/played", {}, timeout=5, retries=0)
    return bool(resp.get("ok"))


def _ack_announcement(ann: dict) -> None:
    """Tell zoe-data the claimed announcement was PLAYED (its claim alone is not
    proof: TTS or playback can fail after the claim).

    Bounded retries (``zoe_voice_announce.ACK_RETRY_DELAYS_S``: 3 attempts over
    ~10 s) on a background thread, so a slow or restarting zoe-data never delays
    the next announcement. Never raises."""
    ann_id = str(ann.get("id") or "").strip()
    if not ann_id or _announce_logic is None:
        return
    threading.Thread(
        target=_announce_logic.ack_with_retries,
        kwargs={"post": _post_played_ack, "ann_id": ann_id, "logger": log},
        daemon=True, name=f"announce-ack-{ann_id[:8]}",
    ).start()


def _announce_poll_thread():
    """Background thread: poll/claim/speak server announcements (P-W2.3)."""
    if not ANNOUNCE_POLL_ENABLED:
        log.info("Announce polling disabled (ZOE_ANNOUNCE_POLL_ENABLED=false)")
        return
    if _announce_logic is None:
        log.warning(
            "zoe_voice_announce.py not found next to the daemon — server-pushed "
            "announcements will NOT be spoken. Deploy it to the same directory."
        )
        return
    poller = _announce_logic.AnnouncePoller(
        fetch=_fetch_announcements,
        speak=_speak_announcement_then_listen,
        is_busy=_daemon_busy,
        poll_interval_s=ANNOUNCE_POLL_S,
        logger=log,
        ack=_ack_announcement,
        **_enroll_poller_kwargs(_announce_logic),
    )
    log.info("Announce poll thread started (interval=%.1fs)", ANNOUNCE_POLL_S)
    poller.run(_shutdown.wait)
    log.info("Announce poll thread stopped.")


# ══ Enrollment mode (Zoe-driven voice enrolment) ═════════════════════════════════════════════════════════════════════════════
# Everything the daemon does for "Zoe, learn my voice" lives in THIS section, so it merges cleanly beside the turn-quality and
# long-speech-capture changes. The server queues a `voice_enroll` COMMAND on the announcement lane (voice_announce.enqueue_command);
# the poller hands it to `_handle_server_command`, which only RECORDS the request; the MAIN LOOP then runs it (`_run_enrollment_mode`) the
# way it runs an orb tap - it closes the shared wake stream, does its work, reopens the stream - so the daemon keeps ownership of the
# mic and never stops itself (the old `zoe_enroll_flow.py voice` stopped the whole service over ssh). The state machine is
# `zoe_voice_enroll_mode.py` (pure, tested); this section only supplies the real mic, the real voice, and the real server calls.
# A `voice_profile_forget` command drops one member's voice signature from the cache and disk copy NOW (forgetting reaches the box).
try:
    import zoe_voice_enroll_mode as _enroll_mode
except ImportError:
    _enroll_mode = None  # partial deploy: enrolment commands are refused loudly, never a crash

ENROLL_MODE_ENABLED = os.environ.get("ZOE_ENROLL_MODE_ENABLED", "true").lower() in ("1", "true", "yes")
ENROLL_RECORD_MAX_S = float(os.environ.get("ZOE_ENROLL_RECORD_MAX_S", "8.0"))
ENROLL_TTS_ATTEMPTS = 4
_enroll_lock = threading.Lock()
_enroll_request: "dict | None" = None
_enroll_running = threading.Event()
_enroll_cancel = threading.Event()
_enroll_screen_failures = 0


def _enroll_screen(state: str, **fields) -> None:
    """Show the enrolment prompt on THIS panel's talk screen (``POST /api/enrollment/screen``; the server pushes it to the panel this
    daemon's device token belongs to). Best effort and fast: a short timeout, no retries, and after two failures in a row (an older
    server without the endpoint, the server down) the rest of the run stops trying - the spoken prompt is the contract and must never wait
    on the screen. Nothing but the phrase, the step counter and a short line is sent."""
    global _enroll_screen_failures
    if _enroll_screen_failures >= 2:
        return
    try:
        resp = _api_post("/api/enrollment/screen", {"state": state, **fields}, timeout=3, retries=0)
        ok = bool(resp.get("ok"))
    except Exception:  # noqa: BLE001
        ok = False
    _enroll_screen_failures = 0 if ok else _enroll_screen_failures + 1


def _enroll_poller_kwargs(logic) -> dict:
    """`command=` for the announce poller when the deployed `zoe_voice_announce.py` supports it (a stale copy would TypeError and
    kill announce polling - so inspect, and say so loudly instead)."""
    import inspect

    try:
        if "command" in inspect.signature(logic.AnnouncePoller.__init__).parameters:
            return {"command": _handle_server_command}
    except (TypeError, ValueError):
        pass
    log.warning("zoe_voice_announce.py is older than the daemon: server panel commands (voice enrolment, profile purge) are DISABLED "
                "until both files are deployed together")
    return {}


def _speak_announcement_then_listen(ann: dict) -> bool:
    """`_speak_announcement`, then - for an OFFER ("Want to?") - open a listening window with no wake word, the way an orb tap does:
    "yes" is not something anyone says after "Hey Zoe"."""
    played = _speak_announcement(ann)
    if played and ann.get("follow_up"):
        _orb_activate_event.set()
    return played


def _handle_server_command(ann: dict) -> bool:
    """Act on one claimed panel command. True = handled (the row is acknowledged). Never raises."""
    cmd = ann.get("command") or {}
    kind = str(cmd.get("kind") or ann.get("trigger_type") or "")
    try:
        if kind == "voice_enroll":
            return _queue_enrollment(cmd)
        if kind == "voice_profile_forget":
            return _purge_speaker_profile(str(cmd.get("user_id") or ""))
        if kind == "voice_clip_play":
            return _play_clip_then_ask(cmd)
    except Exception as exc:  # noqa: BLE001
        log.warning("panel command %s failed: %s: %s", kind or "?", type(exc).__name__, exc)
        return False
    log.warning("panel command ignored (unknown kind %r)", kind)
    return False


def _play_clip_then_ask(cmd: dict) -> bool:
    """Play the few seconds the server holds behind a single-use token (named_guest_clips.py), then ask who it is and open a listening
    window (no wake word) for the answer. The audio never rides the announcement row. True = played (the row is acknowledged)."""
    global _ignore_wake_until
    token = str(cmd.get("token") or "").strip()
    if not token:
        return False
    resp = _api_post("/api/voice/clip-playback", {"token": token, "panel_id": PANEL_ID}, timeout=15, retries=0)
    audio_b64 = resp.get("audio_base64")
    if not audio_b64:
        log.warning("clip playback: no audio (%s)", resp.get("error", "refused"))
        return False
    _recording_active.set()
    _ignore_wake_until = time.monotonic() + _ANNOUNCE_WAKE_GUARD_MAX_S
    try:
        played = play_audio_b64(audio_b64, resp.get("content_type", "audio/wav"))
    finally:
        _recording_active.clear()
        _ignore_wake_until = time.monotonic() + POST_PLAY_COOLDOWN_S
    ask = str(cmd.get("ask") or "").strip()
    if played and ask:
        _speak_announcement_then_listen({"id": "clip-ask", "text": ask, "trigger_type": "voice_clip_play", "follow_up": True})
    return played


def _queue_enrollment(cmd: dict) -> bool:
    global _enroll_request
    if _enroll_mode is None or not ENROLL_MODE_ENABLED:
        log.warning("voice enrolment requested but not available (module %s, enabled=%s) - deploy zoe_voice_enroll_mode.py next to the daemon",
                    "missing" if _enroll_mode is None else "present", ENROLL_MODE_ENABLED)
        return False
    if not str(cmd.get("user_id") or "").strip():
        log.warning("voice enrolment command without a user_id - ignored")
        return False
    with _enroll_lock:
        if _enroll_request is not None or _enroll_running.is_set():
            log.info("voice enrolment already queued or running - ignoring the duplicate")
            return False
        _enroll_request = dict(cmd)
    log.info("voice enrolment queued (language=%s)", cmd.get("lang", "?"))
    return True


def _enroll_request_pending() -> bool:
    return _enroll_request is not None


def _persist_profile_cache() -> None:
    try:
        os.makedirs(os.path.dirname(_PROFILE_CACHE_PATH), mode=0o700, exist_ok=True)
        with _profile_cache_lock:
            profiles = list(_profile_cache["profiles"])
        fd = os.open(_PROFILE_CACHE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"profiles": profiles}, f)
    except Exception as exc:  # noqa: BLE001
        log.warning("speaker profile cache persist failed: %s", exc)


def _purge_speaker_profile(user_id: str) -> bool:
    """Drop `user_id`'s voice signature from the in-memory cache AND the 0600 disk copy, then re-sync. The server already deleted the row;
    waiting for the hourly sync would keep recognising a voice the member asked Zoe to forget."""
    uid = user_id.strip()
    if not uid:
        return False
    with _profile_cache_lock:
        before = len(_profile_cache["profiles"])
        _profile_cache["profiles"] = [p for p in _profile_cache["profiles"] if str(p.get("user_id") or "") != uid]
        removed = before - len(_profile_cache["profiles"])
        _profile_cache["guests"] = [g for g in (_profile_cache.get("guests") or []) if str(g.get("guest_id") or "") != uid]
    _persist_profile_cache()
    log.info("voice profile purge: removed %d cached profile(s)", removed)
    try:
        _sync_speaker_profiles(force=True)      # the authoritative list (a failed sync keeps what we just trimmed)
    except Exception as exc:  # noqa: BLE001
        log.debug("post-purge sync failed: %s", exc)
    return True


def _enroll_stop_reason() -> str:
    """Why the running enrolment should stop: "shutdown" (the daemon is going down - NOT the person declining) wins over
    "tapped_stop" (the person tapped stop); "" while neither is set."""
    if _shutdown.is_set():
        return "shutdown"
    return "tapped_stop" if _enroll_cancel.is_set() else ""


def _enroll_say(text: str) -> bool:
    """Speak `text` in Zoe's normal voice (the `/api/voice/speak` waterfall every reply uses) and block until it has played. While the
    TTS sidecar is restarting the server answers 503 or falls to the robot fallback: retry a few seconds for the real voice before
    settling, and never use a local espeak of our own."""
    audio, ctype = None, "audio/wav"
    for attempt in range(ENROLL_TTS_ATTEMPTS):
        resp = _api_post("/api/voice/speak", {"text": text[:1200], "panel_id": PANEL_ID}, timeout=30, retries=0)  # this loop IS the retry
        if resp.get("audio_base64"):
            audio, ctype = resp["audio_base64"], resp.get("content_type", "audio/wav")
            if resp.get("provider") != "espeak-ng":
                break
        if attempt + 1 < ENROLL_TTS_ATTEMPTS:
            time.sleep(2.0 * (attempt + 1))
    if not audio:
        log.warning("enrolment: Zoe's voice is unavailable (no audio from /api/voice/speak)")
        return False
    return play_audio_b64(audio, ctype)


def _enroll_beep() -> None:
    """The listen beep before each recording. `play_wake_beep` honours WAKE_BEEP_ENABLED=false; the prompts promise a beep, so fall back
    to the follow-up tone rather than recording in silence."""
    if WAKE_BEEP_ENABLED:
        play_wake_beep()
    else:
        play_follow_up_beep()


def _enroll_record_once(pa) -> "bytes | None":
    """Beep, then record ONE utterance from a mic stream opened just for it (the wake stream is closed for the run); stop at the VAD
    endpoint or after ENROLL_RECORD_MAX_S. WAV bytes, or None when the mic gave nothing."""
    _enroll_beep()
    time.sleep(0.15)  # let the beep's tail die before the mic opens
    kw: dict = dict(format=pyaudio.paInt16, channels=1, rate=SAMPLE_RATE, input=True, frames_per_buffer=CHUNK_SIZE)
    if _INPUT_DEVICE_INDEX is not None:
        kw["input_device_index"] = _INPUT_DEVICE_INDEX
    stream = None
    for attempt in range(1, 6):
        try:
            stream = pa.open(**kw)
            break
        except OSError as exc:
            if attempt == 5:
                log.error("enrolment: could not open the mic: %s", exc)
                return None
            time.sleep(0.15 * attempt)
    frames: list = []
    try:
        endpointer = _Endpointer()
        for _ in range(int(ENROLL_RECORD_MAX_S * SAMPLE_RATE / CHUNK_SIZE)):
            if _enroll_cancel.is_set() or _shutdown.is_set():
                break
            data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            frames.append(data)
            if endpointer.push(data, len(frames)):
                break
    finally:
        try:
            stream.stop_stream()
            stream.close()
        except Exception:  # noqa: BLE001
            pass
    if len(frames) < int(0.3 * SAMPLE_RATE / CHUNK_SIZE):
        return None
    return _frames_to_wav(pa, frames)


def _enroll_speaker_kwargs(cmd: dict, uid: str, name: str):
    """What the enrolment run needs to build a ResNet34 profile ON THE PANEL (``{}`` in default mode - the run is then exactly the
    old one). ``None`` = ResNet34 is the acting model and cannot load. In ``dual`` an unavailable embedder degrades to the legacy
    enrolment alone (logged), and the profile for the other model is simply still missing.

    The panel embeds each of the 5 captures, drops the one that does not sound like the rest (leave-one-out cosine under 0.30) and
    asks for it again, then uploads ONE 256-float profile; audio never leaves the panel for this model. ``dual`` also uploads the
    kept WAVs for the Resemblyzer profile, as always, so both models are enrolled from the same clips."""
    if SPEAKER_MODEL == "resemblyzer":
        return dict()
    if _rn34 is None:
        if SPEAKER_MODEL == "resnet34":
            log.error("enrolment refused: ZOE_SPEAKER_MODEL=resnet34 but zoe_speaker_resnet34.py did not import - the acting model "
                      "could not recognise anyone enrolled now")
            return None
        return dict()                    # dual: Resemblyzer acts, so the legacy enrolment alone is honest
    emb = _get_rn34()
    if emb is None:
        if SPEAKER_MODEL == "resnet34":
            return None
        log.warning("dual enrolment: ResNet34 unavailable (%s) - enrolling Resemblyzer only", _rn34_error)
        return dict()

    def embed(wav: bytes):
        return emb.embed_wav(wav)[0]

    def build(embs: list):
        built = _rn34.build_profile(embs)
        return built.vector, list(built.dropped)

    guest = cmd.get("guest") if isinstance(cmd.get("guest"), dict) else None

    def upload_profile(vec, n_clips: int) -> bool:
        import numpy as _np
        if guest is not None:
            # A NAMED GUEST: the server's single-use ticket names who; the profile never lands on a member.
            resp = _api_post("/api/voice/guests/enroll", dict(
                ticket=str(guest.get("ticket") or ""), model_id=_rn34.MODEL_ID, sample_count=int(n_clips),
                embedding_base64=base64.b64encode(_np.asarray(vec, dtype=_np.float32).tobytes()).decode()), timeout=60)
            return bool(resp.get("ok"))
        resp = _api_post("/api/voice/enroll", dict(
            embedding_base64=base64.b64encode(_np.asarray(vec, dtype=_np.float32).tobytes()).decode(),
            model_id=_rn34.MODEL_ID, sample_count=int(n_clips), user_id=uid, display_name=name or uid,
            panel_id=PANEL_ID, consent=True,    # the person is performing the enrolment
        ), timeout=60)
        return bool(resp.get("ok"))

    return dict(clips=max(int(cmd.get("clips") or 0), _rn34.ENROLL_CLIPS), embed=embed, build=build,
                upload_profile=upload_profile, legacy_upload=(SPEAKER_MODEL == "dual" and guest is None))


def _run_enrollment_mode(pa) -> None:
    """Run the queued enrolment to its end. The caller (the main loop) has closed the wake stream and reopens it afterwards."""
    global _enroll_request, _ignore_wake_until, _enroll_screen_failures
    _enroll_screen_failures = 0
    with _enroll_lock:
        cmd, _enroll_request = _enroll_request, None
    if not cmd or _enroll_mode is None:
        return
    uid = str(cmd.get("user_id") or "").strip()
    name = str(cmd.get("name") or "").strip()
    max_total = float(cmd.get("max_total_s") or 90.0)

    def upload(wav: bytes) -> bool:
        resp = _api_post("/api/voice/enroll", {
            "audio_base64": base64.b64encode(wav).decode(), "user_id": uid, "display_name": name or uid,
            "panel_id": PANEL_ID, "consent": True,   # the person is performing the enrolment
        }, timeout=120)
        return bool(resp.get("ok"))

    def report(outcome: str, samples: int, reason: str = "") -> None:
        # `reason` tells the server whether the PERSON stopped it (said_stop / tapped_stop: a "no") or the daemon was shutting down.
        _api_post("/api/enrollment/result", {"status": outcome, "user_id": uid, "samples": samples, "reason": reason},
                  timeout=10, retries=1)

    extra = _enroll_speaker_kwargs(cmd, uid, name)
    if isinstance(cmd.get("guest"), dict):
        # A guest run: only a panel-built ResNet34 profile under the ticket (no audio upload), and no member enrolment result.
        if not extra:
            extra = None

        def report(outcome: str, samples: int, reason: str = "") -> None:   # noqa: F811 - the member's enrolment state is not touched
            log.info("guest enrolment %s samples=%d reason=%s", outcome, samples, reason or "-")
    if extra is None:
        # ResNet34 is the model this panel ACTS on and it will not load (file missing / drift refused): there is nothing it could
        # store, so say so now rather than recording five clips for nothing.
        log.error("Enrollment mode refused: the ResNet34 embedder is unavailable (%s)", _rn34_error or "module missing")
        _enroll_say(str(((cmd.get("script") or dict()).get("store_failed")) or _enroll_mode.DEFAULT_SCRIPT["store_failed"]))
        report("failed", 0, "encoder_unavailable")
        return
    if extra:
        max_total = max(max_total, 120.0)        # five captures plus any re-asked one take longer than three
    log.info("Enrollment mode START (max %.0fs)", max_total)
    _enroll_running.set()
    _enroll_cancel.clear()
    _recording_active.set()  # pause ambient capture, as during a turn
    _ignore_wake_until = time.monotonic() + max_total + 60.0
    result = None
    try:
        result = _enroll_mode.EnrollmentRun(
            cmd.get("script"), say=_enroll_say, record=lambda: _enroll_record_once(pa), upload=upload, name=name,
            transcribe=stt_on_jetson, report=report,
            cancelled=_enroll_stop_reason, max_total_s=max_total, log=log.info, screen=_enroll_screen, **extra,
        ).run()
    finally:
        _recording_active.clear()
        _enroll_running.clear()
        _ignore_wake_until = time.monotonic() + POST_PLAY_COOLDOWN_S
    log.info("Enrollment mode END outcome=%s samples=%d reason=%s", result.outcome, result.samples, result.reason)
    if result.samples:
        threading.Thread(target=_sync_speaker_profiles, kwargs={"force": True}, daemon=True, name="enroll-profile-sync").start()
# ══ end Enrollment mode ══════════════════════════════════════════════════════════════════════════════════════════════════════


_daemon_started_at = time.time()


# Shared Event that orb-tap /activate can set to trigger a wake sequence.
_orb_activate_event = threading.Event()
# Orb-tap /pull (the dot is showing): deliver what is pending, spoken, as a "what's up?" turn.
_orb_pull_event = threading.Event()
# The fixed transcript of that turn - a pull phrase of proactive/pull.py PULL_PHRASES (pinned by a test).
PULL_PHRASE = "what's up"


def _pull_request_due() -> bool:
    """A queued /pull that may run now. A pull inside MIN_WAKE_INTERVAL_S of the last wake stays queued (it runs the moment
    the interval passes) instead of being silently dropped; claiming it stamps the wake time like an orb-tap does."""
    global _last_wake_at
    if not _orb_pull_event.is_set():
        return False
    now = time.monotonic()
    if (now - _last_wake_at) < MIN_WAKE_INTERVAL_S:
        return False
    _orb_pull_event.clear()
    _last_wake_at = now
    return True


def _run_pull_turn(pa: "pyaudio.PyAudio") -> None:
    """The orb-tap pull turn, guarded like a spoken one (cross-review): the turn-active flag is up BEFORE the request goes out, so a
    polled announcement cannot start speaking over the pull's reply, and a barge monitor owns the mic while the reply plays, so
    speech (or "stop") interrupts it. The wake cooldown is armed afterwards, never shortened."""
    global _ignore_wake_until
    _recording_active.set()
    try:
        _monitor = _BargeMonitor(pa)
        _monitor.start()
        try:
            _do_single_turn(pa, b"", prompt_on_empty=False, text=PULL_PHRASE)
        finally:
            _monitor.stop()
        # Speech over the pull reply is a committed barge-in: its recording is the next turn, exactly as voice_command hands
        # it on (seed -> _follow_up_source -> _turn_with_monitor). No seed (or the feature off) = back to wake mode.
        seed_wav = _monitor.take_seed()
        _turn_fn = _do_single_turn_stream if VOICE_STREAM_ENABLED else _do_single_turn
        done = 0
        while seed_wav is not None and done < max(1, FOLLOW_UP_MAX_TURNS):
            follow_wav = _follow_up_source(pa, seed_wav)
            seed_wav = None
            if follow_wav is None:
                break
            _played, seed_wav = _turn_with_monitor(pa, follow_wav, _turn_fn, window="", prompt_on_empty=False)
            done += 1
    finally:
        _recording_active.clear()
        _ignore_wake_until = max(_ignore_wake_until, time.monotonic() + POST_PLAY_COOLDOWN_S)


def _peer_is_loopback(peer: "str | None") -> bool:
    """The TCP peer is this machine (127.0.0.0/8, ::1, or an IPv4-mapped loopback)."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(peer or "").strip())
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool((mapped or ip).is_loopback)


def _activate_request_allowed(host_header: "str | None", origin_header: "str | None", peer: "str | None") -> bool:
    """May this request POST /activate (starts a recording) or /enroll/cancel? Only the kiosk browser on THIS machine may.

    * a loopback TCP peer - the check a LAN device cannot forge (the Pi binds every interface for GET /health; before
      2026-10-18 any device on its Wi-Fi could start a recording sent to Zoe with the panel's token);
    * a loopback ``Host`` (a DNS-rebinding page reaches loopback under its own name);
    * an ``Origin`` that is absent (a page cannot omit it cross-origin) or ``ZOE_URL``'s / in ``ACTIVATE_ALLOWED_ORIGINS``.
    No shared secret: the kiosk page is served to every browser. ``ACTIVATE_GUARD=off`` = the old Pi behaviour (logged)."""
    if PANEL_PLATFORM != "mac" and os.environ.get("ACTIVATE_GUARD", "on").strip().lower() == "off":
        return True
    if not _peer_is_loopback(peer):
        return False
    from urllib.parse import urlsplit
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        hostname = host[1:].split("]")[0]
    elif host.count(":") == 1:
        hostname = host.split(":")[0]
    else:
        hostname = host
    if hostname not in ("127.0.0.1", "localhost", "::1"):
        return False
    if origin_header is None:
        return True
    got = urlsplit(origin_header.strip())
    got_key = (got.scheme, got.netloc.lower())
    allowed = [ZOE_URL] + [o for o in os.environ.get("ACTIVATE_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    for candidate in allowed:
        want = urlsplit(candidate.strip())
        if want.scheme and want.netloc and got_key == (want.scheme, want.netloc.lower()):
            return True
    return False


# ── Which build is running (deep dive 2 V-3, 2026-10-19) ──────────────────
# deploy-pi-voice.sh writes BUILD.json next to the daemon BEFORE the restart: the git sha it
# shipped from (``-dirty`` when a shipped file differed from that commit) and when. /health
# reports it with the sha256 of the daemon file actually loaded and of the wake model, so
# "which daemon is running?" and "is it the locked wake model?" are answered remotely
# (scripts/maintenance/zoe_ground_truth.sh, models.lock) instead of only at deploy time.
_BUILD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "BUILD.json")


def _file_sha256(path: str) -> str:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return ""


def _read_build_info(path: str = _BUILD_FILE) -> dict:
    """``{"sha", "deployed_at"}`` from BUILD.json; ``sha`` is "unknown" when there is no file
    (a hand-copied daemon) and "unreadable" when it is not valid JSON. Never raises."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return {"sha": "unknown", "deployed_at": ""}
    except Exception:  # noqa: BLE001
        return {"sha": "unreadable", "deployed_at": ""}
    return {"sha": str(data.get("sha") or "unknown")[:80], "deployed_at": str(data.get("deployed_at") or "")[:40]}


_BUILD_INFO = _read_build_info()
_CODE_SHA256 = _file_sha256(os.path.abspath(__file__))
_WAKE_MODEL_SHA256 = ""  # set in main() once the wake model is chosen ("" = the bundled fallback)


def _health_payload() -> dict:
    """The /health body. Always: status, identity, uptime and which build runs (build / code_sha256 / wake_model_sha256). Outside
    the default speaker mode it also names the speaker model and ResNet34's state, and in
    ``resnet34`` (the ACTING model) a not-ready embedder makes the daemon ``degraded`` - health must not say ``ok`` while the model that
    identifies speakers cannot run. In ``dual`` ResNet34 is shadow-only, so its state is reported without degrading the daemon.
    ``deploy-pi-voice.sh`` waits (bounded) for ``speaker_resnet34 == ready`` in ``resnet34`` mode and fails the deploy otherwise."""
    health = dict(
        status="ok",
        service="zoe-voice-daemon",
        panel_id=PANEL_ID,
        uptime_s=int(time.time() - _daemon_started_at),
        wake_phrase=os.environ.get("_ZOE_WAKE_PHRASE_LOG", ""),
        build=_BUILD_INFO["sha"],
        build_deployed_at=_BUILD_INFO["deployed_at"],
        code_sha256=_CODE_SHA256,
        wake_model_sha256=_WAKE_MODEL_SHA256,
    )
    if SPEAKER_MODEL != "resemblyzer":
        state = _rn34_status()
        health.update(speaker_model=SPEAKER_MODEL, speaker_resnet34=state)
        if SPEAKER_MODEL == "resnet34" and state != "ready":
            health["status"] = "degraded"
    return health


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body = json.dumps(_health_payload()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        """Handle orb-tap activation from the touch UI (POST /activate)."""
        if self.path in ("/activate", "/pull"):
            if not _activate_request_allowed(self.headers.get("Host"), self.headers.get("Origin"), self.client_address[0]):
                log.warning("%s refused: peer=%s host=%r origin=%r", self.path, self.client_address[0],
                            (self.headers.get("Host") or "")[:60], (self.headers.get("Origin") or "")[:80])
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/pull":
                _orb_pull_event.set()
                body = json.dumps({"ok": True, "triggered": "pull"}).encode()
            else:
                _orb_activate_event.set()
                body = json.dumps({"ok": True, "triggered": "wake"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/enroll/cancel":
            # A tap on the panel's "stop" while enrolment mode is running (same guard as /activate: the kiosk on this machine).
            if not _activate_request_allowed(self.headers.get("Host"), self.headers.get("Origin"), self.client_address[0]):
                log.warning("%s refused: peer=%s host=%r origin=%r", self.path, self.client_address[0],
                            (self.headers.get("Host") or "")[:60], (self.headers.get("Origin") or "")[:80])
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            _enroll_cancel.set()
            body = json.dumps({"ok": True, "running": _enroll_running.is_set()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, fmt, *args):  # noqa: D401
        pass


def _start_health_server():
    try:
        class _ReuseAddrTcp(socketserver.TCPServer):
            allow_reuse_address = True

        srv = _ReuseAddrTcp((HEALTH_BIND, HEALTH_PORT), _HealthHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        log.info("Health endpoint: http://%s:%d/health", HEALTH_BIND or "0.0.0.0", HEALTH_PORT)
    except Exception as e:
        log.warning("Could not start health server on port %d: %s", HEALTH_PORT, e)


def main():
    global _INPUT_DEVICE_INDEX, _last_wake_at, _HTTP_SESSION, _WAKE_MODEL_SHA256, _MEDIA

    if _CF_ACCESS_REFUSED:
        log.error("Refusing to start: fix ZOE_URL (public https tunnel host) or unset CF_ACCESS_CLIENT_ID/SECRET.")
        sys.exit(1)
    log.info("Build %s (deployed %s), daemon sha256 %s", _BUILD_INFO["sha"], _BUILD_INFO["deployed_at"] or "?",
             _CODE_SHA256[:12] or "?")
    _HTTP_SESSION = _make_http_session()
    _start_health_server()
    if WAKE_ENERGY_GATE:   # also with WAKE_GATE_KEEP=0: the thread carries the WAKE_FIRE lines, keep=0 only keeps no audio
        _ensure_blocked_wake_writer()   # once, here: the mic loop never starts a thread
    try:
        from openwakeword.model import Model as OWWModel
    except ImportError:
        log.error("openwakeword not installed — run the installer script.")
        sys.exit(1)

    if not DEVICE_TOKEN:
        log.error("DEVICE_TOKEN is empty. Set it in ~/.zoe-voice/.env.voice and restart.")
        sys.exit(1)

    log.info("Loading wake word model...")
    oww_framework = _PLATFORM.wakeword_framework()  # "onnx" on the Pi, always
    # The custom model is a framework-specific file: hey_zoe.onnx for ONNX (the Pi),
    # hey_zoe.tflite when the Mac runs the TFLite backend.
    custom_name = "hey_zoe.onnx" if oww_framework == "onnx" else "hey_zoe." + oww_framework
    custom_model = os.path.join(os.path.dirname(__file__), custom_name)
    wake_phrase = "Hey Zoe"
    # Optional Speex NS support: only enable if dependency is available.
    oww_kwargs = {"inference_framework": oww_framework}
    try:
        import speexdsp_ns  # type: ignore  # noqa: F401
        oww_kwargs["enable_speex_noise_suppression"] = True
    except Exception:
        log.info("speexdsp_ns not installed; running wake model without Speex NS")

    if os.path.exists(custom_model):
        oww = OWWModel(
            wakeword_models=[custom_model],
            **oww_kwargs,
        )
        _WAKE_MODEL_SHA256 = _file_sha256(custom_model)
        log.info("Loaded custom hey_zoe model from %s (sha256 %s)", custom_model, _WAKE_MODEL_SHA256[:12])
    else:
        oww = OWWModel(
            wakeword_models=["hey_jarvis"],
            **oww_kwargs,
        )
        wake_phrase = "Hey Jarvis"
        log.warning(
            "Custom %s not found — using bundled 'hey_jarvis'. "
            "Say clearly: **Hey Jarvis** (not Hey Zoe). Place %s in %s to change.",
            custom_name, custom_name, os.path.dirname(__file__),
        )
    os.environ["_ZOE_WAKE_PHRASE_LOG"] = wake_phrase

    pa = pyaudio.PyAudio()
    dev_idx: int | None = None
    if AUDIO_DEVICE and AUDIO_DEVICE != "default":
        if AUDIO_DEVICE.isdigit():
            dev_idx = int(AUDIO_DEVICE)
        else:
            hw_match = re.match(r"hw:(\d+)", AUDIO_DEVICE)
            card_num = int(hw_match.group(1)) if hw_match else None
            for i in range(pa.get_device_count()):
                info = pa.get_device_info_by_index(i)
                # Only consider devices that actually have input channels.
                # Some hw: entries appear as output-only even when the same
                # physical device supports capture (e.g. Jabra Speak 750).
                if int(info.get("maxInputChannels", 0)) == 0:
                    continue
                name = str(info.get("name", ""))
                if card_num is not None and f"(hw:{card_num}," in name:
                    dev_idx = i
                    break
                if AUDIO_DEVICE in name:
                    dev_idx = i
                    break
            if dev_idx is None:
                log.warning(
                    "Could not resolve AUDIO_DEVICE=%s to an input-capable device — using default input",
                    AUDIO_DEVICE,
                )

    _INPUT_DEVICE_INDEX = dev_idx
    if dev_idx is not None:
        log.info("Using audio device index %d (%s) for all audio capture", dev_idx, AUDIO_DEVICE)
    else:
        log.info("Using default PyAudio input for all audio capture")

    # ── Shared audio input stream with fan-out queues (A6 fix) ────────────────
    # ONE PyAudio instance, ONE input stream.  Chunks are distributed to
    # wake detection, barge-in VAD, and ambient VAD via thread-safe queues.
    # This avoids opening 3 concurrent input streams on the same ALSA device,
    # which causes IOError -9996 "Invalid input device" on most USB speakerphones.
    global _WAKE_QUEUE, _BARGE_QUEUE, _AMBIENT_QUEUE
    _WAKE_QUEUE = _queue_module.Queue(maxsize=200)
    _BARGE_QUEUE = _queue_module.Queue(maxsize=200)
    _AMBIENT_QUEUE = _queue_module.Queue(maxsize=200)

    if BARGE_IN_ENABLED:
        _barge_thread = threading.Thread(
            target=_barge_in_vad_thread, daemon=True, name="barge-in-vad"
        )
        _barge_thread.start()
        log.info("Barge-in VAD thread started.")
    else:
        log.info("Barge-in disabled (BARGE_IN_ENABLED=false).")

    # Pre-warm resemblyzer end-to-end in background so first command isn't
    # delayed, and pull the speaker-profile cache (disk copy first so a server
    # outage doesn't blind local matching, then a fresh sync).
    if SPEAKER_MODEL != "resemblyzer":
        # Loaded (pinned + self-tested) whenever the flag names it - enrolment needs it even with SPEAKER_ID_ENABLED off - so /health
        # reports a real ready / refused state rather than "not loaded" forever.
        threading.Thread(target=_rn34_warmup, daemon=True, name="resnet34-warmup").start()
    if SPEAKER_ID_ENABLED:
        if SPEAKER_MODEL != "resnet34":      # resnet34 acts alone: Resemblyzer (torch) is not even loaded then
            threading.Thread(target=_speaker_id_warmup, daemon=True, name="resemblyzer-warmup").start()

        def _profile_warmup() -> None:
            _load_profile_cache_from_disk()
            _sync_speaker_profiles(force=True)

        threading.Thread(target=_profile_warmup, daemon=True, name="speaker-profile-sync").start()

    _ambient_thread = threading.Thread(
        target=_ambient_capture_thread, daemon=True, name="ambient-capture"
    )
    _ambient_thread.start()

    if MEDIA_WATCH_ENABLED and PANEL_PLATFORM != "mac":
        _MEDIA = _MediaWatch()
        _MEDIA.start()
        log.info("Media watch started (log-only).")
    if REFLEX_MODE != "off":  # off: no reflex work at start either
        _reflex_init()  # load the sound bank (fail silent)

    # P-W2.3: server-pushed spoken announcements (morning brief etc.).
    threading.Thread(
        target=_announce_poll_thread, daemon=True, name="announce-poll"
    ).start()

    stream_kw: dict = dict(
        format=pyaudio.paInt16,
        channels=1,
        rate=SAMPLE_RATE,
        input=True,
        frames_per_buffer=CHUNK_SIZE,
    )
    if dev_idx is not None:
        stream_kw["input_device_index"] = dev_idx
    stream = pa.open(**stream_kw)

    log.info(
        "Listening on panel=%s | wake phrase: %s | threshold=%.2f | set WAKEWORD_DEBUG=1 for score logging",
        PANEL_ID,
        wake_phrase,
        WAKEWORD_THRESHOLD,
    )
    log.info(
        "Follow-up config: listen=%.1fs max_turns=%d (raw=%d) vad_threshold=%.2f",
        FOLLOW_UP_LISTEN_S,
        FOLLOW_UP_MAX_TURNS,
        _FOLLOW_UP_MAX_TURNS_RAW,
        FOLLOW_UP_VAD_THRESHOLD,
    )
    log.info(
        "Wake beep: enabled=%s freq=%dHz dur=%dms vol=%.2f",
        WAKE_BEEP_ENABLED,
        WAKE_BEEP_FREQ_HZ,
        WAKE_BEEP_DURATION_MS,
        WAKE_BEEP_VOLUME,
    )
    log.info("Audio output device: %s", AUDIO_OUTPUT_DEVICE)

    def _shutdown_handler(sig, frame):
        log.info("Shutdown signal received.")
        _shutdown.set()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    last_debug = 0.0
    last_near = 0.0
    wake_hits = 0
    wake_first_hit_at = 0.0
    wake_score_max = 0.0   # highest score among the chunks of the confirmation in progress
    try:
        while not _shutdown.is_set():
            # ── Enrollment mode: a queued server command ("learn my voice") runs HERE, with the wake stream closed ──
            if _enroll_request_pending():
                stream.stop_stream()
                stream.close()
                try:
                    _run_enrollment_mode(pa)
                except Exception as exc:
                    log.error("Enrollment mode error: %s", exc)
                finally:
                    time.sleep(0.3)
                    stream = pa.open(**stream_kw)
                continue
            # ── Check for orb-tap activation ────────────────────────────
            if _orb_activate_event.is_set():
                _orb_activate_event.clear()
                now = time.monotonic()
                if (now - _last_wake_at) >= MIN_WAKE_INTERVAL_S:
                    _last_wake_at = now
                    log.info("Orb-tap activation received — triggering wake sequence")
                    stream.stop_stream()
                    stream.close()
                    try:
                        on_wake()
                        voice_command(pa, oww)
                    except Exception as exc:
                        log.error("Orb-tap command pipeline error: %s", exc)
                    finally:
                        time.sleep(0.3)
                        stream = pa.open(**stream_kw)
                    continue

            if _pull_request_due():
                log.info("Orb-tap pull received - running a %r turn", PULL_PHRASE)
                stream.stop_stream()
                stream.close()
                try:
                    _run_pull_turn(pa)
                except Exception as exc:
                    log.error("Orb-tap pull turn error: %s", exc)
                finally:
                    time.sleep(0.3)
                    stream = pa.open(**stream_kw)
                continue

            audio_chunk = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            _PREROLL.append(audio_chunk)
            if WAKE_ENERGY_GATE:
                _WAKE_GATE_RING.append(audio_chunk)
            # OpenWakeWord expects int16 PCM at 16 kHz (not float32 [-1,1] — that yields ~0 scores forever).
            audio_pcm = np.frombuffer(audio_chunk, dtype=np.int16)

            # ── Fan-out: distribute chunk to all consumers ───────────────
            # Non-blocking puts — drop if consumer queue is full (never block main loop).
            try:
                # Stamped with the chunk's capture START so the barge thread can
                # drop anything captured before playback began.
                _BARGE_QUEUE.put_nowait((time.monotonic() - _CHUNK_S, audio_chunk))
            except _queue_module.Full:
                pass
            try:
                _AMBIENT_QUEUE.put_nowait(audio_chunk)
            except _queue_module.Full:
                pass

            now = time.monotonic()
            if now < _ignore_wake_until:
                # Still run predict so streaming feature state stays aligned.
                oww.predict(audio_pcm)
                continue

            prediction = oww.predict(audio_pcm)
            scores = list(prediction.values()) if prediction else []
            mx = max(scores) if scores else 0.0
            if WAKEWORD_DEBUG and (now - last_debug) >= 3.0:
                last_debug = now
                log.info(
                    "wakeword debug: max_score=%.4f threshold=%.4f keys=%s",
                    mx,
                    WAKEWORD_THRESHOLD,
                    list(prediction.keys()) if prediction else [],
                )
            elif (not WAKEWORD_DEBUG) and mx >= 0.18 and mx < WAKEWORD_THRESHOLD and (now - last_near) >= 12.0:
                last_near = now
                log.info(
                    "wakeword near-miss: max_score=%.4f (need %.4f) — lower WAKEWORD_THRESHOLD or say %s more clearly",
                    mx,
                    WAKEWORD_THRESHOLD,
                    os.environ.get("_ZOE_WAKE_PHRASE_LOG", "the wake phrase"),
                )

            if scores and mx >= WAKEWORD_THRESHOLD:
                if wake_hits == 0:
                    wake_hits = 1
                    wake_first_hit_at = now
                    if WAKE_ENERGY_GATE:
                        wake_score_max = mx
                elif (now - wake_first_hit_at) <= WAKE_CONFIRM_WINDOW_S:
                    wake_hits += 1
                    if WAKE_ENERGY_GATE:
                        wake_score_max = max(wake_score_max, mx)
                else:
                    wake_hits = 1
                    wake_first_hit_at = now
                    if WAKE_ENERGY_GATE:
                        wake_score_max = mx
            else:
                # Expire stale partial confirmations.
                if wake_hits and (now - wake_first_hit_at) > WAKE_CONFIRM_WINDOW_S:
                    wake_hits = 0

            if wake_hits >= WAKE_CONFIRM_COUNT:
                wake_hits = 0
                # Guard against back-to-back re-triggers from echo bursts/noise.
                if (now - _last_wake_at) < MIN_WAKE_INTERVAL_S:
                    continue
                # Energy gate: a wake the model confirmed on a silent room stops here (one WAKE_FIRE
                # line, nothing else). It does not start the minimum interval, so a real wake a
                # moment later is not refused for following a blocked one.
                if WAKE_ENERGY_GATE and not _wake_fire_allowed(_WAKE_GATE_RING, mx, wake_score_max):
                    _keep_blocked_wake(_WAKE_GATE_RING)
                    continue
                _last_wake_at = now
                if WAKE_ENERGY_GATE:
                    _WAKE_GATE_RING.clear()   # the next gate decision never reads this wake's audio
                # Keep the wake stream OPEN and record the command straight from it.
                # Closing it here (then chiming, then opening a fresh stream) left a
                # several-hundred-ms hole in which the user was already speaking, so
                # the front of the command was deleted before STT ever saw it.
                # voice_command() closes this stream once the command is captured —
                # before _BargeMonitor opens the device, since some USB speakerphones
                # (e.g. Jabra) reject a second input stream with -9985.
                try:
                    on_wake()
                    voice_command(pa, oww, wake_stream=stream)
                except Exception as exc:
                    log.error("Command pipeline error: %s", exc)
                finally:
                    time.sleep(0.5)
                    stream = pa.open(**stream_kw)
                    log.info("Listening again (cooldown %.1fs after TTS)...", POST_PLAY_COOLDOWN_S)
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        try:
            pa.terminate()
        except Exception:
            pass
        # Background shadow scorers are daemon threads: without this bounded
        # drain, a restart right after a turn would drop its row + journal line.
        _drain_shadow_scoring()
        log.info("Voice daemon stopped.")


if __name__ == "__main__":
    main()
