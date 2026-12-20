"""Forget reaches ``ambient_memory``: room speech a panel heard, filed under its OWN speaker (``POST /api/voice/ambient``, alembic
0017) and read back by the brain's ``ambient_search`` tool (``mcp_server.py``).

The keyword index is the Postgres ``search_vector`` column (alembic 0002): ``GENERATED ALWAYS AS (to_tsvector(transcript)) STORED``
on the same row, with a GIN index over it. It is not a second copy: deleting the row removes its index entry in the same statement,
so every eraser here deletes ROWS and there is nothing else to clean.

Scope: only the forgetting member's rows (``user_id``). A row with no owner (written before alembic 0017; the write path has refused
ownerless audio since 2026-10-14) is never touched, as in every other member-keyed table the forget reaches, and the search never
returns it (it always filters on the caller's ``user_id``).

  * ``forget_user``  - the member erase (``MemoryService.delete_user``): every row of the member. RAISES (the delete is retried).
  * ``erase_entity`` - "forget Dana" (the forget cascade's ``ambient_memory`` step, durable retry by the ledger's own pattern).
  * ``erase_topic``  - "forget what I told you about <topic>" (``forget_topic.forget``): rows holding the whole topic, by the topic
                       forget's own matcher; parked by id beside the other stores when the Zoe OS shadow is on (``erase_ids``).

Serving (``unforgotten``): ``ambient_search`` drops every row that names something the member has forgotten, by the forget
ledger's own check (``memory_forgotten.keep_unforgotten``'s rule, strict, matched in a worker thread) and the live tombstones. So a row
an erase has not reached yet (a pending retry) or a segment filed just after a forget is never served. The write path is unchanged.

No feature flag: forget runs whatever ambient capture is set to.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

LEDGER_BUDGET_S = 0.6     # the serve paths' bound on the ledger lookup (conversation_notes._LEDGER_BUDGET_S)


def _db():
    from db_compat import get_compat_db

    return get_compat_db()


def _no_store(exc: BaseException) -> bool:
    """"There is no ambient store to clear": the table is not migrated here, or this process NEVER had a database pool (a lab, a bare
    unit run). A pool that was lost is a failure: the rows may still be there."""
    s = str(exc).lower()
    if type(exc).__name__ == "UndefinedTableError" or ("ambient_memory" in s and ("no such table" in s or "does not exist" in s)):
        return True
    if isinstance(exc, RuntimeError) and re.match(r"(?:db[_ ])?pool not initialised", str(exc)):
        from db_pool import pool_ever_initialised

        return not pool_ever_initialised()
    return False


async def forget_user(user_id: str) -> int:
    """The member erase: every ambient row of the member (and so its keyword index entries). RAISES on a failure."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    try:
        async with _db() as db:
            cur = await db.execute("DELETE FROM ambient_memory WHERE user_id = ?", (uid,))
            await db.commit()
            return int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        logger.error("ambient_forget: rows NOT erased for a forgotten member (%s)", type(exc).__name__)
        raise


#: rows read per page (keyset on ``id``): the member's ambient rows have no age limit, so a forget never reads them all at once
PAGE_ROWS = 500


def _new_budget() -> list:
    """The on-loop allowance of one forget (``provenance_answers.new_inline_budget``, the forget neighbours' pattern): rows are
    matched ON the loop only while they fit what is left of it, and past it in a worker thread."""
    import provenance_answers as pa

    return pa.new_inline_budget()


#: characters of transcript that count as ONE row of the inline allowance (``new_inline_budget`` counts rows): a page of a few very
#: long transcripts is charged by its text, so it goes to the worker thread like a page of many short ones
ROW_CHARS = 2000


def _row_cost(text) -> int:
    return 1 + len(str(text or "")) // ROW_CHARS


async def _match(page: list, matches: Callable[[str], bool], budget: list) -> list:
    def scan(rows: list) -> list:
        return [r[0] for r in rows if matches(str(r[1] or ""))]

    cost = sum(_row_cost(r[1]) for r in page)
    if cost <= budget[0]:                         # decided from the text lengths alone: a small store makes no executor hop
        budget[0] -= cost
        return scan(page)
    return await asyncio.to_thread(scan, page)


async def _erase_matching(user_id: str, matches: Callable[[str], bool], *, strict: bool, plan_only: bool = False,
                          inline_budget: Optional[list] = None) -> int | list[str]:
    """Page through the member's rows (``PAGE_ROWS`` at a time, by id) and delete those ``matches`` accepts, COMMITTING each page:
    a failure part-way leaves the pages already done erased, so the retry (or the member's repeat) has less to do and finishes.
    No SQL pre-filter: the keyword column stems and drops words, so it can miss a row the name pattern or the ledger pattern
    would match. ``plan_only``: the ids, nothing deleted."""
    uid = str(user_id or "").strip()
    if not uid:
        return [] if plan_only else 0
    budget = inline_budget if inline_budget is not None else _new_budget()
    found: list = []
    after = 0
    try:
        async with _db() as db:
            while True:
                cur = await db.execute("SELECT id, transcript FROM ambient_memory WHERE user_id = ? AND id > ? ORDER BY id LIMIT ?",
                                       (uid, after, PAGE_ROWS))
                page = list(await cur.fetchall())
                if not page:
                    break
                after = page[-1][0]
                doomed = await _match(page, matches, budget)
                if plan_only:
                    found.extend(str(rid) for rid in doomed)
                elif doomed:
                    for rid in doomed:
                        await db.execute("DELETE FROM ambient_memory WHERE id = ? AND user_id = ?", (rid, uid))
                    await db.commit()
                    found.extend(doomed)
                if len(page) < PAGE_ROWS:
                    break
        return found if plan_only else len(found)
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return [] if plan_only else 0
        if strict:
            raise
        logger.warning("ambient_forget: erase failed (%s): rows NOT erased", type(exc).__name__)
        return len(found)


async def erase_entity(user_id: str, rx, *, strict: bool = False) -> int:
    """"Forget Dana": the member's rows whose transcript the cascade's name pattern (or the retry's ledger pattern) finds."""
    return await _erase_matching(user_id, lambda text: bool(rx.search(text)), strict=strict)


async def erase_topic(user_id: str, matches: Callable[[str], bool], *, plan_only: bool = False) -> int | list[str]:
    """"Forget what I told you about <topic>": the member's rows ``matches`` (``forget_topic.row_matches``) accepts. RAISES.
    ``plan_only``: their ids, nothing deleted (the Zoe OS shadow parks them; ``erase_ids`` finishes them)."""
    return await _erase_matching(user_id, matches, strict=True, plan_only=plan_only)


async def erase_ids(user_id: str, ids) -> int:
    """Finish a parked erase (``turn_forget.finish_parked``): the member's rows by id. RAISES (the park is kept for the next job)."""
    uid = str(user_id or "").strip()
    keys = [int(i) for i in ids if str(i).strip().isdigit()]
    if not uid or not keys:
        return 0
    try:
        async with _db() as db:
            for rid in keys:
                await db.execute("DELETE FROM ambient_memory WHERE id = ? AND user_id = ?", (rid, uid))
            await db.commit()
        return len(keys)
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        raise


class _Abandoned(Exception):
    """The serve check timed out: its worker stops at the next row and its verdicts are never used."""


async def unforgotten(user_id: str, rows: list, *, text_of=lambda r: r["transcript"]) -> list:
    """The rows ``ambient_search`` may serve ``user_id``: none that names a forgotten entity (the ledger, near spellings included)
    or a live tombstone. RAISES on a ledger outage or when the whole check outlasts ``LEDGER_BUDGET_S`` (the caller serves nothing).
    An unconfigured ledger holds no forget to check, so the rows pass as they did before (the tombstones still apply).

    ``memory_forgotten.keep_unforgotten``'s rule, with the transcript matching (unbounded text, up to the search's 50 rows) in a
    worker thread: a ``wait_for`` cannot interrupt synchronous work on the loop. The ledger read and the tombstone snapshot stay
    on the loop. A timed-out worker stops at its next row, and only this call's own return can deliver rows, so it never does."""
    if not rows:
        return rows
    import memory_forgotten as mf
    import memory_tombstones as mt

    texts = [str(text_of(r) or "") for r in rows]
    stop = threading.Event()

    def verdicts(wanted: frozenset, tombs: tuple) -> list:
        out = []
        for t in texts:
            if stop.is_set():
                raise _Abandoned()
            exact, near = mf.spans_in(user_id, t, wanted, near=True) if wanted else ([], [])
            out.append((bool(exact) or bool(mt.name_in(tombs, t)), near))
        return out

    async def check() -> list:
        wanted = frozenset()
        if mf.configured() and user_id:
            wanted = await mf.active_hashes(user_id, strict=True)
        found = await asyncio.to_thread(verdicts, wanted, mt.live_names(user_id))
        kept = []
        for r, t, (named, near) in zip(rows, texts, found):
            if near:
                await mf._ask_about(user_id, t, near)    # keep_unforgotten's "did you also mean ...?" (best effort)
            if not (named or near):
                kept.append(r)
        return kept

    try:
        return await asyncio.wait_for(check(), LEDGER_BUDGET_S)
    finally:
        stop.set()
