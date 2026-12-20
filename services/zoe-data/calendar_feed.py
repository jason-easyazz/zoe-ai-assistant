"""calendar_feed - a member's read-only calendar subscription (an ICS feed), Stage 1 core: fetch seam, parse, reconcile.

Design: the Stage 1 design note of the 2026-11-13 gap audit (record ``docs/knowledge/connected-accounts.md``). Migration 0079.
Flag ``ZOE_CALENDAR_FEED`` = off (default) | shadow | on, read per call; nothing schedules a sync yet (the tick is a follow-up).

NO LINK, NO SECRET. A subscription address is a bearer credential and Zoe stores none until the credential vault lands (owner
decision). The engine never sees one: it is handed an injected ``Fetcher`` (later a separate broker process) that is given a
``FetchRequest`` (the account id, the last validators, the size cap) and returns a ``FetchResult`` (a status class, the bytes, the
new validators). ``account_secrets`` still refuses everything; no URL column exists.

THE FETCHER CONTRACT (the real fetcher is NOT in this module; it moves to the broker). The engine enforces only what it can see:
  * a hard, ENGINE-OWNED bound on every fetch (``FETCH_TIMEOUT_S``). An async fetch runs as its own task; at the bound the engine
    cancels it and ABANDONS it (never waits for the cancellation, so a fetcher that swallows ``CancelledError`` cannot hold the sync;
    the task is kept referenced and its eventual result or exception is retrieved and dropped). A sync fetcher runs in this module's
    own small thread pool (``MAX_FETCH_THREADS``), and at the bound the engine stops waiting. Either way the run is recorded failed
    (class ``network``, ``SyncReport.detail`` ``fetch_timeout``). Neither a thread nor a task that ignores cancellation can be
    killed, so a feed with a fetch still running is refused (``fetch_outstanding``, the fetcher is not called), at most
    ``MAX_FETCH_THREADS`` stuck calls can exist (more queue, and a queued one is cancelled at its bound), and while
    ``MAX_ABANDONED_FETCHES`` abandoned tasks are still running no new async fetch starts (``fetch_capacity``);
  * the size cap on the RESULT: the seam hands over bytes, so a body over ``max_bytes`` is refused (``quota`` / ``too_large``)
    whatever status came with it, before anything is parsed or written. Aborting AT the cap while reading belongs to the fetcher;
  * the fetcher's own text never reaches a log, a row or the report: a raised exception is logged by its type name only.
What the fetcher MUST do itself: stream the body and stop at ``FetchRequest.max_bytes``; use connect / read timeouts shorter than
``FETCH_TIMEOUT_S``; follow at most 3 redirects and re-check every hop; refuse loopback, link-local, private, multicast, reserved
and cloud-metadata addresses AFTER DNS resolution and connect to the address it checked (``agent_safety.assert_public_url`` plus a
pinned address), returning ``blocked``; and never put the address, host or a token in an exception, a log line or a result field.

* Fetch: conditional (ETag / Last-Modified go back to the fetcher); a 304, or a body whose sha256 equals the last good one, means
  everything unchanged and the parse is skipped. The engine re-checks the size cap (``ZOE_CALENDAR_FEED_MAX_BYTES``) and that the
  body is a calendar at all. A failure maps to an error CLASS plus a plain-words CODE (``connected_accounts.ERROR_CODES``) and an
  exponential backoff (30 min doubling to 6 h, never sooner than a 429's Retry-After).
* Parse: ``calendar_ical.parse_ics`` off the event loop (``proactive.scheduler.run_blocking``). Masters and overrides stay STORED rows
  (never expanded). Kept: what overlaps [today - 7 d, today + 400 d], a master whose rule reaches into it, and a master whose rule
  ``calendar_read`` cannot read (counted ``rrule_unsupported``; it would show once).
* Reconcile (``on``): one transaction per batch, each inside ``erase_gate.writing`` and ``connected_accounts.still_current`` - a
  false stops the run with that batch unwritten (erased / fenced). Idempotent ``connected_accounts.upsert_row`` keyed (calendar, UID,
  RECURRENCE-ID) with ``version_col="content_hash"``; attendees / alarms replaced only on created / updated; overrides linked to their
  master. No UID = skipped; a duplicate key keeps the highest SEQUENCE. Children and series links always use the id the upsert
  returns (the row actually stored), never a locally proposed one. ONE SYNC PER ACCOUNT at a time: a second sync of an account
  whose sync is still running returns at once (outcome ``skipped``, detail ``busy``; no run is recorded). The guard is held from
  the start of the sync to its end on every path; it never outlives the sync, because the fetch inside it is bounded: a fetch
  still running after the bound leaves the account in ``_outstanding`` instead, and the next sync is refused as
  ``fetch_outstanding`` (recorded) until that fetch returns.
* VISIBILITY CLAMP: an event's visibility is the MORE PRIVATE of its calendar's policy and its own CLASS (``parse_ics`` maps
  CLASS:PUBLIC to "family"); a provider never widens a private calendar to the household. A calendar this engine creates is
  ``personal``.
* FORGOTTEN PEOPLE: before any attendee write (create AND update) the member's forget ledger is applied with the forget cascade's
  own rule (``memory_forget_cascade.attendee_forgotten``): an attendee or organiser whose name or email names a forgotten person
  is written anonymous, as the cascade leaves it, so a re-sync never brings back what a forget scrubbed. Titles, descriptions,
  places and alarm text are stored as the provider sent them: the cascade does not scrub them on calendar rows either (owner
  decision: attendee names are scrubbed, titles kept). FAIL CLOSED: an unconfigured ledger refuses the sync before the fetch, and
  an unreadable one stops the write (``ledger_unavailable``); nothing is written unshielded.
* Remote deletes: a stored row whose key is absent from a complete fetch is hard-deleted with its attendees, alarms and anticipation
  offers; a row that left the window, or that the provider MOVED outside it, is "pruned" (never kept at its old time, never
  counted as a delete). MASS-DELETE GUARD: 0 events after some, or > 50 % and > 20 rows to delete = delete nothing, outcome
  partial / provider / ``suspect_empty``, and only a second consecutive identical body confirms it.
* FORGET SHIELD: every incoming key is checked against the member's ledger (``memory_forgotten.feed_item_hash``, strict) before it
  is written, inside the batch's erase-gate lock; a hit is skipped and counted ``suppressed``. FAIL CLOSED: an unconfigured or
  unreadable ledger refuses the sync (``ledger_unavailable``). ``forget_feed_event`` is NEVER refused (owner rule: a forget cannot
  be blocked): it always deletes. When the ledger entry cannot be made durable (unconfigured, or its write fails) it logs loud
  (no title, no UID), says so in its result (``FeedForget.permanent`` False, ``note`` = main's ``UNCONFIGURED_NOTE``), and keeps
  a LOCAL marker in the feed calendar's ``sync_cursor`` (``forgotten``: a SHA-256 of member + UID + recurrence id, never the UID
  or a title) that every later sync honours like the ledger, so the event stays gone after a restart too. ``_mark_success``
  carries the markers over every cursor rewrite. A forgotten RECURRENCE-ID override's original date is kept there too
  (``excluded``: SHA-256 of member + UID -> ISO dates, no words), so the master's rule never brings that occurrence back, even
  after the provider drops the override; it goes with the calendar (disconnect, member delete).
  Main has no retry for a ledger write; none is added here.
* ``shadow``: fetch, parse, count against the stored rows, write ``sync_runs`` only.
* ``disconnect_feed``: the fence (``connected_accounts.disconnect``), then the account's calendars, events, attendees, alarms and
  offers. Forget-me reaches the same rows through ``calendar_forget.forget_user`` / ``connected_accounts.forget_user``.

Logs carry the account id, counts, outcome, class and code ONLY: never a title, place, attendee, description, URL, host or body.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import hashlib
import inspect
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Union

import calendar_forget
import calendar_read
import calendar_service as cal
import connected_accounts as ca
import memory_forgotten
import user_erase_gate as erase_gate

logger = logging.getLogger(__name__)

FLAG = "ZOE_CALENDAR_FEED"
PROVIDER = "subscription"          # connected_accounts.provider of a feed account
SOURCE = "subscription"            # events.source / calendars.source of its rows (calendar_read.PROVIDER_SOURCES: read-only)
SCOPE = "calendar_feed"            # sync_runs.scope
FEED_CALENDAR_ID = "feed"          # calendars.source_calendar_id: one calendar per feed account (never the address or its hash)
DEFAULT_CALENDAR_VISIBILITY = "personal"
PARSER_VERSION = 1                 # a bump discards the stored validators: the next run is a full resync
WINDOW_PAST_DAYS = 7
WINDOW_FUTURE_DAYS = calendar_read.MAX_WINDOW_DAYS
BATCH = 200
GUARD_MIN_ROWS = 20
GUARD_RATIO = 0.5
FETCH_TIMEOUT_S = 45.0             # the engine's own bound on one fetch, whatever the fetcher does
MAX_FETCH_THREADS = 2              # the sync-fetcher pool: a bound on how many stuck calls can pile up
MAX_ABANDONED_FETCHES = 4          # async fetches abandoned at the bound and still running: a bound on how many can pile up
BACKOFF_BASE_S = 30 * 60
BACKOFF_MAX_S = 6 * 3600

#: a fetcher's status classes, and what each failure records: (error class, error code)
FETCH_STATUSES = ("ok", "not_modified", "unauthorized", "not_found", "rate_limited", "too_large", "network", "server_error",
                  "blocked")
_FAILURES = {
    "unauthorized": ("auth", "revoked_link"),
    "not_found": ("auth", "http_404"),
    "rate_limited": ("rate_limited", None),
    "too_large": ("quota", "too_large"),
    "network": ("network", None),
    "server_error": ("provider", None),
    "blocked": ("config", "ssrf_blocked"),
}
_PRIVACY = {"family": 0, "busy": 1, "personal": 2}
_BASE_COLS = ("title", "start_date", "start_time", "end_date", "end_time", "duration", "category", "location")
#: parsed 0052 columns the engine copies (identity, provenance and links are the engine's own)
_PARSED_EXTRA = ("description", "timezone", "end_timezone", "start_at", "end_at", "status", "transparency", "url",
                 "conference_url", "sequence", "rrule", "rdates", "exdates")


@dataclass(frozen=True)
class FetchRequest:
    account_id: str
    etag: Optional[str]
    last_modified: Optional[str]
    max_bytes: int


@dataclass(frozen=True)
class FetchResult:
    status: str                              # one of FETCH_STATUSES
    body: bytes = b""
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    content_type: Optional[str] = None
    retry_after_s: Optional[int] = None


#: given the request, returns the result (sync callables run in a worker thread; async ones are awaited)
Fetcher = Callable[[FetchRequest], Union[FetchResult, Awaitable[FetchResult]]]


@dataclass
class SyncReport:
    account_id: str
    mode: str
    outcome: str                             # skipped | ok | partial | error | fenced | erased
    error_class: Optional[str] = None
    error_code: Optional[str] = None
    counts: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)   # reason -> n (no_uid / out_of_window / duplicate); not persisted
    n_bytes: int = 0
    duration_ms: int = 0
    backoff_until: Optional[str] = None
    detail: Optional[str] = None                  # a fixed word (fetch_timeout / fetch_outstanding / fetch_capacity / busy); not
                                                  # persisted


class FetchTimeout(Exception):
    """The fetch did not finish inside the engine's bound."""


#: account ids with a fetch not yet finished: in flight, or abandoned at the bound and still running (a task that ignored its
#: cancellation, or a thread). Released when the last of them ends.
_outstanding: set = set()
_tasks: dict = {}                 # abandoned async fetch task -> account id (the strong reference that keeps it alive)
_threads: dict = {}               # sync fetch future still running -> account id
_inflight = 0                     # async fetches reserved a slot and not yet returned (they may still be abandoned into _tasks)
_lock = threading.Lock()          # thread callbacks touch these too
_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _fetch_pool() -> concurrent.futures.ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_FETCH_THREADS, thread_name_prefix="calendar-feed-fetch")
    return _pool


@dataclass(frozen=True)
class FeedForget:
    """``forget_feed_event``'s honest result. ``done``: the member's row (and its series) is gone. ``permanent``: the ledger entry is
    durable; False means only the calendar's local marker keeps it out, or a step of the forget's bookkeeping (marker, a forgotten
    override's date) could not be written (``note`` is main's fixed reply addition for that case)."""
    done: bool
    permanent: bool = True

    def __bool__(self) -> bool:
        return self.done

    @property
    def note(self) -> str:
        return "" if (self.permanent or not self.done) else memory_forgotten.UNCONFIGURED_NOTE


# -- flags and small helpers ------------------------------------------------------------------------------------------------------

def mode() -> str:
    from typed_env import flag

    return flag(FLAG)


def interval_minutes() -> int:
    from typed_env import flag

    return max(5, int(flag("ZOE_CALENDAR_FEED_INTERVAL_MIN")))


def max_bytes() -> int:
    from typed_env import flag

    return max(1, int(flag("ZOE_CALENDAR_FEED_MAX_BYTES")))


def is_due(last_finished_at: Optional[str], backoff_until: Optional[str], now: datetime) -> bool:
    """For the (follow-up) scheduler tick: past the interval since the last finish and past any backoff."""
    stamp = _iso(now)
    if backoff_until and backoff_until > stamp:
        return False
    return not last_finished_at or last_finished_at <= _iso(now - timedelta(minutes=interval_minutes()))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db():
    from db_compat import get_compat_db
    return get_compat_db()


def clamp_visibility(policy: Optional[str], event_visibility: Optional[str]) -> str:
    """The MORE PRIVATE of the calendar's policy and the event's own class; anything unknown counts as personal (fail closed)."""
    p = policy if policy in _PRIVACY else "personal"
    e = event_visibility if event_visibility in _PRIVACY else "personal"
    return p if _PRIVACY[p] >= _PRIVACY[e] else e


def backoff_seconds(failures: int, retry_after_s: Optional[int] = None) -> int:
    s = min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** max(0, failures - 1)))
    return max(s, int(retry_after_s or 0))


def _looks_like_calendar(body: bytes, content_type: Optional[str]) -> bool:
    if "html" in str(content_type or "").lower():
        return False
    head = body[:64].lstrip(b"\xef\xbb\xbf \t\r\n").upper()
    return head.startswith(b"BEGIN:VCALENDAR")


def _window(now: datetime) -> "tuple[date, date]":
    from time_utils import zoe_timezone

    today = now.astimezone(zoe_timezone()).date()
    return today - timedelta(days=WINDOW_PAST_DAYS), today + timedelta(days=WINDOW_FUTURE_DAYS)


def _d(raw: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(raw or "").strip()[:10])
    except ValueError:
        return None


def rrule_unsupported(row: dict) -> bool:
    raw = str(row.get("rrule") or "").strip()
    return bool(raw) and calendar_read._rule_with_bounds(raw)[0] is None


def in_window(row: dict, w0: date, w1: date) -> bool:
    """Does this stored or parsed row belong in the window? A series by any occurrence; an override also by its original date; a
    rule this module cannot read keeps its master once it has begun before the window ends."""
    d0 = _d(row.get("start_date"))
    if d0 is None:
        return False
    end = _d(row.get("end_date")) or d0
    rid = _d(row.get("recurrence_id"))
    if rid is not None and w0 <= rid <= w1:
        return True
    if calendar_read.is_recurring(row):
        if rrule_unsupported(row):
            return d0 <= w1
        span = max(0, (end - d0).days)
        return bool(calendar_read.occurrence_dates(row, w0 - timedelta(days=span), w1))
    return d0 <= w1 and end >= w0


def mass_delete_suspect(n_parsed: int, n_stored_in_window: int, n_delete: int) -> bool:
    """The mass-delete guard: a fetch that parses to 0 events while rows exist, or would delete more than half and more than 20."""
    if n_delete <= 0:
        return False
    return (n_parsed == 0 and n_stored_in_window > 0) or (n_delete > GUARD_MIN_ROWS and n_delete > GUARD_RATIO * n_stored_in_window)


def content_hash(values: dict, attendees: list, alarms: list) -> str:
    """sha256 of the normalised event + attendees + alarms. DTSTAMP is never parsed, so a re-export alone changes nothing."""
    payload = {"v": PARSER_VERSION, "event": values, "attendees": attendees, "alarms": alarms}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _key(uid: Any, rid: Any) -> "tuple[str, str]":
    return str(uid), str(rid or "")


# -- the plan: parsed feed -> the rows to keep (pure) ----------------------------------------------------------------------------

@dataclass
class _Item:
    key: "tuple[str, str]"
    values: dict
    attendees: list
    alarms: list
    hash: str


def plan(parsed: list, *, policy: str, w0: date, w1: date, report: SyncReport,
         outside: Optional[dict] = None) -> "dict[tuple[str, str], _Item]":
    """The kept items by key. Counts ``seen``, ``skipped`` (with reasons) and ``rrule_unsupported`` into ``report``. ``outside``
    receives the items the feed still carries that fall outside the window, by key (a stored copy of one is pruned: never kept at its
    old time)."""
    c, why = report.counts, report.skipped
    c["seen"] = len(parsed)
    best: dict = {}
    far: dict = {}
    for p in parsed:
        ev = p["event"]
        if not ev.get("external_uid"):
            why["no_uid"] = why.get("no_uid", 0) + 1
            continue
        target = best
        if not in_window(ev, w0, w1):
            why["out_of_window"] = why.get("out_of_window", 0) + 1
            target = far
        k = _key(ev["external_uid"], ev.get("recurrence_id"))
        if k in target:
            if target is best:
                why["duplicate"] = why.get("duplicate", 0) + 1
            if int(ev.get("sequence") or 0) < int(target[k]["event"].get("sequence") or 0):
                continue
        target[k] = p
    out = {k: _item(k, p, policy, c) for k, p in best.items()}
    if outside is not None:
        outside.update({k: _item(k, p, policy, None) for k, p in far.items() if k not in out})
    c["skipped"] = sum(why.values())
    return out


def _item(k: "tuple[str, str]", p: dict, policy: str, counts: Optional[dict]) -> _Item:
    ev = p["event"]
    values = {col: ev.get(col) for col in _BASE_COLS}
    values["all_day"] = 1 if ev.get("all_day") else 0
    for col in _PARSED_EXTRA:
        v = ev.get(col)
        values[col] = json.dumps(v) if col in ("rdates", "exdates") and v is not None else v
    values["visibility"] = clamp_visibility(policy, ev.get("visibility"))
    values["provider_updated_at"] = ev.get("provider_updated_at")
    values["category"] = values.get("category") or "general"
    if counts is not None and rrule_unsupported(ev):
        counts["rrule_unsupported"] = counts.get("rrule_unsupported", 0) + 1
    return _Item(k, values, p["attendees"], p["alarms"], content_hash(values, p["attendees"], p["alarms"]))


# -- the engine -------------------------------------------------------------------------------------------------------------------

async def _account(account_id: str) -> Optional[dict]:
    async with _db() as db:
        cur = await db.execute("SELECT user_id, provider, kind, status FROM connected_accounts WHERE id = ?", (account_id,))
        row = await cur.fetchone()
    if row is None:
        return None
    return {"user_id": str(row[0]), "provider": str(row[1]), "kind": str(row[2]), "status": str(row[3])}


async def _failures_since_success(account_id: str) -> int:
    """Failed runs of the account since its last good one (``sync_runs``; 0 when none). The run being recorded is still
    ``running``, so it is not counted."""
    async with _db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM sync_runs WHERE account_id = ? AND outcome = 'error' AND started_at >= COALESCE("
            "(SELECT MAX(started_at) FROM sync_runs WHERE account_id = ? AND outcome IN ('ok', 'partial')), '')",
            (account_id, account_id))
        row = await cur.fetchone()
    return int(row[0] or 0) if row else 0


async def _calendar(user_id: str, account_id: str) -> Optional[dict]:
    async with _db() as db:
        cur = await db.execute("SELECT id, default_visibility, sync_cursor, consecutive_failures FROM calendars "
                               "WHERE user_id = ? AND source = ? AND source_account_id = ?", (user_id, SOURCE, account_id))
        row = await cur.fetchone()
    if row is None:
        return None
    try:
        cursor = json.loads(row[2] or "{}")
    except (TypeError, ValueError):
        cursor = {}
    if not isinstance(cursor, dict):
        cursor = {}
    local = _markers(cursor)                       # the local forget markers outlive a parser bump; the validators do not
    if cursor.get("v") != PARSER_VERSION:
        cursor = {}
    return {"id": str(row[0]), "policy": str(row[1] or DEFAULT_CALENDAR_VISIBILITY), "cursor": cursor,
            "failures": int(row[3] or 0), "forgotten": local}


async def _stored(calendar_id: str, user_id: str) -> dict:
    """The feed owner's OWN synced rows in the calendar (what the reconcile may update or delete): another member's event in the
    same calendar is never read here, so a sync can never change or delete it."""
    async with _db() as db:
        cur = await db.execute("SELECT id, external_uid, recurrence_id, content_hash, start_date, end_date, rrule, recurring, "
                               "rdates, exdates, all_day FROM events WHERE calendar_id = ? AND user_id = ? "
                               "AND external_uid IS NOT NULL", (calendar_id, user_id))
        rows = await cur.fetchall()
    names = ("id", "external_uid", "recurrence_id", "content_hash", "start_date", "end_date", "rrule", "recurring", "rdates",
             "exdates", "all_day")
    out = {}
    for r in rows:
        d = dict(zip(names, tuple(r)))
        out[_key(d["external_uid"], d["recurrence_id"])] = d
    return out


class _Stop(Exception):
    def __init__(self, why: str):
        super().__init__(why)
        self.why = why                       # "erased" | "fenced" | "ledger"


async def _gated(run: ca.Run, step: Callable[[Any, frozenset], Awaitable[Any]], *, shield: bool = False) -> Any:
    """One write step: the member's erase gate, then ONE transaction that first checks the account generation. ``shield`` loads the
    member's forgotten set (strict) under the gate's lock, so a forget that landed before this step is honoured by it."""
    async with erase_gate.writing(run.user_id, run.scheduled_at) as live:
        if not live:
            raise _Stop("erased")
        wanted: frozenset = frozenset()
        if shield:
            try:
                wanted = await memory_forgotten.active_hashes(run.user_id, strict=True)
            except memory_forgotten.LedgerUnavailable:
                raise _Stop("ledger") from None
        async with _db() as db:
            async with db.transaction():
                if not await ca.still_current(db, run.account_id, run.generation):
                    raise _Stop("fenced")
                return await step(db, wanted)


def shield_attendees(user_id: str, wanted: frozenset, attendees: list) -> list:
    """The forget cascade's own attendee rule (``memory_forget_cascade.attendee_forgotten``) over the member's ledger: an attendee
    (the organiser included) whose name or email names a forgotten person is written ANONYMOUS, exactly as the cascade leaves it."""
    if not wanted:
        return attendees
    from memory_forget_cascade import attendee_forgotten

    rx = memory_forgotten.LedgerPattern(user_id, wanted)
    return [dict(a, display_name=None, email=None, person_id=None, person_link_source=None) if attendee_forgotten(rx, a) else a
            for a in attendees]


def _shielded(user_id: str, wanted: frozenset, key: "tuple[str, str]") -> bool:
    if not wanted:
        return False
    if memory_forgotten.feed_item_hash(user_id, key[0], key[1]) in wanted:
        return True
    return bool(key[1]) and memory_forgotten.feed_item_hash(user_id, key[0], None) in wanted   # the whole series was forgotten


LOCAL_FORGOTTEN = "forgotten"      # sync_cursor key: the local forget markers (see FORGET SHIELD)


def _local_mark(user_id: str, external_uid: str, recurrence_id: Optional[str]) -> str:
    """A forgotten feed event's local marker: SHA-256 of member, UID and recurrence id (no salt needed, never the UID itself)."""
    raw = "calendar_feed.forgotten" + chr(124) + str(user_id) + chr(124) + str(external_uid) + chr(124) + str(recurrence_id or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


LOCAL_EXCLUDED = "excluded"        # sync_cursor key: {sha256(member, UID): [dates]} of forgotten overrides' original occurrences


def _excluded(cursor: Any) -> dict:
    got = cursor.get(LOCAL_EXCLUDED) if isinstance(cursor, dict) else None
    if not isinstance(got, dict):
        return {}
    return {str(k): sorted({str(x) for x in v}) for k, v in got.items() if isinstance(v, list)}


def _markers(cursor: Any) -> frozenset:
    got = cursor.get(LOCAL_FORGOTTEN) if isinstance(cursor, dict) else None
    return frozenset(str(x) for x in got) if isinstance(got, list) else frozenset()


def _locally_forgotten(user_id: str, local: frozenset, key: "tuple[str, str]") -> bool:
    if not local:
        return False
    if _local_mark(user_id, key[0], key[1]) in local:
        return True
    return bool(key[1]) and _local_mark(user_id, key[0], None) in local   # the whole series was forgotten


async def _markers_on(db, calendar_id: str) -> frozenset:
    """The calendar's local forget markers, read on the caller's connection (inside its transaction)."""
    cur = await db.execute("SELECT sync_cursor FROM calendars WHERE id = ?", (calendar_id,))
    row = await cur.fetchone()
    try:
        return _markers(json.loads(row[0] or "{}")) if row else frozenset()
    except (TypeError, ValueError):
        return frozenset()


async def _excluded_on(db, calendar_id: str) -> dict:
    """The calendar's forgotten-occurrence dates, read on the caller's connection (inside its transaction)."""
    cur = await db.execute("SELECT sync_cursor FROM calendars WHERE id = ?", (calendar_id,))
    row = await cur.fetchone()
    try:
        return _excluded(json.loads(row[0] or "{}")) if row else {}
    except (TypeError, ValueError):
        return {}


async def _delete_rows(db, user_id: str, ids: list) -> int:
    """THE removal of the feed owner's rows (their forget, a sync where the event left the feed, a disconnect): the member's OWN
    rows among ``ids`` go with their alarms, attendees and offers; an id that is not the member's is skipped. Another member's
    event that names one of them as its series master has that link cut (``series_id`` cleared, nothing else of their row
    changes), as the member erase does, so the owner's content never stays behind because someone linked to it."""
    n = 0
    if not ids:
        return 0
    for i in range(0, len(ids), BATCH):
        chunk = [str(x) for x in ids[i:i + BATCH]]
        ph = ", ".join("?" for _ in chunk)
        cur = await db.execute(f"SELECT id FROM events WHERE id IN ({ph}) AND user_id = ?", (*chunk, user_id))
        own = {str(r[0]) for r in await cur.fetchall()}
        chunk = [x for x in chunk if x in own]
        if not chunk:
            continue
        ph = ", ".join("?" for _ in chunk)
        await calendar_forget.withdraw_event_offers(db, user_id, chunk)
        await db.execute(f"DELETE FROM event_alarms WHERE event_id IN ({ph})", chunk)
        await db.execute(f"DELETE FROM event_attendees WHERE event_id IN ({ph})", chunk)
        # every event linked to a row going now (the member's own overrides, another member's event) is cut loose first: only
        # ``series_id`` changes, and the delete below can never cascade onto a kept row
        await db.execute(f"UPDATE events SET series_id = NULL WHERE series_id IN ({ph})", chunk)
        cur = await db.execute(f"DELETE FROM events WHERE id IN ({ph}) AND user_id = ?", (*chunk, user_id))
        n += int(getattr(cur, "rowcount", 0) or 0)
    return n


async def _count_rows(db, user_id: str, ids: list) -> int:
    """How many of the member's rows among ``ids`` are still there, in ``BATCH``-sized statements (the same bound as ``_delete_rows``:
    one statement over every id of a long series would pass the driver's bind-argument limit and roll the forget back). An empty
    list is already gone: ``IN ()`` is invalid on Postgres."""
    left = 0
    for i in range(0, len(ids), BATCH):
        chunk = [str(x) for x in ids[i:i + BATCH]]
        ph = ", ".join("?" for _ in chunk)
        cur = await db.execute(f"SELECT COUNT(*) FROM events WHERE id IN ({ph}) AND user_id = ?", (*chunk, user_id))
        left += int((await cur.fetchone())[0] or 0)
    return left


def _with_exdates(raw: Any, dates: "set[str]") -> str:
    """The master's ``exdates`` JSON with the forgotten occurrences' dates added (sorted, no duplicates by date)."""
    have = calendar_read._dates(raw)
    cur = []
    try:
        loaded = json.loads(raw) if isinstance(raw, str) else (raw or [])
        cur = list(loaded) if isinstance(loaded, list) else []
    except ValueError:
        cur = []
    add = [d for d in sorted(dates) if (_d(d) not in have)]
    return json.dumps(cur + add)


async def _exclude_occurrence(db, user_id: str, cal_id: Any, ext: str, rid: str) -> None:
    """A forgotten RECURRENCE-ID override leaves its ORIGINAL occurrence to the master's rule (the read side suppresses a master's
    occurrence only while an override row exists). So the occurrence's date goes onto the stored master's ``exdates`` right after
    the delete, under the same erase-gate hold; ``_forgotten_exdates`` keeps it there across every later sync of the feed."""
    d = _d(rid)
    if d is None or not cal_id:
        return
    cur = await db.execute("SELECT id, exdates FROM events WHERE user_id = ? AND calendar_id = ? AND external_uid = ? "
                           "AND COALESCE(recurrence_id, '') = ''", (user_id, cal_id, ext))
    for mid, ex in await cur.fetchall():
        await db.execute("UPDATE events SET exdates = ? WHERE id = ? AND user_id = ?",
                         (_with_exdates(ex, {d.isoformat()}), mid, user_id))


async def _record_excluded(db, user_id: str, cal_id: Any, ext: str, rid: str) -> None:
    """The forgotten override's original date, kept in the feed calendar's ``sync_cursor`` (``excluded``: SHA-256 of member + UID
    -> ISO dates, no words) so ``_forgotten_exdates`` re-applies it whatever a later feed says: the ledger holds hashes only, so
    once the provider DROPS the override its date could not be rebuilt from the feed. One date per forgotten override; it goes
    with the calendar (a disconnect clears the cursor or deletes the calendar, a member delete deletes it)."""
    d = _d(rid)
    if d is None or not cal_id:
        return
    cur = await db.execute("SELECT sync_cursor FROM calendars WHERE id = ? AND user_id = ?", (cal_id, user_id))
    crow = await cur.fetchone()
    if crow is None:
        return
    try:
        cursor = json.loads(crow[0] or "{}")
    except (TypeError, ValueError):
        cursor = {}
    cursor = cursor if isinstance(cursor, dict) else {}
    kept = _excluded(cursor)
    mark = _local_mark(user_id, ext, None)
    kept[mark] = sorted(set(kept.get(mark, [])) | {d.isoformat()})
    cursor[LOCAL_EXCLUDED] = kept
    await db.execute("UPDATE calendars SET sync_cursor = ? WHERE id = ? AND user_id = ?",
                     (json.dumps(cursor, sort_keys=True), cal_id, user_id))


def _forgotten_exdates(user_id: str, wanted: frozenset, local: frozenset, plan: dict, uid: str,
                       excluded: Optional[dict] = None) -> "set[str]":
    """The dates of this feed's overrides of ``uid`` that the member forgot: the master refresh must not bring those occurrences
    back from its rule. From the calendar's recorded dates (``excluded``: they hold whatever the incoming feed says, even when it
    dropped the override) and from the plan's overrides under the ledger or a local marker."""
    out = set((excluded or {}).get(_local_mark(user_id, uid, None), ()))
    for k in plan:
        if k[0] == uid and k[1] and (_shielded(user_id, wanted, k) or _locally_forgotten(user_id, local, k)):
            d = _d(k[1])
            if d is not None:
                out.add(d.isoformat())
    return out


async def _link_members(db, event_id: str, attendees: list) -> None:
    """``event_attendees.member_user_id`` for an attendee whose email is a household member's own (``member_identities``)."""
    import member_identities as mi

    emails = {mi.normalise("email", a.get("email")) for a in attendees if a.get("email")}
    emails.discard(None)
    if not emails:
        return
    ph = ", ".join("?" for _ in emails)
    cur = await db.execute(f"SELECT value_norm, user_id FROM member_identities WHERE kind = 'email' AND value_norm IN ({ph})",
                           tuple(emails))
    for value, member in await cur.fetchall():
        await db.execute("UPDATE event_attendees SET member_user_id = ? WHERE event_id = ? AND LOWER(email) = ?",
                         (member, event_id, value))


def _release(account_id: str) -> None:
    with _lock:
        if account_id not in _tasks.values() and account_id not in _threads.values():
            _outstanding.discard(account_id)


def _thread_done(account_id: str, fut: "concurrent.futures.Future") -> None:
    with _lock:
        _threads.pop(fut, None)
    _release(account_id)
    if not fut.cancelled():
        fut.exception()                          # retrieved, so a late failure is never reported anywhere with its text


def _prune_dead() -> None:
    """Forget abandoned tasks whose event loop has closed: they can never finish or call back (a process normally has one loop
    for its life; a script or a test that runs several would otherwise leak entries and, at the bound, refuse every fetch)."""
    with _lock:
        dead = [(t, aid) for t, aid in _tasks.items() if t.get_loop().is_closed()]
        for t, _aid in dead:
            _tasks.pop(t, None)
    for _t, aid in dead:
        _release(aid)


def _task_done(account_id: str, task: "asyncio.Task") -> None:
    with _lock:
        _tasks.pop(task, None)
    _release(account_id)
    if not task.cancelled():
        task.exception()                         # retrieved: no "exception was never retrieved" line, no text anywhere


async def _bounded(awaitable: Any, timeout: float, account_id: str) -> Any:
    """Await ``awaitable`` for at most ``timeout`` seconds without ever waiting on its cancellation: at the bound the task is
    cancelled and abandoned (see the module docstring). Raises ``FetchTimeout``."""
    task = asyncio.ensure_future(awaitable)
    try:
        done, _pending = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:              # the sync itself was cancelled: do not leave the fetch unaccounted for
        _abandon(task, account_id)
        raise
    if not done:
        _abandon(task, account_id)
        raise FetchTimeout()
    return task.result()


def _abandon(task: "asyncio.Task", account_id: str) -> None:
    task.cancel()
    with _lock:
        _tasks[task] = account_id
        _outstanding.add(account_id)
    task.add_done_callback(functools.partial(_task_done, account_id))


def _is_async(fetcher: Any) -> bool:
    return inspect.iscoroutinefunction(fetcher) or inspect.iscoroutinefunction(getattr(fetcher, "__call__", None))


def _reserve_slot(fetcher: Any) -> bool:
    """Check-and-reserve async fetch capacity in one step (no await between them), counting fetches still running as well as
    abandoned ones, so concurrent syncs cannot together exceed ``MAX_ABANDONED_FETCHES``. A thread fetcher needs no slot."""
    global _inflight
    if not _is_async(fetcher):
        with _lock:
            return len(_tasks) < MAX_ABANDONED_FETCHES
    with _lock:
        if len(_tasks) + _inflight >= MAX_ABANDONED_FETCHES:
            return False
        _inflight += 1
        return True


def _release_slot(fetcher: Any) -> None:
    global _inflight
    if _is_async(fetcher):
        with _lock:
            _inflight = max(0, _inflight - 1)


async def _fetch(fetcher: Fetcher, req: FetchRequest, timeout: float) -> FetchResult:
    """The fetch under the engine's bound (see the module docstring). Raises ``FetchTimeout`` at the bound."""
    aid = req.account_id
    with _lock:
        _outstanding.add(aid)
    deadline = time.monotonic() + timeout
    try:
        if _is_async(fetcher):
            res = await _bounded(fetcher(req), timeout, aid)
        else:
            cf = _fetch_pool().submit(fetcher, req)
            with _lock:
                _threads[cf] = aid
            cf.add_done_callback(functools.partial(_thread_done, aid))
            res = await asyncio.wait_for(asyncio.wrap_future(cf), timeout)     # cancels a call still queued at the bound
            if inspect.isawaitable(res):
                res = await _bounded(res, max(0.0, deadline - time.monotonic()), aid)
    except asyncio.TimeoutError:
        raise FetchTimeout() from None
    finally:
        _release(aid)
    if (not isinstance(res, FetchResult) or res.status not in FETCH_STATUSES
            or not isinstance(res.body, (bytes, bytearray))):
        raise TypeError("the fetcher returned something that is not a FetchResult with a bytes body")
    return res


#: accounts with a sync running in this process (one entry per running sync, removed when it ends: bounded by the syncs running)
_syncing: set = set()


async def sync_account(account_id: str, fetcher: Fetcher, *, run_mode: Optional[str] = None, now: Optional[datetime] = None,
                       scheduled_at: Optional[int] = None, fetch_timeout_s: Optional[float] = None) -> SyncReport:
    """One sync of one feed account, never two at once (see ``_sync_once``; a second one returns ``skipped`` / ``busy``)."""
    if account_id in _syncing:                    # no await between this check and the add: one event loop, atomic
        logger.info("CALENDAR_FEED busy account=%s", account_id)
        rep = SyncReport(account_id, run_mode or mode(), "skipped")
        rep.detail = "busy"
        return rep
    _syncing.add(account_id)
    try:
        return await _sync_once(account_id, fetcher, run_mode=run_mode, now=now, scheduled_at=scheduled_at,
                                fetch_timeout_s=fetch_timeout_s)
    finally:
        _syncing.discard(account_id)


async def _sync_once(account_id: str, fetcher: Fetcher, *, run_mode: Optional[str] = None, now: Optional[datetime] = None,
                     scheduled_at: Optional[int] = None, fetch_timeout_s: Optional[float] = None) -> SyncReport:
    """One sync of one feed account. Never raises for a provider or parse problem (it is recorded on the run); raises only on a
    programming error. ``run_mode`` overrides the flag (the lab); ``now`` fixes the clock and ``fetch_timeout_s`` shortens the
    engine's fetch bound (tests; it can only shorten it)."""
    m = run_mode or mode()
    rep = SyncReport(account_id, m, "skipped")
    if m not in ("shadow", "on"):
        return rep
    acct = await _account(account_id)
    if acct is None or acct["provider"] != PROVIDER or acct["kind"] != "calendar":
        raise ValueError("calendar_feed.sync_account: not a calendar subscription account")
    uid = acct["user_id"]
    started = time.monotonic()
    now = now or datetime.now(timezone.utc)
    cal_row = await _calendar(uid, account_id)          # shadow reads it too (counts against the stored rows) and writes nothing
    writes = m == "on"
    cursor = dict(cal_row["cursor"]) if cal_row else {}
    run = await ca.start_run(account_id, uid, scope=SCOPE, cursor_before=cursor.get("sha"), scheduled_at=scheduled_at)
    if run is None:
        rep.outcome = "erased" if acct["status"] != "revoked" else "fenced"
        return rep

    async def finish(outcome: str, *, error_class=None, error_code=None, retry_after=None, failures: int = 0) -> SyncReport:
        rep.error_class, rep.error_code = error_class, error_code
        rep.duration_ms = int((time.monotonic() - started) * 1000)
        if outcome == "error":
            rep.backoff_until = _iso(now + timedelta(seconds=backoff_seconds(max(1, failures), retry_after)))
        done = await ca.finish_run(run, outcome=outcome, counts=rep.counts, cursor_after=cursor.get("sha"),
                                   error_class=error_class, error_code=error_code, backoff_until=rep.backoff_until,
                                   n_bytes=rep.n_bytes, duration_ms=rep.duration_ms, update_account=writes)
        if done:
            rep.outcome = outcome
        elif erase_gate.generation(uid) != run.scheduled_at:
            rep.outcome = "erased"
        else:
            rep.outcome = "fenced"
        logger.info("CALENDAR_FEED run account=%s mode=%s outcome=%s class=%s code=%s detail=%s seen=%d created=%d updated=%d deleted=%d "
                    "unchanged=%d skipped=%d pruned=%d suppressed=%d rrule_unsupported=%d bytes=%d ms=%d", account_id, m,
                    rep.outcome, error_class, error_code, rep.detail, *(int(rep.counts.get(k, 0)) for k in (
                        "seen", "created", "updated", "deleted", "unchanged", "skipped", "pruned", "suppressed",
                        "rrule_unsupported")), rep.n_bytes, rep.duration_ms)
        return rep

    async def failed(error_class: str, error_code: Optional[str], retry_after: Optional[int] = None) -> SyncReport:
        # the failures so far come from the run log, which is written from the very first run: a feed that has only ever
        # failed (no calendar row yet) still backs off further each time, across a restart too
        failures = max((cal_row or {}).get("failures", 0), await _failures_since_success(account_id)) + 1
        if cal_row is not None and writes:
            async def bump(db, _w):
                await db.execute("UPDATE calendars SET consecutive_failures = consecutive_failures + 1, last_sync_status = ?, "
                                 "updated_at = ? WHERE id = ?", ("error", _iso(now), cal_row["id"]))
            try:
                await _gated(run, bump)
            except _Stop:
                pass                         # erased / fenced: finish_run records which
        return await finish("error", error_class=error_class, error_code=error_code, retry_after=retry_after, failures=failures)

    # forgotten means forever: without a working ledger nothing is fetched or written
    if not memory_forgotten.configured():
        logger.warning("CALENDAR_FEED refused account=%s: the forget ledger is not configured", account_id)
        return await failed("config", "ledger_unavailable")

    cap = max_bytes()
    _prune_dead()
    if account_id in _outstanding:                # its last fetch has not returned: never stack another on a stuck call
        rep.detail = "fetch_outstanding"
        return await failed("network", None)
    if not _reserve_slot(fetcher):                # too many async fetches abandoned or reserved: start no more until they end
        rep.detail = "fetch_capacity"
        return await failed("network", None)
    # the stored digest is keyed by the window's first day: on a new day the validators are NOT sent, so a byte-identical feed is
    # fetched and re-parsed as its window rolls forward (a 304 has no body to re-parse); the same day still skips
    w0, w1 = _window(now)
    same_window = cursor.get("window") == w0.isoformat()
    req = FetchRequest(account_id, *((cursor.get("etag"), cursor.get("last_modified")) if same_window else (None, None)), cap)
    bound = min(FETCH_TIMEOUT_S, fetch_timeout_s) if fetch_timeout_s else FETCH_TIMEOUT_S
    try:
        try:
            res = await _fetch(fetcher, req, bound)
        finally:
            _release_slot(fetcher)                # after any abandon has registered the task in _tasks: no gap in the count
    except TypeError:
        raise
    except FetchTimeout:
        logger.warning("CALENDAR_FEED fetch timed out account=%s", account_id)
        rep.detail = "fetch_timeout"
        return await failed("network", None)
    except Exception as exc:  # noqa: BLE001 - a fetcher failure is a network-class failure; its text is never logged
        logger.warning("CALENDAR_FEED fetch failed account=%s (%s)", account_id, type(exc).__name__)
        return await failed("network", None)
    rep.n_bytes = len(res.body)
    if rep.n_bytes > cap:                         # however it was delivered and whatever status came with it
        return await failed("quota", "too_large")
    if res.status in _FAILURES:
        cls, code = _FAILURES[res.status]
        return await failed(cls, code, res.retry_after_s)
    stored = await _stored(cal_row["id"], uid) if cal_row else {}

    async def unchanged() -> SyncReport:
        rep.counts["unchanged"] = len(stored)
        if cal_row is not None and writes:
            # the provider is back on the accepted feed: a pending mass-delete suspect is dropped, so a confirmation needs two
            # CONSECUTIVE identical suspect bodies (A -> empty -> A -> empty never deletes)
            new_cursor = {k: v for k, v in cursor.items() if k != "suspect"}
            new_cursor.update(etag=res.etag or cursor.get("etag"), last_modified=res.last_modified or cursor.get("last_modified"))

            async def mark(db, _w):
                await _mark_success(db, cal_row["id"], new_cursor, now, "ok")
            try:
                await _gated(run, mark)
            except _Stop:
                pass
        return await finish("ok", error_code=None)

    if res.status == "not_modified":
        return await unchanged()
    body = bytes(res.body)
    if not _looks_like_calendar(body, res.content_type):
        return await failed("provider", "not_calendar")
    sha = hashlib.sha256(body).hexdigest()
    if cursor.get("sha") == sha and same_window and not cursor.get("suspect"):
        return await unchanged()

    policy = cal_row["policy"] if cal_row else DEFAULT_CALENDAR_VISIBILITY
    try:
        import calendar_ical
        from proactive.scheduler import run_blocking

        parsed = await run_blocking(calendar_ical.parse_ics, body, default_visibility=policy)
    except Exception as exc:  # noqa: BLE001 - malformed provider data; its text is never logged
        logger.warning("CALENDAR_FEED parse failed account=%s (%s)", account_id, type(exc).__name__)
        return await failed("provider", "parse_failed")

    outside: dict = {}
    items = plan(parsed, policy=policy, w0=w0, w1=w1, report=rep, outside=outside)
    try:
        wanted = await memory_forgotten.active_hashes(uid, strict=True)
    except memory_forgotten.LedgerUnavailable:
        return await failed("internal", "ledger_unavailable")
    local = (cal_row or {}).get("forgotten") or frozenset()
    local_sup = {k for k in items if _locally_forgotten(uid, local, k)}
    suppressed = {k for k in items if _shielded(uid, wanted, k)} | local_sup
    gone = [s for k, s in stored.items() if k not in items or k in suppressed]
    # an event the provider MOVED outside the window is pruned (its old time must not be served), and never counts as a delete
    to_delete = [s for s in gone if _key(s["external_uid"], s["recurrence_id"]) not in suppressed | set(outside)
                 and in_window(s, w0, w1)]
    in_win = sum(1 for s in stored.values() if in_window(s, w0, w1))
    guard = mass_delete_suspect(len(parsed), in_win, len(to_delete))
    confirmed = guard and cursor.get("suspect") == sha

    if m == "shadow":
        c = rep.counts
        c["suppressed"] = len(suppressed)
        for k, it in items.items():
            if k in suppressed:
                continue
            s = stored.get(k)
            name = "created" if s is None else "unchanged" if s.get("content_hash") == it.hash else "updated"
            c[name] = c.get(name, 0) + 1
        if guard and not confirmed:
            return await finish("partial", error_class="provider", error_code="suspect_empty")
        c["deleted"] = len(to_delete)
        c["pruned"] = len(gone) - len(to_delete) - sum(1 for s in gone if _key(s["external_uid"], s["recurrence_id"]) in suppressed)
        return await finish("ok", error_code=None)

    try:
        cal_id = cal_row["id"] if cal_row else await _gated(run, lambda db, _w: _ensure_calendar(db, uid, account_id, now))
        if local_sup:
            rep.counts["suppressed"] = rep.counts.get("suppressed", 0) + len(local_sup)
        await _write_items(run, uid, cal_id, {k: v for k, v in items.items() if k not in local_sup}, stored, now, rep,
                           plan=items)
        if guard and not confirmed:
            # the body's changes to surviving events are already written, so the accepted validators and digest are dropped:
            # on recovery the provider cannot answer 304 against them, the next fetch is unconditional and reconciles in full
            new_cursor = {k: v for k, v in cursor.items() if k not in ("etag", "last_modified", "sha")}
            new_cursor.update(suspect=sha, v=PARSER_VERSION)

            async def hold(db, _w):
                await _mark_success(db, cal_id, new_cursor, now, "partial")
            await _gated(run, hold)
            return await finish("partial", error_class="provider", error_code="suspect_empty")

        async def remove(db, w):
            # a forget may have landed since the plan: re-check under this step's lock, then delete what is gone
            sup_rows = [s for s in gone if _key(s["external_uid"], s["recurrence_id"]) in suppressed
                        or _shielded(uid, w, _key(s["external_uid"], s["recurrence_id"]))]
            sup_ids = {s["id"] for s in sup_rows}
            dele = [s["id"] for s in to_delete if s["id"] not in sup_ids]
            skip = sup_ids | set(dele)
            prune = [s["id"] for s in gone if s["id"] not in skip]
            rep.counts["deleted"] = await _delete_rows(db, uid, dele)
            rep.counts["pruned"] = await _delete_rows(db, uid, prune)
            await _delete_rows(db, uid, list(sup_ids))
            new_cursor = {"v": PARSER_VERSION, "etag": res.etag, "last_modified": res.last_modified, "sha": sha,
                          "window": w0.isoformat()}
            await _mark_success(db, cal_id, new_cursor, now, "ok")
        await _gated(run, remove, shield=True)
        cursor["sha"] = sha
    except _Stop as stop:
        if stop.why == "ledger":
            return await finish("error", error_class="internal", error_code="ledger_unavailable")
        return await finish("partial")       # erased / fenced: finish_run writes nothing / records "fenced"
    return await finish("ok", error_code=None)


async def _ensure_calendar(db, user_id: str, account_id: str, now: datetime) -> str:
    cur = await db.execute("SELECT id FROM calendars WHERE user_id = ? AND source = ? AND source_account_id = ?",
                           (user_id, SOURCE, account_id))
    row = await cur.fetchone()
    if row is not None:
        return str(row[0])
    cid = f"cal_{uuid.uuid4().hex}"
    stamp = _iso(now)
    await db.execute("INSERT INTO calendars (id, user_id, name, source, source_account_id, source_calendar_id, default_visibility, "
                     "writable, household_shared, sync_enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 1, ?, ?)",
                     (cid, user_id, "Subscribed calendar", SOURCE, account_id, FEED_CALENDAR_ID, DEFAULT_CALENDAR_VISIBILITY,
                      stamp, stamp))
    return cid


async def _mark_success(db, calendar_id: str, cursor: dict, now: datetime, status: str) -> None:
    stamp = _iso(now)
    cursor = {k: v for k, v in cursor.items() if k not in (LOCAL_FORGOTTEN, LOCAL_EXCLUDED)}
    local = await _markers_on(db, calendar_id)        # the stored markers, re-read under this step's lock: never dropped
    if local:
        cursor[LOCAL_FORGOTTEN] = sorted(local)
    kept = await _excluded_on(db, calendar_id)
    if kept:
        cursor[LOCAL_EXCLUDED] = kept
    await db.execute("UPDATE calendars SET sync_cursor = ?, last_synced_at = ?, last_success_at = ?, consecutive_failures = 0, "
                     "last_sync_status = ?, updated_at = ? WHERE id = ?",
                     (json.dumps(dict(cursor, v=PARSER_VERSION), sort_keys=True), stamp, stamp, status, stamp, calendar_id))


async def _write_items(run: ca.Run, user_id: str, cal_id: str, items: dict, stored: dict, now: datetime, rep: SyncReport,
                       plan: Optional[dict] = None) -> None:
    """Masters, then overrides, in batches; each batch one gated + fenced transaction that re-reads the forget shield."""
    c = rep.counts
    stamp = _iso(now)
    master_ids = {k[0]: s["id"] for k, s in stored.items() if not k[1]}
    ordered = sorted(items.values(), key=lambda it: (bool(it.key[1]), it.key))
    for i in range(0, len(ordered), BATCH):
        batch = ordered[i:i + BATCH]

        async def step(db, wanted, batch=batch):
            # a non-durable forget (its local marker) may have landed since the sync read the markers: re-read them on this
            # transaction's connection. The forget holds the erase gate this step runs under, so it is either finished (its marker
            # is visible here) or waits for this batch and then deletes what it wrote: the event can never be brought back
            local = await _markers_on(db, cal_id)
            excluded = await _excluded_on(db, cal_id)
            for it in batch:
                if _shielded(user_id, wanted, it.key) or _locally_forgotten(user_id, local, it.key):
                    c["suppressed"] = c.get("suppressed", 0) + 1
                    continue
                s = stored.get(it.key)
                proposed = s["id"] if s else str(uuid.uuid4())
                values = dict(it.values, id=proposed, user_id=user_id, source=SOURCE, read_only=1, deleted=0,
                              account_generation=run.generation, last_synced_at=stamp, content_hash=it.hash)
                if not it.key[1]:
                    gone_dates = _forgotten_exdates(user_id, wanted, local, plan if plan is not None else items, it.key[0], excluded)
                    if gone_dates:        # a forgotten override's original occurrence stays out of the master's rule
                        base = dict(it.values, exdates=_with_exdates(it.values.get("exdates"), gone_dates))
                        values.update(exdates=base["exdates"], content_hash=content_hash(base, it.attendees, it.alarms))
                # the STORED row's id, re-read in this transaction: another sync may have created the row since ``stored`` was read
                got, eid = await ca.upsert_row(
                    db, "events", match={"calendar_id": cal_id, "user_id": user_id, "external_uid": it.key[0],
                                         "recurrence_id": it.key[1] or None},     # never another member's row
                    values=values, version_col="content_hash")
                c[got] = c.get(got, 0) + 1
                if not it.key[1]:
                    master_ids[it.key[0]] = eid
                if got in ("created", "updated"):
                    attendees = shield_attendees(user_id, wanted, it.attendees)
                    await cal.replace_attendees(db, eid, user_id, attendees)
                    await cal.replace_alarms(db, eid, user_id, it.alarms)
                    await _link_members(db, eid, attendees)
                if it.key[1]:
                    await db.execute("UPDATE events SET series_id = ? WHERE id = ? AND user_id = ? "
                                     "AND COALESCE(series_id, '') <> COALESCE(?, '')",
                                     (master_ids.get(it.key[0]), eid, user_id, master_ids.get(it.key[0])))
        await _gated(run, step, shield=True)


# -- forget one feed event, and disconnect a feed ---------------------------------------------------------------------------------

async def _write_local_marker(db, user_id: str, cal_id: Any, ext: str, rid: Optional[str]) -> None:
    """A forgotten feed event's local marker (``_local_mark``: a hash, never the UID) into the feed calendar's ``sync_cursor``."""
    cur = await db.execute("SELECT sync_cursor FROM calendars WHERE id = ? AND user_id = ?", (cal_id, user_id))
    crow = await cur.fetchone()
    try:
        cursor = json.loads(crow[0] or "{}") if crow else {}
    except (TypeError, ValueError):
        cursor = {}
    cursor = cursor if isinstance(cursor, dict) else {}
    cursor[LOCAL_FORGOTTEN] = sorted(_markers(cursor) | {_local_mark(user_id, ext, rid)})
    await db.execute("UPDATE calendars SET sync_cursor = ? WHERE id = ? AND user_id = ?",
                     (json.dumps(cursor, sort_keys=True), cal_id, user_id))


async def _bookkeep(what: str, step: Callable[[Any], Awaitable[Any]]) -> bool:
    """One step of a forget's bookkeeping in its own transaction: False (and one loud line, no words) when it failed. Never
    raises: the forget it follows is already done and must not be failed by it."""
    try:
        async with _db() as db:
            async with db.transaction():
                await step(db)
        return True
    except Exception as exc:  # noqa: BLE001 - the forget itself is done: never refused or failed by this
        logger.error("CALENDAR_FEED forget: %s not written (%s); deleted anyway", what, type(exc).__name__)
        return False


async def forget_feed_event(user_id: str, event_id: str) -> FeedForget:
    """'Forget that event' on a feed row: write the permanent shield FIRST, then hard-delete the row (a master takes its whole
    series), its attendees, alarms and offers (``_delete_rows``: the one removal rule). NEVER refused (a forget cannot be blocked):
    when the ledger entry cannot be made durable (unconfigured, or its write fails) the delete still happens, a loud log line says
    so (no title, no UID), a local marker in the calendar's ``sync_cursor`` keeps the event out of every later sync, and the result
    says ``permanent=False``. ``done`` False when it is not the member's feed event, or a row of it is still there."""
    async with _db() as db:
        cur = await db.execute("SELECT external_uid, recurrence_id, calendar_id FROM events WHERE id = ? AND user_id = ? "
                               "AND source = ?", (event_id, user_id, SOURCE))
        row = await cur.fetchone()
    if row is None or not row[0]:
        return FeedForget(False)
    ext, rid, cal_id = str(row[0]), (str(row[1]) if row[1] else None), row[2]
    async with erase_gate.erasing(user_id, bump=False):          # an in-flight batch finishes first, or waits and sees the shield
        configured = memory_forgotten.configured()
        durable = configured and await memory_forgotten.add_feed_item(user_id, ext, rid, actor=user_id)
        async with _db() as db:                                    # THE forget: the delete, in its own transaction
            async with db.transaction():
                if rid is None:
                    cur = await db.execute("SELECT id FROM events WHERE user_id = ? AND calendar_id = ? AND external_uid = ?",
                                           (user_id, cal_id, ext))
                    ids = [str(r[0]) for r in await cur.fetchall()]
                else:
                    ids = [event_id]
                n = await _delete_rows(db, user_id, ids)
                left = await _count_rows(db, user_id, ids)
        # the bookkeeping that keeps it out of later syncs, each step in its own transaction and still under this one hold of the
        # erase gate (a sync batch takes ``writing`` and re-reads the markers, so none can run between the delete and these):
        # a step that fails never rolls the delete back, it is logged (no words) and the result says it may not stay gone
        kept = True
        if not durable:
            if cal_id:
                kept = await _bookkeep("local marker", lambda db: _write_local_marker(db, user_id, cal_id, ext, rid))
            # main's policy for a ledger that cannot hold a forget: do it anyway, say so loudly (no words), and be honest after
            logger.error("CALENDAR_FEED forget not permanent: ledger=%s; deleted anyway, local marker %s",
                         "write_failed" if configured else "unconfigured", "kept" if kept else "not written")
        if rid is not None:
            kept = await _bookkeep("occurrence exdate", lambda db: _exclude_occurrence(db, user_id, cal_id, ext, rid)) and kept
            kept = await _bookkeep("occurrence date", lambda db: _record_excluded(db, user_id, cal_id, ext, rid)) and kept
    logger.info("CALENDAR_FEED forget rows=%d left=%d permanent=%s", n, left, bool(durable and kept))
    return FeedForget(left == 0, bool(durable and kept))    # done only when the member's row (and its series) is really gone


#: the name a disconnected feed calendar keeps while another member's event still sits in it (the feed's own name is feed content)
STRIPPED_CALENDAR_NAME = "Calendar"


async def disconnect_feed(account_id: str) -> Optional[int]:
    """Disconnect a feed: the fence first (``connected_accounts.disconnect``: generation bumped, revoked, secrets removed), then the
    account's calendars and the member's OWN rows in them (``_delete_rows``: the one removal rule). Another member's event in one of
    those calendars is never changed (only a ``series_id`` that pointed at a removed row is cleared). So a calendar that still holds
    another member's event is NOT deleted out from under it: its feed connection is stripped instead (no account, no source ids, no
    fetch state, sync off, a plain name), so nothing can sync into it again. A calendar nobody else uses is deleted. Rows removed,
    or None when there is no such account."""
    acct = await _account(account_id)
    if acct is None:
        return None
    if await ca.disconnect(account_id) is None:
        return None
    uid = acct["user_id"]
    stamp = _iso(datetime.now(timezone.utc))
    async with erase_gate.erasing(uid, bump=False):
        async with _db() as db:
            async with db.transaction():
                cur = await db.execute("SELECT id FROM calendars WHERE user_id = ? AND source_account_id = ?", (uid, account_id))
                cal_ids = [str(r[0]) for r in await cur.fetchall()]
                n = 0
                for cid in cal_ids:
                    cur = await db.execute("SELECT id FROM events WHERE calendar_id = ? AND user_id = ?", (cid, uid))
                    n += await _delete_rows(db, uid, [str(r[0]) for r in await cur.fetchall()])
                    cur = await db.execute("SELECT COUNT(*) FROM events WHERE calendar_id = ?", (cid,))
                    if int((await cur.fetchone())[0] or 0):
                        await db.execute(
                            "UPDATE calendars SET name = ?, description = NULL, source = 'local', source_account_id = NULL, "
                            "source_calendar_id = NULL, sync_enabled = 0, sync_cursor = NULL, last_synced_at = NULL, "
                            "last_sync_status = NULL, last_success_at = NULL, consecutive_failures = 0, updated_at = ? "
                            "WHERE id = ? AND user_id = ?", (STRIPPED_CALENDAR_NAME, stamp, cid, uid))
                        continue
                    cur = await db.execute("DELETE FROM calendars WHERE id = ? AND user_id = ?", (cid, uid))
                    n += int(getattr(cur, "rowcount", 0) or 0)
    logger.info("CALENDAR_FEED disconnect account=%s rows=%d", account_id, n)
    return n
