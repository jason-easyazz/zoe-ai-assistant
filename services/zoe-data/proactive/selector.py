"""Proactivity selector — flag-dark (``ZOE_PROACTIVE_SELECTOR``, default OFF, read per call).

Precompute, don't improvise (research gap #5, docs/research/samantha-context-engineering-
2026-09-29.md §4.5). Nightly, inside the dreaming cycle, each real member gets at most
``CAP`` ranked "things worth raising" in ``proactive_candidates``. At runtime a brain
turn may carry ONE of them as a ``[RAISE …]`` block — on an open/greeting turn, or when
a candidate's cue word is in the user's words — at most once per conversation, and
per member at most ``ZOE_PROACTIVE_RAISE_PER_DAY`` a local day, ``ZOE_PROACTIVE_RAISE_GAP_S``
apart. The model only phrases; ranking, triggers, spacing and cooldown are decided here.

Salience = importance × recency × relevance (Generative Agents' three factors, as a
product so a zero in any one — stale, trivial, not due — sinks the item):
  importance  open loop: emotional_weight / 5 (1–5 → 0.2–1.0) · emotional moment:
              ``candidate_intensity`` clamped to [0.3, 1], default 0.6 · event: 0.6
  recency     0.5 ** (age_h / 72) — half-life 72 h, the continuity window
              (routers.memories._CONTINUITY_RECENT_WINDOW_S) · events: 1.0
  relevance   open loop: follow-up due within 24 h (or overdue) 1.0, within 48 h 0.6,
              no date 0.7, later → not a candidate (``ZOE_LOOP_LIFECYCLE``: within 7 d
              0.4, later 0.25 — the extractor dates loops 3–14 d out, so nights 1–2
              kept nothing) · moment: 0.8 · event: starts within 24 h 1.0, within 48 h 0.7
Items below ``MIN_SALIENCE`` are dropped. Full contract:
docs/knowledge/synthetic-users-and-proactive-recipients.md ("Proactivity selector").
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# Shared with the day brief: naive DB timestamps are UTC; stored text is flattened,
# bracket-free (cannot forge a delimiter) and capped.
import restraint
from brief_first_turn import _as_utc, _clean, trigger_key
from proactive import lines  # delivery-ledger lines (BH2): raised / withheld, with the reason

logger = logging.getLogger(__name__)

CAP = 5
MIN_SALIENCE = 0.1
HALF_LIFE_H = 72.0
COOLDOWN = timedelta(days=3)
MAX_SURFACED = 2          # raised twice without resolution → never again (no nagging)
EXPIRES = timedelta(hours=36)  # one missed nightly run must not strand stale rows
EVENT_HORIZON = timedelta(hours=48)
LOOP_WEEK = timedelta(days=7)
_PREPARE_TIMEOUT_S = 2.0
_TRUTHY = {"1", "true", "yes", "on"}

RAISE_OPEN = "[RAISE — once, naturally, only if it fits; otherwise ignore]"
# A greeting raise is the one thing chosen for this conversation's first open turn: the
# header must not hand the brain an "ignore" exit (the sidecar strips by the "[RAISE"
# prefix, context-blocks.ts, so the header text after it is free).
RAISE_OPEN_GREETING = "[RAISE — do this]"
RAISE_CLOSE = "[END RAISE]"
_ASK = {
    "open_loop": "briefly and warmly ask how that is going",
    "emotional": "briefly and warmly ask how that is going now",
    "event": "mention it only if it is useful for their day",
}


def selector_enabled() -> bool:
    return (os.environ.get("ZOE_PROACTIVE_SELECTOR", "") or "").strip().lower() in _TRUTHY


def raise_gap_s() -> int:
    """Minimum seconds between two raises to one member, across conversations
    (``ZOE_PROACTIVE_RAISE_GAP_S``, default 7200, read per call; 0 = no gap; negative →
    default). Capped at ``COOLDOWN``: the evidence is the candidates' ``last_surfaced_at``,
    and a raised row is kept at least that long (the nightly delete waits out cooldown)."""
    from typed_env import env_int

    gap = env_int("ZOE_PROACTIVE_RAISE_GAP_S", 7200)
    return min(gap if gap >= 0 else 7200, int(COOLDOWN.total_seconds()))


def raise_per_day() -> int:
    """Raises per member per local day (``ZOE_PROACTIVE_RAISE_PER_DAY``, default 2, read
    per call; 0 = no cap; negative → default)."""
    from typed_env import env_int

    cap = env_int("ZOE_PROACTIVE_RAISE_PER_DAY", 2)
    return cap if cap >= 0 else 2


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Candidate:
    kind: str           # open_loop | emotional | event
    source_ref: str
    text: str
    hint: str
    salience: float
    cues: str           # space-separated anchor words
    expires_at: datetime


def salience(importance: float, age_h: float | None, relevance: float) -> float:
    recency = 1.0 if age_h is None else 0.5 ** (max(0.0, age_h) / HALF_LIFE_H)
    return round(max(0.0, min(1.0, importance)) * recency * relevance, 4)


def loop_relevance(due: datetime | None, now: datetime, *, decay: bool = False) -> float | None:
    """``decay`` (``ZOE_LOOP_LIFECYCLE``): a later-due loop ranks lower instead of
    being excluded — still salience-ranked and capped, so a due item wins."""
    if due is None:
        return 0.7
    if due <= now + timedelta(hours=24):
        return 1.0
    if due <= now + EVENT_HORIZON:
        return 0.6
    if not decay:
        return None
    return 0.4 if due <= now + LOOP_WEEK else 0.25


def score_all(loops: list[dict], moments: list[dict], events: list[dict],
              now: datetime) -> list[Candidate]:
    """Pure: every eligible item from the three sources, scored.

    loops: {id, text, hint, weight, created, due} · moments: {id, text, intensity,
    added} · events: {id, title, start (aware), tz}. Loops and moments must name
    something (open_loop_quality.loop_is_concrete), so junk rows never surface."""
    from memory_digest import _content_tokens
    from open_loop_lifecycle import lifecycle_enabled
    from open_loop_quality import loop_anchors, loop_is_concrete

    out: list[Candidate] = []
    decay = lifecycle_enabled()
    for lp in loops:
        text = _clean(lp.get("text"))
        rel = loop_relevance(_as_utc(lp.get("due")), now, decay=decay)
        if rel is None or not text or not loop_is_concrete(text):
            continue
        created = _as_utc(lp.get("created")) or now
        weight = max(1, min(5, int(lp.get("weight") or 1)))
        out.append(Candidate("open_loop", f"open_loops:{lp['id']}", text,
                             _clean(lp.get("hint")) or _ASK["open_loop"],
                             salience(weight / 5, (now - created).total_seconds() / 3600, rel),
                             " ".join(sorted(loop_anchors(text))), now + EXPIRES))
    for mo in moments:
        text = _clean(mo.get("text"))
        if not text or not loop_is_concrete(text):
            continue
        try:
            intensity = max(0.3, min(1.0, float(mo.get("intensity"))))
        except (TypeError, ValueError):
            intensity = 0.6
        added = _as_utc(mo.get("added")) or now
        out.append(Candidate("emotional", f"memory:{mo['id']}", text, _ASK["emotional"],
                             salience(intensity, (now - added).total_seconds() / 3600, 0.8),
                             " ".join(sorted(loop_anchors(text))), now + EXPIRES))
    for ev in events:
        start, title = ev.get("start"), _clean(ev.get("title"))
        if not title or start is None or not now < start <= now + EVENT_HORIZON:
            continue
        when = start.astimezone(ev.get("tz") or timezone.utc).strftime("%a %H:%M")
        out.append(Candidate("event", f"events:{ev['id']}", f"{title} ({when})", _ASK["event"],
                             salience(0.6, None, 1.0 if start <= now + timedelta(hours=24) else 0.7),
                             " ".join(sorted(_content_tokens(title))), start))
    return out


def rank(scored: list[Candidate]) -> list[Candidate]:
    """At most CAP candidates, highest salience first, one per topic."""
    from memory_digest import _content_tokens, _loop_is_dup

    kept: list[Candidate] = []
    seen: list[set[str]] = []
    for c in sorted(scored, key=lambda c: c.salience, reverse=True):
        tokens = _content_tokens(c.text)
        if c.salience < MIN_SALIENCE or _loop_is_dup(tokens, seen):
            continue
        kept.append(c)
        seen.append(tokens)
        if len(kept) >= CAP:
            break
    return kept


# ── Nightly precompute ───────────────────────────────────────────────────────
async def _gather(db, user_id: str, now: datetime) -> tuple[list, list, list]:
    """The three sources: unresolved open loops, the continuity recency read's
    emotional rows (72 h, the S4 source) minus moments the emotional_followup push
    already spoke, and the member's own events in the next 48 h."""
    from memory_digest import fact_has_topic
    from memory_service import get_memory_service, is_emotional_memory

    async with db.execute(
        "SELECT id, loop_text, follow_up_hint, emotional_weight, created_at, follow_up_after "
        # a pendant follow-up (owner decision D5) is an open loop with no alarm: never raised (omi_review_apply.QUIET_LOOP_PREFIX)
        "FROM open_loops WHERE user_id = ? AND resolved IS NOT TRUE AND COALESCE(context, '') NOT LIKE 'pendant:%'", (user_id,),
    ) as cur:
        loops = [{"id": r[0], "text": r[1], "hint": r[2], "weight": r[3], "created": r[4],
                  "due": r[5]} for r in await cur.fetchall()]
    moments = []
    for ref in await get_memory_service().load_recent_for_prompt(
            user_id, window_s=HALF_LIFE_H * 3600, limit=50, emotional_first=True):
        if not (is_emotional_memory(ref) and fact_has_topic(ref.text or "")):
            continue
        async with db.execute(
            "SELECT 1 FROM proactive_pending WHERE trigger_type = 'emotional_followup' "
            "AND item_id = ? LIMIT 1", (ref.id,),
        ) as cur:
            if await cur.fetchone():
                continue
        meta = ref.metadata or {}
        moments.append({"id": ref.id, "text": ref.text, "added": meta.get("added_at"),
                        "intensity": meta.get("candidate_intensity")})
    return loops, moments, await _events_ahead(db, user_id, now)


async def _events_ahead(db, user_id: str, now: datetime) -> list[dict]:
    """The member's OWN events starting in the next three household days, via the shared read path (a repeat's occurrence
    counts, cancelled / EXDATE do not, a zoned event is at its household time); one per event, its next one not yet begun."""
    import calendar_read
    from time_utils import zoe_timezone

    tz = zoe_timezone()
    local = now.astimezone(tz)
    days = [(local + timedelta(days=i)).date().isoformat() for i in range(3)]
    events, seen = [], set()
    for o in await calendar_read.events_in_window(db, user_id, days[0], days[-1], own_only=True):
        m = re.match(r"^\s*(\d{1,2}):(\d{2})", str(o["start_time"] or ""))
        try:
            day = datetime.fromisoformat(o["date"]).replace(tzinfo=tz)
        except ValueError:
            continue
        start = day.replace(hour=int(m.group(1)), minute=int(m.group(2))) if m and int(m.group(1)) < 24 else day
        if o["date"] not in days or o["event_id"] in seen or (o["is_recurring"] and start <= now):
            continue
        seen.add(o["event_id"])
        events.append({"id": o["event_id"], "title": o["title"], "start": start, "tz": tz})
    return events


async def _people_names(db, user_id: str) -> list[str]:
    """The member's contacts' names (see ``restraint.people_names``)."""
    return await restraint.people_names(db, user_id)


async def select_for_user(user_id: str, *, now: datetime | None = None) -> dict | None:
    """Rank and persist one member's candidates. None when the flag is off (no
    I/O). Surfaced state (cooldown, count, session) survives the upsert; rows no
    longer selected are expired, and deleted once out of cooldown."""
    if not selector_enabled():
        return None
    from db_compat import get_compat_db

    now = now or datetime.now(timezone.utc)
    stamp = _iso(now)
    async with get_compat_db() as db:
        scored = score_all(*await _gather(db, user_id, now), now)
        kept = rank(scored)
        import erase_watermark

        async def write() -> list:    # CREATED keys only: an existing candidate is UPDATEd (never re-created), and never undone
            if restraint.mode() != "off":
                # The thread classes are decided here, in code, and stored (invalidate, never delete).
                await restraint.store_thread_classes(
                    db, user_id, [(c.source_ref, c.text, c.kind) for c in kept], await _people_names(db, user_id), now)
            async with db.execute("SELECT kind, source_ref FROM proactive_candidates WHERE user_id = ?", (user_id,)) as cur:
                there = {(str(r[0]), str(r[1])) for r in await cur.fetchall()}
            created = []
            for c in kept:
                if (c.kind, c.source_ref) in there:
                    await db.execute(
                        "UPDATE proactive_candidates SET text = ?, hint = ?, salience = ?, on_open = 1, cue_words = ?, expires_at = ?, "
                        "updated_at = ? WHERE user_id = ? AND kind = ? AND source_ref = ?",
                        (c.text, c.hint, c.salience, c.cues, _iso(c.expires_at), stamp, user_id, c.kind, c.source_ref))
                    continue
                created.append((c.kind, c.source_ref))
                await db.execute(
                    """INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, hint,
                           salience, on_open, cue_words, expires_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (user_id, kind, source_ref) DO UPDATE SET text = excluded.text,
                           hint = excluded.hint, salience = excluded.salience, on_open = excluded.on_open,
                           cue_words = excluded.cue_words, expires_at = excluded.expires_at,
                           updated_at = excluded.updated_at""",
                    (uuid.uuid4().hex, user_id, c.kind, c.source_ref, c.text, c.hint, c.salience,
                     1, c.cues, _iso(c.expires_at), stamp, stamp),
                )
            return created

        async def undo(keys: list) -> None:          # exactly the candidates just CREATED, nothing that existed before
            for kind, ref in keys:
                await db.execute("DELETE FROM proactive_candidates WHERE user_id = ? AND kind = ? AND source_ref = ?", (user_id, kind, ref))
            await db.commit()
        # a night pass that ranked rows read before the member's erase: checked right before and right after the upserts
        if await erase_watermark.guarded_write(user_id, "proactive_selector", write, undo) is None:
            return {"user_id": user_id, "status": "erased_since_cycle"}
        await db.execute(
            # a 'commitment' candidate (commitments.py) is not the nightly pass's to expire: it lives until its own expiry
            "UPDATE proactive_candidates SET expires_at = ? WHERE user_id = ? AND updated_at < ? "
            "AND expires_at > ? AND kind <> 'commitment'", (stamp, user_id, stamp, stamp),
        )
        await db.execute(
            "DELETE FROM proactive_candidates WHERE user_id = ? AND expires_at <= ? "
            "AND (cooldown_until IS NULL OR cooldown_until <= ?)", (user_id, stamp, stamp),
        )
    logger.info("PROACTIVE_SELECT user=%s candidates=%d kept=%d", user_id, len(scored), len(kept))
    return {"kept": len(kept), "kinds": [c.kind for c in kept]}


# ── Runtime raise (both brain lanes: prepare before the turn, settle in its finally) ──
# ("s", session) / ("u", user) -> (token, t): injected, not yet settled. The user hold
# spaces two conversations whose turns overlap (the DB record lands only at settle).
_holds: dict[tuple[str, str], tuple[str, float]] = {}
_HOLD_S = 120.0  # brief_first_turn._BRIEFING_HOLD_S: a lost settle cannot hold forever
_raised_sessions: set[str] = set()  # settled with text (backstop for a failed DB write)
_raise_marks: set[str] = set()     # users whose turn deferred a contact offer for a raise
_settling: set = set()
_LEAD = {"event": "On their calendar"}


@dataclass
class Raise:
    user_id: str
    session_id: str
    candidate_id: str
    kind: str
    shape: str      # greeting | cue
    text: str
    hint: str
    token: str
    lifecycle: bool = False  # ZOE_LOOP_LIFECYCLE at prepare: the question phrasing
    trigger: str = ""        # ``trigger_key`` of the utterance this raise rode in on

    @property
    def body(self) -> str:
        lead = _LEAD.get(self.kind, "Earlier they told you")
        if self.kind != "event" and self.lifecycle:
            return f"{lead}: {self.text}. {ask_phrasing(self.hint, shape=self.shape)}"
        return (f"{lead}: {self.text}. If it fits, {self.hint} — once, in your own words, "
                "never quoting them and never as a list or a reminder.")

    @property
    def block(self) -> str:
        """The Flue seam's block, appended after the user's words."""
        head = RAISE_OPEN_GREETING if (self.shape == "greeting" and self.lifecycle) else RAISE_OPEN
        return f"{head}\n{self.content}\n{RAISE_CLOSE}"

    @property
    def content(self) -> str:
        """The raise text BOTH brain lanes inject (Flue wraps it in ``block``; the core lane in ``[RAISE]``): the body plus the
        clock / no-invented-when rule, so neither lane gets the undated fact bare."""
        return f"{self.body}{self._when_rule()}"

    def _when_rule(self) -> str:
        """A loop or moment has no stored mention time, so the brain is told the real clock and
        forbidden from inventing when they said it ("this morning" for something said yesterday)."""
        if self.kind == "event":
            return ""
        try:
            from time_utils import clock_stamp

            now = clock_stamp()
        except Exception:  # noqa: BLE001 - a clock line is optional; the raise is not
            return ""
        if not now:
            return ""
        return (f"\nIt is now {now}. You are not told when they said it: never say when "
                '("this morning", "yesterday", "earlier"); just ask.')


def ask_phrasing(hint: str, *, shape: str = "cue") -> str:
    """How a loop or moment is raised (``ZOE_LOOP_LIFECYCLE``). The block rides in the
    USER message, so a bare hint ("How did the dentist go?") read as the user asking
    and drew "I don't have any information about how your dentist appointment went"
    (day sim, 2026-10-03). Say who asks, and forbid the disclaimer.

    ``shape``: a **greeting** raise is the one thing the selector chose for the first open
    turn of a conversation — the brain should bring it up (the day sim's confirmation run
    on 2026-10-04 injected + settled the dentist and the reply never voiced it under the
    "if it fits … leave it out" wording). A **cue** raise rides a turn about something
    else, so "if it fits" stays its escape hatch."""
    hint = (hint or "").replace('"', "").strip()
    example = f' — for example: "{hint}"' if hint.endswith("?") else (f" ({hint})" if hint else "")
    tail = ("You are asking THEM how it is for them; you do not need to know the answer, "
            "so never say you have no information about it. One sentence, never quoting "
            "them, never as a list or a reminder.")
    if shape == "greeting":
        # Measured live 2026-10-04 (5 samples each, temperature 0.5, the dentist loop on
        # "Hi Zoe, how are things?"): "Bring this up … do raise it" voiced 0/5, the block
        # placed before the user's words 0/5, the cue wording 0/5; "Your reply MUST open
        # with one short, warm question …" voiced 5/5. A 4B model follows a required
        # opening, not an invitation.
        # "answer what they said", not "their greeting": turn_shape() also classes agenda
        # asks ("what's on today?") as greeting turns (Codex, #1821).
        return ("Your reply MUST open with ONE short, gentle question asking them about it, in "
                f"your own words{example}, then answer what they said. {tail} The only "
                "exception: they have just brought up something heavier themselves.")
    return (f"If it fits this conversation, ask them about it with ONE short, gentle question "
            f"in your own words{example}. {tail} If it does not fit, leave it out.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _eligible(uid: str) -> bool:
    """Real members. The one synthetic exception is a harness-minted id
    (``demo_<tag>_<hex>``, user_filters.synthetic_forget_refusal): it can only
    hold candidates through the internal Samantha-bar hook, never the nightly pass."""
    from user_filters import is_synthetic_user, synthetic_forget_refusal

    return not is_synthetic_user(uid) or synthetic_forget_refusal(uid) is None


def _is_command(message: str) -> bool:
    """A deterministic intent hit is a command (or ack/meta): never a raise turn."""
    try:
        from intent_router import detect_intent

        return detect_intent(message, log_miss=False) is not None
    except Exception:  # noqa: BLE001 — unknown shape: fail closed, no raise
        return True


def _words(message: str) -> set[str]:
    low = (message or "").lower()
    toks = set(re.findall(r"[a-z0-9:'-]+", low)) | set(re.findall(r"[a-z0-9]+", low))
    return toks | {t.rstrip("s") for t in toks}


def _held(key: tuple[str, str]) -> bool:
    hold = _holds.get(key)
    if hold and time.monotonic() - hold[1] >= _HOLD_S:
        _holds.pop(key, None)
        hold = None
    return hold is not None


def _spacing(rows: list[tuple], now: datetime) -> str:
    """Why a member's raise must wait ("gap" | "daily_cap"), or "". Durable: the
    evidence is each candidate's ``last_surfaced_at`` (set at settle), so it survives a
    restart. A candidate is raised at most once per ``COOLDOWN`` (> 1 day), so one
    stamp per row counts every raise of the local day."""
    stamps = sorted(str(r[11]) for r in rows if r[11])
    if not stamps:
        return ""
    gap = raise_gap_s()
    if gap and stamps[-1] > _iso(now - timedelta(seconds=gap)):
        return "gap"
    cap = raise_per_day()
    if cap:
        from time_utils import zoe_timezone

        midnight = now.astimezone(zoe_timezone()).replace(hour=0, minute=0, second=0, microsecond=0)
        # Distinct stamps = deliveries: a day brief marks everything it mentioned with
        # ONE stamp (mark_brief_surfaced), and that is one proactive mention, not three.
        if len({s for s in stamps if s >= _iso(midnight)}) >= cap:
            return "daily_cap"
    return ""


async def _load(user_id: str) -> list[tuple]:
    from db_compat import get_compat_db

    async with get_compat_db() as db:
        async with db.execute(
            "SELECT id, kind, text, hint, salience, on_open, cue_words, expires_at, "
            "cooldown_until, surfaced_count, last_surfaced_session, last_surfaced_at, source_ref "
            # a 'commitment' candidate is delivered by the PULL only (commitments.py): it is Zoe's own sentence, not a thread
            # for the brain to raise in its own words
            "FROM proactive_candidates WHERE user_id = ? AND kind <> 'commitment'", (user_id,),
        ) as cur:
            return [tuple(r) for r in await cur.fetchall()]


def _log(uid: str, kind: str, shape: str, injected: bool, settled: bool, reason: str = "") -> None:
    logger.info("PROACTIVE_RAISE user=%s kind=%s shape=%s injected=%d settled=%d%s", uid, kind,
                shape, int(injected), int(settled), f" reason={reason}" if reason else "")


async def _held_line(r: tuple, uid: str, sid: str, shape: str, reason: str, *,
                     shadow: bool = False) -> None:
    """Delivery-ledger line (BH2, ``ZOE_DELIVERY_LEDGER``): this turn's candidate was held and
    why. Never raises; no-op with the ledger off."""
    await lines.log_held(candidate_id=str(r[0]), user_id=uid, reason=reason, shape=shape,
                         session_id=sid, shadow=shadow, now=_now())


async def _class_hold(rows: list[tuple], r: tuple, uid: str, now_dt: datetime) -> str:
    """``class_off`` / ``class_backoff`` when the member's own "not now" taps say this item CLASS
    should wait (``lines.class_hold``); ``""`` otherwise. Never raises."""
    if not lines.lines_enabled():
        return ""
    try:
        from db_compat import get_compat_db

        last = max((str(x[11]) for x in rows if x[1] == r[1] and x[11]), default=None)
        async with get_compat_db() as db:
            return await lines.class_hold(db, uid, str(r[1]), last, now_dt, raise_gap_s())
    except Exception as exc:  # noqa: BLE001
        logger.debug("proactive-selector: class hold unreadable (non-fatal): %r", exc)
        return ""


async def _stored_classes(uid: str) -> dict:
    """The member's stored thread classes (``restraint_classes``); {} when unreadable (the class is
    then recomputed from the text)."""
    from db_compat import get_compat_db

    try:
        async with get_compat_db() as db:
            return await restraint.load_thread_classes(db, uid)
    except Exception:  # noqa: BLE001
        return {}


def _restraint_allows(uid: str, r: tuple, shape: str, turn, mutes, stored: dict) -> bool:
    """May this candidate row ride this turn? ``restraint.decide`` over its class and the mutes; in
    shadow it logs a would-withhold and says yes. An ``event`` is the member's own schedule, not a
    thread: only the guest rule (a voice the speaker gate did not confirm) withholds it."""
    ref = str(r[12]) if len(r) > 12 and r[12] else ""
    text, kind = str(r[2] or ""), str(r[1])
    classes = restraint.thread_classes(ref, text, kind, stored)
    surface = "raise_greeting" if shape == "greeting" else "raise_cue"
    if kind == "event":
        dec = restraint.decide(text, classes, turn if turn.verdict is False else restraint.make_turn("what's up"),
                               (), surface=surface, source_ref=ref)
    else:
        dec = restraint.decide(text, classes, turn, mutes, surface=surface, source_ref=ref)
    return restraint.gate(uid, dec, surface)


async def _declined(uid: str, now_dt: datetime) -> dict | None:
    """The member's keys held by the decline ladder (``proactive/decline_ladder.py``): ``{}`` when off (no I/O), ``None`` when
    the evidence cannot be read."""
    from proactive import decline_ladder

    if not decline_ladder.enabled():
        return {}
    try:
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            return await decline_ladder.held_keys(db, uid, now_dt)
    except Exception as exc:  # noqa: BLE001
        logger.warning("proactive-selector: decline ladder unreadable user=%s: %r", uid, exc)
        return None


async def _prepare(message: str, uid: str, sid: str, brief_active: bool) -> Raise | None:
    from brief_first_turn import turn_shape
    from zoe_flue_client import is_continuity_turn

    shape = turn_shape(message)
    if shape != "greeting":
        if _is_command(message):
            return None
        shape = "cue"
    # The continuity check-in is that turn's one job (the offer defers there too).
    if is_continuity_turn(message, uid) or _held(("s", sid)) or sid in _raised_sessions:
        return None
    rows = await _load(uid)
    if any(r[10] == sid for r in rows):
        return None  # already raised in this conversation (durable across restarts)
    now_dt = _now()
    now, words = _iso(now_dt), _words(message)
    # Restraint (ZOE_RESTRAINT, restraint.py): what this turn may not carry is removed here, BEFORE the
    # pick, so a withheld candidate never blocks the next one and nothing is ever put in a prompt
    # with an instruction not to say it.
    rturn = restraint.make_turn(message, verdict=restraint.current_verdict()) if restraint.mode() != "off" else None
    rctx: dict = {}   # mutes + stored classes, read once and only when a candidate actually matches this turn
    ranks: dict = {}
    try:   # equal salience: the first-presence re-score's own order (due time, ref), not row order (ZOE_OUTCOME_EDGES; {} when off)
        from db_compat import get_compat_db
        from proactive import outcome_edges

        if outcome_edges.enabled():
            async with get_compat_db() as _rdb:
                ranks = await outcome_edges.todays_ranks(_rdb, uid, now_dt)
    except Exception:  # noqa: BLE001
        ranks = {}
    declined = await _declined(uid, now_dt)   # ZOE_DECLINE_LADDER: {} when off; None = unreadable (unknown, never all-clear)
    for r in sorted(rows, key=lambda r: (-float(r[4] or 0), ranks.get(str(r[12]), 1_000_000))):
        if str(r[7]) <= now or (r[8] and str(r[8]) > now) or int(r[9] or 0) >= MAX_SURFACED:
            continue
        if (shape == "greeting" and int(r[5] or 0)) or (shape == "cue" and words & set(str(r[6]).split())):
            if rturn is not None:
                if not rctx:
                    rctx["mutes"], rctx["stored"] = await restraint.list_mutes(uid), await _stored_classes(uid)
                if not _restraint_allows(uid, r, shape, rturn, rctx["mutes"], rctx["stored"]):
                    continue
            if declined is None:      # the member's declines could not be read: nothing unsolicited this turn
                _log(uid, r[1], shape, False, False, "declined_unknown")
                await _held_line(r, uid, sid, shape, "declined_unknown")
                return None
            if (str(r[1]), str(r[12])) in declined:   # this matter was turned down and its rung has not run out
                _log(uid, r[1], shape, False, False, "declined")
                await _held_line(r, uid, sid, shape, "declined")
                continue
            if brief_active:  # the [Today] brief owns this turn; the candidate waits
                _log(uid, r[1], shape, False, False, "brief")
                await _held_line(r, uid, sid, shape, "brief")
                return None
            # The person's own "not now" taps tune RAISING per item class (ZOE_DELIVERY_LEDGER
            # = on); in shadow the hold is only logged. Awaited BEFORE the spacing check: the
            # check-to-hold stretch below must stay await-free.
            chold = await _class_hold(rows, r, uid, now_dt)
            if chold:
                _log(uid, r[1], shape, False, False, chold + ("" if lines.backoff_active() else "-shadow"))
                await _held_line(r, uid, sid, shape, chold, shadow=not lines.backoff_active())
                if lines.backoff_active():
                    continue  # this CLASS waits; another class's candidate stays eligible
            # The ledger's back-off (SAL7): read BEFORE the synchronous block below, which must have
            # no await between its check and the hold.
            backoff = ""
            if rturn is not None:
                backoff = await restraint.backoff_why(uid, str(r[1]), rows, now_dt,
                                                      base_gap_s=raise_gap_s() or 7200)
            # Per member, not per conversation. No await from this check to the hold
            # below, so two overlapping turns cannot both pass it.
            why = "held" if _held(("u", uid)) else (_spacing(rows, now_dt) or backoff)
            if why:
                _log(uid, r[1], shape, False, False, why)
                await _held_line(r, uid, sid, shape, why)
                return None
            token = uuid.uuid4().hex
            _holds[("s", sid)] = _holds[("u", uid)] = (token, time.monotonic())
            _raise_marks.add(uid)
            from open_loop_lifecycle import lifecycle_enabled

            return Raise(uid, sid, str(r[0]), str(r[1]), shape, _clean(r[2]),
                         _clean(r[3]) or _ASK.get(str(r[1]), _ASK["open_loop"]), token,
                         lifecycle_enabled(), trigger_key(message))
    return None


async def prepare(message: str, user_id: str, session_id: str, *,
                  brief_active: bool = False) -> Raise | None:
    """The raise for this turn, or None. NEVER raises; time-boxed. No I/O when off."""
    uid, sid = (user_id or "").strip(), (session_id or "").strip()
    if not selector_enabled() or not uid or not sid or not _eligible(uid):
        return None
    try:
        # The member's first turn of the local day: re-score today's due items before the pick
        # (ZOE_OUTCOME_EDGES, proactive/outcome_edges.py; no I/O when off, once a day, never raises).
        from proactive import outcome_edges

        if outcome_edges.enabled():
            try:
                await asyncio.wait_for(outcome_edges.on_presence(uid, _now()), timeout=_PREPARE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - a slow re-score must not cost the turn its raise
                logger.debug("proactive-selector: presence re-score skipped (non-fatal): %r", exc)
        return await asyncio.wait_for(_prepare(message or "", uid, sid, brief_active),
                                      timeout=_PREPARE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — a raise must never break a turn
        logger.debug("proactive-selector: prepare skipped (non-fatal): %r", exc)
        return None


async def settle(raised: Raise | None, *, produced: bool) -> bool:
    """Mark the candidate surfaced once the turn EMITTED reply text (cooldown,
    count, this session). Called from each lane's stream ``finally`` — the
    brief_first_turn.settle pattern: shielded, so a barge-in still records a raise
    that was heard; ``produced=False`` records nothing. Under ``ZOE_PROACTIVE_LEDGER`` the
    delivery is also entered in the ledger (``proactive/ledger.py``). NEVER raises."""
    if raised is None:
        return False
    task = asyncio.ensure_future(_settle(raised, produced))
    _settling.add(task)
    task.add_done_callback(_settling.discard)
    return await asyncio.shield(task)


async def _settle(raised: Raise, produced: bool) -> bool:
    settled = False
    try:
        if produced:
            if len(_raised_sessions) > 4096:
                _raised_sessions.clear()
            _raised_sessions.add(raised.session_id)
            from db_compat import get_compat_db

            now = _now()
            async with get_compat_db() as db:
                await db.execute(
                    "UPDATE proactive_candidates SET surfaced_count = surfaced_count + 1, "
                    "cooldown_until = ?, last_surfaced_session = ?, last_surfaced_at = ? WHERE id = ?",
                    (_iso(now + COOLDOWN), raised.session_id, _iso(now), raised.candidate_id),
                )
                from proactive import ledger  # flag-dark delivery ledger (no I/O when off)

                await ledger.record_for_candidate(
                    db, candidate_id=raised.candidate_id, user_id=raised.user_id,
                    session_id=raised.session_id, shape=raised.shape, now=now,
                    trigger=raised.trigger)
                from proactive import outcome_edges  # flag-dark outcome edge (no I/O when off)

                await outcome_edges.open_for_candidate(
                    db, candidate_id=raised.candidate_id, user_id=raised.user_id,
                    touch_point=outcome_edges.RAISE, now=now)
                await lines.log_for_candidate(
                    db, line="raised", candidate_id=raised.candidate_id, user_id=raised.user_id,
                    reason="open_turn" if raised.shape == "greeting" else "cue",
                    shape=raised.shape, session_id=raised.session_id, now=now)
            settled = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("proactive-selector: settle failed user=%s: %r", raised.user_id, exc)
    finally:
        for key in (("s", raised.session_id), ("u", raised.user_id)):
            if (_holds.get(key) or ("",))[0] == raised.token:
                _holds.pop(key, None)
    _log(raised.user_id, raised.kind, raised.shape, True, settled)
    return settled


async def mark_brief_surfaced(user_id: str, session_id: str,
                              items: list[tuple[str, str, str]], *, trigger: str = "") -> int:
    """The ``[Today]`` brief mentioned these ``(kind, source_ref, text)`` items: record
    them as surfaced exactly as a raise would (count, cooldown, this session, ONE shared
    stamp), so the next conversation does not raise the loop the brief just voiced.
    An item the nightly pass never selected gets an already-expired row that carries
    the cooldown, so a later night cannot select it fresh. Called from
    ``brief_first_turn`` settle (``ZOE_LOOP_LIFECYCLE``). Under ``ZOE_PROACTIVE_LEDGER`` each
    item also lands in the delivery ledger. Never raises."""
    if not items or not user_id or not session_id or not selector_enabled():
        return 0
    try:
        from db_compat import get_compat_db
        from open_loop_quality import loop_anchors
        from proactive import ledger

        now = _now()
        stamp, cool = _iso(now), _iso(now + COOLDOWN)
        async with get_compat_db() as db:
            for kind, ref, text in items:
                await db.execute(
                    """INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text,
                           salience, on_open, cue_words, expires_at, cooldown_until,
                           surfaced_count, last_surfaced_session, last_surfaced_at,
                           created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?, 1, ?, ?, ?, ?)
                       ON CONFLICT (user_id, kind, source_ref) DO UPDATE SET
                           surfaced_count = proactive_candidates.surfaced_count + 1,
                           cooldown_until = excluded.cooldown_until,
                           last_surfaced_session = excluded.last_surfaced_session,
                           last_surfaced_at = excluded.last_surfaced_at""",
                    (uuid.uuid4().hex, user_id, kind, ref, _clean(text),
                     " ".join(sorted(loop_anchors(text))), stamp, cool, session_id, stamp,
                     stamp, stamp),
                )
                if ledger.ledger_enabled():
                    await ledger.record(
                        db, user_id=user_id, candidate_id=None, kind=kind, source_ref=ref,
                        shape="brief", delivered_by="brief", session_id=session_id,
                        cue_words=" ".join(sorted(loop_anchors(text))), now=now,
                        trigger=trigger)
                await lines.record(db, user_id=user_id, line="raised", kind=kind,
                                   source_ref=ref, reason="brief", shape="brief",
                                   session_id=session_id, now=now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("proactive-selector: brief mark failed user=%s: %r", user_id, exc)
        return 0
    logger.info("PROACTIVE_RAISE user=%s kind=brief shape=brief injected=1 settled=1 marked=%d",
                user_id, len(items))
    return len(items)


def consume_raise_mark(user_id: str) -> bool:
    """True when a raise deferred this user's contact offer since the last
    offer-aging tick (latent_intent_detector); clears the mark."""
    if user_id in _raise_marks:
        _raise_marks.discard(user_id)
        return True
    return False


def _reset_state() -> None:
    """Clear in-process state (tests; simulates a restart)."""
    _holds.clear()
    _raised_sessions.clear()
    _raise_marks.clear()
