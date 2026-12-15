"""Routines, stage 1: the store (alembic 0081; record ``docs/knowledge/routines.md``).

A routine is a named, ordered checklist for ONE person (the subject), tied to a moment of the day, that starts fresh each day. This
module owns the four tables and every rule that keeps a tick honest. It speaks nothing and prompts nothing: the voice tier
(``routines_tier``) and the panel card routes call it.

FLAG ``ZOE_ROUTINES`` = off (default) | on, read per call by the callers. The store itself does not check it: the erasers must run
whatever the flag says (forgotten means forever).

THE RULES (each a store-level check, not a caller convention):
  * Text is stored and returned EXACTLY as entered: no strip, no case change, no number touched. Only an empty or over-long line is
    refused. (Speech is another matter: ``tts_waterfall._clean_for_speech`` rewrites dashes, ``~ > < | * _`` and degree signs, so a
    line read ALOUD can differ from the stored text; the save-time "Zoe will say it like this" check is a later PR.)
  * A day copy is made LAZILY, on first need (a read, a tick, a one-off). Template steps are copied in only once the day has come,
    so an edit before then still applies; a one-off for a later day creates that day's row early with no snapshot.
  * A SAID tick can only tick the step Zoe just named (``note_named``), for the same person, in the same session, within
    ``WALK_S`` (120 s). The caller never passes a step id for a said tick, so it cannot pick the wrong one.
  * A ``medicine`` step is ticked only by its subject, with a verified voice or the subject's own member session; never by a
    household tap, never on a family routine (the store refuses a medicine step there).
  * Visibility matches lists and reminders: a member sees their own routines and every ``family`` one; a guest / the unidentified
    panel sees family routines only. Personal = subject only for every write; family = any member, and a household tap may tick,
    skip or snooze a non-medicine line (main's fridge rule; the card route no longer sends one: owner 2026-11-30, ticking is for
    anyone RECOGNISED).

FORGET WINS EVERY RACE (the store-wide write rule, pinned by a structural test that enumerates this module's writers): every write
path names its SUBJECT member (whose routine), its ACTOR member(s) (who acts; a household tap has none) and the ENTITY text it
carries, and runs inside ``_guarded_write``, which holds the erase gate of each member involved (sorted id order) and, inside ONE
real transaction with the same per-member advisory locks the erasers take, re-checks each member's erase mark (a write that began
before a member erase is refused, ``erased``) and the entity shield (the in-flight tombstone and the durable ``memory_forgotten``
ledger, exact words, fail closed: a forgotten name is never written, ``names_forgotten``). Every READ that returns routine text
(``get_routine``, ``list_routines``, ``day_copy``, ``live_lines``) applies the same shield: a forget's erase may still be pending or
have failed (the cascade is retried), and its words are withheld meanwhile.

LOGS: one marker per event, codes and counts only - ``ROUTINE event=<prompted|ticked|skipped|snoozed|undo|missed|refused|created|
step_added|one_off> kind=<k> via=<said|tapped|-> verified=<0|1> member=<hash8> routine=<hash8>``; never a step's text or a name.
``undo quick=1`` (an undo within ``QUICK_UNDO_S`` of the tick) is the wrong-tick measure, which must stay 0.
"""
from __future__ import annotations

import contextlib
import contextvars
import kernel_door
import routine_door
import hashlib
import logging
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

ENV = "ZOE_ROUTINES"
ANCHORS = ("waking", "breakfast", "lunch", "dinner", "leaving", "bed", "window")
KINDS = ("check", "take_with", "medicine")          # 'reading' arrives with its own PR
ONE_OFF_KINDS = ("check", "take_with")
VISIBILITY = ("personal", "family")
PROMPT_MODES = ("card", "silent", "phone")
#: the household default window per anchor ('HH:MM', household time); a routine's own window overrides it
DEFAULT_WINDOWS = {"waking": ("05:00", "10:00"), "breakfast": ("06:00", "10:00"), "leaving": ("06:00", "10:00"),
                   "lunch": ("11:00", "14:00"), "dinner": ("16:00", "20:00"), "bed": ("19:00", "23:59"), "window": ("00:00", "23:59")}
MAX_TEXT = 300
MAX_NAME = 60
MAX_STEPS = 30
WALK_S = 120.0
QUICK_UNDO_S = 600.0
SNOOZE_MIN = 15
ONE_OFF_BASE = 1000                                  # one-off lines sort after the template steps


def enabled() -> bool:
    from typed_env import flag

    return str(flag(ENV) or "off").strip().lower() == "on"


class StoreError(Exception):
    """A refused write: ``code`` is a fixed word the caller maps to its reply / HTTP status (``status``)."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status


# -- time --------------------------------------------------------------------------------------------------------------------------
def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def household_now(now: Optional[datetime] = None) -> datetime:
    """The household clock (``ZOE_TIMEZONE``), the same clock reminders fire on."""
    import zoneinfo

    from typed_env import flag

    try:
        tz = zoneinfo.ZoneInfo(str(flag("ZOE_TIMEZONE") or "Australia/Perth"))
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    return (now or _now_utc()).astimezone(tz)


def household_today(now: Optional[datetime] = None) -> date:
    return household_now(now).date()


def _iso(now: Optional[datetime] = None) -> str:
    return (now or _now_utc()).astimezone(timezone.utc).isoformat()


def window_of(routine: dict) -> tuple[str, str]:
    d = DEFAULT_WINDOWS.get(routine.get("anchor") or "window", ("00:00", "23:59"))
    return (routine.get("window_start") or d[0], routine.get("window_end") or d[1])


def in_window(routine: dict, now: Optional[datetime] = None) -> bool:
    hm = household_now(now).strftime("%H:%M")
    a, b = window_of(routine)
    return a <= hm <= b


def runs_on(routine: dict, day: date) -> bool:
    """Does the routine run on ``day``? NULL rule = every day; an unparseable rule = never (fail closed: no wrong day copy)."""
    rule = routine.get("days_rule")
    if not rule:
        return True
    from reminder_recurrence import occurs_on, parse_rrule

    parsed = parse_rrule(rule)
    if parsed is None:
        return False
    try:
        anchor = date.fromisoformat(str(routine.get("created_at") or "")[:10])
    except ValueError:
        anchor = day
    return occurs_on(parsed, min(anchor, day), day)


# -- the store plumbing ------------------------------------------------------------------------------------------------------------
def _db():
    from db_compat import get_compat_db

    return get_compat_db()


def _no_store(exc: BaseException) -> bool:
    """"There is nothing to erase": the tables are not migrated, or the process NEVER had a database pool (a lab / bare unit run). A
    pool that was lost is not that, and still raises."""
    s = str(exc)
    if "routine" in s and ("no such table" in s or "does not exist" in s):
        return True
    if isinstance(exc, RuntimeError) and re.match(r"(?:db[_ ])?pool not initialised", s):
        from db_pool import pool_ever_initialised

        return not pool_ever_initialised()
    return False


async def _rows(db, sql: str, params=()) -> list[tuple]:
    cur = await db.execute(sql, tuple(params))
    return [tuple(r) for r in (await cur.fetchall() or [])]


def h8(value: str) -> str:
    return hashlib.sha256(str(value or "").encode()).hexdigest()[:8]


_HELD: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("routines_held_logs", default=None)


def _log(event: str, *, kind: str = "-", via: str = "-", verified: Optional[bool] = None, member: str = "", routine: str = "",
         **extra) -> None:
    held = _HELD.get()
    if held is not None:                                  # inside a write whose log lines wait for its outcome (add_one_off)
        held.append((event, kind, via, verified, member, routine, extra))
        return
    _emit(event, kind, via, verified, member, routine, extra)


def _held_logs(stamps_at: Optional[dict]):
    """Door off (``stamps_at`` None): nothing, so the lines are logged at once, mid-write, exactly as ``main``. Door on: ``_hold``."""
    return _hold() if stamps_at is not None else contextlib.nullcontext()


@contextlib.asynccontextmanager
async def _hold():
    """Hold this task's ``_log`` lines until the block ends, then emit them in order. A kernel refusal rolls the block's writes
    back, so the lines describing them are dropped with them; every other outcome emits them, exactly as main did (door off: always)."""
    held: list = []
    token = _HELD.set(held)
    try:
        yield
    except routine_door.RoutineRefused:
        held.clear()
        raise
    finally:
        _HELD.reset(token)
        for line in held:
            _emit(*line)


def _emit(event, kind, via, verified, member, routine, extra) -> None:
    tail = "".join(f" {k}={v}" for k, v in extra.items())
    logger.info("ROUTINE event=%s kind=%s via=%s verified=%s member=%s routine=%s%s", event, kind, via,
                "-" if verified is None else int(bool(verified)), h8(member) if member else "-", h8(routine) if routine else "-", tail)


# -- the ONE write gate (every write path in this module goes through it; a structural test enumerates them) -----------------
@dataclass(frozen=True)
class _Seen:
    """When a write STARTED (before its first read): this process's erase generations, and the wall-clock instant (the durable
    member-erase watermark is compared with it, so a member erased by ANOTHER process after this point also makes the write stale)."""
    gen: dict
    at: datetime


def _wall() -> datetime:
    return datetime.now(timezone.utc)                # the real clock (``_now_utc`` is the household-day seam the tests freeze)


def _fresh_seen() -> "_Seen":
    import user_erase_gate as erase_gate

    return _Seen(erase_gate.snapshot(), _wall())


_ENTRY: "contextvars.ContextVar[Optional[_Seen]]" = contextvars.ContextVar("routines_entry_seen", default=None)


def _start() -> "_Seen":
    """Taken at the START of a write, before its first read. A member erase after this point makes the write stale for good
    (``_guarded_write`` refuses it), however long it then waits. Inside an ``entry`` (every public writer, and the voice / card
    turns that call them) it is the snapshot the OUTERMOST entry took as its first act, so no lookup an entry awaits before its
    write can be outrun by a forget (landing review of 0b05ff79: forget order, as a class)."""
    held = _ENTRY.get()
    return held if held is not None else _fresh_seen()


def entry(fn):
    """Decorator for every public entry point that can reach ``_guarded_write`` (pinned by a scan in
    ``tests/test_routines_manage.py``), and for the turns that call them (``routines_tier.tier``, ``routines_dialogue.answer`` /
    ``carer_answer``, ``routines_card.tap``): the erase-gate snapshot is taken before the function's first statement runs, and a
    nested entry joins the outer one. Nothing else changes: no read, no statement."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if _ENTRY.get() is not None:
            return await fn(*args, **kwargs)
        token = _ENTRY.set(_fresh_seen())
        try:
            return await fn(*args, **kwargs)
        finally:
            _ENTRY.reset(token)
    wrapper.__routines_entry__ = True
    return wrapper


class _Write:
    """What a guarded write holds: ``db`` (inside ONE real transaction on Postgres) and the shield over the members' forgotten
    entities, fetched under the gate before the connection was borrowed (``forgotten`` is pure, so it may be asked mid-transaction)."""

    def __init__(self, members: list, hashes: dict):
        self.members, self._hashes, self.db = members, hashes, None

    def forgotten(self, text) -> bool:
        if not text:
            return False
        import memory_forgotten
        import memory_tombstones

        for m in self.members:
            if memory_tombstones.matching_tombstone(m, str(text)):
                return True
            wanted = self._hashes.get(m)
            if wanted and memory_forgotten.spans_in(m, str(text), wanted, near=False)[0]:
                return True
        return False

    def refuse_forgotten(self, *texts) -> None:
        if any(self.forgotten(t) for t in texts):
            raise StoreError("names_forgotten", 409)


async def _forgotten_hashes(member: str) -> frozenset:
    import memory_forgotten

    if not memory_forgotten.configured():
        return frozenset()                       # unconfigured: nothing can have been forgotten durably (the tombstone still holds)
    try:
        return await memory_forgotten.active_hashes(member, strict=True)
    except memory_forgotten.LedgerUnavailable:
        raise StoreError("ledger_unavailable", 503) from None   # fail closed: an outage never lets a forgotten name be written


@contextlib.asynccontextmanager
async def _same(db):
    yield db


async def _durable_recheck(w: "_Write", seen: "_Seen", texts) -> None:
    """INSIDE the transaction, after the advisory locks: the DURABLE marks, read on the gate's own connection (no cache, no second
    connection), so a forget recorded by any process is seen. (a) a member's erase watermark (``erase_watermark``, written by
    ``MemoryService.delete_user`` BEFORE it erases) at or after the write's start = ``erased``; (b) the forgotten-entity ledger
    re-read (``memory_forgotten.active_hashes_on``) and ``texts`` checked again = ``names_forgotten``. Unreadable = fail closed."""
    import erase_watermark
    import memory_forgotten

    wm_backend = erase_watermark.get_backend()
    if isinstance(wm_backend, erase_watermark.SqlBackend):
        wm_backend = erase_watermark.SqlBackend(ctx=lambda: _same(w.db))
    try:
        for m in w.members:
            at = await erase_watermark.watermark(m, backend=wm_backend)
            if at is not None and at >= seen.at:
                raise StoreError("erased", 409)
            if memory_forgotten.configured():
                w._hashes[m] = await memory_forgotten.active_hashes_on(w.db, m)
    except StoreError:
        raise
    except Exception:  # noqa: BLE001 - an unreadable mark is never "not erased"
        raise StoreError("ledger_unavailable", 503) from None
    w.refuse_forgotten(*texts)


@contextlib.asynccontextmanager
async def _txn(db, members):
    """ONE real transaction holding a per-member advisory lock (``list_service.list_write_txn``'s pattern), so an eraser and a writer
    serialise across PROCESSES too (``db_pool.AsyncpgCompat.commit`` is a no-op: without this every statement autocommits). Locks are
    taken in sorted member order. A DB shim without ``transaction`` (the SQLite tests) runs unwrapped."""
    txn = getattr(db, "transaction", None)
    if not callable(txn):
        yield
        return
    async with txn():
        for m in sorted(members):
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"routines|{m}",))
        yield


def _erased(seen: "_Seen", member: str) -> bool:
    import user_erase_gate as erase_gate

    return erase_gate.generation(member) != seen.gen.get(member, 0) or erase_gate.in_progress(member)


@contextlib.asynccontextmanager
async def _guarded_write(seen: "_Seen", *, subject: str, actors=(), texts=()):
    """THE write gate. ``seen`` = ``_start()`` taken before the write's first read; ``subject`` = whose routine; ``actors`` = who is
    acting (a member id; None / a guest = a household tap); ``texts`` = the entity text the write carries.

    1. the erase gate of EVERY member involved (subject and actors), in sorted id order (the one global order: a writer never waits
       on a lower id while holding a higher one; an eraser holds one member's gate only, so no cycle can form);
    2. each member's erase mark: moved since ``seen`` or a whole-member erase running = ``StoreError("erased")`` (a stale write);
    3. the entity shield (in-flight tombstone + the ``memory_forgotten`` ledger, exact words, fail closed) over ``texts`` for every
       member, from the per-process cache: the cheap FAST PATH, before a connection is borrowed;
    4. the connection, ONE transaction, the per-member advisory locks (same order), (2) again, then ``_durable_recheck``: each
       member's durable erase watermark and the forgotten ledger RE-READ on this connection, inside this transaction, immediately
       before the write. Steps 1-2 are per process; step 4 is what holds across processes.

    Why both orders are safe across processes (the forget path writes its durable mark FIRST - the intent records the
    ``memory_forgotten`` entry, ``delete_user`` records the erase watermark - and only then runs the eraser, which takes the same
    advisory lock): a writer that gets the lock BEFORE the eraser either already sees the committed mark on its re-read (refused) or
    commits first, and the eraser that follows deletes what it wrote; a writer that gets the lock AFTER the eraser re-reads a mark
    committed before the eraser started (refused). A write that STARTED after a member's watermark is new activity (the
    ``erase_watermark.keep_after`` rule) and proceeds; an entity forget whose ledger write failed shields only its own process."""
    import user_erase_gate as erase_gate

    members = sorted({m for m in (subject, *actors) if m and not _guest(m)})
    async with contextlib.AsyncExitStack() as stack:
        for m in members:
            live = await stack.enter_async_context(erase_gate.writing(m, seen.gen.get(m, 0)))
            if not live or _erased(seen, m):
                raise StoreError("erased", 409)
        w = _Write(members, {m: await _forgotten_hashes(m) for m in members})   # before a connection is borrowed (the ledger may borrow one)
        w.refuse_forgotten(*texts)
        w.db = await stack.enter_async_context(_db())
        await stack.enter_async_context(_txn(w.db, members))
        if any(_erased(seen, m) for m in members):
            raise StoreError("erased", 409)
        await _durable_recheck(w, seen, texts)
        yield w
        await w.db.commit()


def _asking(stamps_at: Optional[dict]):
    """Around a guarded write that ASKS the kernel (``ZOE_OS_ROUTINES=kernel``). The ask is made INSIDE the write, after every
    check of the store's own (who may edit, ``MAX_STEPS``, a closed day, the write gate's erase and forgotten-words checks), so
    the kernel never hears, or refuses, a change the store itself would refuse; its ``done`` goes out once the write has
    committed. Door off (``stamps_at`` None): nothing, exactly as ``main``."""
    return kernel_door.reports_after() if stamps_at is not None else contextlib.nullcontext()


@contextlib.asynccontextmanager
async def _guarded_erase(member: str, *, whole: bool):
    """The erasers' half of the gate: the member's erase gate (``whole`` bumps the generation: every write scheduled before it is
    stale), the connection, one transaction with the member's advisory lock."""
    import user_erase_gate as erase_gate

    async with erase_gate.erasing(member, bump=whole), _db() as db, _txn(db, [member]):
        yield db
        await db.commit()


def _guest(user_id: Optional[str]) -> bool:
    if not user_id:
        return True
    import panel_principal

    return panel_principal.is_guest_id(user_id)


def _check_text(text, cap: int = MAX_TEXT) -> str:
    if not isinstance(text, str) or not text.strip():
        raise StoreError("empty_text")
    if len(text) > cap:
        raise StoreError("text_too_long")
    return text                                   # verbatim: never stripped, re-cased or rewritten


_R_COLS = ("id", "user_id", "created_by", "name", "anchor", "window_start", "window_end", "days_rule", "visibility", "prompt_mode",
           "enabled", "created_at", "given")
_DS_COLS = ("id", "day_id", "step_id", "origin", "text", "kind", "position", "state", "snooze_until", "known_by", "actor_user_id",
            "verified", "prompts", "updated_at")


def _routine(row: tuple) -> dict:
    r = dict(zip(_R_COLS, row))
    r["given"] = bool(r["given"])        # stored yes/no: "someone else set this up for its subject"; survives the creator's erase
    return r


# -- visibility --------------------------------------------------------------------------------------------------------------------
def can_see(routine: dict, viewer: Optional[str]) -> bool:
    """Own routines and family ones; a guest / the unidentified panel (``viewer`` None or a guest id) sees family ones only."""
    if routine.get("visibility") == "family":
        return True
    return not _guest(viewer) and routine.get("user_id") == viewer


def can_edit(routine: dict, actor: Optional[str]) -> bool:
    if _guest(actor):
        return False
    if routine.get("visibility") == "family":
        return True                                  # any member, as family reminders
    return actor in (routine.get("user_id"), routine.get("created_by"))


def can_tick(routine: dict, kind: str, actor: Optional[str], *, verified: bool) -> Optional[str]:
    """None when ``actor`` may tick / skip / snooze a line of ``kind``; else the refusal code."""
    if kind == "medicine":
        if _guest(actor) or actor != routine.get("user_id"):
            return "not_the_subject"
        return None if verified else "unverified"
    if routine.get("visibility") == "family":
        return None                                  # the fridge rule: anyone at the panel, a household tap included
    return None if (not _guest(actor) and actor == routine.get("user_id")) else "not_the_subject"


# -- routines and steps ------------------------------------------------------------------------------------------------------------
@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def create_routine(owner: str, name: str, anchor: str, *, created_by: Optional[str] = None, visibility: str = "personal",
                         window_start: Optional[str] = None, window_end: Optional[str] = None, days_rule: Optional[str] = None,
                         prompt_mode: str = "card", steps=()) -> dict:
    """A new routine for ``owner`` (the subject) with its template steps (``(text, kind)`` pairs or bare texts). Raises StoreError."""
    stamps_at = routine_door.stamps_now()      # ZOE_OS_ROUTINES=kernel: before anything is awaited (None while off)
    seen = _start()
    if _guest(owner):
        raise StoreError("guest_owns_nothing", 403)
    _check_text(name, MAX_NAME)
    if anchor not in ANCHORS or visibility not in VISIBILITY or prompt_mode not in PROMPT_MODES:
        raise StoreError("bad_field")
    for hm in (window_start, window_end):
        if hm is not None and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", hm):
            raise StoreError("bad_window")
    if days_rule:
        from reminder_recurrence import parse_rrule

        if parse_rrule(days_rule) is None:
            raise StoreError("bad_days_rule")
    pairs = [(s, "check") if not isinstance(s, (tuple, list)) else (s[0], s[1]) for s in steps]
    if len(pairs) > MAX_STEPS:
        raise StoreError("too_many_steps")
    for text, kind in pairs:
        _check_text(text)
        _check_kind(kind, visibility)
    rid, now = str(uuid.uuid4()), _iso()
    async with _asking(stamps_at), _guarded_write(
            seen, subject=owner, actors=(created_by or owner,), texts=(name, *(t for t, _ in pairs))) as w:
        asked = await routine_door.ask(routine_door.CREATE, created_by or owner, rid, owner=owner, household=visibility == "family",
                                       stamps_at=stamps_at)          # after every check of the store's own, the write gate's too
        async with kernel_door.reported(asked):
            db = w.db
            await db.execute(
                "INSERT INTO routines (id, user_id, created_by, name, anchor, window_start, window_end, days_rule, visibility, "
                "prompt_mode, enabled, deleted, created_at, updated_at, given) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                (rid, owner, created_by or owner, name, anchor, window_start, window_end, days_rule, visibility, prompt_mode, now, now,
                 1 if (created_by or owner) != owner else 0))   # ``given`` says WHETHER, never who: the erase rewrite below leaves it
            for pos, (text, kind) in enumerate(pairs, 1):
                await db.execute("INSERT INTO routine_steps (id, routine_id, position, text, kind, deleted, created_at, updated_at) "
                                 "VALUES (?, ?, ?, ?, ?, 0, ?, ?)", (str(uuid.uuid4()), rid, pos, text, kind, now, now))
    _log("created", member=owner, routine=rid, steps=len(pairs))
    return await get_routine(owner, rid)


def _check_kind(kind: str, visibility: str) -> None:
    if kind not in KINDS:
        raise StoreError("bad_kind")
    if kind == "medicine" and visibility == "family":
        raise StoreError("medicine_not_on_family")


async def _load(db, routine_id: str) -> Optional[dict]:
    rows = await _rows(db, f"SELECT {', '.join(_R_COLS)} FROM routines WHERE id = ? AND deleted = 0", (routine_id,))
    return _routine(rows[0]) if rows else None


async def _steps(db, routine_id: str) -> list[dict]:
    rows = await _rows(db, "SELECT id, position, text, kind FROM routine_steps WHERE routine_id = ? AND deleted = 0 ORDER BY position",
                       (routine_id,))
    return [{"id": r[0], "position": int(r[1]), "text": r[2], "kind": r[3]} for r in rows]


async def get_routine(viewer: Optional[str], routine_id: str) -> Optional[dict]:
    """The routine with its template steps, or None when it does not exist, the viewer may not see it (never a 403 oracle), or its
    NAME names an entity its subject or the viewer has forgotten. A template step naming a forgotten entity is withheld. The same
    shield on READ as ``list_routines`` / ``day_copy`` / ``live_lines``: a forget's erase may still be pending or have failed (it is
    retried), and nothing it covers is shown meanwhile. ``names_forgotten`` opens its own connection, so it runs after this one."""
    async with _db() as db:
        r = await _load(db, routine_id)
        if r is None or not can_see(r, viewer):
            return None
        steps = await _steps(db, routine_id)
    who = {r["user_id"], None if _guest(viewer) else viewer}
    if await names_forgotten(who, r["name"]):
        return None
    r["steps"] = [st for st in steps if not await names_forgotten(who, st["text"])]
    return r


async def list_routines(viewer: Optional[str]) -> list[dict]:
    """Every routine ``viewer`` may see, the same filter as lists: ``visibility = 'family' OR user_id = viewer``; a routine whose
    NAME names an entity its subject or the viewer has forgotten is withheld (its erase may still be pending; callers speak names)."""
    me = None if _guest(viewer) else viewer
    async with _db() as db:
        rows = await _rows(db, f"SELECT {', '.join(_R_COLS)} FROM routines WHERE deleted = 0 AND (visibility = 'family' OR user_id = ?) "
                               "ORDER BY created_at", (me,))
    out = []
    for r in (_routine(x) for x in rows):
        if not await names_forgotten({r["user_id"], me}, r["name"]):
            out.append(r)
    return out


async def names_forgotten(members, text) -> bool:
    """Does ``text`` name an entity any of ``members`` has forgotten (tombstone, then the DURABLE ledger read uncached on a connection
    of its own, so a forget recorded by another process is seen)? A READ check for what is about to be shown or said; an unreadable
    ledger counts as forgotten (withhold, never leak). Never called while the caller holds a connection."""
    import memory_forgotten
    import memory_tombstones

    who = {m for m in members if m and not _guest(m)}
    for m in who:
        if memory_tombstones.matching_tombstone(m, str(text or "")):
            return True
    if not text or not who or not memory_forgotten.configured():
        return False
    try:
        async with _db() as db:
            for m in who:
                wanted = await memory_forgotten.active_hashes_on(db, m)
                if wanted and memory_forgotten.spans_in(m, str(text), wanted, near=False)[0]:
                    return True
    except Exception:  # noqa: BLE001 - unreadable: withhold
        return True
    return False


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def add_step(actor: str, routine_id: str, text: str, kind: str = "check") -> dict:
    stamps_at = routine_door.stamps_now()
    seen = _start()
    _check_text(text)
    async with _db() as db:
        r = await _load(db, routine_id)
    if r is None or not can_see(r, actor):
        raise StoreError("not_found", 404)
    if not can_edit(r, actor):
        raise StoreError("not_allowed", 403)
    _check_kind(kind, r["visibility"])
    sid, now = str(uuid.uuid4()), _iso()
    async with _asking(stamps_at), _guarded_write(seen, subject=r["user_id"], actors=(actor,), texts=(text,)) as w:
        if await _load(w.db, routine_id) is None:              # erased or deleted since the read above
            raise StoreError("not_found", 404)
        top = await _rows(w.db, "SELECT COALESCE(MAX(position), 0), COUNT(*) FROM routine_steps WHERE routine_id = ? AND deleted = 0",
                          (routine_id,))
        if int(top[0][1]) >= MAX_STEPS:
            raise StoreError("too_many_steps")
        asked = await routine_door.ask(routine_door.add(r), actor, routine_id, owner=r["user_id"],
                                       household=r["visibility"] == "family", stamps_at=stamps_at)   # after the store's own checks
        async with kernel_door.reported(asked):
            await w.db.execute("INSERT INTO routine_steps (id, routine_id, position, text, kind, deleted, created_at, updated_at) "
                               "VALUES (?, ?, ?, ?, ?, 0, ?, ?)", (sid, routine_id, int(top[0][0]) + 1, text, kind, now, now))
    _log("step_added", kind=kind, member=r["user_id"], routine=routine_id)
    return {"id": sid, "text": text, "kind": kind}


# -- managing a routine: who may, and the changes (create for someone, rename, delete, remove / move a step) -----------------
#: the closed day choices a guided creation offers (``days_rule`` values; None = every day)
DAY_CHOICES = {"every_day": None, "school_days": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "weekends": "FREQ=WEEKLY;BYDAY=SA,SU"}
MAX_PAUSE_DAYS = 31
ROLE_BUDGET_S = 2.0


async def _role_lookup(user_id: str) -> Optional[str]:
    """``adult`` (``manner_block.is_adult``: the ONE adult answer home control and the intercom read), ``child`` (POSITIVELY a
    child: a kid / minor member mode, or a child account role), else None. A failed lookup is None (neither), never a guess."""
    import manner_block
    import persona_layer

    if _guest(user_id):
        return None
    if await manner_block.is_adult(user_id, quiet=True):
        return "adult"
    try:
        member = await persona_layer.load_member_mode(user_id)
        if member.minor or member.mode in persona_layer.MINOR_MODES:
            return "child"
        async with persona_layer._db(None) as conn:
            row = await (await conn.execute("SELECT role FROM auth_users WHERE user_id = ?", (user_id,))).fetchone()
        return "child" if row and str(row[0] or "").strip().lower() in manner_block.CHILD_ROLES else None
    except Exception:  # noqa: BLE001 - not knowing is neither
        return None


async def member_role(user_id: Optional[str]) -> Optional[str]:
    """``adult`` | ``child`` | None for a member id (guests and failures: None). Bounded by ``ROLE_BUDGET_S``."""
    import asyncio

    if not user_id or _guest(user_id):
        return None
    try:
        return await asyncio.wait_for(_role_lookup(str(user_id)), timeout=ROLE_BUDGET_S)
    except Exception:  # noqa: BLE001
        return None


async def can_manage(routine: dict, actor: Optional[str]) -> bool:
    """May ``actor`` see and change ``routine`` through the management entry points (the routine's kernel verb then decides the
    rest)? Its subject; any member for a household routine; a positively-adult member for a positively-child subject. The
    existing entry points (``add_step``, ``add_one_off``, the readers) keep main's own ``can_see`` / ``can_edit``."""
    if _guest(actor):
        return False
    if actor == routine.get("user_id") or routine.get("visibility") == "family":
        return True
    return await member_role(actor) == "adult" and await member_role(routine.get("user_id")) == "child"


async def _managed(actor: str, routine_id: str, *, change: bool) -> dict:
    """The routine ``actor`` may manage, or StoreError (``not_found`` for one they may not, never a 403 oracle). ``change``: a
    CHILD changing or removing what someone else set up for them is refused here too (``adults_only``), so the rule holds with
    the door off."""
    if _guest(actor):
        raise StoreError("not_allowed", 403)
    async with _db() as db:
        r = await _load(db, routine_id)
    if r is None or not await can_manage(r, actor):
        raise StoreError("not_found", 404)
    if change and r["given"] and actor == r["user_id"] and await member_role(actor) != "adult":
        raise StoreError("adults_only", 403)
    if change and r["visibility"] == "family" and await member_role(actor) != "adult":
        # Owner rule (2026-11-30, applied generally on the landing review of 93f4e77e): a child may ADD to a routine an adult
        # made, but taking an adult's steps away or changing them is adults-only, whichever routine it is. A household routine
        # is always an adult's (a child does not set one up), so a child changes, removes, moves and deletes nothing on it.
        raise StoreError("adults_only", 403)
    return r


async def manageable_routines(actor: Optional[str]) -> list[dict]:
    """Every routine ``actor`` may manage, each with its template steps and its pause days from today: ``[{..., "steps": [...],
    "paused": ["YYYY-MM-DD", ...]}]``. A routine or step naming a forgotten entity is withheld (the same shield as the readers)."""
    if _guest(actor):
        return []
    today = household_today()
    async with _db() as db:
        rows = await _rows(db, f"SELECT {', '.join(_R_COLS)} FROM routines WHERE deleted = 0 ORDER BY created_at")
        mine = [r for r in (_routine(x) for x in rows)]
    out = []
    for r in mine:
        if not await can_manage(r, actor):
            continue
        who = {r["user_id"], actor}
        if await names_forgotten(who, r["name"]):
            continue
        async with _db() as db:
            steps = await _steps(db, r["id"])
            paused = [x[0] for x in await _rows(db, "SELECT day FROM routine_days WHERE routine_id = ? AND close_reason = 'paused' "
                                                    "AND day >= ? ORDER BY day", (r["id"], today.isoformat()))]
        r["steps"] = [st for st in steps if not await names_forgotten(who, st["text"])]
        r["paused"] = paused
        out.append(r)
    return out


async def people_for(actor: Optional[str]) -> list[dict]:
    """Whom ``actor`` may set a routine up for (``create_for``): an adult, themself and each member who is positively a child; a
    child, themself only; nobody otherwise. ``[{"id", "name", "role", "me"}]``; names from ``users`` (identity, not a memory)."""
    role = None if _guest(actor) else await member_role(actor)
    if role is None:
        return []
    async with _db() as db:
        rows = await _rows(db, "SELECT id, name FROM users ORDER BY name, id")
    out = []
    for uid, name in rows:
        if _guest(uid):
            continue
        them = role if uid == actor else (await member_role(uid) if role == "adult" else None)
        if uid == actor or them == "child":
            out.append({"id": uid, "name": str(name or "").strip() or uid, "role": them, "me": uid == actor})
    return out


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def day_for(actor: Optional[str], routine_id: str, day: Optional[date] = None) -> Optional[dict]:
    """Today's copy of a routine ``actor`` MANAGES (an adult reading a child's routine to tick for them), read as its subject would
    see it, then shielded for the actor too. None when they may not, or it does not run that day."""
    async with _db() as db:
        r = await _load(db, routine_id)
    if r is None or not await can_manage(r, actor):
        return None
    d = await day_copy(r["user_id"], routine_id, day)
    if d is None or await names_forgotten({actor}, r["name"]):
        return None
    d["steps"] = [s for s in d["steps"] if not await names_forgotten({actor}, s["text"])]
    return d


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def create_for(actor: str, subject: str, name: str, anchor: str, *, days: str = "every_day", household: bool = False,
                     steps=()) -> dict:
    """A GUIDED creation (voice or panel): ``actor`` makes a routine for ``subject``. Allowed: an adult for themself, for a child,
    or a household routine; a CHILD for themself (owner 2026-11-30: "yes"; it is theirs, not given, so they may change it); nobody
    else. Then ``create_routine``, which asks the kernel (``routine.create``) and stores ``given`` when the creator is not the
    subject."""
    if _guest(actor) or _guest(subject):
        raise StoreError("not_allowed", 403)
    if days not in DAY_CHOICES:
        raise StoreError("bad_days_rule")
    role = await member_role(actor)
    if role is None or (role == "child" and (subject != actor or household)):
        raise StoreError("adults_only" if role == "child" else "not_allowed", 403)
    if subject != actor and not household and await member_role(subject) != "child":
        raise StoreError("not_allowed", 403)            # an adult does not set up another adult's routine
    return await create_routine(subject, name, anchor, created_by=actor, visibility="family" if household else "personal",
                                days_rule=DAY_CHOICES[days], steps=steps)


@contextlib.asynccontextmanager
async def _asked_change(w, stamps_at: Optional[dict], actor: str, r: dict, verb: str, *, count_first: bool = False):
    """Inside the entry point's ``_guarded_write``: the routine still there, then the kernel asked (``routine_door.change`` for
    an edit / a delete, the verb itself otherwise) AFTER the store's own checks, and ``done`` / ``failed`` reported. A refusal
    raises out of the gate: nothing is written."""
    if await _load(w.db, r["id"]) is None:
        raise StoreError("not_found", 404)
    if count_first:                                   # an add: ``MAX_STEPS`` is the store's own check, so it comes before the ask
        n = await _rows(w.db, "SELECT COUNT(*) FROM routine_steps WHERE routine_id = ? AND deleted = 0", (r["id"],))
        if int(n[0][0]) >= MAX_STEPS:
            raise StoreError("too_many_steps")
    v = routine_door.change(verb, r) if verb in (routine_door.EDIT, routine_door.DELETE) else verb
    child = await member_role(actor) != "adult"
    held = await _adult_positions(w.db, r["id"]) if child else None
    asked = await routine_door.ask(v, actor, r["id"], owner=r["user_id"], household=r["visibility"] == "family",
                                   stamps_at=stamps_at)
    async with kernel_door.reported(asked):
        yield
        if held and await _adult_positions(w.db, r["id"]) != held:
            # THE one check every child-actor management write goes through (inside its transaction, after the write: a
            # remove, a move, a delete, an add, anything later): an adult's step keeps its place, its order and its
            # existence. Owner rule: a child may add to a routine an adult made, but not take an adult's steps away or change
            # them (landing review of 0b05ff79). Raising here rolls the whole write back.
            raise StoreError("adults_only", 403)


async def _adult_positions(db, routine_id: str) -> dict:
    """``{step id: position}`` of the steps an ADULT added (``routine_steps.by_adult``, 0083)."""
    return {sid: int(pos) for sid, pos in await _rows(
        db, "SELECT id, position FROM routine_steps WHERE routine_id = ? AND deleted = 0 AND by_adult = 1", (routine_id,))}


def _at() -> tuple:
    """``(stamps, seen)``: the FIRST statement of every management entry point, before anything is awaited."""
    return routine_door.stamps_now(), _start()


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def add_step_managed(actor: str, routine_id: str, text: str, kind: str = "check") -> dict:
    """A permanent step added through the management entry points: the same row as ``add_step``, reached by ``can_manage`` (an
    adult adds to a child's routine; a child may add to one set up for them, ``routine.add_given``). ``add_step`` keeps main's."""
    at = _at()
    _check_text(text)
    r = await _managed(actor, routine_id, change=False)
    _check_kind(kind, r["visibility"])
    by_adult = int(actor != r["user_id"] and await member_role(actor) == "adult")   # an adult's step on someone else's routine
    sid, now = str(uuid.uuid4()), _iso()
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,), texts=(text,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.add(r), count_first=True):
        top = await _rows(w.db, "SELECT COALESCE(MAX(position), 0) FROM routine_steps WHERE routine_id = ? AND deleted = 0",
                          (routine_id,))
        await w.db.execute("INSERT INTO routine_steps (id, routine_id, position, text, kind, deleted, created_at, updated_at, by_adult) "
                           "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)", (sid, routine_id, int(top[0][0]) + 1, text, kind, now, now, by_adult))
    _log("step_added", kind=kind, member=r["user_id"], routine=routine_id)
    return {"id": sid, "text": text, "kind": kind}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def rename_routine(actor: str, routine_id: str, name: str) -> dict:
    at = _at()
    _check_text(name, MAX_NAME)
    r = await _managed(actor, routine_id, change=True)
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,), texts=(name,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.EDIT):
        await w.db.execute("UPDATE routines SET name = ?, updated_at = ? WHERE id = ?", (name, _iso(), routine_id))
    _log("renamed", member=r["user_id"], routine=routine_id)
    return {"id": routine_id, "name": name}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def set_days(actor: str, routine_id: str, days: str) -> dict:
    """Which days the routine runs: one of ``DAY_CHOICES`` (the same closed choices as a guided creation). Who may: as a rename
    (``_managed(change=True)``; the kernel asks ``routine.edit``). Lines already copied stay in the store as they are (history,
    never rewritten); which days the routine is shown and copied on follows the new rule from now on."""
    if days not in DAY_CHOICES:
        raise StoreError("bad_days_rule")
    at = _at()
    r = await _managed(actor, routine_id, change=True)
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.EDIT):
        await w.db.execute("UPDATE routines SET days_rule = ?, updated_at = ? WHERE id = ?", (DAY_CHOICES[days], _iso(), routine_id))
    _log("days_set", member=r["user_id"], routine=routine_id)
    return {"id": routine_id, "days": days}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def delete_routine(actor: str, routine_id: str) -> dict:
    """Gone for good: the routine, its steps, its days and their lines are DELETED (not marked), so no text outlives it."""
    at = _at()
    r = await _managed(actor, routine_id, change=True)
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.DELETE):
        await _delete_routines(w.db, [routine_id])
    _log("deleted", member=r["user_id"], routine=routine_id)
    return {"id": routine_id, "deleted": True}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def remove_step(actor: str, routine_id: str, step_id: str) -> dict:
    """The template step is DELETED; its copy still to do goes with it from every open or PAUSED day (a done line stays as the
    record)."""
    at = _at()
    r = await _managed(actor, routine_id, change=True)
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w:
        found = await _rows(w.db, "SELECT id FROM routine_steps WHERE id = ? AND routine_id = ? AND deleted = 0", (step_id, routine_id))
        if not found:
            raise StoreError("not_found", 404)           # the store's own check, under the lock, BEFORE the kernel is asked
        async with _asked_change(w, at[0], actor, r, routine_door.EDIT):
            await w.db.execute("DELETE FROM routine_steps WHERE id = ?", (step_id,))
            # its copy still to do goes from every open day AND every paused one (a resume reopens a paused day as it is)
            await w.db.execute("DELETE FROM routine_day_steps WHERE step_id = ? AND state IN ('pending', 'snoozed', 'paused') AND day_id IN "
                               "(SELECT id FROM routine_days WHERE routine_id = ? AND (closed_at IS NULL OR close_reason = 'paused'))",
                               (step_id, routine_id))
            await _renumber(w.db, routine_id, [x["id"] for x in await _steps(w.db, routine_id)])
    _log("step_removed", member=r["user_id"], routine=routine_id)
    return {"id": step_id, "removed": True}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def move_step(actor: str, routine_id: str, step_id: str, to: str) -> list[dict]:
    """``to`` = up | down | first | last. Returns the steps in their new order."""
    at = _at()
    if to not in ("up", "down", "first", "last"):
        raise StoreError("bad_field")
    r = await _managed(actor, routine_id, change=True)
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w:
        order = [x["id"] for x in await _steps(w.db, routine_id)]
        if step_id not in order:
            raise StoreError("not_found", 404)           # the store's own check, under the lock, BEFORE the kernel is asked
        async with _asked_change(w, at[0], actor, r, routine_door.EDIT):
            i = order.index(step_id)
            order.pop(i)
            order.insert({"up": max(0, i - 1), "down": min(len(order), i + 1), "first": 0, "last": len(order)}[to], step_id)
            await _renumber(w.db, routine_id, order)
            steps = await _steps(w.db, routine_id)
        steps = [x for x in steps if not w.forgotten(x["text"])]   # the forget shield on the reply, as ``manageable_routines``
    _log("step_moved", member=r["user_id"], routine=routine_id)
    return steps


async def _renumber(db, routine_id: str, ids: list) -> None:
    for pos, sid in enumerate(ids, 1):
        await db.execute("UPDATE routine_steps SET position = ?, updated_at = ? WHERE id = ? AND routine_id = ?",
                         (pos, _iso(), sid, routine_id))


# -- pause (a sick day, a holiday) -------------------------------------------------------------------------------------------------
async def _pausable(actor: Optional[str], routine_id: str) -> dict:
    """Owner decision 2026-11-30: ANYONE IN THE HOUSEHOLD may pause (or resume) a routine for a sick day or a holiday: a member
    who is positively an adult or a child, for any routine. A guest, a named guest, an unknown voice and a member of unknown
    role may not (least access). ``not_found`` for a routine that does not exist."""
    if _guest(actor) or _is_guest_ref(actor) or await member_role(actor) is None:
        raise StoreError("not_allowed", 403)
    async with _db() as db:
        r = await _load(db, routine_id)
    if r is None:
        raise StoreError("not_found", 404)
    return r


async def pausable_routines(actor: Optional[str], subject: str) -> list[dict]:
    """``subject``'s routines, for a household member about to pause one by its name ("pause Sam's morning routine"): ids, names
    and moments only (a name naming an entity the actor or subject forgot is withheld). Nobody else gets anything."""
    if _guest(actor) or _is_guest_ref(actor) or await member_role(actor) is None:
        return []
    async with _db() as db:
        rows = await _rows(db, f"SELECT {', '.join(_R_COLS)} FROM routines WHERE deleted = 0 AND user_id = ? ORDER BY created_at",
                           (subject,))
    return [r for r in (_routine(x) for x in rows) if not await names_forgotten({actor, subject}, r["name"])]


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def pause_routine(actor: str, routine_id: str, start: date, end: Optional[date] = None) -> dict:
    """Pause ``start``..``end`` (inclusive; default one day; today or later; at most ``MAX_PAUSE_DAYS``). Each day the routine
    runs becomes a CLOSED day (``close_reason='paused'``): nothing on it is ticked and nothing on it is ever counted ``missed``.
    A day not yet copied gets no lines; on one already copied, every line still to do (pending or snoozed) becomes ``paused``:
    not to do, never ticked, and how a reader tells the day is paused from the lines it already holds (no extra read on main's
    start path). Ticked lines are history and stay as they are. Anyone in the household (``_pausable``; the
    kernel asks ``routine.pause``)."""
    at = _at()
    end = end or start
    today = household_today()
    if start < today or end < start:
        raise StoreError("past_day")
    if (end - start).days + 1 > MAX_PAUSE_DAYS:
        raise StoreError("too_long")
    r = await _pausable(actor, routine_id)
    days, now = [], _iso()
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.PAUSE):
        day = start
        while day <= end:
            if runs_on(r, day):
                did = _day_id(routine_id, day)
                await w.db.execute("INSERT INTO routine_days (id, routine_id, user_id, day, snapshot_at, closed_at, close_reason, "
                                   "created_at) VALUES (?, ?, ?, ?, ?, ?, 'paused', ?) ON CONFLICT DO NOTHING",
                                   (did, routine_id, r["user_id"], day.isoformat(), now, now, now))
                await w.db.execute("UPDATE routine_days SET closed_at = ?, close_reason = 'paused' WHERE id = ? AND closed_at IS NULL",
                                   (now, did))
                # only a day that IS paused now (never one closed for another reason, e.g. settled at its end)
                await w.db.execute("UPDATE routine_day_steps SET state = 'paused', snooze_until = NULL, updated_at = ? "
                                   "WHERE day_id = ? AND state IN ('pending', 'snoozed') AND day_id IN "
                                   "(SELECT id FROM routine_days WHERE id = ? AND close_reason = 'paused')", (now, did, did))
                days.append(day.isoformat())
            day += timedelta(days=1)
    _log("paused", member=r["user_id"], routine=routine_id, days=len(days))
    return {"id": routine_id, "paused": days}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def resume_routine(actor: str, routine_id: str) -> dict:
    """End every pause from today on: an empty paused day is deleted (it is made again, fresh, on first need); a paused day that
    already held lines is opened again as it was, its ``paused`` lines to do again (``pending``)."""
    at = _at()
    r = await _pausable(actor, routine_id)
    today = household_today().isoformat()
    async with _asking(at[0]), _guarded_write(at[1], subject=r["user_id"], actors=(actor,)) as w, \
            _asked_change(w, at[0], actor, r, routine_door.PAUSE):
        rows = await _rows(w.db, "SELECT d.id, (SELECT COUNT(*) FROM routine_day_steps ds WHERE ds.day_id = d.id) FROM routine_days d "
                                 "WHERE d.routine_id = ? AND d.close_reason = 'paused' AND d.day >= ?", (routine_id, today))
        for did, n in rows:
            if int(n) == 0:
                await w.db.execute("DELETE FROM routine_days WHERE id = ?", (did,))
            else:
                await w.db.execute("UPDATE routine_days SET closed_at = NULL, close_reason = NULL WHERE id = ?", (did,))
                await w.db.execute("UPDATE routine_day_steps SET state = 'pending', updated_at = ? WHERE day_id = ? AND state = 'paused'",
                                   (_iso(), did))
    _log("resumed", member=r["user_id"], routine=routine_id, days=len(rows))
    return {"id": routine_id, "resumed": len(rows)}


async def paused_on(viewer: Optional[str], routine_id: str, day: Optional[date] = None) -> bool:
    """Is ``day`` (default today) a paused day of a routine ``viewer`` may see or manage? (False for one they may not.) Callers ask
    it only on their own paths (a day showing nothing to do, the card), never on main's."""
    day = day or household_today()
    async with _db() as db:
        r = await _load(db, routine_id)
        rows = await _rows(db, "SELECT 1 FROM routine_days WHERE id = ? AND close_reason = 'paused'", (_day_id(routine_id, day),))
    return bool(rows) and r is not None and (can_see(r, viewer) or await can_manage(r, viewer))


# -- day copies --------------------------------------------------------------------------------------------------------------------
def _day_id(routine_id: str, day: date) -> str:
    return f"{routine_id}:{day.isoformat()}"


async def _ensure_day(w, r: dict, day: date, today: date) -> str:
    """The (routine, day) row, made if missing (deterministic id + ON CONFLICT: two racing callers make ONE). Template steps are
    copied in once the day has come; earlier days of the routine still open are settled (``missed``) on the way. Runs INSIDE the
    caller's ``_guarded_write``: the template is read and copied under the same gate and transaction the erasers take, so an entity
    erase lands wholly before the read (nothing to copy) or wholly after the copy (and erases it); a line naming a forgotten entity
    is never copied (the shield)."""
    db = w.db
    did, now = _day_id(r["id"], day), _iso()
    await db.execute("INSERT INTO routine_days (id, routine_id, user_id, day, created_at) VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT DO NOTHING", (did, r["id"], r["user_id"], day.isoformat(), now))
    if day <= today:
        snap = await _rows(db, "SELECT snapshot_at FROM routine_days WHERE id = ?", (did,))
        if snap and snap[0][0] is None:
            for s in await _steps(db, r["id"]):
                if w.forgotten(s["text"]):
                    continue
                await db.execute(
                    "INSERT INTO routine_day_steps (id, day_id, step_id, origin, text, kind, position, state, prompts, created_via, "
                    "created_at, updated_at) VALUES (?, ?, ?, 'template', ?, ?, ?, 'pending', 0, NULL, ?, ?) ON CONFLICT DO NOTHING",
                    (f"{did}:{s['id']}", did, s["id"], s["text"], s["kind"], s["position"], now, now))
            await db.execute("UPDATE routine_days SET snapshot_at = ? WHERE id = ? AND snapshot_at IS NULL", (now, did))
        await _settle_before(db, r, day)
    return did


async def _settle_before(db, r: dict, day: date) -> None:
    """Close the routine's earlier open days: every line still pending there is ``missed`` (logged), the day is closed."""
    for (did,) in await _rows(db, "SELECT id FROM routine_days WHERE routine_id = ? AND day < ? AND closed_at IS NULL "
                                  "AND snapshot_at IS NOT NULL", (r["id"], day.isoformat())):
        for kind, n in await _rows(db, "SELECT kind, COUNT(*) FROM routine_day_steps WHERE day_id = ? AND state IN ('pending', 'snoozed') "
                                       "GROUP BY kind", (did,)):
            _log("missed", kind=kind, member=r["user_id"], routine=r["id"], n=int(n))
        await db.execute("UPDATE routine_days SET closed_at = ?, close_reason = 'window_end' WHERE id = ? AND closed_at IS NULL",
                         (_iso(), did))


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def day_copy(viewer: Optional[str], routine_id: str, day: Optional[date] = None, *, now: Optional[datetime] = None) -> Optional[dict]:
    """``viewer``'s view of one routine's copy for ``day`` (default today), made on first need. None = not visible / not found / the
    routine does not run that day / its name names a forgotten entity. ``{"routine", "day", "day_id", "steps": [...]}``, steps in
    order with their states; a line naming a forgotten entity is withheld (the shield on read: callers speak these lines)."""
    seen = _start()
    today = household_today(now)
    day = day or today
    async with _db() as db:
        r = await _load(db, routine_id)
        # A day no longer on the schedule (its days were changed, ``set_days``) still shows a copy made before the change: what
        # was copied, and ticked, is history. Read only when the day is off the schedule, so a day that runs adds nothing to
        # main's statements; an empty paused day (no ``snapshot_at``) is not a copy and is never copied now.
        copied = r is not None and not runs_on(r, day) and bool(await _rows(
            db, "SELECT 1 FROM routine_days WHERE id = ? AND snapshot_at IS NOT NULL", (_day_id(routine_id, day),)))
    if r is None or not can_see(r, viewer) or not r["enabled"] or not (copied or runs_on(r, day)):
        return None
    try:
        async with _guarded_write(seen, subject=r["user_id"], actors=(viewer,)) as w:
            r = await _load(w.db, routine_id)
            if r is None or w.forgotten(r["name"]):
                return None                               # gone, or named for a forgotten entity whose erase is still pending
            did = await _ensure_day(w, r, day, today)
            rows = await _rows(w.db, f"SELECT {', '.join(_DS_COLS)} FROM routine_day_steps WHERE day_id = ? ORDER BY position",
                               (did,))
            # the shield on READ too: every caller (the voice tier, the card) speaks or shows these lines, so a line naming a
            # forgotten entity is withheld even while its erase is still pending (checked against the marks re-read under the lock)
            rows = [x for x in rows if not w.forgotten(x[_DS_COLS.index("text")])]
    except StoreError as exc:
        if exc.code == "erased":
            return None                                   # the subject or the viewer is being forgotten: nothing to show
        raise
    steps = [dict(zip(_DS_COLS, x)) for x in rows]
    for s in steps:
        s["today_only"] = s["origin"] == "one_off"
    return {"routine": r, "day": day.isoformat(), "day_id": did, "steps": steps}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def add_one_off(actor: str, routine_id: str, day: date, text: str, *, kind: str = "take_with", created_via: str = "voice",
                      now: Optional[datetime] = None) -> dict:
    """One extra line on ONE day's copy ("take the drill", tomorrow's morning). Refused for a past day, a day the routine does not run,
    a medicine kind (a medicine line is a template step, never a one-off), or someone who may not edit the routine."""
    stamps_at = routine_door.stamps_now()
    seen = _start()
    _check_text(text)
    if kind not in ONE_OFF_KINDS:
        raise StoreError("bad_kind")
    today = household_today(now)
    if day < today:
        raise StoreError("past_day")
    async with _db() as db:
        r = await _load(db, routine_id)
    if r is None or not can_see(r, actor):
        raise StoreError("not_found", 404)
    if not can_edit(r, actor):
        raise StoreError("not_allowed", 403)
    if not r["enabled"] or not runs_on(r, day):
        raise StoreError("not_that_day")
    stamp = _iso()
    async with _held_logs(stamps_at), _asking(stamps_at), _guarded_write(seen, subject=r["user_id"], actors=(actor,), texts=(text,)) as w:
        if await _load(w.db, routine_id) is None:
            raise StoreError("not_found", 404)
        # Main's order with the door on or off: the day copy is made, then its checks. The kernel is asked after the checks
        # and right before the one-off's own row; a refusal there raises out of the write gate, which rolls the day copy back
        # (and _held_logs drops the "missed" lines that copy logged).
        did = await _ensure_day(w, r, day, today)
        closed = await _rows(w.db, "SELECT closed_at FROM routine_days WHERE id = ?", (did,))
        if closed and closed[0][0] is not None:
            raise StoreError("day_closed", 409)
        n = (await _rows(w.db, "SELECT COUNT(*) FROM routine_day_steps WHERE day_id = ? AND origin = 'one_off'", (did,)))[0][0]
        if int(n) >= MAX_STEPS:
            raise StoreError("too_many_steps")
        asked = await routine_door.ask(routine_door.add(r), actor, routine_id, owner=r["user_id"],
                                       household=r["visibility"] == "family", stamps_at=stamps_at)   # after the store's own checks
        dsid = f"{did}:o{uuid.uuid4().hex[:12]}"
        async with kernel_door.reported(asked):
            await w.db.execute(
                "INSERT INTO routine_day_steps (id, day_id, step_id, origin, text, kind, position, state, prompts, created_via, "
                "created_at, updated_at) VALUES (?, ?, NULL, 'one_off', ?, ?, ?, 'pending', 0, ?, ?, ?)",
                (dsid, did, text, kind, ONE_OFF_BASE + int(n) + 1, created_via, stamp, stamp))
    _log("one_off", kind=kind, member=r["user_id"], routine=routine_id,
         via=created_via if created_via in ("voice", "chat", "card", "panel", "shadow") else "-")   # fixed codes only
    return {"id": dsid, "day_id": did, "day": day.isoformat(), "text": text, "kind": kind}


# -- the walk: what Zoe just named -------------------------------------------------------------------------------------------------
@dataclass
class Named:
    member: str
    day_step_id: str
    at: float


_NAMED: "OrderedDict[str, Named]" = OrderedDict()      # session -> the step Zoe named last
_LAST: "OrderedDict[str, tuple]" = OrderedDict()       # session -> (day_step_id, member, at, previous state) of the last said change
_MAX_SESSIONS = 1024


def _mono() -> float:
    return time.monotonic()


def _bounded(d: OrderedDict, key: str, value) -> None:
    d[key] = value
    d.move_to_end(key)
    while len(d) > _MAX_SESSIONS:
        d.popitem(last=False)


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def note_named(session_id: str, member: str, day_step_id: str) -> Optional[str]:
    """Zoe's reply is about to name ``day_step_id`` to ``member`` in ``session_id``: the ONLY step a bare "done" can now tick, for
    ``WALK_S``. Counts the prompt (``prompts`` + 1, ``event=prompted``). Returns the line's text AS IT IS NOW - re-read under the
    gate, and None (nothing named) when the line is gone, settled or names a forgotten entity: the caller speaks only what this
    returns, never the text it read earlier."""
    _prune_walks()
    if not session_id or not member:
        return None
    seen = _start()
    async with _db() as db:
        rows = await _rows(db, "SELECT ds.kind, d.routine_id, d.user_id FROM routine_day_steps ds JOIN routine_days d ON d.id = ds.day_id "
                               "WHERE ds.id = ?", (day_step_id,))
        r = await _load(db, rows[0][1]) if rows else None
    if r is None or not can_see(r, member):
        close_walk(session_id, keep_last=True)            # missing and not-yours are the same answer: no text, no counter
        return None
    try:
        async with _guarded_write(seen, subject=rows[0][2], actors=(member,)) as w:
            now = await _rows(w.db, "SELECT ds.text, ds.state, d.closed_at FROM routine_day_steps ds JOIN routine_days d "
                                    "ON d.id = ds.day_id WHERE ds.id = ?", (day_step_id,))
            if not now or now[0][1] not in ("pending", "snoozed") or now[0][2] is not None or w.forgotten(now[0][0]):
                close_walk(session_id, keep_last=True)
                return None
            await w.db.execute("UPDATE routine_day_steps SET prompts = prompts + 1, last_prompt_at = ? WHERE id = ?",
                               (_iso(), day_step_id))
    except StoreError:
        close_walk(session_id, keep_last=True)            # erased meanwhile: nothing is counted and nothing stays named
        return None
    _bounded(_NAMED, session_id, Named(member, day_step_id, _mono()))
    _log("prompted", kind=rows[0][0], member=rows[0][2], routine=rows[0][1])
    return now[0][0]


def named_step(session_id: str, member: str) -> Optional[str]:
    """The step a bare reply in this session may act on: named within ``WALK_S``, to this same member. Else None."""
    _prune_walks()
    n = _NAMED.get(session_id or "")
    if n is None or n.member != member or _mono() - n.at > WALK_S:
        return None
    parts = n.day_step_id.split(":")
    if len(parts) < 2 or parts[1] != household_today().isoformat():
        return None                                       # named on another household day (a walk across midnight): stale
    return n.day_step_id


def walk_entry(session_id: str) -> Optional["Named"]:
    """The session's current walk entry (identity only: a caller compares it before / after a turn to see whether that turn named a
    step)."""
    return _NAMED.get(session_id or "")


def walk_open(session_id: str, member: str) -> bool:
    return named_step(session_id, member) is not None


def close_walk(session_id: str, *, keep_last: bool = False) -> None:
    """End the session's walk: the named step AND (unless ``keep_last``, used only by the turn that made the change) the last said
    change, so "untick that" after any other turn changes nothing."""
    _NAMED.pop(session_id or "", None)
    if not keep_last:
        _LAST.pop(session_id or "", None)


def drop_last(session_id: str) -> None:
    _LAST.pop(session_id or "", None)


def last_entry(session_id: str):
    """The session's last said change (identity only: the tier compares it before / after a turn)."""
    return _LAST.get(session_id or "")


async def _apply(ds_id: str, action: str, actor: Optional[str], *, via: str, verified: bool, carer: bool = False,
                 recognised_only: bool = False) -> dict:
    """Change one day line: done | skip | snooze (from pending / snoozed) or undo (back to pending). Every visibility and medicine
    rule is checked HERE, so neither the voice tier nor a card route can skip them. A closed day is settled: nothing on it changes
    (``day_closed``). The write is gated on the SUBJECT's and the ACTOR's erasure (``_guarded_write``)."""
    stamps_at = routine_door.stamps_now()
    seen = _start()
    async with _db() as db:
        rows = await _rows(db, "SELECT ds.state, ds.kind, d.routine_id, d.closed_at FROM routine_day_steps ds "
                               "JOIN routine_days d ON d.id = ds.day_id WHERE ds.id = ?", (ds_id,))
        r = await _load(db, rows[0][2]) if rows else None
    # ``carer`` (off for every existing caller, so their path is main's): a RECOGNISED member ticking a line of someone else's
    # routine (``may_tick_for``, owner decisions 2026-11-30). Asked only when the plain rule would refuse.
    for_child = False
    if carer and rows and r is not None and actor != r["user_id"] and verified:
        for_child = await may_tick_for(actor, r, rows[0][1])
    if not rows or r is None or not (can_see(r, actor) or for_child):
        raise StoreError("not_found", 404)
    state, kind = rows[0][0], rows[0][1]
    if rows[0][3] is not None:
        raise StoreError("day_closed", 409)
    refusal = can_tick(r, kind, actor, verified=verified)
    if refusal in ("not_the_subject", "unverified") and for_child:
        refusal = None                                       # a recognised member or carer, an ORDINARY line (never medicine)
    if refusal is None and recognised_only and not verified:
        # ``recognised_only`` (the voice tier, which runs only with ``ZOE_ROUTINES`` on; off for every main caller): owner
        # 2026-11-30, acting on a routine is for anyone RECOGNISED. An unverified voice hears answers and changes nothing, an
        # ordinary line included. No read is added: main's recorded statements are unchanged for every main caller.
        refusal = "unverified"
    if refusal:
        _log("refused", kind=kind, via=via, verified=verified, member=r["user_id"], routine=r["id"], reason=refusal)
        raise StoreError(refusal, 403)
    if action == "undo":
        if state not in ("done", "skipped", "snoozed"):
            raise StoreError("nothing_to_undo", 409)
        new = "pending"
    else:
        if state not in ("pending", "snoozed"):
            raise StoreError("already_" + state, 409)
        new = {"done": "done", "skip": "skipped", "snooze": "snoozed"}.get(action)
        if new is None:
            raise StoreError("bad_action")
    until = _iso(_now_utc() + timedelta(minutes=SNOOZE_MIN)) if new == "snoozed" else None
    known = None if new == "pending" else via
    async with _guarded_write(seen, subject=r["user_id"], actors=(actor,)) as w:
        cur = await w.db.execute(
            "UPDATE routine_day_steps SET state = ?, snooze_until = ?, known_by = ?, actor_user_id = ?, verified = ?, updated_at = ? "
            "WHERE id = ? AND state = ? AND day_id IN (SELECT id FROM routine_days WHERE closed_at IS NULL)",
            (new, until, known, None if _guest(actor) else actor, int(bool(verified)), _iso(), ds_id, state))
        if int(getattr(cur, "rowcount", 1) or 0) == 0:
            raise StoreError("changed_meanwhile", 409)       # a tap and a voice raced (or the day closed): never a double act
    routine_door.told(new, actor, r, stamps_at)              # made first, told afterwards (ZOE_OS_ROUTINES=kernel; off: nothing)
    event = {"done": "ticked", "skipped": "skipped", "snoozed": "snoozed", "pending": "undo"}[new]
    _log(event, kind=kind, via=via, verified=verified, member=r["user_id"], routine=r["id"],
         **({"was": state} if new == "pending" else {}))
    return {"id": ds_id, "state": new, "previous": state, "kind": kind, "routine_id": r["id"]}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def act_said(session_id: str, member: str, action: str, *, verified: bool, recognised_only: bool = False) -> dict:
    """A bare spoken reply ("done" / "skip" / "later") inside a walk: acts on the step Zoe JUST named, nothing else. No step was
    named (or it was > ``WALK_S`` ago, another person, another session) = ``StoreError("nothing_named")``: nothing is ticked."""
    ds_id = named_step(session_id, member)
    if ds_id is None:
        raise StoreError("nothing_named", 409)
    out = await _apply(ds_id, action, member, via="said", verified=verified, recognised_only=recognised_only)
    _bounded(_LAST, session_id, (ds_id, member, _mono(), out["previous"]))
    close_walk(session_id, keep_last=True)              # this change is what "untick that" on the NEXT turn may undo
    return out


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def undo_said(session_id: str, member: str, *, verified: bool, recognised_only: bool = False) -> dict:
    """"No, I haven't" / "untick that" right after a said change: put that one line back. ``quick=1`` = within ``QUICK_UNDO_S``."""
    last = _LAST.get(session_id or "")
    if last is None or last[1] != member or _mono() - last[2] > WALK_S:
        raise StoreError("nothing_to_undo", 409)
    out = await _apply(last[0], "undo", member, via="said", verified=verified, recognised_only=recognised_only)
    _LAST.pop(session_id, None)
    out["text"] = await note_named(session_id, member, last[0])   # named again ONLY through note_named: its current text, or None
    logger.info("ROUTINE event=undo_window quick=%d", int(_mono() - last[2] <= QUICK_UNDO_S))
    return out


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def act_tapped(actor: Optional[str], day_step_id: str, action: str, *, verified: bool, carer: bool = False) -> dict:
    """A tap on a card row. ``actor`` None = a household tap at the panel (nobody identified). ``verified`` = the subject's own member
    session or voice session holds the card. ``carer``: the caller is RECOGNISED (``may_tick_for``: any household member, or the
    subject's carer, ticks an ORDINARY line of anyone's routine; a medicine line stays its verified subject's, as on main). The
    card route never passes ``actor`` None (owner 2026-11-30: the bare panel ticks nothing); main's household tap stays here."""
    return await _apply(day_step_id, action, actor, via="tapped", verified=verified, carer=carer)


async def _household_member(actor: Optional[str]) -> bool:
    """``actor`` is a member of the household (``member_role`` knows them: an adult or a child), never a guest principal or a
    named guest's ref."""
    if _guest(actor) or _is_guest_ref(actor):
        return False
    return await member_role(actor) is not None


async def may_tick_for(actor: Optional[str], routine: dict, kind: str) -> bool:
    """May a RECOGNISED ``actor`` (the caller has checked recognition) tick a line of ``kind`` on someone else's routine?

    Owner decision 2026-11-30, "I think we allowed it for anyone recognised with the future step of permissions in settings": any
    recognised member of the household (an adult or a child) ticks an ORDINARY line of anyone's routine. The subject's CARER (an
    active ``carer_grants`` row: a member or a recognised named guest) ticks as their grant's permissions say, which an admin
    chooses per carer (owner 2026-12-01: "It should just be based off permissions in settings"): ``tick_ordinary`` (default on)
    and ``tick_medicine`` (default off).

    A MEDICINE line is ticked for someone else ONLY by a carer whose grant has ``tick_medicine``; for everyone else it stays as on
    main (its subject, verified). A guest principal, an unknown voice and the bare panel never reach this (``actor`` None / a
    guest id)."""
    if not actor or _guest(actor) or actor == routine.get("user_id"):
        return False
    perms = await carer_permissions(actor, routine.get("user_id"))
    if kind == "medicine":
        return bool(perms and perms["tick_medicine"])        # only a carer an admin allowed it (default: no)
    if perms and perms["tick_ordinary"]:
        return True
    return await _household_member(actor)


# -- carer grants (alembic 0083): "this person is cared for by these people", set by an admin ------------------------------------
GUEST_REF = "person:"                                  # a named guest carer: ``person:<people id>`` (``named_guests.Guest.person_id``)


def _is_guest_ref(ref: Optional[str]) -> bool:
    return bool(ref) and str(ref).startswith(GUEST_REF)


def guest_ref(person_id: str) -> str:
    return GUEST_REF + str(person_id)


#: what a carer may do, chosen by an admin per grant (owner 2026-12-01: "It should just be based off permissions in settings");
#: the defaults are the default template (alembic 0084: an existing grant keeps what it allowed before)
CARER_PERMS = ("see_routines", "see_medicine", "tick_ordinary", "tick_medicine")
DEFAULT_CARER_PERMS = {"see_routines": True, "see_medicine": True, "tick_ordinary": True, "tick_medicine": False}
#: the relationship roles an admin sets between two people (owner 2026-12-01: "a permissions section with the ability to set a
#: carer, parent or guardian"), each with the template a new grant starts from; the admin adjusts each pair afterwards. A grant =
#: (person, role, cared-for, permissions), so the permissions work (#2739) can extend the same section to other areas.
ROLE_DEFAULTS = {
    "carer": DEFAULT_CARER_PERMS,
    "parent": {k: True for k in CARER_PERMS},
    "guardian": {k: True for k in CARER_PERMS},
}


async def carer_permissions(carer_ref: Optional[str], cared_for: Optional[str], *,
                            now: Optional[datetime] = None) -> Optional[dict]:
    """The ACTIVE grant's permissions (``CARER_PERMS`` -> bool), or None: no grant, expired (``expires_at`` NULL or later than now
    is active), or held by a carer Zoe no longer knows (``_carer_still_known``). Every carer check reads this, never a fixed
    rule. Unreadable = None (fail closed)."""
    if not carer_ref or not cared_for:
        return None
    try:
        async with _db() as db:
            rows = await _rows(db, "SELECT expires_at, " + ", ".join(CARER_PERMS) + " FROM carer_grants "
                                   "WHERE carer_ref = ? AND user_id = ?", (carer_ref, cared_for))
    except Exception:  # noqa: BLE001
        return None
    at = _iso(now)
    live = [x for x in rows if x[0] is None or str(x[0]) > at]
    if not live or not await _carer_still_known(carer_ref):
        return None
    return {k: bool(int(v or 0)) for k, v in zip(CARER_PERMS, live[0][1:])}


async def is_carer(carer_ref: Optional[str], cared_for: Optional[str], *, now: Optional[datetime] = None) -> bool:
    """An ACTIVE grant (``carer_permissions``), whatever it permits."""
    return await carer_permissions(carer_ref, cared_for, now=now) is not None


async def cared_for_by(carer_ref: Optional[str], *, now: Optional[datetime] = None) -> list[str]:
    """The members ``carer_ref`` holds an active grant for (sorted ids)."""
    if not carer_ref:
        return []
    try:
        async with _db() as db:
            rows = await _rows(db, "SELECT user_id, expires_at FROM carer_grants WHERE carer_ref = ?", (carer_ref,))
    except Exception:  # noqa: BLE001
        return []
    at = _iso(now)
    live = sorted({c for c, e in rows if e is None or str(e) > at})
    return live if live and await _carer_still_known(carer_ref) else []


async def carer_grants(admin: str) -> list[dict]:
    """Every grant (an admin's settings view). ``StoreError`` for anyone else."""
    await _require_admin(admin)
    async with _db() as db:
        rows = await _rows(db, "SELECT id, user_id, carer_kind, carer_ref, created_at, expires_at, role, " + ", ".join(CARER_PERMS) +
                               " FROM carer_grants ORDER BY created_at")
    head = ("id", "cared_for", "carer_kind", "carer_ref", "created_at", "expires_at", "role")
    return [{**dict(zip(head, r[:7])), "permissions": {k: bool(int(v or 0)) for k, v in zip(CARER_PERMS, r[7:])}} for r in rows]


async def carer_people(admin: str) -> dict:
    """Whom an admin may pick, never typed (the Permissions section): ``{"members": [{"id", "name"}], "guests": [{"id": people
    id, "name"}]}``. Members from ``users`` (identity, not a memory; guest principals left out); named guests from
    ``named_guests.kept_guests`` (none if that cannot be read: fail closed, members still listed). ``StoreError`` for anyone
    but an admin."""
    await _require_admin(admin)
    async with _db() as db:
        rows = await _rows(db, "SELECT id, name FROM users ORDER BY name, id")
    members = [{"id": uid, "name": str(name or "").strip() or uid} for uid, name in rows
               if not _guest(uid) and await member_role(uid) is not None]
    try:
        import named_guests

        guests = await named_guests.kept_guests()
    except Exception:  # noqa: BLE001
        guests = []
    return {"members": members, "guests": guests}


def _carer_perms(given: Optional[dict], base: dict) -> dict:
    """``base`` with the admin's choices from ``given`` (only ``CARER_PERMS`` keys, each a bool); anything else is ``bad_field``."""
    out = dict(base)
    for k, v in (given or {}).items():
        if k not in CARER_PERMS or not isinstance(v, bool):
            raise StoreError("bad_field")
        out[k] = v
    return out


async def _require_admin(actor: Optional[str]) -> None:
    import auth

    if _guest(actor) or _is_guest_ref(actor):
        raise StoreError("admins_only", 403)
    try:
        async with _db() as db:
            rows = await _rows(db, "SELECT role FROM auth_users WHERE user_id = ?", (actor,))
    except Exception:  # noqa: BLE001
        raise StoreError("admins_only", 403) from None
    if not rows or not auth.is_admin_role(rows[0][0]):
        raise StoreError("admins_only", 403)


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def grant_carer(admin: str, cared_for: str, carer_ref: str, *, expires_at: Optional[datetime] = None,
                      permissions: Optional[dict] = None, role: str = "carer") -> dict:
    """An admin sets ``carer_ref`` (a member id, or ``guest_ref(people id)`` for a named guest) as a carer of ``cared_for``. One
    grant per pair (a second replaces the first's expiry). ``expires_at`` None = until revoked (the spoken, time-limited hand-over
    is deferred; the column is ready for it). ``role``: carer | parent | guardian (``ROLE_DEFAULTS``); ``permissions``: the
    admin's choices (``CARER_PERMS``), the rest the role's template. Not yet behind a kernel door: the permissions work owns
    that (design note)."""
    seen = _start()
    await _require_admin(admin)
    if role not in ROLE_DEFAULTS:
        raise StoreError("bad_field")
    perms = _carer_perms(permissions, ROLE_DEFAULTS[role])
    if _guest(cared_for) or _is_guest_ref(cared_for) or not carer_ref or carer_ref == cared_for or _guest(carer_ref):
        raise StoreError("bad_field")
    kind = "guest" if _is_guest_ref(carer_ref) else "member"
    until = _iso(expires_at) if expires_at else None
    if until is not None and until <= _iso():
        raise StoreError("past_day")
    gid, now = str(uuid.uuid4()), _iso()
    async with _guarded_write(seen, subject=cared_for, actors=(admin, *(() if kind == "guest" else (carer_ref,)))) as w:
        await w.db.execute("DELETE FROM carer_grants WHERE user_id = ? AND carer_ref = ?", (cared_for, carer_ref))
        await w.db.execute("INSERT INTO carer_grants (id, user_id, carer_kind, carer_ref, granted_by, created_at, expires_at, role, "
                           + ", ".join(CARER_PERMS) + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (gid, cared_for, kind, carer_ref, admin, now, until, role, *(int(perms[k]) for k in CARER_PERMS)))
    _log("carer_granted", member=cared_for, kind=kind)
    return {"id": gid, "cared_for": cared_for, "carer_kind": kind, "carer_ref": carer_ref, "expires_at": until, "role": role,
            "permissions": perms}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def set_carer_permissions(admin: str, grant_id: str, permissions: dict) -> dict:
    """An admin changes what one carer may do (any of ``CARER_PERMS``; the others stay as they are). At once: every check reads
    the grant on its next use."""
    seen = _start()
    await _require_admin(admin)
    change = _carer_perms(permissions, {})              # only the permissions the admin changed (anything else: bad_field)
    if not change:
        raise StoreError("bad_field")
    async with _db() as db:
        rows = await _rows(db, "SELECT user_id FROM carer_grants WHERE id = ?", (grant_id,))
    if not rows:
        raise StoreError("not_found", 404)
    # Read and write INSIDE the gate, and write ONLY the changed columns: two overlapping changes never put back a permission
    # the other one turned off (review of d910af2b: a read-all-then-write-all could re-grant tick_medicine).
    async with _guarded_write(seen, subject=rows[0][0], actors=(admin,)) as w:
        cur = await w.db.execute("UPDATE carer_grants SET " + ", ".join(f"{k} = ?" for k in change) + " WHERE id = ?",
                                 (*(int(v) for v in change.values()), grant_id))
        now = await _rows(w.db, "SELECT " + ", ".join(CARER_PERMS) + " FROM carer_grants WHERE id = ?", (grant_id,))
        if not now or int(getattr(cur, "rowcount", 1) or 0) == 0:
            raise StoreError("not_found", 404)
    _log("carer_permissions_set", member=rows[0][0])
    return {"id": grant_id, "permissions": {k: bool(int(v or 0)) for k, v in zip(CARER_PERMS, now[0])}}


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def revoke_carer(admin: str, grant_id: str) -> dict:
    seen = _start()
    await _require_admin(admin)
    async with _db() as db:
        rows = await _rows(db, "SELECT user_id FROM carer_grants WHERE id = ?", (grant_id,))
    if not rows:
        raise StoreError("not_found", 404)
    async with _guarded_write(seen, subject=rows[0][0], actors=(admin,)) as w:
        await w.db.execute("DELETE FROM carer_grants WHERE id = ?", (grant_id,))
    _log("carer_revoked", member=rows[0][0])
    return {"id": grant_id, "revoked": True}


async def _carer_still_known(carer_ref: str) -> bool:
    """Is the carer a grant names still someone Zoe knows? A member: still on the household roster (``member_role`` answers). A
    named guest (``person:<people id>``): their person is still kept (not deleted). A deleted person's leftover grant is INERT ON
    READ: deleting someone never writes here (owner, 2026-12-01: deleting someone does not rewrite routine history), so the grant
    row may stay, but it grants nothing. Unreadable = no (fail closed)."""
    if _is_guest_ref(carer_ref):
        try:
            async with _db() as db:
                rows = await _rows(db, "SELECT 1 FROM people WHERE id = ? AND (deleted = 0 OR deleted IS NULL)",
                                   (carer_ref[len(GUEST_REF):],))
        except Exception:  # noqa: BLE001
            return False
        return bool(rows)
    return await member_role(carer_ref) is not None


@kernel_door.scoped      # an entry point of the one writer: joins its caller's request scope, or opens its own
@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def act_for(actor: str, day_step_id: str, action: str = "done", *, verified: bool) -> dict:
    """A SPOKEN tick for someone else ("they've taken their tablets"): the carer path of ``_apply`` (``may_tick_for``), said."""
    return await _apply(day_step_id, action, actor, via="said", verified=verified, carer=True)


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def open_lines_for(actor: str, subject: str) -> list[dict]:
    """Today's lines still to do on ``subject``'s routines that ``actor`` may tick for them (``may_tick_for``), re-read under the
    gate and shielded: ``[{"id", "text", "kind", "seen"}]``. Used to find the one line a carer means; nothing is written but the
    copy. ``seen``: may ``actor`` SEE that routine (``can_see``, ``can_manage``, or the subject's carer)? A line they may tick but
    not see is matched only by its whole words and never spoken back (landing review of 110234a7)."""
    out = []
    perms = None
    for r in await list_routines(subject):
        if r["user_id"] != subject or not r.get("enabled", 1):
            continue
        d = await day_copy(subject, r["id"])
        if d is None or await names_forgotten({actor}, r["name"]):
            continue
        own = None
        for s in d["steps"]:
            if s["state"] in ("pending", "snoozed") and await may_tick_for(actor, r, s["kind"]) \
                    and not await names_forgotten({actor}, s["text"]):
                if own is None:
                    perms = perms if perms is not None else (await carer_permissions(actor, subject) or {})
                    own = can_see(r, actor) or await can_manage(r, actor)
                out.append({"id": s["id"], "text": s["text"], "kind": s["kind"], "seen": bool(own or _carer_sees(perms, s["kind"]))})
    return out


def _carer_sees(perms: Optional[dict], kind: str) -> bool:
    """Does a carer's grant let them SEE a line of ``kind``? (``see_routines``; a medicine line also needs ``see_medicine``.)"""
    return bool(perms and perms.get("see_routines") and (kind != "medicine" or perms.get("see_medicine")))


async def may_read_status(actor: Optional[str], subject: Optional[str], *, medicine: bool = False) -> bool:
    """May ``actor`` be told how ``subject`` is getting on (the status answers)? The same visibility ``status_for`` applies to a
    private routine: an adult managing a child's (``can_manage``), or the subject's carer, parent or guardian whose grant has
    ``see_routines`` (and ``see_medicine`` for a medicine question). Asked BEFORE anyone is chosen, listed or named (review of
    154923ef: a person the speaker may not see is never named). A subject's SHARED (household) routines are any member's to ask
    about, as ``can_see`` has them (review of d910af2b), never for a medicine question (a household routine holds no medicine)
    and only for what is shared (``status_for`` still shows nothing private). Reads only; no day copy is made."""
    if not actor or not subject or actor == subject or _guest(actor) or _guest(subject):
        return False
    perms = await carer_permissions(actor, subject)
    if perms and perms.get("see_routines") and (not medicine or perms.get("see_medicine")):
        return True
    if await member_role(actor) == "adult" and await member_role(subject) == "child":
        return True
    if medicine or _is_guest_ref(actor) or await member_role(actor) is None:
        return False
    try:
        async with _db() as db:
            shared = await _rows(db, "SELECT 1 FROM routines WHERE user_id = ? AND visibility = 'family' LIMIT 1", (subject,))
    except Exception:  # noqa: BLE001
        return False
    return bool(shared)


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it (it reaches day_copy's gate)
async def status_for(actor: Optional[str], subject: str) -> list[dict]:
    """Today's status of ``subject``'s routines that ``actor`` may SEE, READ ONLY. The subject's carer sees ALL of them, medicine
    included (owner decision 2026-12-01: "if someone is setup as a carer, they should be able to see all routines ... has dad
    taken his medication or is dad up yet"), as far as the grant's permissions allow (``see_routines``; medicine lines also
    ``see_medicine``); anyone else only what ``can_see`` / ``can_manage`` allow. Reading never grants a tick (``may_tick_for``).
    ``[{"name", "anchor", "paused", "medicine_visible", "steps": [{"text", "kind", "state"}]}]`` (a medicine line the speaker
    may not see is left out, and ``medicine_visible`` says so), shielded on read; nothing is written but the copy."""
    if not actor or _guest(actor) or actor == subject:
        return []
    perms = await carer_permissions(actor, subject) or {}
    out = []
    for r in await list_routines(subject):
        if r["user_id"] != subject or not r.get("enabled", 1):
            continue
        own = can_see(r, actor) or await can_manage(r, actor)
        if not (own or perms.get("see_routines")):
            continue
        d = await day_copy(subject, r["id"])
        if d is None or await names_forgotten({actor}, r["name"]):
            continue
        steps = [{"text": x["text"], "kind": x["kind"], "state": x["state"]} for x in d["steps"]
                 if (own or _carer_sees(perms, x["kind"])) and not await names_forgotten({actor}, x["text"])]
        out.append({"name": r["name"], "anchor": r["anchor"], "paused": await paused_on(subject, r["id"]), "steps": steps,
                    "medicine_visible": bool(own or perms.get("see_medicine"))})
    return out


def _prune_walks() -> None:
    """Walk entries older than ``WALK_S`` go on every write and read (ids and a member id only, never text)."""
    now = _mono()
    for k in [k for k, v in _NAMED.items() if now - v.at > WALK_S]:
        _NAMED.pop(k, None)
    for k in [k for k, v in _LAST.items() if now - v[2] > WALK_S]:
        _LAST.pop(k, None)


def _forget_caches(member: str) -> None:
    """Both erasers end here: the member's walk entries go, and the tier's listed lines (``routines_tier.forget_member``) - only if
    the tier was ever imported (it loads only with its flags on; looked up in ``sys.modules``, so no import and no cycle)."""
    import sys

    for k in [k for k, v in _NAMED.items() if v.member == member]:
        _NAMED.pop(k, None)
    for k in [k for k, v in _LAST.items() if v[1] == member]:
        _LAST.pop(k, None)
    tier = sys.modules.get("routines_tier")
    if tier is not None:
        tier.forget_member(member)
    if not enabled():
        # Flag off: no dialogue or card can exist (a flag change needs a restart, which empties both), so main's erasers make
        # no further call (landing review of f15fc096).
        return
    for name in ("routines_dialogue", "routines_card"):     # the managing dialogue (the words said until "yes"); the panel card
        mod = sys.modules.get(name)
        if mod is not None:
            mod.forget_member(member)


@entry   # takes the erase-gate snapshot FIRST, before anything is awaited; nested entries join it
async def live_lines(viewer: Optional[str], day_step_ids) -> list[dict]:
    """The day lines ``day_step_ids`` as they are NOW, for a reply about to SPEAK them: each re-read by id under its subject's gate
    and transaction (``_guarded_write``, the same gate the card's ``day_copy`` takes; nothing is written) and dropped when gone,
    not visible to ``viewer``, settled, on a closed day, or naming a forgotten entity. ``[{"id", "text"}]`` in the given order."""
    seen = _start()
    out = []
    for ds_id in day_step_ids:
        async with _db() as db:
            rows = await _rows(db, "SELECT d.routine_id FROM routine_day_steps ds JOIN routine_days d ON d.id = ds.day_id WHERE ds.id = ?",
                               (ds_id,))
            r = await _load(db, rows[0][0]) if rows else None
        if r is None or not can_see(r, viewer):
            continue
        try:
            async with _guarded_write(seen, subject=r["user_id"], actors=(viewer,)) as w:
                cur = await _rows(w.db, "SELECT ds.text, ds.state, d.closed_at FROM routine_day_steps ds JOIN routine_days d "
                                        "ON d.id = ds.day_id WHERE ds.id = ?", (ds_id,))
                keep = bool(cur) and cur[0][1] in ("pending", "snoozed") and cur[0][2] is None and not w.forgotten(cur[0][0])
        except StoreError:
            continue
        if keep:
            out.append({"id": ds_id, "text": cur[0][0]})
    return out


def reset_walks() -> None:
    _NAMED.clear()
    _LAST.clear()


# -- forget ------------------------------------------------------------------------------------------------------------------------
async def _delete_routines(db, ids: list[str]) -> int:
    n = 0
    for rid in ids:
        await db.execute("DELETE FROM routine_day_steps WHERE day_id IN (SELECT id FROM routine_days WHERE routine_id = ?)", (rid,))
        await db.execute("DELETE FROM routine_days WHERE routine_id = ?", (rid,))
        await db.execute("DELETE FROM routine_steps WHERE routine_id = ?", (rid,))
        cur = await db.execute("DELETE FROM routines WHERE id = ?", (rid,))
        n += int(getattr(cur, "rowcount", 0) or 0)
    return n


async def forget_user(user_id: str) -> int:
    """The member erase (``MemoryService.delete_user``), whatever the flag says: every routine the member is the subject of, with its
    steps, days and lines, deleted; the member blanked as the actor / creator on anyone else's. RAISES on a failure (fail closed)."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    try:
        async with _guarded_erase(uid, whole=True) as db:
            ids = [r[0] for r in await _rows(db, "SELECT id FROM routines WHERE user_id = ?", (uid,))]
            n = await _delete_routines(db, ids)
            await db.execute("DELETE FROM routine_day_steps WHERE day_id IN (SELECT id FROM routine_days WHERE user_id = ?)", (uid,))
            await db.execute("DELETE FROM routine_days WHERE user_id = ?", (uid,))
            await db.execute("UPDATE routine_day_steps SET actor_user_id = NULL WHERE actor_user_id = ?", (uid,))
            # The erased creator's id goes; the stored ``given`` flag (a yes/no, no identity) is left as it is. The routine, its
            # name and its steps STAY with their subject (owner, 2026-12-01: "think of something like a divorce and then one of the
            # parents accounts being deleted and loosing all the routines that they set up for the kids"): they are the subject's
            # now, not a forget leak.
            await db.execute("UPDATE routines SET created_by = user_id WHERE created_by = ?", (uid,))
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        logger.error("ROUTINE event=forget_failed error=%s", type(exc).__name__)
        raise
    _forget_caches(uid)
    logger.info("ROUTINE event=forget_user routines=%d", n)
    return n


async def erase_entity(user_id: str, rx: "re.Pattern[str]", *, strict: bool = False) -> int:
    """"Forget Dana": in the member's own routines, a routine whose NAME names the entity goes whole; a template step or a day line
    whose words name it is deleted. Counts only are logged. ``strict`` raises on a failure (the cascade's contract).

    Under the member's erase gate and advisory lock (``_guarded_erase``, no generation bump): a write in flight lands first and is
    erased here; one queued behind this sees the forgotten ledger (written by the forget BEFORE the cascade runs) and is refused."""
    try:
        n = 0
        async with _guarded_erase(user_id, whole=False) as db:
            mine = await _rows(db, "SELECT id, name FROM routines WHERE user_id = ?", (user_id,))
            n += await _delete_routines(db, [rid for rid, name in mine if rx.search(name or "")])
            keep = [rid for rid, name in mine if not rx.search(name or "")]
            for rid in keep:
                for sid, text in await _rows(db, "SELECT id, text FROM routine_steps WHERE routine_id = ?", (rid,)):
                    if rx.search(text or ""):
                        await db.execute("DELETE FROM routine_steps WHERE id = ?", (sid,))
                        n += 1
                for dsid, text in await _rows(db, "SELECT ds.id, ds.text FROM routine_day_steps ds JOIN routine_days d ON d.id = ds.day_id "
                                                  "WHERE d.routine_id = ?", (rid,)):
                    if rx.search(text or ""):
                        await db.execute("DELETE FROM routine_day_steps WHERE id = ?", (dsid,))
                        n += 1
        _forget_caches(user_id)                          # ids only, but nothing listed / named for the member survives a forget
        logger.info("ROUTINE event=erase_entity removed=%d", n)
        return n
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        logger.error("ROUTINE event=erase_entity_failed error=%s", type(exc).__name__)
        if strict:
            raise
        return 0
