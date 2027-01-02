"""Keep the household's brain PREFIX resident in llama-server's one slot between conversations (``ZOE_BRAIN_PREFIX_KEEPER``).

Measured 2026-11-02 over 26 real wake warm-ups (``docs/knowledge/cold-wake-2026-11-02.md``): 12 were a COLD ~3.3k-token
prefill (``first_cache_n=0``, 4.2-5.8 s), and 10 of those 12 followed >= 4 background helper prompts since the last
conversation. Every helper prompt (a few hundred tokens, ~70 ms) makes llama-server swap the slot's prompt into its host
cache and load something else; after a handful the member's prefix no longer comes back. ``brain_slot_guard`` already
batches the guarded helpers into quiet periods, but nothing puts the prefix BACK once the batch has run, so the next wake
pays 5 s of prefill while the person is already speaking (and the real turn queues behind it).

This module is that missing step. A cheap poll of ``GET /slots`` (the slot's current prompt length, no inference) says
whether the slot still holds a conversation-sized prompt. When it does not (a helper batch ran, the brain restarted, an
unguarded caller displaced it), and nothing is going on, it runs the SAME throwaway KV warm the wake runs
(``zoe_flue_client.warm_kv_prefix``) for the panel's likely speaker. The next wake's own warm then sees the prefix resident
(``first_cache_n`` ~3.2k, ~0.3-1 s) or is skipped as hot. No llama-server flag, no new endpoint, works on b11194 and b11982
(``/slots`` reports ``n_prompt_tokens`` on both).

Never raises into the loop; never competes with a live conversation or a lab harness. It acts only when ALL hold:
  * enabled, the Flue lane, ``ZOE_BRAIN_KV_WARM_ON_WAKE`` on, and a panel speaker was noted in the last 12 h (``warm_speaker``)
    - or ``ZOE_PREFIX_PREWARM_MEMBERS`` is on (the member roster below, which needs no recent speaker; the guest is the fallback);
  * ``brain_slot_guard`` is not hot (no turn in flight or within the quiet window) and no helper is queued or running;
  * the brain-window lock (``/tmp/zoe-brain-window.lock``: landings, the voice gate, bake-offs, the night window) is not held;
  * ``/slots`` is reachable, the slot is idle, and its prompt is shorter than ``ZOE_BRAIN_PREFIX_KEEPER_MIN_TOKENS``
    for ``SETTLE_S`` in a row (a back-to-back helper burst is over);
  * rate limits: >= ``MIN_GAP_S`` between warms, <= ``MAX_PER_HOUR`` an hour, ``FAIL_BACKOFF_S`` after a failed one.
"""
from __future__ import annotations

import asyncio
import collections
import fcntl
import logging
import os
import json
import random
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import brain_gate
import brain_slot_guard
from typed_env import env_bool, env_int, env_str

logger = logging.getLogger(__name__)

ENV = "ZOE_BRAIN_PREFIX_KEEPER"
ENV_MIN_TOKENS = "ZOE_BRAIN_PREFIX_KEEPER_MIN_TOKENS"
DEFAULT_MIN_TOKENS = 2000   # the prefix is ~3.2k tokens; a helper prompt is < 500
POLL_S = 15.0
SETTLE_S = 8.0              # the slot must look displaced this long, so a helper burst is over before the warm starts
MIN_GAP_S = 120.0
MAX_PER_HOUR = 8
FAIL_BACKOFF_S = 300.0
SLOTS_TIMEOUT_S = 2.0
WINDOW_LOCK = "/tmp/zoe-brain-window.lock"

_clock = time.monotonic
_state: dict = {"displaced_since": None, "last_warm": None, "warms": collections.deque(), "backoff_until": 0.0}
STATS: "collections.Counter[str]" = collections.Counter()


def enabled() -> bool:
    return env_bool(ENV, default=True)


def min_tokens() -> int:
    return max(1, env_int(ENV_MIN_TOKENS, DEFAULT_MIN_TOKENS))


def reset() -> None:
    """Test hook."""
    _state.update(displaced_since=None, last_warm=None, backoff_until=0.0)
    _state["warms"].clear()
    STATS.clear()
    _roster.clear()
    _roster.update(_roster_fresh())
    global _loop, _tombs_loaded, _tombs_failed, _marker_checked
    _marker_checked = False
    _loop = None
    _tombs_loaded = False
    _tombs_failed = False
    _erase_tasks.clear()


def take_window_lock(path: Optional[str] = None) -> "Optional[int]":
    """Claim the brain-window lock EXCLUSIVELY for the length of one warm (non-blocking). It fails if ANYONE holds the file
    (the A/B harnesses hold it shared, the bake-off and the night window exclusive) and, while held, excludes shared
    holders too: a harness preflight probes with a shared lock, so a shared hold here would let it start under the warm.
    The file is created when missing (after a reboot), exactly as a harness preflight would create it, so a harness cannot start
    under a warm that held nothing. Returns the open fd (the caller closes it to release), or None when someone holds the lock
    or it cannot be established (the warm is skipped either way)."""
    try:
        fd = os.open(path or WINDOW_LOCK, os.O_RDONLY | os.O_CREAT, 0o666)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:       # BlockingIOError (someone holds it) or any other failure to lock
        os.close(fd)
        return None


def window_lock_held(path: Optional[str] = None) -> bool:
    """True while another process holds the brain-window lock in any mode. Holds nothing afterwards."""
    fd = take_window_lock(path)
    if fd is not None:
        os.close(fd)
    return fd is None


async def _brain_http(verb: str, path: str, timeout_s: float, **kw):
    """The keeper's one outbound call to the local brain (``get`` / ``post`` on ``gemma_base() + path``); errors propagate to the caller."""
    import httpx

    from gemma_endpoint import gemma_base

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        return await getattr(client, verb)(f"{gemma_base()}{path}", **kw)


async def read_slot() -> "Optional[dict]":
    """``{"tokens": int, "processing": bool}`` for slot 0 from llama-server's ``/slots``, or None when unreachable or
    unreadable. A slot that has never run a task has no ``n_prompt_tokens`` key: that is 0 tokens."""
    try:
        resp = await _brain_http("get", "/slots", SLOTS_TIMEOUT_S)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, list) or not data or not all(isinstance(x, dict) for x in data):
            return None
        # Fail closed: every slot must say explicitly whether it is processing (a missing field is no answer, not 'idle').
        if not all(isinstance(x.get("is_processing"), bool) for x in data):
            return None
        # Any busy slot means busy; the prefix is resident if ANY slot holds a conversation-sized prompt (a future two-slot
        # layout keeps working). A slot that never ran a task has no ``n_prompt_tokens`` key: 0 tokens.
        ids = [int(x["id_task"]) for x in data if isinstance(x.get("id_task"), int)]
        return {"tokens": max(int(x.get("n_prompt_tokens") or 0) for x in data),
                "processing": any(x["is_processing"] for x in data),
                # llama-server numbers tasks from 0 per process: a lower id than last seen (or none at all) = the brain restarted
                "id_task": max(ids) if ids else None}
    except Exception:  # noqa: BLE001 - unreachable / mid-restart / not JSON: no decision
        return None


def _reset_debounce() -> None:
    _state["displaced_since"] = None


async def tick() -> str:
    """One decision. Returns a short label (tests and the loop's counters); warms at most once."""
    try:
        roster = roster_enabled()   # the one roster flag read this tick; off = main's keeper (no tombstone load, no purge check)
        if roster:
            await asyncio.to_thread(_ensure_tombs)
        if _roster["purge"]:   # a forget's slot erase waits behind NO guard below (not the keeper flag, a hot turn, the gate or the window lock); a plain in-process read, so a pending erase survives the roster flag being turned off
            if not await _erase_pending():
                return "purge_pending"   # nothing is warmed or called 'resident' on top of a slot that may hold a forgotten prompt
        if roster and _roster["flush"]:   # ... and the host cache is emptied before anything is warmed again. Flag off: nothing is sent; the flush stays owed (marker file)
            label = await _flush_tick()
            if label:
                return label
        if not enabled():
            _reset_debounce()
            return "off"
        import zoe_flue_client
        from brain_dispatch import use_flue_brain

        if not use_flue_brain() or not zoe_flue_client.kv_warm_enabled():
            _reset_debounce()
            return "lane_off"
        import warm_speaker

        member = await asyncio.to_thread(warm_speaker.latest)
        # Flag on only: a forgotten member (not active since) is never warmed; the guest is. Flag off is main: tombstones left by a
        # rollback are ignored here (the warm renders current, already-forgotten memory, and the forget's slot-0 erase still ran).
        if member and roster and _tombstoned(member):
            member = ""
        if not member and not roster:
            _reset_debounce()
            return "no_speaker"
        if brain_slot_guard.is_hot() or brain_slot_guard.waiters() > 0 or brain_slot_guard.active_turns() > 0:
            _reset_debounce()
            return "busy"
        if brain_gate.must_wait():   # ZOE_BRAIN_GATE (off -> always False): a turn is in flight, a wake was just heard, or a background call is queued
            _reset_debounce()
            return "busy"
        lock_fd = await asyncio.to_thread(take_window_lock)
        if lock_fd is None:
            _reset_debounce()
            return "window_lock"
        try:
            return await _decide_and_warm(member, zoe_flue_client, roster)
        finally:
            os.close(lock_fd)   # released only after the warm has finished
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a keeper must never take the loop down
        logger.warning("PREFIX_KEEPER tick failed (non-fatal): %s", type(exc).__name__)
        return "error"


async def _decide_and_warm(member: str, zoe_flue_client, roster: "Optional[bool]" = None) -> str:
    """The rest of one tick, run with the window lock held (exclusive) so no harness can start under the warm."""
    slot = await read_slot()
    if slot is None:
        _reset_debounce()
        return "unreachable"
    if slot["processing"]:
        _reset_debounce()
        return "processing"
    if roster_enabled() if roster is None else roster:
        label = await _roster_tick(slot, member, zoe_flue_client)
        if label:
            _reset_debounce()
            return label
    if slot["tokens"] >= min_tokens():
        _reset_debounce()
        return "resident"
    now = _clock()
    if _state["displaced_since"] is None:
        _state["displaced_since"] = now
        return "settling"
    if now - _state["displaced_since"] < SETTLE_S:
        return "settling"
    if now < _state["backoff_until"]:
        return "backoff"
    if _state["last_warm"] is not None and now - _state["last_warm"] < MIN_GAP_S:
        return "rate_gap"
    warms = _state["warms"]
    while warms and now - warms[0] > 3600.0:
        warms.popleft()
    if len(warms) >= MAX_PER_HOUR:
        return "rate_cap"
    if brain_gate.must_wait():   # again, after the lock and the slot read were awaited: a wake or a turn may have arrived
        _reset_debounce()
        return "busy"
    settled_s = now - _state["displaced_since"]
    # yield_to_helpers: re-checks, inside the warm and just before it takes the slot, that no helper queued meanwhile.
    outcome = await zoe_flue_client.warm_kv_prefix(member, yield_to_helpers=True)
    if not outcome.startswith("skipped:"):   # a skip ran nothing, so it costs no budget and is retried next poll
        _state["last_warm"] = now
        warms.append(now)
        if outcome == "warmed":
            _reset_debounce()
        else:
            _state["backoff_until"] = _clock() + FAIL_BACKOFF_S
    logger.info("PREFIX_KEEPER outcome=%s slot_tokens=%d displaced_s=%.0f", outcome, slot["tokens"], settled_s)
    return f"warm:{outcome}"


# ── Member roster (``ZOE_PREFIX_PREWARM_MEMBERS``, default OFF; owner-approved 2026-12-05) ────────────────────────────────────
#
# The warm above renders ONE envelope: the panel's likely speaker, or a guest once that guess is older than 12 h. 11 of 26 voice
# conversations (2026-11-17 .. 12-04) started 15-32 h after the last verified speaker, so the warm was a guest's and the member's
# first turn re-prefilled 1.1-5.8k tokens (1.8-8.5 s). The roster leaves one PREFIX-ONLY entry per enrolled adult member (plus the
# guest) in llama-server's ``--cache-ram`` host cache, so whoever speaks first finds their own prefix without anyone guessing.
#
# Why it resumes (llama.cpp b13004): at a member's turn the slot holds some other prompt; ``server_slot_sched`` asks the host cache
# for a better start (tools/server/server-slot-sched.cpp:454 ``has_better`` -> ``find_better`` 167-213: an entry wins when BOTH
# f_keep and f_sim beat the slot's). The member's own entry shares everything up to the end of the tool block (f_keep ~0.95,
# f_sim ~0.99) against ~0.75 for another envelope, so it is restored (``load`` 220-270) and, because the divergence (the user message)
# sits inside the entry's last 512 positions, ``server_prompt::get_reuse`` (13-48) keeps it: the first turn prefills ~50 tokens.
#
# Why the SPILL: llama-server saves the slot into the host cache only when the next task would lose most of it (f_keep < 0.5,
# server-slot-sched.cpp ~424) or the cache holds a better start (454). Member B's warm shares ~75% of member A's warm, so A's
# state would simply be overwritten. A tiny prompt after each member warm forces the save.
#
# Why the spill has THIS shape (``SPILL_PROMPT``; tests/test_prefix_roster_server_rules.py runs the rules): ``load`` TAKES the winning
# entry OUT of the cache, and the next prompt then overwrites it. After an unrelated spill (" ": <bos> + 1 token, f_keep 0.5) member B's
# warm finds A's entry better (~0.66-0.75) and destroys it, so no member entry survived a pass. The spill is therefore the 7 tokens every
# brain prompt opens with plus 1 that none has: f_keep 7/8 = 0.875 for any brain prompt. That beats another envelope's entry (<= ~0.81
# measured), so nothing is taken, and loses to a member's OWN entry (~0.99), so someone who speaks right after a spill still resumes.
# The same prompt is sent BEFORE the pass (``_shield``), or the first warm would take an entry while a helper's prompt is in the slot.
#
# Memory: an entry is ~49 MiB at ~4.6k tokens (4 global layers x 8,704 B/token in full + 20 SWA layers x 1,088 B/token for the
# last 512 positions only, q8_0 K/V); four members + guest ~245 MiB inside the existing --cache-ram 512 cap.
#
# Privacy: a roster warm renders a member's card into KV without a recent verified speaker (that is the point). It is replay-marked
# (its tool calls commit nothing), never reaches a guest's turn (a hit needs the member's exact bytes) and writes nothing.
# Children and guests are never in the roster (``manner_block.is_adult``).
#
# When: the brain restarted (llama-server's task ids went backwards or the slot never ran a task), an idle brain job ran (the 21:00
# composer, a night pass: ``brain_scheduler`` counts them), a member's envelope changed (card / manner / persona / register / now
# card: re-checked every ROSTER_CHECK_S), or a member's own conversation consumed their entry (llama-server moves a restored entry
# into the slot). Only inside this keeper's usual guards (nobody talking, no helper queued, the window lock held).

ROSTER_ENV = "ZOE_PREFIX_PREWARM_MEMBERS"
ROSTER_MAX = 4                 # adults warmed; ~49 MiB each
ROSTER_CHECK_S = 600.0         # how often the members' envelopes are re-derived to catch a card / block change
ROSTER_LIST_S = 600.0          # how long the enrolled-adult list is cached
ROSTER_JOB_GAP_S = 7200.0      # at most one "after an idle job" pass per two hours
ROSTER_JOB_SETTLE_S = 60.0     # ... and only once no idle job has reached the slot for this long
ROSTER_MEMBER_GAP_S = 600.0    # a member is re-warmed for a changed key / consumed entry at most this often
ROSTER_WARM_MAX_S = 20.0       # one roster warm: a cold 4.6k prefill (~7 s) + the card-confirm repeat
SPILL_TIMEOUT_S = 5.0
# <bos> <|turn> system \n You are Zoe | spill (real b13004 tokenizer, the brain's GGUF). Gemma's chat template opens every prompt that has a
# system message this way, and the sidecar refuses a persona that does not open "You are Zoe" (persona.ts PERSONA_ANCHOR).
SPILL_PROMPT = "<|turn>system\nYou are Zoe spill"


def _roster_fresh() -> dict:
    return {"members": [], "listed_at": None, "id_task": None, "due_all": "", "due": set(), "keys": {}, "sessions": {},
            "warmed_at": {}, "checked_at": None, "idle_runs": None, "idle_changed_at": None, "job_pass_at": None, "purge": False, "flush": False, "flush_at": 0.0, "flush_fails": 0, "gen": {}, "tomb": {}, "purge_seq": 0, "retry_at": 0.0, "marked": False,
            "pass_done": set()}


_roster: dict = _roster_fresh()


def roster_enabled() -> bool:
    return env_bool(ROSTER_ENV, default=False)


async def _eligible(uid: str) -> bool:
    """One member, checked NOW: a consented voice profile in the acting speaker model and ``manner_block.is_adult``. False on any failure."""
    try:
        import manner_block
        import persona_layer
        import speaker_models
        import user_filters

        u = (uid or "").strip()
        if not u or user_filters.is_unidentified(u):
            return False
        sql = ("SELECT 1 FROM speaker_profiles WHERE user_id = ? AND consent_at IS NOT NULL AND "
               + speaker_models.MODEL_SQL + " = ? LIMIT 1")
        async with persona_layer._db(None) as conn:
            row = await (await conn.execute(sql, (u, speaker_models.acting_model()))).fetchone()
        return bool(row) and await manner_block.is_adult(u, quiet=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("PREFIX_KEEPER eligibility check failed (non-fatal): %s", type(exc).__name__)
        return False


async def roster_members() -> "list[str]":
    """Enrolled ADULT members: a consented voice profile in the acting speaker model, and ``manner_block.is_adult`` (child roles,
    minor modes, guests and lookup failures say no). Sorted, at most ``ROSTER_MAX``. [] on any failure. The list is cached for
    ``ROSTER_LIST_S``; ``_roster_tick`` therefore re-checks each member with ``_eligible`` right before warming them."""
    try:
        import speaker_models
        import persona_layer

        sql = ("SELECT DISTINCT user_id FROM speaker_profiles WHERE consent_at IS NOT NULL AND "
               + speaker_models.MODEL_SQL + " = ?")
        async with persona_layer._db(None) as conn:
            rows = await (await conn.execute(sql, (speaker_models.acting_model(),))).fetchall()
        import manner_block
        import user_filters

        out = []
        for (uid,) in rows:
            u = str(uid or "").strip()
            if u and not user_filters.is_unidentified(u) and await manner_block.is_adult(u, quiet=True):
                out.append(u)
        return sorted(out)[:ROSTER_MAX]
    except Exception as exc:  # noqa: BLE001
        logger.warning("PREFIX_KEEPER roster lookup failed (non-fatal): %s", type(exc).__name__)
        return []


def tombs_ready() -> bool:
    """False until the saved tombstones have been read (or there is no file to read); ``warm_kv_prefix`` skips member warms until then."""
    return _tomb_path() is None or _tombs_loaded


def request_purge(uid: str, *, persist: bool = True, state_known: bool = False) -> None:
    """Called by every forget path and the member delete through ``forget_redact.persist_roster_forget`` (flag on only: with it off
    those callers make one flag read and nothing more), which passes ``state_known=True``. Without it this checks ``has_prefix_state``
    itself (one stat: only for callers that are not on the event loop).

    Drops the member from the roster at once (no further warm renders their card) and queues a slot erase for the keeper's next
    pass, then a flush of the whole host cache at the next idle moment (``_flush_cache``): llama-server (b13004) has no API to evict one
    entry of its ``--cache-ram`` cache, and without ``--slot-save-path`` it refuses the slot erase too. Until that flush has run the saved
    prefix is still in the brain's RAM: KV tensors, not text, and only a prompt that repeats the same bytes up to the forgotten text can
    restore it (the rebuilt card no longer does). Never raises."""
    try:
        if not state_known and not has_prefix_state():   # flag off AND the roster never warmed slot 0 since the last erase: identical to main
            return
        u = (uid or "").strip()
        r = _roster
        brain_slot_guard.note_forget()   # a generation already in flight will re-pend the erase when it ends
        r["members"] = [m for m in r["members"] if m != u]
        r["listed_at"] = None   # the list is re-read (and every member re-checked) on the next pass
        for k in ("keys", "sessions", "warmed_at"):
            r[k].pop(u, None)
        r["due"].discard(u)
        r["gen"][u] = r["gen"].get(u, 0) + 1   # a pass already running sees this change before it renders and after its warm returns
        # Tombstone: the roster reloads every consented adult, and a forget need not revoke the voice profile, so the member would be
        # listed and warmed again on the next read. They stay out until a real turn of theirs (a new session id) shows them active.
        # ``epoch``: the forget epoch just after THIS forget. Only a turn whose own START epoch is >= it (it began after the forget) lifts the tombstone.
        r["purge"] = True   # before the save: the writer records the owed flush with the tombstones
        r["tomb"][u] = {"session": None, "epoch": brain_slot_guard.forget_epoch()}
        if persist:
            _save_tombs()
        r["purge_seq"] += 1
        _schedule_erase()   # the slot is erased now, not at the next keeper poll that passes every idle check
    except Exception:  # noqa: BLE001
        pass


def _marker_path() -> "Optional[Path]":
    p = _tomb_path()
    return None if p is None else p.with_name("prefix-roster-warmed")


def has_prefix_state() -> bool:
    """True when a forget has prefix-cache work to do: the roster flag is on, or the roster warmed slot 0 since the last erase (a durable
    marker file, so a rollback that turned the flag off still erases). One stat; with neither, a forget is identical to main."""
    if roster_enabled():
        return True
    try:
        p = _marker_path()
        return p is not None and p.exists()
    except Exception:  # noqa: BLE001
        return False


_marker_checked = False   # start-up's ONE marker check has finished (set by it, or by an erase that removed the marker)


def roster_marked() -> "Optional[bool]":
    """The in-process state a flag-off forget reads: True = the roster warmed slot 0 (this process, or a previous one: see
    ``load_tombs_if_state``) and no erase has emptied it since; False = known to be clear; None = UNKNOWN (start-up's check has not
    finished, or it failed): the caller must fall back to ``marker_present`` off the loop."""
    if _roster["marked"]:
        return True
    return False if _marker_checked else None


def marker_present() -> bool:
    """One stat of the durable warmed-marker. Raises on an unreadable path: the caller treats that as 'check again / purge'. Off the loop."""
    p = _marker_path()
    return p is not None and p.exists()


def check_marker_once() -> bool:
    """The FIRST flag-off forget or member delete after boot (state unknown), on a worker thread: one marker stat, cached. Present = the
    in-process state becomes True and the forgotten-member tombstones are loaded here, so the purge that follows is complete; absent =
    known False (later forgets read only that). Raises on an unreadable marker: the caller purges anyway and the state stays unknown."""
    global _marker_checked
    present = marker_present()
    if present:
        _roster["marked"] = True
    _marker_checked = True
    if present:
        _ensure_tombs()
    return present


def load_tombs_if_state() -> None:
    """Start-up (on a worker thread, once, roster flag ON only; flag off schedules nothing): one marker stat. If the marker is there, set the in-process ``marked`` state;
    if it is there or the roster flag is on, load the forgotten-member tombstones. A failed check leaves the state UNKNOWN (a forget
    then checks for itself), never false."""
    global _marker_checked
    try:
        present = marker_present()
        if present:
            _roster["marked"] = True
        if present or roster_enabled():
            _ensure_tombs()
        _marker_checked = True
    except Exception:  # noqa: BLE001
        logger.warning("PREFIX_KEEPER start-up marker check failed; a forget will check the marker itself")


FLUSH_OWED = "forget"   # the marker file's text while a forget's cache flush is owed (no words, no ids); empty = the roster only warmed


def _load_owed_flush() -> None:
    """After a zoe-data restart: a flush the last process still owed is owed by this one. ``_tomb_io`` held, off the loop."""
    try:
        p = _marker_path()
        if p is not None and p.read_text() == FLUSH_OWED:
            _roster["flush"] = True
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 - unreadable: unknown, so flush
        _roster["flush"] = True


def _write_marker(text: str = "") -> bool:
    """Create the marker; ``text`` replaces what it says, '' leaves it as it is. False when it could not be written."""
    try:
        p = _marker_path()
        if p is not None:
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            p.touch(mode=0o600)
            if text:
                p.write_text(text)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("PREFIX_KEEPER warmed-marker not written")
        return False


def _mark_warmed() -> None:
    r = _roster
    if r["marked"]:
        return
    r["marked"] = _write_marker()


def _clear_marker() -> None:
    global _marker_checked
    with _tomb_io:
        if _roster["purge"] or _roster["flush"]:   # a newer forget landed: its writer records the owed flush under this lock
            return
        _roster["marked"] = False
        _marker_checked = True   # slot and host cache hold nothing the roster put there, and the marker is going: known clear
        try:
            p = _marker_path()
            if p is not None:
                p.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


def _on_forgotten_generation_end() -> None:
    """``brain_slot_guard`` hook: a generation that began before a forget has ended, and may have put the forgotten prompt in slot 0
    AFTER the erase. Pend the erase again."""
    # Runs on the loop when a turn ends: no stat here. The forget epoch only moves in ``request_purge`` once a forget found prefix state,
    # so an epoch change already means there is state (flag on, or the warmed-marker seen off the loop by the forget).
    r = _roster
    r["purge"] = True
    r["purge_seq"] += 1
    _schedule_erase()


if _on_forgotten_generation_end not in brain_slot_guard.FORGET_HOOKS:
    brain_slot_guard.FORGET_HOOKS.append(_on_forgotten_generation_end)


def _last_turns() -> dict:
    try:
        import zoe_flue_client

        return zoe_flue_client._LAST_TURN
    except Exception:  # noqa: BLE001
        return {}


def _tombstoned(uid: str) -> bool:
    """True while a forgotten member has not been active since: no real turn of theirs under a session id newer than the one they had
    at the forget. Clears the tombstone (re-admits them) once they have."""
    u = (uid or "").strip()
    if _tombs_failed:
        return True   # unreadable tombstone file: nobody is warmed (fail closed)
    t = _roster["tomb"].get(u)
    if t is None:
        return False
    started = (_last_turns().get(u) or {}).get("start_epoch")   # the START epoch of that member's latest turn (stored when the turn began)
    if started is not None and started >= t.get("epoch", 0):
        _roster["tomb"].pop(u, None)
        _save_tombs()
        return False
    return True


# The tombstones are durable (member id + the session id they had at the forget: no words), so a zoe-data restart, which reloads every
# still-consented voice profile, cannot bring a forgotten member back before a new real turn of theirs.
_tombs_loaded = False
_tombs_failed = False
_tomb_io = threading.Lock()


def _tomb_path() -> "Optional[Path]":
    override = env_str("ZOE_PREFIX_TOMBSTONE_STATE")
    if env_str("PYTEST_CURRENT_TEST"):   # a live-store guard: a test run never reads or writes the real tombstone file
        live = Path(os.path.abspath(Path.home() / ".zoe"))   # lexical (no filesystem call): this runs on the warm's event-loop path
        o = Path(os.path.abspath(override)) if override else None
        if o is None or o == live or live in o.parents:
            return None
    return Path(override) if override else Path.home() / ".zoe" / "prefix-tombstones.json"


def _load_tombs_locked(p: "Path") -> None:
    """Merge the saved tombstones into memory (never replacing one a forget already made). ``_tomb_io`` held."""
    global _tombs_loaded, _tombs_failed
    try:
        raw = json.loads(p.read_text())
        if not isinstance(raw, dict):
            raise ValueError("tombstone file is not an object")
        for u, sess in raw.items():
            _roster["tomb"].setdefault(str(u), {"session": None, "epoch": 0})   # saved by an earlier process: every turn of this one began after the forget
        if _tombs_failed:
            _roster["listed_at"] = None   # the roster was emptied while the file was unreadable: re-list at once
        _tombs_loaded, _tombs_failed = True, False
    except FileNotFoundError:
        _tombs_loaded, _tombs_failed = True, False
    except Exception as exc:  # noqa: BLE001
        # FAIL CLOSED: the file exists but cannot be read, so who is forgotten is unknown. Everyone counts as tombstoned (no member is warmed)
        # until a read succeeds; every poll retries.
        _tombs_loaded, _tombs_failed = False, True
        logger.error("PREFIX_KEEPER tombstone file UNREADABLE (%s): no member will be warmed until it reads cleanly", type(exc).__name__)


def _persist_tombs() -> None:
    """THE one writer: load the file first if nothing has (so a forget before the load cannot save a snapshot that lacks the saved
    ones), then snapshot and write under the same lock, so whichever writer runs last writes the latest state."""
    p = _tomb_path()
    if p is None:
        return
    try:
        with _tomb_io:
            if _roster["purge"] or _roster["flush"]:
                _write_marker(FLUSH_OWED)
            if not _tombs_loaded:
                _load_tombs_locked(p)
            if _tombs_failed:
                logger.error("PREFIX_KEEPER tombstones NOT saved: the existing file is unreadable and would be overwritten")
                return
            data = json.dumps({u: t["session"] for u, t in _roster["tomb"].items()})
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
            with os.fdopen(fd, "w") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(data)
            os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        logger.warning("PREFIX_KEEPER tombstones not saved")


def _save_tombs() -> None:
    """Persist the tombstones on a short daemon thread (never disk I/O on the loop or the turn path)."""
    try:
        if _tomb_path() is None:
            return
        threading.Thread(target=_persist_tombs, name="prefix-tomb-save", daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _ensure_tombs() -> None:
    """Merge the saved tombstones in, once per process (called off the loop: ``asyncio.to_thread``)."""
    p = _tomb_path()
    if p is None or _tombs_loaded:
        return
    with _tomb_io:
        if not _tombs_loaded:
            _load_owed_flush()
            _load_tombs_locked(p)


ERASE_RETRY_S = (0.0, 2.0, 5.0, 10.0)   # one purge's immediate erase: tries at these offsets, so it is done (or given up to the keeper) within ~17 s
_loop: "Optional[asyncio.AbstractEventLoop]" = None
_erase_tasks: set = set()


async def _erase_pending() -> bool:
    """Erase slot 0 for a pending forget, and owe the host-cache flush. Clears the flag only when no newer forget landed during the call.
    True = nothing pending. The warmed-marker stays until the flush is done."""
    r = _roster
    seq = r["purge_seq"]
    if not r["purge"]:
        return True
    if await _erase_slot():
        if r["purge_seq"] == seq:
            r["flush"], r["purge"], r["flush_at"] = True, False, 0.0
            r["due_all"] = r["due_all"] or "after_forget"
        return not r["purge"]
    return False


async def _erase_now() -> None:
    for delay in ERASE_RETRY_S:
        if delay:
            await asyncio.sleep(delay)
        if not _roster["purge"] or await _erase_pending():
            return
    logger.warning("PREFIX_KEEPER slot erase after a forget failed %d times; the keeper retries every poll", len(ERASE_RETRY_S))


def _schedule_erase() -> None:
    """Start the bounded erase on the running loop (or the keeper's loop when called from a thread). With no loop at all the flag stays
    set and the keeper's first poll erases before anything else."""
    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = _loop
            if loop is None or loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(_erase_now(), loop)
            return
        task = loop.create_task(_erase_now())
        _erase_tasks.add(task)
        task.add_done_callback(_erase_tasks.discard)
    except Exception:  # noqa: BLE001
        pass


async def _erase_slot() -> bool:
    """``POST /slots/0?action=erase``: the live slot drops whatever prompt it holds. Not a generation request.

    A server started without ``--slot-save-path`` (the brain's unit) answers 501 to EVERY slot action, always (server-context.cpp 5856-5861).
    Retrying that for ever stopped the keeper, so it counts as handled: the flush that follows pushes the slot's prompt out as well."""
    try:
        with _declare("brain_prefix_keeper._erase_slot"):
            r = await _brain_http("post", "/slots/0", SPILL_TIMEOUT_S, params={"action": "erase"})
        if r.status_code == 501:
            logger.info("PREFIX_KEEPER slot erase not supported by this server; the cache flush clears the slot instead")
            return True
        return r.status_code < 300
    except Exception:  # noqa: BLE001
        return False


async def _ask_brain(prompt: str) -> "Optional[int]":
    """One raw prompt, one token out: how many of its tokens llama-server reused (``timings.cache_n``). None on any failure, and when a
    household turn started meanwhile (the request is dropped at once; ``_person_waiting`` is then true)."""
    try:
        brain_slot_guard.turn_started(keeper=True)
        try:
            with _declare("brain_prefix_keeper._spill"):
                r = await brain_slot_guard.run_until_turn(lambda: _brain_http(
                    "post", "/completion", SPILL_TIMEOUT_S,
                    json={"prompt": prompt, "n_predict": 1, "temperature": 0.0, "cache_prompt": True}))
            return int(r.json()["timings"]["cache_n"]) if r.status_code < 300 else None
        finally:
            brain_slot_guard.turn_finished(keeper=True)
    except Exception:  # noqa: BLE001
        return None


async def _spill() -> bool:
    """``SPILL_PROMPT``, so llama-server saves the member warm it just ran into the host cache and the next warm takes nothing out of it."""
    return await _ask_brain(SPILL_PROMPT) is not None


async def _shield() -> bool:
    """The same prompt before a pass: whatever is in the slot (a helper's prompt, a conversation) must not let the first warm take an entry."""
    return await _spill()


# The flush: entries leave the host cache only oldest-first under the size cap, so new prompts push the old ones out. Marks go in first; once
# a mark is gone, everything older (the forgotten prompt included) is gone too, whatever the cap is. A filler of <= 512 tokens costs the most
# cache per prefilled token (30,464 B/token): ~18k tokens, ~27 s at the live 670 tok/s for --cache-ram 512. Small fillers (~256 tokens, ~0.4 s)
# because llama-server notices a dropped request only once a second: a turn that starts under one waits for the rest of it at most.
# BOUNDS: at most 236 requests and FLUSH_MAX_S seconds (+ one request) a try. Past either it is 'failed': never counted as done, still owed,
# tried again after 10 minutes, then 20, 40 ... up to ~5 h. A try a person stopped starts again at the next idle tick.
FLUSH_MARKS = 14
FLUSH_STEP = 16           # fillers between two looks: 13 looks x 16 fillers = ~1.5 GiB, above any --cache-ram this box can afford
FLUSH_FILLER_WORDS = 240
FLUSH_MAX_S = 90.0
MARK_BYTES = 24           # random, as hex: ~40 tokens. A prompt that shares 25% of a mark by chance takes it out of the cache, and a mark lost
                          # that way would read as proof: with 8 bytes the model showed a false "done" in 8% of flushes
MARK_HIT_TOKENS = 12      # a mark that is gone reuses <bos> and at most a few chance tokens
_FILLER = "stone river lamp green window paper cloud train apple bridge salt garden".split()


async def _flush_cache() -> str:
    """Push every prompt now in the slot or the host cache out of llama-server. ``done`` only when PROVEN (a mark younger than all of them is
    gone, after a first mark was seen to be found again); ``yield`` when a person or helper needs the brain; ``failed`` otherwise."""
    marks = [os.urandom(MARK_BYTES).hex() + " mark" for _ in range(FLUSH_MARKS)]

    def prompts():
        for m in marks:
            yield m, ""
        yield marks[0] + " seen", "control"
        for m in marks[1:]:
            for _ in range(FLUSH_STEP):
                yield os.urandom(8).hex() + " " + " ".join(random.choices(_FILLER, k=FLUSH_FILLER_WORDS)), ""
            yield m + " seen", "look"

    started = _clock()
    for prompt, kind in prompts():
        if _person_waiting():
            return "yield"
        if _clock() - started >= FLUSH_MAX_S:
            return "failed"
        reused = await _ask_brain(prompt)
        if reused is None and _person_waiting():
            return "yield"   # dropped for a turn that began under it
        if reused is None or (kind == "control" and reused < MARK_HIT_TOKENS):
            return "failed"
        if kind == "look" and reused < MARK_HIT_TOKENS:
            return "done"
    return "failed"


async def _flush_tick() -> str:
    """Run the owed flush when the brain is idle. '' = done, or not now (the keeper goes on; it is never stopped by an owed flush)."""
    r = _roster
    if _clock() < r["flush_at"] or _person_waiting():
        return ""
    fd = await asyncio.to_thread(take_window_lock)
    if fd is None:
        return ""
    try:
        slot = await read_slot()
        if slot is None or slot["processing"]:
            return ""
        seq = r["purge_seq"]
        outcome = await _flush_cache()
    finally:
        os.close(fd)
    r["due_all"] = r["due_all"] or "after_forget"   # even a part flush evicted members' entries: everyone is owed again
    r["pass_done"].clear()
    if outcome == "done" and r["purge_seq"] == seq:
        r["flush"], r["flush_fails"] = False, 0
        await asyncio.to_thread(_clear_marker)
        logger.info("PREFIX_KEEPER host cache flushed after a forget")
        return ""
    if outcome == "failed":
        wait_s = ROSTER_MEMBER_GAP_S * 2 ** min(r["flush_fails"], 5)
        r["flush_fails"] += 1
        r["flush_at"] = _clock() + wait_s
        logger.warning("PREFIX_KEEPER host cache flush after a forget FAILED; still owed, retried in %d s", int(wait_s))
    return f"flush:{outcome}"


def _declare(label: str):
    import contextlib

    try:
        import brain_scheduler

        return brain_scheduler.declare(label)
    except Exception:  # noqa: BLE001
        return contextlib.nullcontext()


def _idle_runs() -> int:
    try:
        import brain_scheduler

        return int(brain_scheduler.STATS.get("idle_runs") or 0)
    except Exception:  # noqa: BLE001
        return 0


async def _roster_due(slot: dict, zoe_flue_client) -> "tuple[str, list[str]]":
    """(reason, members to warm) - ('', []) when nothing is due. Updates the bookkeeping that decides it."""
    r = _roster
    now = _clock()
    if r["listed_at"] is None or now - r["listed_at"] >= ROSTER_LIST_S:
        r["members"] = [m for m in await roster_members() if not _tombstoned(m)]
        r["listed_at"] = now
    members = [m for m in r["members"] if not _tombstoned(m)]
    # 1. brain restart: task ids went backwards, or the slot never ran a task (an empty host cache either way).
    #    KNOWN LIMIT: a restart whose new process runs past the last id seen before the next poll is missed (the id did not go
    #    backwards). b13004's ``/slots`` (server-context.cpp ``to_json`` ~842: id, n_ctx, speculative, is_processing, id_task, prompt
    #    counts, params, next_token) carries no start time or build value, and this keeper calls no other endpoint. Such a restart is
    #    then caught by the next idle job, a changed envelope or a consumed entry instead.
    tid = slot.get("id_task")
    if tid is None or (r["id_task"] is not None and tid < r["id_task"]):
        r["due_all"] = r["due_all"] or "brain_restart"
        r["pass_done"].clear()   # a restart emptied the host cache: members warmed earlier in an interrupted pass are owed again
    r["id_task"] = tid
    # 2. an idle brain job (the 21:00 composer, a night pass) reached the slot
    runs = _idle_runs()
    if r["idle_runs"] is None:
        r["idle_runs"] = runs
    elif runs != r["idle_runs"]:
        r["idle_runs"], r["idle_changed_at"] = runs, now
    if (r["idle_changed_at"] is not None and now - r["idle_changed_at"] >= ROSTER_JOB_SETTLE_S
            and (r["job_pass_at"] is None or now - r["job_pass_at"] >= ROSTER_JOB_GAP_S)):
        r["due_all"] = r["due_all"] or "after_job"
        r["idle_changed_at"] = None
    if r["due_all"]:   # an interrupted pass resumes with the members it has not warmed yet (the final occupant still follows)
        return r["due_all"], [m for m in members if m not in r["pass_done"]]
    # 3. a member's own conversation took their entry into the slot (their last real turn's session moved on)
    for m in members:
        sess = (zoe_flue_client._LAST_TURN.get(m) or {}).get("session", "")
        prev = r["sessions"].get(m)   # None = never observed; "" = observed with no turn yet (a first turn then moves it on)
        if sess and prev is not None and sess != prev:
            r["due"].add(m)
        r["sessions"][m] = sess
    # 4. a member's envelope changed (card / manner / persona / register / now card), every ROSTER_CHECK_S
    if r["checked_at"] is None or now - r["checked_at"] >= ROSTER_CHECK_S:
        r["checked_at"] = now
        for m in members:
            try:
                _msg, key = await zoe_flue_client._kv_warm_outbound(m)
            except Exception:  # noqa: BLE001
                continue
            if r["keys"].get(m) != key:
                r["due"].add(m)
    due = [m for m in members if m in r["due"]
           and (r["warmed_at"].get(m) is None or now - r["warmed_at"][m] >= ROSTER_MEMBER_GAP_S or m not in r["keys"])]
    return ("member_changed" if due else ""), due


def _person_waiting() -> bool:
    return (brain_slot_guard.is_hot() or brain_slot_guard.waiters() > 0 or brain_slot_guard.active_turns() > 0
            or brain_gate.must_wait())


async def _roster_tick(slot: dict, likely: str, zoe_flue_client) -> str:
    """Run one roster pass when one is due. '' = nothing due (the caller goes on with the single-speaker keeper)."""
    r = _roster
    if r["purge"] and not await _erase_pending():   # normally done already by tick() / the immediate erase; a failure is retried next poll
        logger.warning("PREFIX_KEEPER slot erase after a forget failed; retried next poll")
        return ""
    if _clock() < r["retry_at"]:   # a final warm failed: the owed pass waits, not one 4.6k prefill per poll
        return ""
    reason, todo = await _roster_due(slot, zoe_flue_client)
    if not reason:
        return ""
    await asyncio.to_thread(_mark_warmed)   # durable: from here slot 0 may hold a roster member's prompt (a forget with the flag off still erases)
    warmed, outcomes = 0, []
    todo = list(todo)
    gen0 = dict(r["gen"])   # purge generations when this pass began: any change for a member means a forget landed during the pass

    def purged(u: str) -> bool:
        return r["gen"].get(u, 0) != gen0.get(u, 0)

    if not _person_waiting() and not await _shield():   # unshielded, the first warm could take another member's entry: wait instead
        if not _person_waiting():   # dropped for a person who just spoke: no backoff
            r["retry_at"] = _clock() + ROSTER_MEMBER_GAP_S
        return ""
    for m in list(todo):
        if _person_waiting():
            break
        if purged(m) or _tombstoned(m) or not await _eligible(m) or purged(m):   # consent / adult status re-read at the point of use, and a forget re-checked after it
            todo.remove(m)
            r["members"] = [x for x in r["members"] if x != m]
            r["due"].discard(m)
            continue
        try:   # the key the warm is about to submit, read BEFORE it: an envelope that changes during the warm then reads as changed (due again)
            key0 = (await zoe_flue_client._kv_warm_outbound(m))[1]
        except Exception:  # noqa: BLE001
            key0 = None
        outcome = await zoe_flue_client.warm_kv_prefix(m, yield_to_helpers=True, max_s=ROSTER_WARM_MAX_S)
        if purged(m):   # forgotten while the warm ran: the slot holds their prompt. Erase it, record nothing, warm no one else this pass.
            r["purge"] = True   # the immediate erase may have cleared the flag BEFORE the warm ended: it is pending again until an erase that
            await _erase_pending()   # starts AFTER the warm succeeds (a failure stays pending; tick() retries it ahead of everything)
            todo.remove(m)
            outcomes.append("purged")
            break
        outcomes.append(outcome)
        if outcome.startswith("skipped:"):
            break
        if _person_waiting():   # a person began while the warm ran: no unrelated prompt into the slot behind them; the member stays pending
            outcomes[-1] = "spill_skipped"
            break
        spilled = await _spill()   # even after a failed warm: the slot must not keep a half state another member's warm overwrites
        if outcome == "warmed":
            if not spilled:   # never saved to the host cache: the member stays pending, and no other warm overwrites the slot meanwhile
                outcomes[-1] = "spill_skipped" if _person_waiting() else "spill_failed"
                break
            if key0 is not None:
                r["keys"][m] = key0
            r["warmed_at"][m] = _clock()
            r["sessions"][m] = (zoe_flue_client._LAST_TURN.get(m) or {}).get("session", "")   # their entry is in the host cache as of now
            r["due"].discard(m)
            if r["due_all"]:
                r["pass_done"].add(m)
            warmed += 1
    complete = len(outcomes) == len(todo) and all(o == "warmed" for o in outcomes)
    if any(o.startswith("failed") or o == "spill_failed" for o in outcomes):
        # a member warm or its spill FAILED: the owed members wait, as after a failed final warm, not one 4.6k prefill per poll
        r["retry_at"] = _clock() + ROSTER_MEMBER_GAP_S
    if complete and not _person_waiting():
        # the final occupant stays in the slot without a spill: the likely speaker if one is known, else the guest.
        # The likely speaker is re-checked like any member: a revoked consent or a forget since the guess means the guest is warmed.
        who = likely or ""
        if who and (purged(who) or _tombstoned(who) or not await _eligible(who) or purged(who)):
            who = ""
        final = await zoe_flue_client.warm_kv_prefix(who, yield_to_helpers=True, max_s=ROSTER_WARM_MAX_S)
        if who and purged(who):
            r["purge"] = True
            await _erase_pending()
            final = "purged"
        outcomes.append("final:" + final)
        if final == "warmed":   # a failed or skipped final warm leaves the pass owed
            if r["due_all"] == "after_job":
                r["job_pass_at"] = _clock()
            r["due_all"] = ""
            r["pass_done"].clear()
        else:
            if not final.startswith("skipped:"):   # a skip (a person or helper arrived) owes the warm again but takes no failure backoff
                r["retry_at"] = _clock() + ROSTER_MEMBER_GAP_S
            if not r["due_all"]:   # a member-only pass: keep the final occupant owed (members done), or nothing retries it after retry_at
                r["due_all"] = "final_retry"
                r["pass_done"].update(r["members"])
    elif complete and not r["due_all"]:   # a person arrived during the last spill: the final warm was never tried, so it stays owed (no backoff)
        r["due_all"] = "final_retry"
        r["pass_done"].update(r["members"])
    logger.info("PREFIX_KEEPER roster reason=%s members=%d warmed=%d complete=%d outcomes=%s",
                reason, len(todo), warmed, int(complete), ",".join(o.replace(" ", "_") for o in outcomes) or "-")
    return f"roster:{reason}"


async def run_loop() -> None:
    """Started once by ``main`` (lifespan). One poll every ``POLL_S``; each tick is cheap unless it warms."""
    global _loop
    _loop = asyncio.get_running_loop()
    await asyncio.sleep(30.0)   # let the brain, the sidecar and the startup warm settle first
    while True:
        label = await tick()
        STATS[label.split(":")[0]] += 1
        await asyncio.sleep(POLL_S)
