"""Speaker turns in a member's pendant recordings, the voices Zoe hears in them, and the voices she learns from the member's tags.

Design ``docs/architecture/memories-space.md`` sections 2.4 / 2.6; owner decision 2026-10-14 ("Zoe needs to learn" - NO spoken-
consent gate). Tables: migration 0055 (+ ``learned_voiceprints`` from 0053). Writers: ``omi_recordings._transcribe_one`` (segments,
via ``store_segments`` + ``learn``) and ``routers/omi_voices.py`` (the member's own tag API). Flags:

  ``ZOE_OMI_SPEAKER_TAG`` (omi_diarize.mode)  off = no segments are written at all; shadow / on = turns are stored with labels.
  ``ZOE_OMI_LEARN_VOICES`` (default OFF)      off = no bystander embedding is stored, no voice is clustered, a tag is a LABEL only.

THE GUARDRAILS (each pinned by ``tests/test_omi_voices.py``):
  1. In the TAGGING member's layer, on the box: every query filters on that member; another member's voices are invisible to
     them (two members who tag the same person hold two separate voiceprints). Never exported; the backup skips the data.
  2. Suggestions / attribution in that member's own recordings ONLY. Nothing here is read by auth, sign-in, the voice session,
     presence, ``/api/voice/identify`` or the profile sync - a static allow-list test pins which modules may name the tables.
  3. A suggestion is never a tag until the member says yes; the day review reads only confirmed tags (``review_segments``).
  4. Learned voiceprints are kept until forgotten (owner D15; an expiry only if explicitly configured), bystander embeddings and
     unknown-voice clusters expire after 14 days (``sweep``); "forget
     <name>" (``purge_people`` via ``contacts_store.forget_voiceprints``), "forget this voice", "stop learning", deleting a
     recording (``drop_recording``: contributions removed and the mean REBUILT) and erasing the member (``forget_user``) erase.
  5. Children: a member who is not positively an adult (``manner_block.eligible``) never has a bystander voice stored, and a
     tagged person who is (or may be) a child is a label only - no voiceprint (D16).
The wearer's own ``you`` segments are never stored; an ``unsure`` one only when it scored well below the wearer's bar, so the
wearer's voice cannot leak into somebody else's voiceprint.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import numpy as np

from person_age import CHILD_WORDS, person_may_be_child  # noqa: F401  (re-exported: omi_day_review + tests use these names)
from typed_env import env_bool, env_float, env_int, env_str

logger = logging.getLogger(__name__)

EMBED_TTL_DAYS = 14
#: owner decision D15 (2026-10-19): a learned voice is KEPT UNTIL FORGOTTEN. 0 = no expiry (the default); a positive
#: ``ZOE_OMI_VOICEPRINT_PROVISIONAL_DAYS`` / ``_IDLE_DAYS`` is an explicit, bounded loosening that brings the old 30 / 365-day sweep back.
#: Forgetting still erases (``purge_people``, ``forget_voice``, ``drop_recording``, ``forget_user``). ``expires_at`` is NOT NULL
#: (migration 0053), so a kept print carries ``KEEP_UNTIL_FORGOTTEN``, a date the sweep never reaches.
PROVISIONAL_DAYS = 0
IDLE_DAYS = 0
KEEP_UNTIL_FORGOTTEN = "9999-12-31T23:59:59Z"
CLUSTER_MIN = 0.45            # an unknown voice joins a cluster at this cosine to its centroid (calibrated, knowledge doc)
SUGGEST_MIN = 0.45            # a learned voice is suggested at this cosine ...
SUGGEST_MARGIN = 0.10         # ... and this far above the runner-up (Omi's own margin rule)
REJECT_STEP = 0.02            # each "no, that isn't them" raises that voice's margin (capped at 5 steps)
LOW_MARGIN = 0.10             # an ``unsure`` segment is learnable only this far below the wearer's bar
MIN_LEARN_MS = 2000
LOO_TAU = 0.30                # leave-one-out outlier rule of the panel's 5-clip enrolment (#2024)
NOT_PERSON_KINDS = ("zoe", "tv", "radio", "media")
_SEG_COLS = ("id", "recording_id", "seq", "start_ms", "end_ms", "text", "speaker", "score", "windows", "owner_label", "not_person",
             "tagged_person_id", "tag_source", "suggested_person_id", "suggested_score", "voice_cluster_id")


def learn_enabled() -> bool:
    return env_bool("ZOE_OMI_LEARN_VOICES", default=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days(value: int) -> int:
    return max(1, value)


def _print_days(kind: str) -> int:
    """Days a learned voice lives after ``kind`` (provisional | idle); 0 = kept until forgotten (D15, the default)."""
    if kind == "provisional":
        return max(0, env_int("ZOE_OMI_VOICEPRINT_PROVISIONAL_DAYS", PROVISIONAL_DAYS))
    return max(0, env_int("ZOE_OMI_VOICEPRINT_IDLE_DAYS", IDLE_DAYS))


def voiceprints_expire() -> bool:
    """Is a learned-voice expiry configured at all? Off (D15) = the sweep never deletes a learned voice, whatever date it carries
    (prints learned before D15 still hold a 30 / 365-day ``expires_at``)."""
    return _print_days("provisional") > 0 or _print_days("idle") > 0


def _print_expiry(kind: str, now: datetime) -> str:
    days = _print_days(kind)
    return _iso(now + timedelta(days=days)) if days > 0 else KEEP_UNTIL_FORGOTTEN


def _blob(v: Any) -> bytes:
    return np.asarray(v, dtype="<f4").reshape(-1).tobytes()


def _vec(b: Any) -> np.ndarray:
    return np.frombuffer(bytes(b), dtype="<f4").astype(np.float32)


def _unit(v: Any) -> np.ndarray:
    a = np.asarray(v, dtype=np.float64).reshape(-1)
    return (a / max(float(np.linalg.norm(a)), 1e-12)).astype(np.float32)


def _qs(n: int) -> str:
    return ",".join("?" * n)


def _missing(exc: BaseException) -> bool:
    return type(exc).__name__ == "UndefinedTableError" or "no such table" in str(exc).lower()


async def _all(db, sql: str, params: Iterable = ()) -> list:
    cur = await db.execute(sql, tuple(params))
    return list(await cur.fetchall())


async def _run(db, sql: str, params: Iterable = ()) -> int:
    cur = await db.execute(sql, tuple(params))
    return int(getattr(cur, "rowcount", 0) or 0)


class VoiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- who may learn --------------------------------------------------------------------------------------------------------
async def member_learning(db, user_id: str) -> bool:
    """The member's own "stop learning voices" switch (default on)."""
    rows = await _all(db, "SELECT learning_enabled FROM omi_voice_settings WHERE user_id = ?", (user_id,))
    return bool(rows[0][0]) if rows else True


async def may_learn(db, user_id: str) -> bool:
    """Flag on, the member's switch on, and the member POSITIVELY an adult (fail closed: a child's layer holds no bystander
    voiceprint, and an unknown role or a failed lookup means no)."""
    if not learn_enabled() or not await member_learning(db, user_id):
        return False
    import manner_block
    return await manner_block.eligible(user_id, db=db)


async def wearer_profile(db, user_id: str, model_id: str) -> Optional[np.ndarray]:
    """The member's OWN consented panel profile in THIS model (the stricter fallback until a pendant enrolment exists), or None."""
    import speaker_models
    rows = await _all(db, "SELECT embedding_blob FROM speaker_profiles WHERE user_id = ? AND consent_at IS NOT NULL AND "
                          + speaker_models.MODEL_SQL + " = ?", (user_id, model_id))
    if not rows or not rows[0][0]:
        return None
    v = _vec(rows[0][0])
    return _unit(v) if v.size == 256 and np.all(np.isfinite(v)) else None


# --- segments --------------------------------------------------------------------------------------------------------------
async def store_segments(db, user_id: str, rid: str, segs: list, *, model_id: Optional[str], channel: Optional[str]) -> list[str]:
    """Replace the recording's segments (a re-run after a crash rewrites them, never duplicates). ``segs``: dicts with
    start_ms, end_ms, text, speaker, score, windows. Returns the new ids in order."""
    await _run(db, "DELETE FROM omi_segment_embeddings WHERE segment_id IN (SELECT id FROM omi_segments WHERE recording_id = ?)", (rid,))
    await _run(db, "DELETE FROM omi_segments WHERE recording_id = ?", (rid,))
    now, ids = _iso(_now()), []
    for i, s in enumerate(segs):
        sid = str(uuid.uuid4())
        ids.append(sid)
        await _run(db, "INSERT INTO omi_segments (id, recording_id, user_id, seq, start_ms, end_ms, text, speaker, score, windows, "
                       "model_id, profile_channel, not_person, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (sid, rid, user_id, i, int(s["start_ms"]), int(s["end_ms"]), s.get("text") or "", s["speaker"], s.get("score"),
                    int(s.get("windows") or 0), model_id, channel, s.get("not_person"), now))
    return ids


_PANEL_CACHE: dict = {}          # (first bucket, last bucket) -> the panel turns of the WHOLE buckets (+ margin); the night job asks per recording, the Pi is read once
_PANEL_BUCKET_S, _PANEL_MARGIN_S = 600, 120


def _panel_turns(t0: float, t1: float) -> list:
    """The wall panel's voice turns around [t0, t1] (epoch s) from its voice.log - a local copy (``ZOE_OMI_ANCHOR_PANEL_LOG``) or one bounded ssh read. [] on any failure.
    The cache holds every turn of the buckets the key names and each call filters to ITS OWN interval, so a later recording in the same bucket is not served the first one's slice."""
    import os
    import sys
    key = (int(t0 // _PANEL_BUCKET_S), int(t1 // _PANEL_BUCKET_S))
    lo, hi = t0 - _PANEL_MARGIN_S, t1 + _PANEL_MARGIN_S
    if key not in _PANEL_CACHE:
        wide_lo, wide_hi = key[0] * _PANEL_BUCKET_S - _PANEL_MARGIN_S, (key[1] + 1) * _PANEL_BUCKET_S + _PANEL_MARGIN_S
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts", "lib"))
            import panel_voice_log as pvl
            lines = pvl.fetch_lines(env_str("ZOE_OMI_ANCHOR_PANEL_LOG", "") or None, timeout_s=20)
            tns = [t for t in pvl.turns(pvl.events(lines)) if t.recorded_ts is not None and wide_lo <= t.recorded_ts.timestamp() <= wide_hi]
            try:
                for i, c in pvl.match_clips(tns, pvl.corpus_index()).items():
                    tns[i].clip = c.path
            except Exception:  # noqa: BLE001 - clips are optional: the offset then rests on the text alone
                pass
        except Exception as exc:  # noqa: BLE001
            logger.info("OMI_ANCHOR panel log unreadable: %s", type(exc).__name__)
            tns = []
        _PANEL_CACHE.clear()
        _PANEL_CACHE[key] = tns
    return [t for t in _PANEL_CACHE[key] if lo <= t.recorded_ts.timestamp() <= hi]


def _read_wav(path: str) -> Optional[tuple]:
    import wave
    try:
        with wave.open(path, "rb") as w:
            if w.getsampwidth() != 2:
                return None
            ch, sr = w.getnchannels(), w.getframerate()
            x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768.0
        return (x.reshape(-1, ch).mean(axis=1) if ch > 1 else x), sr
    except Exception:  # noqa: BLE001
        return None


def measure_shifts(audio_path: str, t0: float, turns: list, *, max_clips: int = 8) -> list:
    """Per-clip clock shifts (panel_time - pendant_time, s) by log-mel correlation of the panel's saved clips against the recording's audio, searched +-60 s
    around the nominal offset (``ZOE_OMI_ANCHOR_PRIOR_S``, 88). A clip that does not stand out is skipped. [] when nothing can be measured."""
    import os
    import omi_panel_anchor as pa
    pend = _read_wav(audio_path) if audio_path and os.path.exists(audio_path) else None
    if not pend:
        return []
    prior = env_float("ZOE_OMI_ANCHOR_PRIOR_S", 88.0)
    out = []
    for t in [x for x in turns if getattr(x, "clip", None)][:max_clips]:
        clip = _read_wav(t.clip)
        if not clip or clip[1] != pend[1]:
            continue
        panel_t = t.recorded_ts.timestamp()
        hit = pa.correlate_shift(pend[0], clip[0], pend[1], predicted_s=panel_t - prior - t0)
        if hit:
            out.append(panel_t - (t0 + hit[0]))
    return out


def anchor_mode() -> str:
    """``ZOE_OMI_PANEL_ANCHORS``: ``off`` (default - nothing reads the panel), ``night`` (the night re-pass only; one bounded ssh read of the panel log) or ``on``
    (the first pass too - a network read in the upload path, so not recommended)."""
    from typed_env import env_str
    v = env_str("ZOE_OMI_PANEL_ANCHORS", "off").strip().lower()
    return v if v in ("night", "on") else "off"


async def _accepted_member(t) -> Optional[str]:
    """The member a panel clip's speaker claim identifies once the SERVER accepts it: the same gate as ``routers/voice_tts._accepted_voice_claim``
    (the acting model's threshold, the member's live consent). The voice.log carries the daemon's raw best match - it is logged even when its
    own decision was ``accept=False`` - so it is never trusted on its own. Not established (no claim, rejected, gate unavailable) -> None: the
    speaker stays unknown and the pendant's voice match decides."""
    user, score = getattr(t, "claim_user", None), getattr(t, "claim_score", None)
    if not user or score is None:
        return None
    try:
        import speaker_models
        from routers import voice_tts as vt
        payload = {"voice_user_id": user, "voice_score": score, "voice_model_id": speaker_models.acting_model()}     # the log's claim is the ACTING model's
        return await vt._accepted_voice_claim(payload, {"source": "device"})
    except Exception as exc:  # noqa: BLE001 - cannot establish acceptance: unknown, never "you"
        logger.info("OMI_ANCHOR claim acceptance unavailable: %s", type(exc).__name__)
        return None


async def panel_evidence(db, user_id: str, rid: str, *, night: bool = False, segs: Optional[list] = None, said: Optional[list] = None, turns: Optional[list] = None,
                         shifts: Optional[list] = None, guest_verdict: Any = None, greeting: Optional[str] = None) -> Optional[tuple]:
    """(Evidence, recording start epoch s, first-pass segments) for one recording, or None when the panel's account cannot be trusted against it.
    None unless the recording clock is ``device`` / ``corrected`` (an ``estimated`` clock cannot be aligned) and the Flue store AND the panel log were
    readable. ``said``/``turns``/``shifts`` are injection points (tests, and the log-mel offset measurement); ``guest_verdict(turn)`` -> person key for a
    named guest the panel recognised (the voice.log carries the member claim only). The offset is 0.0 with ``offset_clips`` 0 until shifts fix it, and
    then ``covered`` stays False: an unaligned clock must not decide who is Zoe."""
    import omi_panel_anchor as pa
    mode = anchor_mode()
    if mode == "off" or (mode == "night" and not night):
        return None
    rows = await _all(db, "SELECT started_at, duration_s, time_quality FROM omi_recordings WHERE id = ? AND user_id = ?", (rid, user_id))
    if not rows or rows[0][2] not in ("device", "corrected"):
        return None
    try:
        t0 = datetime.strptime(rows[0][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None
    t1 = t0 + float(rows[0][1] or 0)
    if segs is None:
        segs = [{"start_ms": r[0], "end_ms": r[1], "text": r[2] or ""} for r in await _all(
            db, "SELECT start_ms, end_ms, text FROM omi_segments WHERE recording_id = ? AND user_id = ? ORDER BY seq", (rid, user_id))]
    sd = said if said is not None else pa.flue_said(t0, t1)
    tn = turns if turns is not None else _panel_turns(t0, t1)
    if sd is None or not tn:
        return None
    accepted = {id(t): await _accepted_member(t) for t in tn}          # the server's own acceptance of each clip's claim, not the raw claim

    def resolve(t):
        g = guest_verdict(t) if guest_verdict else None
        if g:
            return "guest", g
        who = accepted.get(id(t))
        return ("member", "you") if who and who == user_id else ("member", None) if who else ("unknown", None)
    zs = [s for s in sd if s.kind == "zoe"]
    if greeting and zs:                 # the logged voice_greeting ("Good evening ...") is spoken before the first reply's own words
        zs[0].text = greeting.strip() + " " + zs[0].text
    sayings = zs + pa.join_verdicts([s for s in sd if s.kind == "person"], tn, resolve)
    if shifts is None:
        arow = await _all(db, "SELECT audio_path FROM omi_recordings WHERE id = ? AND user_id = ?", (rid, user_id))
        import asyncio
        shifts = await asyncio.to_thread(measure_shifts, (arow[0][0] if arow else "") or "", t0, tn)
    est = pa.estimate_offset(shifts) if shifts else None
    ev = pa.Evidence(said=sayings, offset_s=est[0] if est else 0.0, offset_clips=est[1] if est else 0, covered=est is not None)
    return ev, t0, segs


async def zoe_spoken_spans(db, user_id: str, rid: str, **kw) -> list[tuple[int, int]]:
    """THE SEAM for "the pendant heard Zoe": spans (ms into recording ``rid``) of the first-pass segments that MATCH something Zoe actually said, within the
    clock jitter (``omi_panel_anchor.zoe_spans``) - text and time, never her voice print alone, and never a line that names her. [] when the panel's
    account cannot be aligned (no device/corrected clock, no readable store/log, no night offset): the caller then keeps its print fallback."""
    import omi_panel_anchor as pa
    got = await panel_evidence(db, user_id, rid, **kw)
    if not got or not got[0].covered:
        return []
    ev, t0, segs = got
    return pa.zoe_spans(segs, ev, t0)


async def panel_spans(db, user_id: str, rid: str, **kw) -> tuple:
    """(Zoe spans, person anchors, covered) from ONE evidence read - the re-pass's single call."""
    import omi_panel_anchor as pa
    got = await panel_evidence(db, user_id, rid, night=True, **kw)
    if not got or not got[0].covered:
        return [], [], False
    ev, t0, segs = got
    return pa.zoe_spans(segs, ev, t0), pa.person_anchors(segs, ev, t0), True


async def panel_anchors(db, user_id: str, rid: str, **kw) -> list[dict]:
    """Strong anchors from panel utterances with a KNOWN per-clip speaker (``omi_panel_anchor.person_anchors``): [{start_ms, end_ms, key, speaker}]. [] when
    unaligned or when every panel verdict was unknown."""
    import omi_panel_anchor as pa
    got = await panel_evidence(db, user_id, rid, **kw)
    if not got or not got[0].covered:
        return []
    ev, t0, segs = got
    return pa.person_anchors(segs, ev, t0)


def mark_overlaps(segs: list, spans: list, kind: str = "zoe", min_share: float = 0.5) -> int:
    """Mark each segment at least ``min_share`` inside the given spans as not a person. Pure; returns how many. A line carrying a HUMAN decision (``carry``: a tag, "me" or not-person from the
    owner) is never overridden: the owner's word wins over the panel's guess."""
    n = 0
    for s in segs:
        dur = max(1, int(s["end_ms"]) - int(s["start_ms"]))
        cover = sum(max(0, min(int(s["end_ms"]), b) - max(int(s["start_ms"]), a)) for a, b in spans)
        if cover / dur >= min_share and not s.get("not_person") and not s.get("carry"):
            s["not_person"] = kind
            n += 1
    return n


def learnable(seg: dict, you_min: float) -> bool:
    if seg.get("not_person") or seg.get("embedding") is None or int(seg["end_ms"]) - int(seg["start_ms"]) < MIN_LEARN_MS:
        return False
    if seg["speaker"] == "other":
        return True
    return seg["speaker"] == "unsure" and seg.get("score") is not None and float(seg["score"]) <= you_min - LOW_MARGIN


async def learn(db, user_id: str, ids: list[str], segs: list, *, model_id: str, you_min: float) -> dict:
    """After a recording's segments are stored: keep each learnable segment's embedding (TTL), file it under an unknown voice of
    THIS member, and suggest a learned voice for it. Nothing at all while learning is off for the member."""
    out = {"stored": 0, "clustered": 0, "suggested": 0}
    if not await may_learn(db, user_id):
        return out
    now = _now()
    exp = _iso(now + timedelta(days=_days(env_int("ZOE_OMI_SEGMENT_EMBED_TTL_DAYS", EMBED_TTL_DAYS))))
    clusters = [dict(id=r[0], c=_vec(r[1]), n=int(r[2]), status=r[3], kind=r[4]) for r in await _all(
        db, "SELECT id, centroid, n_segments, status, not_person_kind FROM omi_voice_clusters WHERE user_id = ? AND model_id = ?",
        (user_id, model_id))]
    prints = await _voiceprints_for_suggest(db, user_id, model_id)
    cmin = env_float("ZOE_OMI_VOICE_CLUSTER_MIN", CLUSTER_MIN)
    for sid, seg in zip(ids, segs):
        if not learnable(seg, you_min):
            continue
        e = _unit(seg["embedding"])
        best = max(clusters, key=lambda c: float(c["c"] @ e), default=None)
        if best is not None and float(best["c"] @ e) >= cmin:
            if best["status"] == "not_a_person":     # the member said "that's the TV / Zoe": mark the line, hold nothing of it
                await _run(db, "UPDATE omi_segments SET not_person = ? WHERE id = ? AND user_id = ?", (best["kind"], sid, user_id))
                await _run(db, "UPDATE omi_voice_clusters SET last_heard_at = ?, expires_at = ? WHERE id = ?", (_iso(now), exp, best["id"]))
                continue
            best["c"] = _unit(best["c"] * best["n"] + e)
            best["n"] += 1
            await _run(db, "UPDATE omi_voice_clusters SET centroid = ?, n_segments = ?, last_heard_at = ?, expires_at = ? WHERE id = ?",
                       (_blob(best["c"]), best["n"], _iso(now), exp, best["id"]))
        else:
            rows = await _all(db, "SELECT COALESCE(MAX(seq), 0) FROM omi_voice_clusters WHERE user_id = ?", (user_id,))
            best = dict(id=str(uuid.uuid4()), c=e, n=1, status="open")
            clusters.append(best)
            await _run(db, "INSERT INTO omi_voice_clusters (id, user_id, model_id, seq, centroid, n_segments, status, first_heard_at, "
                           "last_heard_at, created_at, expires_at) VALUES (?, ?, ?, ?, ?, 1, 'open', ?, ?, ?, ?)",
                       (best["id"], user_id, model_id, int(rows[0][0] or 0) + 1, _blob(e), _iso(now), _iso(now), _iso(now), exp))
        await _run(db, "INSERT INTO omi_segment_embeddings (segment_id, user_id, model_id, embedding, expires_at) VALUES (?, ?, ?, ?, ?)",
                   (sid, user_id, model_id, _blob(e), exp))
        await _run(db, "UPDATE omi_segments SET voice_cluster_id = ? WHERE id = ? AND user_id = ?", (best["id"], sid, user_id))
        out["stored"] += 1
        out["clustered"] += 1
        hit = suggest(e, prints)
        if hit:
            await _run(db, "UPDATE omi_segments SET suggested_person_id = ?, suggested_score = ? WHERE id = ? AND user_id = ?",
                       (hit[0], round(hit[1], 4), sid, user_id))
            out["suggested"] += 1
    await db.commit()
    return out


# --- suggestions (a suggestion is NEVER a tag) -------------------------------------------------------------------------------
async def _voiceprints_for_suggest(db, user_id: str, model_id: str) -> list[dict]:
    rows = await _all(db, "SELECT v.people_id, v.embedding, v.rejections, p.relationship, p.birthday FROM learned_voiceprints v "
                          "JOIN people p ON p.id = v.people_id WHERE v.owner_user_id = ? AND v.model_id = ? AND v.learning_enabled = 1 "
                          "AND v.channel = 'pendant' AND p.user_id = ? AND (p.deleted = 0 OR p.deleted IS NULL)", (user_id, model_id, user_id))
    # a contact edited into a child AFTER their voice was learned is never suggested (the label-only child rule holds after edits)
    return [dict(person=r[0], v=_unit(_vec(r[1])), rej=int(r[2] or 0)) for r in rows
            if not person_may_be_child({"relationship": r[3], "birthday": r[4]})]


def suggest(e: np.ndarray, prints: list[dict]) -> Optional[tuple[str, float]]:
    """The best learned voice for ``e`` if it clears ``ZOE_OMI_SUGGEST_MIN`` AND beats the runner-up by the margin (raised by that
    voice's rejections). Pure."""
    if not prints:
        return None
    scored = sorted(((float(p["v"] @ e), p) for p in prints), key=lambda t: -t[0])
    s, p = scored[0]
    second = scored[1][0] if len(scored) > 1 else -1.0
    margin = env_float("ZOE_OMI_SUGGEST_MARGIN", SUGGEST_MARGIN) + REJECT_STEP * min(p["rej"], 5)
    if s >= env_float("ZOE_OMI_SUGGEST_MIN", SUGGEST_MIN) and s - second >= margin:
        return p["person"], s
    return None


# --- the member's API ----------------------------------------------------------------------------------------------------
def _label(row: dict) -> str:
    if row.get("not_person"):
        return "not_a_person"
    if row.get("tagged_person_id"):
        return "person"
    spk = row.get("owner_label") or row["speaker"]
    return {"you": "you", "other": "someone_else", "unsure": "not_sure", "mixed": "not_sure"}.get(spk, "unverified")


def public_segment(row: Any) -> dict:
    d = {k: row[k] for k in _SEG_COLS}
    d["label"] = _label(d)
    d["source"] = "confirmed" if (d["owner_label"] or d["tag_source"]) else "model"
    return d


async def segments_for(db, user_id: str, rid: str) -> list[dict]:
    rows = await _all(db, f"SELECT {', '.join(_SEG_COLS)} FROM omi_segments WHERE user_id = ? AND recording_id = ? ORDER BY seq",
                      (user_id, rid))
    return [public_segment(r) for r in rows]


async def review_segments(db, user_id: str, recording_ids: list[str]) -> list[dict]:
    """THE seam for the day review: the member's segments of DONE recordings with their label and CONFIRMED person only. A
    suggestion is withheld here on purpose (guardrail 3): the review may say "Sam (you tagged)", never "Sam (suggested)". Lines
    marked not a person (Zoe's replies, TV, radio, media) are left out: they are never a candidate. Unless
    ``ZOE_OMI_SPEAKER_TAG=on`` a MODEL-only label reads ``unverified`` (shadow: the owner sees labels, the review does not use them)."""
    if not recording_ids:
        return []
    rows = await _all(db, f"SELECT s.{', s.'.join(_SEG_COLS)} FROM omi_segments s JOIN omi_recordings r ON r.id = s.recording_id "
                          f"WHERE s.user_id = ? AND r.user_id = ? AND r.status = 'done' AND s.not_person IS NULL AND s.recording_id IN ({_qs(len(recording_ids))}) "
                          "ORDER BY r.started_at, s.seq", (user_id, user_id, *recording_ids))
    import omi_diarize
    trusted = omi_diarize.mode() == "on"           # shadow shows model labels to the owner; the review ignores them (design 9)
    out = []
    for r in rows:
        d = public_segment(r)
        d.pop("suggested_person_id")
        d.pop("suggested_score")
        d.pop("voice_cluster_id")
        if not trusted and d["source"] != "confirmed":      # the member's own word (owner label, tag) always counts
            d["label"] = d["speaker"] = "unverified"
        out.append(d)
    return out


SEARCH_MAX = 50


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def search_said(db, user_id: str, q: str = "", *, person_id: Optional[str] = None, limit: int = SEARCH_MAX) -> list[dict]:
    """"What did Sam say about the trip?" (owner decision OD5, 2026-10-19: searching what other people said is allowed - WORDS ONLY,
    shown privately to the wearer). The member's OWN lines of their own ``done`` recordings, newest first: every word of ``q`` must be
    in the line (case-folded, wildcards escaped), optionally only lines the member TAGGED as ``person_id`` (one of their own people;
    anyone else's id is a 404). Lines marked not-a-person (Zoe, TV ...) are left out; suggestions are never an attribution here
    either. No audio, no embedding: text, time, label and the confirmed person only. Nothing is written."""
    words = re.findall(r"[^\W_]{2,}", str(q or "").lower())[:6]
    if not words and not person_id:
        raise VoiceError("give some words to look for, or a person")
    names = {p["id"]: p["name"] for p in await own_people(db, user_id)}
    if person_id and person_id not in names:
        raise VoiceError("person not found", 404)
    sql = ("SELECT s.id, s.recording_id, s.start_ms, s.end_ms, s.text, s.speaker, s.owner_label, s.tagged_person_id, s.tag_source, "
           "r.started_at FROM omi_segments s JOIN omi_recordings r ON r.id = s.recording_id WHERE s.user_id = ? AND r.user_id = ? "
           "AND r.status = 'done' AND s.not_person IS NULL")
    params: list = [user_id, user_id]
    for w in words:
        sql += " AND lower(s.text) LIKE ? ESCAPE '\\'"
        params.append(_like(w))
    if person_id:
        sql += " AND s.tagged_person_id = ?"
        params.append(person_id)
    sql += " ORDER BY r.started_at DESC, s.seq LIMIT ?"
    params.append(max(1, min(SEARCH_MAX, int(limit))))
    out = []
    for sid, rid, a, b, text, spk, owner_label, tagged, tag_source, started in await _all(db, sql, tuple(params)):
        pid = tagged if tagged in names else None          # a tag to a row that is not (or no longer) the member's own: nobody
        out.append({"segment_id": sid, "recording_id": rid, "started_at": started, "start_ms": a, "end_ms": b, "text": text or "",
                    "label": _label({"not_person": None, "tagged_person_id": pid, "owner_label": owner_label, "speaker": spk}),
                    "person_id": pid, "person_name": names.get(pid) if pid else None})
    return out


async def recordings_with_segments(db, user_id: str, recording_ids: list[str]) -> set[str]:
    """Which of these recordings have ANY segment row - including lines the member marked not-a-person, which ``review_segments``
    leaves out. The day review needs the difference: a recording with segments is read turn by turn (and may be empty), one with
    none keeps the joined transcript."""
    if not recording_ids:
        return set()
    rows = await _all(db, f"SELECT DISTINCT recording_id FROM omi_segments WHERE user_id = ? AND recording_id IN ({_qs(len(recording_ids))})",
                      (user_id, *recording_ids))
    return {str(r[0]) for r in rows}


async def _withdraw_wearer_samples(db, user_id: str, seg_ids: list[str]) -> int:
    """The owner corrected these lines AWAY from "me" (other / a named person / not a person): the wearer-print windows a first-pass "you" decision taught from inside them
    (``omi_wearer_samples``, source owner_label, keyed by recording + time) are withdrawn, so ``wearer_print`` stops identifying that voice as the wearer. A window belongs to a line when
    its midpoint lies inside it. A box without the table (0075 not applied) has nothing to withdraw."""
    if not seg_ids:
        return 0
    n = 0
    try:
        for rid, a, b in await _all(db, f"SELECT recording_id, start_ms, end_ms FROM omi_segments WHERE user_id = ? AND id IN ({_qs(len(seg_ids))})", (user_id, *seg_ids)):
            n += await _run(db, "DELETE FROM omi_wearer_samples WHERE user_id = ? AND recording_id = ? AND source = 'owner_label' AND status = 'confirmed' "
                                "AND (start_ms + end_ms) / 2 >= ? AND (start_ms + end_ms) / 2 < ?", (user_id, rid, int(a), int(b)))
    except Exception as exc:  # noqa: BLE001
        if not _missing(exc):
            raise
    return n


async def set_owner_label(db, user_id: str, segment_id: str, value: Optional[str]) -> bool:
    if value not in (None, "you", "other"):
        raise VoiceError("owner_label is you, other or null")
    former = [r[0] for r in await _all(db, "SELECT voice_cluster_id FROM omi_segments WHERE id = ? AND user_id = ? "
                                           "AND voice_cluster_id IS NOT NULL", (segment_id, user_id))]
    n = await _run(db, "UPDATE omi_segments SET owner_label = ?, owner_labelled_at = ? WHERE id = ? AND user_id = ?",
                   (value, _iso(_now()) if value else None, segment_id, user_id))
    if n and value != "you":
        await _withdraw_wearer_samples(db, user_id, [segment_id])
    if n and value == "you":          # "that was me": the wearer's own voice is never held as a bystander's - the embedding goes too
        await _run(db, "DELETE FROM omi_segment_embeddings WHERE segment_id = ? AND user_id = ?", (segment_id, user_id))
        await _release_contributions(db, user_id, [segment_id])       # tagged as a person before: that print un-learns the wearer's voice
        await _run(db, "UPDATE omi_segments SET voice_cluster_id = NULL, suggested_person_id = NULL, suggested_score = NULL, "
                       "tagged_person_id = NULL, tag_source = NULL, tagged_at = NULL WHERE id = ? AND user_id = ?", (segment_id, user_id))
        for cid in former:
            await rebuild_cluster(db, cid)
    await db.commit()
    return bool(n)


async def list_unknown(db, user_id: str, *, samples: int = 3) -> list[dict]:
    """Unknown voices in the member's recordings: "Voice 3 - heard in 14 recordings over 3 days", with sample segment ids."""
    out = []
    for cid, seq, first, last in await _all(db, "SELECT id, seq, first_heard_at, last_heard_at FROM omi_voice_clusters "
                                                "WHERE user_id = ? AND status = 'open' ORDER BY last_heard_at DESC", (user_id,)):
        segs = await _all(db, "SELECT s.id, s.recording_id, s.start_ms, s.end_ms, r.started_at, s.text, r.audio_path FROM omi_segments s "
                              "JOIN omi_recordings r "
                              "ON r.id = s.recording_id WHERE s.user_id = ? AND s.voice_cluster_id = ? AND s.tagged_person_id IS NULL "
                              "AND s.not_person IS NULL AND r.status = 'done' ORDER BY s.end_ms - s.start_ms DESC", (user_id, cid))
        if not segs:
            continue
        recs = {s[1] for s in segs}
        days = {str(s[4])[:10] for s in segs if s[4]}
        out.append({"id": cid, "name": f"Voice {seq}", "segments": len(segs), "recordings": len(recs), "days": len(days),
                    "first_heard_at": first, "last_heard_at": last,
                    "samples": [{"segment_id": s[0], "recording_id": s[1], "start_ms": s[2], "end_ms": s[3], "started_at": s[4],
                                 "text": s[5] or "", "has_audio": bool(s[6])} for s in segs[:samples]]})
    return out


async def own_people(db, user_id: str) -> list[dict]:
    """The member's OWN live people (id, name) for the "Who is this?" picker - never another member's rows, family-visible or not
    (a tag may only name a person ``_resolve_person`` would accept)."""
    rows = await _all(db, "SELECT id, name FROM people WHERE user_id = ? AND (deleted = 0 OR deleted IS NULL) ORDER BY name", (user_id,))
    return [{"id": r[0], "name": r[1]} for r in rows if str(r[1] or "").strip()]


async def cluster_is_me(db, user_id: str, cluster_id: str) -> int:
    """"That voice is me" on a whole unknown voice: the pendant channel can score the wearer's own voice as ``other`` (the panel
    profile is a different microphone), so the wearer's voice lands in an unknown voice. Every line of it becomes the wearer's own
    (``owner_label='you'``, the same ground truth as the per-line "That was me"), its held embeddings go (the wearer's voice is
    never held as a bystander's) and the voice itself goes. Nothing is learned. Returns the lines changed."""
    if not await _all(db, "SELECT id FROM omi_voice_clusters WHERE id = ? AND user_id = ? AND status = 'open'", (cluster_id, user_id)):
        raise VoiceError("not found", 404)
    seg_ids = [r[0] for r in await _all(db, "SELECT id FROM omi_segments WHERE user_id = ? AND voice_cluster_id = ?", (user_id, cluster_id))]
    now = _iso(_now())
    if seg_ids:
        await _release_contributions(db, user_id, seg_ids)
        await _run(db, f"DELETE FROM omi_segment_embeddings WHERE user_id = ? AND segment_id IN ({_qs(len(seg_ids))})", (user_id, *seg_ids))
        await _run(db, f"UPDATE omi_segments SET owner_label = 'you', owner_labelled_at = ?, voice_cluster_id = NULL, "
                       f"suggested_person_id = NULL, suggested_score = NULL, tagged_person_id = NULL, tag_source = NULL, tagged_at = NULL "
                       f"WHERE user_id = ? AND id IN ({_qs(len(seg_ids))})", (now, user_id, *seg_ids))
    await _run(db, "DELETE FROM omi_voice_clusters WHERE id = ? AND user_id = ?", (cluster_id, user_id))
    await db.commit()
    logger.info("OMI_VOICE_IS_WEARER segments=%d", len(seg_ids))
    return len(seg_ids)


async def _resolve_person(db, user_id: str, person_id: Optional[str], name: Optional[str], ref: str) -> dict:
    import contacts_store as cs
    import people_service

    stamps_at = people_service.stamps_now()      # the Zoe OS contacts door (a member's tag can make a contact): before anything is awaited
    if person_id:
        p = await cs.own_person(db, user_id, person_id)
        if not p:
            raise VoiceError("person not found", 404)
        rel = await _all(db, "SELECT relationship FROM people WHERE id = ?", (person_id,))
        return {**p, "relationship": rel[0][0] if rel else None, "created": False}
    clean = re.sub(r"\s+", " ", str(name or "")).strip()[:80]
    if not clean:
        raise VoiceError("give person_id or a name")
    key = cs.fold(clean)              # a typed name that IS one of the member's own people links to them, never a duplicate row
    same = [p for p in await own_people(db, user_id) if key and cs.fold(p["name"]) == key]
    if len(same) == 1:
        return await _resolve_person(db, user_id, same[0]["id"], None, ref)
    if same:
        raise VoiceError("more than one of your people has that name - pick one", 409)
    now = cs.now_iso()
    # visibility 'personal': layer 2, never the household's. A member's tag (or their guided enrolment of a guest) drives this.
    pid = await cs._create_person(db, user_id, clean, now=now, actor=user_id, stamps_at=stamps_at)
    await cs.add_field(db, user_id, pid, kind="name", value=clean, provenance="entered_by_member", provenance_ref=ref)
    return {"id": pid, "name": clean, "birthday": None, "relationship": None, "created": True}


async def _release_contributions(db, user_id: str, seg_ids: list[str], *, keep_person: Optional[str] = None, keep_empty: bool = False, skip_frozen: bool = False) -> list[tuple]:
    """Take these segments' contributions out of the member's voiceprints (all of them, or all but ``keep_person``'s) and REBUILD
    each voiceprint that lost one - the print goes when none is left. A re-tag or a "not a person" correction must un-learn what
    the first tag taught. Returns ``(segment_id, model_id, embedding)`` of what was released so a re-tag can hand it to the new
    person (the held embedding was deleted at the first tag, so the contribution is the only copy). ``keep_empty``: a print left with no
    contribution stays as an EMPTY row (its learning opt-out, status and rejections intact) instead of going - for a caller that is about to
    re-teach it (the night re-pass replacing a recording's segments). ``skip_frozen``: a print whose learning was stopped keeps its contributions (the re-pass could
    not re-teach it, so releasing would shrink or zero a print the owner froze). No segment ids -> nothing to do (``IN ()`` is a syntax error on Postgres)."""
    if not seg_ids:
        return []
    sql = ("SELECT c.voiceprint_id, c.segment_id, v.model_id, c.embedding FROM learned_voiceprint_segments c "
           "JOIN learned_voiceprints v ON v.id = c.voiceprint_id WHERE v.owner_user_id = ? "
           f"AND c.segment_id IN ({_qs(len(seg_ids))})")
    params: list = [user_id, *seg_ids]
    if keep_person:
        sql, params = sql + " AND v.people_id != ?", params + [keep_person]
    if skip_frozen:
        sql += " AND v.learning_enabled = 1"
    rows = await _all(db, sql, tuple(params))
    for vp, sid, _model, _blob_ in rows:
        await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ? AND segment_id = ?", (vp, sid))
    for vp in sorted({r[0] for r in rows}):
        await rebuild(db, vp, keep_empty=keep_empty)
    return [(r[1], r[2], r[3]) for r in rows]


async def _drop_voiceprints(db, user_id: str, person_id: str) -> None:
    """Delete every learned voiceprint (and its contributions) of one person; their tags and labels stay. Used when a person turns out
    to be a child: the label-only rule must hold after the contact is edited, not only when the voice was first tagged."""
    # the PENDANT's prints only: a named guest's panel print (channel='panel') is the panel's own recognition, not an Omi voice - tagging
    # a pendant line as a child must not silently erase it
    for (vp,) in await _all(db, "SELECT id FROM learned_voiceprints WHERE owner_user_id = ? AND people_id = ? AND (channel IS NULL OR channel <> 'panel')",
                            (user_id, person_id)):
        await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp,))
        await _run(db, "DELETE FROM learned_voiceprints WHERE id = ?", (vp,))


async def tag(db, user_id: str, *, person_id: Optional[str] = None, name: Optional[str] = None, cluster_id: Optional[str] = None,
              segment_id: Optional[str] = None, source: str = "owner") -> dict:
    """The member says who a voice is. Every named segment gets the CONFIRMED tag; the person is the member's own (picked, or
    created ``visibility='personal'`` with a provenance-stamped name field). With learning allowed the segments' stored
    embeddings join that person's voiceprint; otherwise (flag off, member switched off, a child on either side) it is a label only.
    The stored bystander embeddings of the tagged segments are deleted either way (used)."""
    if bool(cluster_id) == bool(segment_id):
        raise VoiceError("tag a cluster or a segment")
    where, key = ("voice_cluster_id = ?", cluster_id) if cluster_id else ("id = ?", segment_id)
    segs = await _all(db, f"SELECT id, recording_id FROM omi_segments WHERE user_id = ? AND {where}", (user_id, key))
    if not segs:
        raise VoiceError("not found", 404)
    person = await _resolve_person(db, user_id, person_id, name, f"omi_tag:{key}")
    seg_ids = [s[0] for s in segs]
    now = _iso(_now())
    former = [r[0] for r in await _all(db, f"SELECT DISTINCT voice_cluster_id FROM omi_segments WHERE user_id = ? AND voice_cluster_id IS NOT NULL "
                                           f"AND id IN ({_qs(len(seg_ids))})", (user_id, *seg_ids))]
    await _withdraw_wearer_samples(db, user_id, seg_ids)                                         # a person is not the wearer: any "me" window taught from these lines goes
    moved = await _release_contributions(db, user_id, seg_ids, keep_person=person["id"])         # a RE-tag: the old person un-learns it
    await _run(db, f"UPDATE omi_segments SET tagged_person_id = ?, tag_source = ?, tagged_at = ?, suggested_person_id = NULL, "
                   f"suggested_score = NULL, voice_cluster_id = NULL WHERE user_id = ? AND id IN ({_qs(len(seg_ids))})",
               (person["id"], source, now, user_id, *seg_ids))
    embs = await _all(db, f"SELECT segment_id, model_id, embedding FROM omi_segment_embeddings WHERE user_id = ? "
                          f"AND segment_id IN ({_qs(len(seg_ids))})", (user_id, *seg_ids))
    embs = [*embs, *moved]                       # what a re-tag released joins the new person's print (when learning is allowed)
    learning = "off"
    if person_may_be_child(person):
        learning = "label_only_child"
        await _drop_voiceprints(db, user_id, person["id"])      # a print learned before the contact became a child goes now
    elif await may_learn(db, user_id) and embs:
        rec_of = {s[0]: s[1] for s in segs}
        for model_id in sorted({e[1] for e in embs}):
            vp = await _voiceprint(db, user_id, person["id"], model_id, create=True)
            if not vp["learning_enabled"]:
                learning = "stopped"
                continue
            for sid, mid, blob in embs:
                if mid == model_id:
                    await _run(db, "INSERT INTO learned_voiceprint_segments (voiceprint_id, segment_id, recording_id, embedding, added_at) "
                                   "VALUES (?, ?, ?, ?, ?) ON CONFLICT (voiceprint_id, segment_id) DO NOTHING",
                               (vp["id"], sid, rec_of[sid], bytes(blob), now))
            await rebuild(db, vp["id"])
            learning = "learning"
    await _run(db, f"DELETE FROM omi_segment_embeddings WHERE user_id = ? AND segment_id IN ({_qs(len(seg_ids))})", (user_id, *seg_ids))
    if cluster_id:
        await _run(db, "DELETE FROM omi_voice_clusters WHERE id = ? AND user_id = ?", (cluster_id, user_id))
    for cid in former:                           # a one-line tag leaves the voice it came from: its centroid forgets the tagged sample
        if cid != cluster_id:
            await rebuild_cluster(db, cid)
    await db.commit()
    logger.info("OMI_VOICE_TAGGED segments=%d learning=%s created_person=%s", len(seg_ids), learning, person["created"])
    return {"person_id": person["id"], "person_created": person["created"], "segments": len(seg_ids), "learning": learning}


async def answer_suggestion(db, user_id: str, segment_id: str, answer: str) -> dict:
    """"Sounds like Sam?" - ``yes`` makes it a tag (``suggested_confirmed``) and confirms the voice; ``no`` / ``someone_else``
    clears it and raises that voice's margin. The suggestion is never used as a training clip on a no."""
    if answer not in ("yes", "no", "someone_else"):
        raise VoiceError("answer is yes, no or someone_else")
    rows = await _all(db, "SELECT suggested_person_id, model_id FROM omi_segments WHERE id = ? AND user_id = ?", (segment_id, user_id))
    if not rows or not rows[0][0]:
        raise VoiceError("no suggestion on that line", 404)
    pid, model_id = rows[0][0], rows[0][1]      # the answer is about the print of the model that made the suggestion, and only that one
    if answer == "yes":
        out = await tag(db, user_id, person_id=pid, segment_id=segment_id, source="suggested_confirmed")
        if out["learning"] == "label_only_child" or not await may_learn(db, user_id):   # a child now, or learning stopped since the
            await db.commit()                                                           # suggestion: a label only, nothing confirmed
            return out
        now = _now()
        for vp, n_seg, n_rec, expires in await _all(
                db, "SELECT id, n_segments, n_recordings, expires_at FROM learned_voiceprints WHERE owner_user_id = ? AND people_id = ? "
                    "AND model_id = ? AND learning_enabled = 1 AND channel = 'pendant'", (user_id, pid, model_id)):      # a stopped print stays frozen
            ok = int(n_seg) >= 3 and int(n_rec) >= 2
            await _run(db, "UPDATE learned_voiceprints SET last_confirmed_at = ?, status = ?, expires_at = ? WHERE id = ?",
                       (_iso(now), "confirmed" if ok else "provisional",
                        _print_expiry("idle", now) if ok else expires, vp))
        await db.commit()
        return out
    await _run(db, "UPDATE omi_segments SET suggested_person_id = NULL, suggested_score = NULL WHERE id = ? AND user_id = ?",
               (segment_id, user_id))
    await _run(db, "UPDATE learned_voiceprints SET rejections = rejections + 1 WHERE owner_user_id = ? AND people_id = ? AND model_id = ? "
                   "AND learning_enabled = 1 AND channel = 'pendant'", (user_id, pid, model_id))          # a stopped print stays frozen, a "no" included
    await db.commit()
    return {"person_id": None, "segments": 1, "learning": "unchanged"}


async def mark_not_a_person(db, user_id: str, *, kind: str, cluster_id: Optional[str] = None, segment_id: Optional[str] = None) -> int:
    """"That's not a person" - Zoe's own reply, the TV, the radio, other media (Omi's ``not_a_person`` answer): the lines are marked,
    excluded from people suggestions and the day review, and their held embeddings go. On a CLUSTER the voice is never offered
    again and a later line matching it is marked too. ``kind=None`` on a segment clears the mark. Returns the lines changed."""
    if kind is not None and kind not in NOT_PERSON_KINDS:
        raise VoiceError("kind is one of " + ", ".join(NOT_PERSON_KINDS))
    if bool(cluster_id) == bool(segment_id):
        raise VoiceError("mark a cluster or a segment")
    if cluster_id:
        if kind is None or not await _run(db, "UPDATE omi_voice_clusters SET status = 'not_a_person', not_person_kind = ? WHERE id = ? "
                                              "AND user_id = ?", (kind, cluster_id, user_id)):
            raise VoiceError("not found", 404)
        where, key = "voice_cluster_id = ?", cluster_id
    else:
        where, key = "id = ?", segment_id
    clear_tag, former = "", []
    if kind is not None and segment_id:          # a line called TV / Zoe leaves its unknown voice (the voice itself stays open)
        former = [r[0] for r in await _all(db, "SELECT DISTINCT voice_cluster_id FROM omi_segments WHERE user_id = ? AND id = ? "
                                               "AND voice_cluster_id IS NOT NULL", (user_id, segment_id))]
    if kind is not None:                         # a tagged line the member now calls TV / Zoe / media: untag it and un-learn it
        tagged = [r[0] for r in await _all(db, f"SELECT id FROM omi_segments WHERE user_id = ? AND {where} AND tagged_person_id IS NOT NULL",
                                           (user_id, key))]
        await _withdraw_wearer_samples(db, user_id, [r[0] for r in await _all(db, f"SELECT id FROM omi_segments WHERE user_id = ? AND {where}", (user_id, key))])
        if tagged:
            await _release_contributions(db, user_id, tagged)
        clear_tag = ", tagged_person_id = NULL, tag_source = NULL, tagged_at = NULL" + (", voice_cluster_id = NULL" if segment_id else "")
    await _run(db, f"DELETE FROM omi_segment_embeddings WHERE user_id = ? AND segment_id IN (SELECT id FROM omi_segments WHERE "
                   f"user_id = ? AND {where})", (user_id, user_id, key))
    n = await _run(db, f"UPDATE omi_segments SET not_person = ?, suggested_person_id = NULL, suggested_score = NULL{clear_tag} WHERE user_id = ? "
                       f"AND {where}", (kind, user_id, key))
    for cid in former:
        await rebuild_cluster(db, cid)
    await db.commit()
    if not n and segment_id:
        raise VoiceError("not found", 404)
    return n


# --- voiceprints ---------------------------------------------------------------------------------------------------------
async def _voiceprint(db, user_id: str, person_id: str, model_id: str, *, create: bool = False) -> Optional[dict]:
    q = ("SELECT id, learning_enabled FROM learned_voiceprints WHERE owner_user_id = ? AND people_id = ? AND model_id = ? "
         "AND channel = 'pendant'")      # the pendant's own print: a panel guest print (named_guests.py) is another microphone
    rows = await _all(db, q, (user_id, person_id, model_id))
    if not rows and create:
        now = _now()
        await _run(db, "INSERT INTO learned_voiceprints (id, owner_user_id, people_id, model_id, channel, embedding, n_segments, "
                       "n_recordings, status, learning_enabled, created_at, updated_at, expires_at) "
                       "VALUES (?, ?, ?, ?, 'pendant', ?, 0, 0, 'provisional', 1, ?, ?, ?)",
                   (str(uuid.uuid4()), user_id, person_id, model_id, _blob(np.zeros(256)), _iso(now), _iso(now),
                    _print_expiry("provisional", now)))
        rows = await _all(db, q, (user_id, person_id, model_id))
    return {"id": rows[0][0], "learning_enabled": bool(rows[0][1])} if rows else None


def loo_mean(E: np.ndarray, tau: float = LOO_TAU) -> tuple[Optional[np.ndarray], list[int]]:
    """Mean of unit vectors after dropping, one at a time and lowest first, a vector whose leave-one-out cosine to the rest is
    under ``tau`` (never below 2 kept). Returns (unit mean | None, dropped indices). Pure."""
    if len(E) == 0:
        return None, []
    keep, dropped = list(range(len(E))), []
    while len(keep) > 2:
        loo = [float(E[i] @ _unit(E[[j for j in keep if j != i]].mean(axis=0))) for i in keep]
        k = int(np.argmin(loo))
        if loo[k] >= tau:
            break
        dropped.append(keep.pop(k))
    return _unit(E[keep].mean(axis=0)), sorted(dropped)


async def rebuild(db, vp_id: str, *, keep_empty: bool = False) -> bool:
    """Recompute a voiceprint from its contributions (un-learning). None left = the voiceprint goes (``keep_empty``: it stays as a zeroed row with its
    settings). Returns True if it remains."""
    rows = await _all(db, "SELECT embedding, recording_id FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp_id,))
    if not rows and keep_empty:
        await _run(db, "UPDATE learned_voiceprints SET embedding = ?, n_segments = 0, n_recordings = 0, updated_at = ? WHERE id = ?",
                   (_blob(np.zeros(256)), _iso(_now()), vp_id))
        return True
    if not rows:
        await _run(db, "DELETE FROM learned_voiceprints WHERE id = ?", (vp_id,))
        return False
    vec, _dropped = loo_mean(np.stack([_unit(_vec(r[0])) for r in rows]))
    await _run(db, "UPDATE learned_voiceprints SET embedding = ?, n_segments = ?, n_recordings = ?, updated_at = ? WHERE id = ?",
               (_blob(vec), len(rows), len({r[1] for r in rows}), _iso(_now()), vp_id))
    return True


async def list_learned(db, user_id: str) -> list[dict]:
    rows = await _all(db, "SELECT v.id, v.people_id, p.name, v.status, v.n_segments, v.n_recordings, v.learning_enabled, "
                          "v.last_confirmed_at, v.expires_at, v.created_at FROM learned_voiceprints v JOIN people p ON p.id = v.people_id "
                          "WHERE v.owner_user_id = ? AND v.channel = 'pendant' AND p.user_id = ? AND (p.deleted = 0 OR p.deleted IS NULL) "
                          "ORDER BY p.name",
                      (user_id, user_id))
    keys = ("id", "person_id", "name", "status", "segments", "recordings", "learning_enabled", "last_confirmed_at", "expires_at",
            "created_at")
    keep = not voiceprints_expire()
    return [{**dict(zip(keys, r)), "learning_enabled": bool(r[6]),
             "expires_at": None if keep or r[8] == KEEP_UNTIL_FORGOTTEN else r[8]} for r in rows]     # None = kept until forgotten (D15)


async def set_voice_learning(db, user_id: str, vp_id: str, enabled: bool) -> bool:
    n = await _run(db, "UPDATE learned_voiceprints SET learning_enabled = ?, updated_at = ? WHERE id = ? AND owner_user_id = ? "
                       "AND channel = 'pendant'",
                   (1 if enabled else 0, _iso(_now()), vp_id, user_id))
    if n and not enabled:             # a stopped voice makes no more suggestions, and the ones it already made are withdrawn
        for pid, model_id in await _all(db, "SELECT people_id, model_id FROM learned_voiceprints WHERE id = ? AND owner_user_id = ?",
                                        (vp_id, user_id)):
            await _run(db, "UPDATE omi_segments SET suggested_person_id = NULL, suggested_score = NULL WHERE user_id = ? "
                           "AND suggested_person_id = ? AND model_id = ?", (user_id, pid, model_id))
    await db.commit()
    return bool(n)


async def _withdraw_orphaned_suggestions(db, user_id: str, person_id: str) -> int:
    """After a voiceprint of ``person_id`` is deleted (forgotten or expired): withdraw the suggestions that no longer have a print
    behind them. A suggestion belongs to the print of the MODEL that made it (``omi_segments.model_id``), so a person who still has a
    print under another model keeps those suggestions. Safe side: a suggestion with no recorded model, or whose own model has no
    print left for that person, goes."""
    return await _run(db, "UPDATE omi_segments SET suggested_person_id = NULL, suggested_score = NULL WHERE user_id = ? "
                          "AND suggested_person_id = ? AND (model_id IS NULL OR NOT EXISTS (SELECT 1 FROM learned_voiceprints v "
                          "WHERE v.owner_user_id = omi_segments.user_id AND v.people_id = omi_segments.suggested_person_id "
                          "AND v.model_id = omi_segments.model_id AND v.channel = 'pendant'))", (user_id, person_id))


async def forget_voice(db, user_id: str, vp_id: str) -> bool:
    """"Forget this voice": the voiceprint and every contribution go, and so do the suggestions it made; the person and the
    member's tags stay (that is "forget <name>")."""
    rows = await _all(db, "SELECT people_id FROM learned_voiceprints WHERE id = ? AND owner_user_id = ? AND channel = 'pendant'",
                      (vp_id, user_id))
    if not rows:
        return False                 # a panel guest's print is erased through the guest API (named_guests), with its memory
    await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp_id,))
    await _run(db, "DELETE FROM learned_voiceprints WHERE id = ? AND owner_user_id = ?", (vp_id, user_id))
    await _withdraw_orphaned_suggestions(db, user_id, rows[0][0])
    await db.commit()
    return True


async def set_member_learning(db, user_id: str, enabled: bool) -> dict:
    """The member's "stop learning voices" switch. Off also lets go of every unknown voice held for them (bystander embeddings and
    open clusters) and clears pending suggestions; learned voices stay listed (each can be forgotten) but are frozen."""
    now = _iso(_now())
    if await _run(db, "UPDATE omi_voice_settings SET learning_enabled = ?, updated_at = ? WHERE user_id = ?",
                  (1 if enabled else 0, now, user_id)) == 0:
        await _run(db, "INSERT INTO omi_voice_settings (user_id, learning_enabled, updated_at) VALUES (?, ?, ?)",
                   (user_id, 1 if enabled else 0, now))
    if not enabled:
        await _run(db, "DELETE FROM omi_segment_embeddings WHERE user_id = ?", (user_id,))
        await _run(db, "UPDATE omi_segments SET suggested_person_id = NULL, suggested_score = NULL WHERE user_id = ?", (user_id,))
        await _run(db, "UPDATE omi_segments SET voice_cluster_id = NULL WHERE user_id = ? AND voice_cluster_id IN "
                       "(SELECT id FROM omi_voice_clusters WHERE user_id = ? AND status = 'open')", (user_id, user_id))
        await _run(db, "DELETE FROM omi_voice_clusters WHERE user_id = ? AND status = 'open'", (user_id,))
    await db.commit()
    return {"learning_enabled": enabled}


# --- erasure + expiry ------------------------------------------------------------------------------------------------------
async def purge_people(db, user_id: str, person_ids: Iterable[str]) -> int:
    """"Forget <name>" (and a soft-deleted person): every learned trace of those people in the member's layer - voiceprint,
    contributions, tags, suggestions. People are soft-deleted, so no FK cascade does this. RAISES (the cascade records it)."""
    ids = sorted(set(person_ids))
    if not ids:
        return 0
    ph = _qs(len(ids))
    n = 0
    import named_guest_memory      # a named guest's remembered panel conversations go with their voice (the same person, this layer)

    on_panels = await named_guest_memory.panel_guest_ids(db, user_id, ids)       # read before the erase: the panels are told after it
    for (vp,) in await _all(db, f"SELECT id FROM learned_voiceprints WHERE owner_user_id = ? AND people_id IN ({ph})", (user_id, *ids)):
        n += await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp,))
    n += await _run(db, f"DELETE FROM learned_voiceprints WHERE owner_user_id = ? AND people_id IN ({ph})", (user_id, *ids))
    n += await _run(db, f"UPDATE omi_segments SET tagged_person_id = NULL, tag_source = NULL, tagged_at = NULL "
                        f"WHERE user_id = ? AND tagged_person_id IN ({ph})", (user_id, *ids))
    n += await _run(db, f"UPDATE omi_segments SET suggested_person_id = NULL, suggested_score = NULL "
                        f"WHERE user_id = ? AND suggested_person_id IN ({ph})", (user_id, *ids))
    n += await named_guest_memory.erase_people(db, user_id, ids)
    await db.commit()
    await named_guest_memory.drop_from_panels(on_panels)
    return n


async def drop_recording(db, rid: str) -> None:
    """A recording is deleted / tombstoned: its segments, held embeddings and every voiceprint contribution from it go, and the
    voiceprints it fed are REBUILT from what remains. A missing table (pre-0055) is nothing to drop."""
    try:
        vps = [r[0] for r in await _all(db, "SELECT DISTINCT voiceprint_id FROM learned_voiceprint_segments WHERE recording_id = ?", (rid,))]
        await _run(db, "DELETE FROM learned_voiceprint_segments WHERE recording_id = ?", (rid,))
        for vp in vps:
            await rebuild(db, vp)
        clusters = [r[0] for r in await _all(db, "SELECT DISTINCT voice_cluster_id FROM omi_segments WHERE recording_id = ? AND "
                                                 "voice_cluster_id IS NOT NULL", (rid,))]
        await _run(db, "DELETE FROM omi_segment_embeddings WHERE segment_id IN (SELECT id FROM omi_segments WHERE recording_id = ?)", (rid,))
        await _run(db, "DELETE FROM omi_segments WHERE recording_id = ?", (rid,))
        for cid in clusters:
            await rebuild_cluster(db, cid)
        import transcript_check
        await transcript_check.drop_recording(db, rid)          # the morning check's items for this audio (0076)
        try:          # the night pass's wearer-print windows (0075) go with the audio they came from; a box without 0075 has none
            await _run(db, "DELETE FROM omi_wearer_samples WHERE recording_id = ?", (rid,))
        except Exception as exc:  # noqa: BLE001
            if not _missing(exc):
                raise
    except Exception as exc:  # noqa: BLE001
        if not _missing(exc):
            raise


async def rebuild_cluster(db, cid: str) -> bool:
    """Recompute an unknown voice's centroid from the embeddings still held for it (its recording deleted, its lines expired). An
    open voice with none left goes - its centroid would otherwise keep a deleted recording's biometric. A "not a person" voice
    holds no embeddings by design (TV, Zoe) and is kept so later matches are still marked. Returns True if it remains."""
    rows = await _all(db, "SELECT e.embedding FROM omi_segment_embeddings e JOIN omi_segments s ON s.id = e.segment_id "
                          "WHERE s.voice_cluster_id = ?", (cid,))
    if not rows:
        n = await _run(db, "DELETE FROM omi_voice_clusters WHERE id = ? AND status = 'open'", (cid,))
        if n:
            await _run(db, "UPDATE omi_segments SET voice_cluster_id = NULL WHERE voice_cluster_id = ?", (cid,))
        return not n
    c = _unit(np.stack([_unit(_vec(r[0])) for r in rows]).mean(axis=0))
    await _run(db, "UPDATE omi_voice_clusters SET centroid = ?, n_segments = ? WHERE id = ? AND status = 'open'", (_blob(c), len(rows), cid))
    return True


async def redact(db, user_id: str, rx: "re.Pattern[str]", mark: str) -> int:
    n = 0
    for sid, text in await _all(db, "SELECT id, text FROM omi_segments WHERE user_id = ?", (user_id,)):
        if text and rx.search(text):
            n += await _run(db, "UPDATE omi_segments SET text = ? WHERE id = ?", (rx.sub(mark, text), sid))
    import transcript_check
    n += await transcript_check.redact(db, user_id, rx)            # a check item IS a sentence: one naming the forgotten entity is deleted
    try:                                        # the clean-read twin (0075) names the same people: it is forgotten with the verbatim
        for sid, text in await _all(db, "SELECT id, clean_text FROM omi_segments WHERE user_id = ? AND clean_text != ''", (user_id,)):
            if text and rx.search(text):
                n += await _run(db, "UPDATE omi_segments SET clean_text = ? WHERE id = ?", (rx.sub(mark, text), sid))
    except Exception as exc:  # noqa: BLE001
        if not (_missing(exc) or type(exc).__name__ == "UndefinedColumnError" or "no such column" in str(exc).lower()):      # pre-0075: no twin to redact
            raise
    return n


async def forget_user(db, user_id: str) -> int:
    """The member is erased: every row of theirs in every voice table."""
    n = 0
    import transcript_check
    n += await transcript_check.forget_user(db, user_id)            # 0075: the check queue and the ask lock (first: independent of the voice tables)
    try:
        for (vp,) in await _all(db, "SELECT id FROM learned_voiceprints WHERE owner_user_id = ?", (user_id,)):
            n += await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp,))
        n += await _run(db, "DELETE FROM learned_voiceprints WHERE owner_user_id = ?", (user_id,))
        for table in ("omi_segment_embeddings", "omi_segments", "omi_voice_clusters", "omi_voice_settings"):
            n += await _run(db, f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        try:
            n += await _run(db, "DELETE FROM omi_wearer_samples WHERE user_id = ?", (user_id,))      # 0075; the other tables must still be erased on a box without it
            n += await _run(db, "DELETE FROM omi_channel_means WHERE user_id = ?", (user_id,))
        except Exception as exc:  # noqa: BLE001
            if not _missing(exc):
                raise
    except Exception as exc:  # noqa: BLE001
        if not _missing(exc):
            raise
    return n


async def sweep(db, *, now: Optional[datetime] = None) -> dict:
    """Runs on every transcription-loop pass WHETHER OR NOT learning is on: expired bystander embeddings and unknown voices go, and
    so does everything learned about a soft-deleted person (the backstop for the People panel's delete). Learned voices are KEPT
    UNTIL FORGOTTEN (D15); only with an expiry explicitly configured (``voiceprints_expire``) do prints past their ``expires_at`` go."""
    stamp = _iso(now or _now())
    out = {"embeddings": 0, "clusters": 0, "voiceprints": 0, "people": 0}
    touched = [r[0] for r in await _all(db, "SELECT DISTINCT s.voice_cluster_id FROM omi_segment_embeddings e JOIN omi_segments s "
                                            "ON s.id = e.segment_id WHERE e.expires_at < ? AND s.voice_cluster_id IS NOT NULL", (stamp,))]
    out["embeddings"] = await _run(db, "DELETE FROM omi_segment_embeddings WHERE expires_at < ?", (stamp,))
    for cid in touched:
        if not await rebuild_cluster(db, cid):
            out["clusters"] += 1
    gone = [r[0] for r in await _all(db, "SELECT id FROM omi_voice_clusters WHERE expires_at < ?", (stamp,))]
    for cid in gone:
        await _run(db, "UPDATE omi_segments SET voice_cluster_id = NULL WHERE voice_cluster_id = ?", (cid,))
        out["clusters"] += await _run(db, "DELETE FROM omi_voice_clusters WHERE id = ?", (cid,))
    expiring = await _all(db, "SELECT id, owner_user_id, people_id FROM learned_voiceprints WHERE expires_at < ?", (stamp,)) \
        if voiceprints_expire() else []           # D15: kept until forgotten unless an expiry is explicitly configured
    for vp, owner, pid in expiring:
        await _run(db, "DELETE FROM learned_voiceprint_segments WHERE voiceprint_id = ?", (vp,))
        out["voiceprints"] += await _run(db, "DELETE FROM learned_voiceprints WHERE id = ?", (vp,))
        await _withdraw_orphaned_suggestions(db, owner, pid)          # what an expired voice suggested goes with it
    for uid, pid in await _all(db, "SELECT DISTINCT s.user_id, p.id FROM people p JOIN omi_segments s ON (s.tagged_person_id = p.id OR "
                                   "s.suggested_person_id = p.id) WHERE p.deleted = 1 UNION SELECT v.owner_user_id, p.id FROM people p "
                                   "JOIN learned_voiceprints v ON v.people_id = p.id WHERE p.deleted = 1"):
        out["people"] += await purge_people(db, uid, [pid])
    await db.commit()
    if any(out.values()):
        logger.info("OMI_VOICES_SWEPT %s", " ".join(f"{k}={v}" for k, v in out.items()))
    return out
