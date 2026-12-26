"""
LLM-driven nightly memory digest.

Reads today's chat messages for a user, prompts Gemma to extract personal
facts as structured JSON, deduplicates against existing MemPalace records,
and writes new facts through MemoryService (the sole memory writer).

Usage:
    result = await run_memory_digest(user_id="jason", db=db_session)
    # {"user_id": "jason", "extracted": 5, "new": 3, "skipped_duplicates": 2}

Scheduled by routers/system.py at 3am daily.
Manual trigger: POST /api/memories/digest?user_id=jason
"""
import conversation_handle as _conv_handle
import memory_actor
import night_dry_run
import asyncio
import functools
import json
import logging

import log_redaction as _log_redaction
import os
import re
import time
import uuid
from typing import Any, Callable, Optional

import brain_slot_guard
import digest_pack
import httpx
from llm_json import strip_code_fence
import memory_authority
import own_words
import trait_challenge
from typed_env import env_bool   # stdlib-only parsers: the nightly flag read imports nothing
import memory_temporal
import erase_watermark as _erase_watermark
import user_erase_gate as erase_gate
from memory_overlap import dedup_verdict, richness
from routers.journal import CREATED_AT_VALID_TIMESTAMP_SQL
from user_filters import GUEST_USERS, drop_synthetic_users, is_unidentified, message_owner_expr
import distress_handoff   # the distress hand-off's text test: a turn it enforces is never digested
from memory_provenance import off_record_sql as _off_record_sql

logger = logging.getLogger(__name__)


def _normalize_gemma_base(raw: str) -> str:
    """Base URL for the local llama-server, WITHOUT a trailing /v1.

    Call sites here append `/v1/chat/completions`. But `GEMMA_SERVER_URL` is shared
    with other modules (e.g. zoe_agent) whose convention INCLUDES `/v1` — and the
    live systemd unit sets it that way. Without this strip, this module produces
    `/v1/v1/chat/completions` → 404 and silently breaks extraction/consolidation.
    Normalize so the appends below are correct regardless of whether the env value
    ends in /v1.
    """
    base = (raw or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")].rstrip("/")
    return base or "http://127.0.0.1:11434"


_GEMMA_URL = _normalize_gemma_base(os.environ.get("GEMMA_SERVER_URL", "http://127.0.0.1:11434"))
_ZOE_TIMEZONE = os.environ.get("ZOE_TIMEZONE", "Australia/Perth")


def _llm_timeout(seconds: float) -> float:
    """A model-call timeout, scaled by ``ZOE_DIGEST_LLM_TIMEOUT_SCALE`` (default 1.0 = unchanged).

    The nightly passes were sized for the 4B (about 8 tok/s: a 500-token reply is about 62 s against a 45 s
    timeout, already marginal). The 12B night window (``scripts/night/``) serves the same passes from a model
    that decodes several times slower and sets the scale for ITS processes only; the live service never does.
    Read at call time so a test or a runner can set it after import. An unparsable or non-positive value is 1.0.
    """
    return digest_pack.scaled_timeout(seconds, allow_shrink=True)     # as before: this one honours 0 < scale < 1


def _pass_timeout(legacy_s: float, system: str, prompt: str, max_tokens: int) -> float:
    """The timeout of one chunked-mode map call: the output cap at the configured decode rate (``ZOE_DIGEST_DECODE_TOK_S``, 60 on the live 4B) plus
    the prefill and slack, never shorter than the fixed timeout the pass always had, then the night window's scale."""
    return _llm_timeout(digest_pack.call_timeout(
        legacy_s, digest_pack.est_tokens(system) + digest_pack.est_tokens(prompt), max_tokens))


# Rolling lookback for the nightly digest, in hours. 30h (not 24h) so a 03:00
# run covers the whole previous calendar day plus the 3h offset, with slack for
# a late or retried run. Overlap between nights is harmless — the extractor
# dedupes (skipped_duplicates in the effects counters).
_DIGEST_LOOKBACK_DEFAULT = 30
#: A 03:00 run needs more than 27h to reach the whole previous calendar day.
_DIGEST_LOOKBACK_MIN = 27


def _digest_lookback_hours() -> int:
    """Parse the lookback, refusing values that would silently break the digest.

    A bare int() has two quiet failure modes, both of which are exactly the
    class of bug this constant was introduced to fix: a typo ("30h") raises at
    IMPORT time and takes the module down when the scheduled loop reaches it,
    and 0 (or anything under the floor) silently recreates the empty window that
    processed nobody for ten consecutive nights.
    """
    raw = (os.environ.get("ZOE_MEMORY_DIGEST_LOOKBACK_HOURS") or "").strip()
    if not raw:
        return _DIGEST_LOOKBACK_DEFAULT
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "memory_digest: ZOE_MEMORY_DIGEST_LOOKBACK_HOURS=%r is not an integer; "
            "using %dh", raw, _DIGEST_LOOKBACK_DEFAULT)
        return _DIGEST_LOOKBACK_DEFAULT
    if hours < _DIGEST_LOOKBACK_MIN:
        logger.warning(
            "memory_digest: ZOE_MEMORY_DIGEST_LOOKBACK_HOURS=%d is below the %dh floor "
            "(a 03:00 run needs the whole previous day); using %dh",
            hours, _DIGEST_LOOKBACK_MIN, _DIGEST_LOOKBACK_DEFAULT)
        return _DIGEST_LOOKBACK_DEFAULT
    return hours


_DIGEST_LOOKBACK_HOURS = _digest_lookback_hours()
_GUEST_USERS = GUEST_USERS  # single source: user_filters.GUEST_USERS

_LINK_RESOLVER_TRUTHY = frozenset({"1", "true", "yes", "on"})


def memory_link_resolver_enabled() -> bool:
    """Cheap per-call read of the idle person-link resolver flag (default OFF).

    When ON, the dream cycle re-links ``person_pending`` facts to a real
    ``people.id`` once the contact exists (see ``_resolve_pending_person_links``).
    A true no-op while OFF — the resolver returns before any store/DB access.
    """
    return (
        os.environ.get("ZOE_MEMORY_LINK_RESOLVER_ENABLED", "").strip().lower()
        in _LINK_RESOLVER_TRUTHY
    )


def _name_from_pending_slug(entity_id: str) -> str:
    """Human name from a ``slug:<body>`` entity_id (person_extractor convention).

    ``"slug:mary_jane"`` → ``"mary jane"``. A bare value (no ``slug:`` prefix) is
    de-underscored as-is so a legacy pending id still resolves.
    """
    s = (entity_id or "").strip()
    if s.startswith("slug:"):
        s = s[len("slug:"):]
    return s.replace("_", " ").strip()


async def _store(call: Callable, /, **kw: Any) -> Any:
    """One ``leased_drawers`` read OFF the event loop (A6 step 2): ``MemoryService._run_sync``, the executor + lease
    search and ingest use, so the store call (and any compaction-gate wait) no longer holds the single worker."""
    from memory_service import MemoryService
    return await MemoryService._run_sync(functools.partial(call, **kw))


_WRITE_ADMIT_S = 0.5   # under the owner lock a write waits at most this long for the store's lease, never for a compaction
_WRITE_TRIES = 3


def _live_ids(col: Any, user_id: str, ids: list, prior_status: list) -> set:
    """The ids that are still live for ``user_id`` NOW, by the read path's own predicate (``MemoryService._filter_visible``:
    expiry, owner visibility, status). A row whose status is the one the pass read (deep sleep reads ``pending`` rows) counts
    as unchanged; any other non-readable status - rejected (a soft forget), archived, superseded, disputed - is skipped."""
    import datetime as _dt
    from memory_service import MemoryService

    cur = col.get(ids=list(ids), include=["documents", "metadatas"])
    want = dict(zip(ids, prior_status))
    metas = []
    for rid, meta in zip(cur.get("ids") or [], cur.get("metadatas") or []):
        m = dict(meta or {})
        if str(m.get("status", "approved") or "approved").strip().lower() == want.get(rid):
            m["status"] = "approved"   # unchanged since the pass read it: judge it as the row the pass is updating
        metas.append(m)
    probe = {"ids": cur.get("ids") or [], "documents": cur.get("documents") or [], "metadatas": metas}
    now = _dt.datetime.now(_dt.timezone.utc)
    return {r.id for r in MemoryService._filter_visible(probe, user_id, now)}


def _upsert_rows(col: Any, ids: list, docs: list, metas: list) -> None:
    col.upsert(ids=ids, documents=docs, metadatas=metas)


def _status_of(meta: Any) -> str:
    return str((meta or {}).get("status", "approved") or "approved").strip().lower()


async def _under_owner_lock(svc: Any, user_id: str, fn: Callable[[], Any]) -> Any:
    """Run ``fn`` in the executor under the owner's memory lock (``svc._user_locks[user_id]``, the key ``erase_rows`` and
    ``review`` take), BOUNDED: the compaction gate is waited for OUTSIDE the lock, and inside it the lease admission gives up
    after ``_WRITE_ADMIT_S`` (then the lock is released and the gate waited for again). So a forget never queues behind a
    store maintenance wait, only behind one admitted re-check + write."""
    from memory_service import MemoryServiceError, _wait_for_maintenance_gate, collection_op

    def _bounded() -> Any:
        with collection_op(timeout=_WRITE_ADMIT_S):
            return fn()

    loop = asyncio.get_running_loop()
    locks = getattr(svc, "_user_locks", None)
    for attempt in range(_WRITE_TRIES):
        await loop.run_in_executor(None, night_dry_run.carry(_wait_for_maintenance_gate))   # run_in_executor copies no context
        try:
            if locks is None:
                return await loop.run_in_executor(None, night_dry_run.carry(_bounded))
            async with locks.setdefault(user_id, asyncio.Lock()):
                return await loop.run_in_executor(None, night_dry_run.carry(_bounded))
        except MemoryServiceError:
            if attempt == _WRITE_TRIES - 1:
                raise


async def _store_upsert(svc: Any, user_id: str, col: Any, *, ids: list, documents: list, metadatas: list,
                        prior_status: Optional[list] = None, update_only: bool = False) -> None:
    """A pass's ``col.upsert`` off the loop: re-checked and written under the owner's lock (``_under_owner_lock``), only
    for rows still live (``_live_ids``). Off the loop a pass's write can interleave with a forget, so a row erased or
    soft-forgotten since the pass read it is never written back (forgotten means forever); a live row gets exactly the
    old write. ``prior_status`` = each row's status as the pass READ it (default: the status being written). ``update_only``:
    rewrite rows that EXIST (``_update_existing``), never create one - for a pass that only modifies (the night-write rule)."""
    prior = list(prior_status) if prior_status is not None else [_status_of(m) for m in metadatas]
    # The lock is keyed by the row's STORED owner - the key ``review`` (soft forget) takes from the row and ``erase_rows`` is
    # called with - so an alias spelling of the pass's user id still serialises with a forget of the same rows.
    owners: dict = {}
    for k, m in enumerate(metadatas):
        owners.setdefault(str((m or {}).get("user_id") or (m or {}).get("wing") or user_id), []).append(k)
    for owner, idx in owners.items():
        def _write(idx: list = idx) -> None:
            live = _live_ids(col, user_id, [ids[k] for k in idx], [prior[k] for k in idx])
            keep = [k for k in idx if ids[k] in live]
            if keep:
                put = _update_existing if update_only else _upsert_rows
                put(col, [ids[k] for k in keep], [documents[k] for k in keep], [metadatas[k] for k in keep])

        await _under_owner_lock(svc, owner, _write)


def _strict_links() -> bool:
    """``ZOE_PEOPLE_STRICT_ATTACH`` (``person_extractor.strict_attach_enabled``); False when unreadable."""
    try:
        from person_extractor import strict_attach_enabled

        return strict_attach_enabled()
    except Exception:  # noqa: BLE001
        return False


def _split_slugs(metas, docs) -> frozenset:
    """The pending slugs that visibly hold MORE than one person: two different values of a kind a person has one of
    (two birthdays for ``slug:sam``). Pure."""
    import person_extractor as pe

    seen: dict = {}
    for meta, doc in zip(metas or (), docs or ()):
        meta = meta or {}
        slug = str(meta.get("entity_id") or "")
        kind = str(meta.get("pattern_type") or meta.get("candidate_pattern_type") or "").strip().lower()
        if not slug or not kind or kind in pe.MULTI_VALUED_KINDS:
            continue
        seen.setdefault((slug, kind), set()).add(pe._normalized_fact_value(str(doc or ""), _name_from_pending_slug(slug)))
    return frozenset(slug for (slug, _kind), values in seen.items() if len(values) > 1)


async def _relink_supported(name: str, person_uuid: str, user_id: str, db, meta: dict, doc: str, split: bool) -> bool:
    """Strict attach, the idle relinker: may this pending row be re-keyed to the ONE contact its slug name now matches?

    A pending slug is a NAME, not a person: every unknown "Sam" was filed under ``slug:sam``, and whoever becomes a
    contact first would otherwise collect them all. There is no confirmed link to read (nothing records that the member
    said "that Sam is this contact"), so the row's own words must carry it - the same rule the writers use
    (``person_extractor.name_context_supports`` over the fact and the turn it was read from): the words give the name the
    role the contact has on file, or hold the contact's full name (two words or more). A slug that visibly holds two
    people (``_split_slugs``) is never relinked on the full name alone. Anything else stays pending."""
    import person_extractor as pe
    from memory_extractor import _person_name_and_role

    stored, role = await _person_name_and_role(person_uuid, user_id, db)
    if not stored:
        return False
    words = f"{doc}\n{meta.get('source_excerpt') or ''}"
    if split:
        return bool(role) and pe._roles_agree(pe._stated_roles(name, words), role, every=True)   # one matching role never outweighs a conflicting one
    return pe.name_context_supports(name, stored, role, words)


async def _resolve_pending_person_links(user_id: str, db=None) -> dict:
    """Idle pass: re-link ``person_pending`` facts to a real ``people.id``.

    Scans this user's ``person_pending`` memories, resolves the slug'd name via
    ``person_extractor._resolve_person_uuid``, and — when a contact now exists —
    rewrites ``entity_id`` → the ``people.id`` and flips ``entity_type``
    ``person_pending`` → ``person``. The rewrite is a **metadata-only**
    ``col.update`` (no document → Chroma does NOT re-embed), the same path
    ``tick_access`` uses.

    Default-OFF: a true no-op (no DB open, no store scan) unless
    ``ZOE_MEMORY_LINK_RESOLVER_ENABLED`` is set. Runs only in the idle dream
    cycle, so it never touches the turn path.
    """
    result = {"user_id": user_id, "scanned": 0, "relinked": 0}
    if not memory_link_resolver_enabled():
        return result

    from person_extractor import _ensure_db
    from memory_extractor import _resolve_unique_person_uuid
    from memory_service import get_memory_service, is_guest_memory_user, leased_drawers

    if not user_id or is_guest_memory_user(user_id):
        return result

    _db, opened = await _ensure_db(db)
    if _db is None:
        return result
    try:
        svc = get_memory_service()
        col = leased_drawers(svc)   # per-call lease: never a handle across an await
        strict = _strict_links()    # ZOE_PEOPLE_STRICT_ATTACH, read ONCE per pass (never per row)
        # Owner + status scoped scan: only THIS user's still-pending person facts.
        results = await _store(
            col.get,
            where={"$and": [
                {"user_id": {"$eq": user_id}},
                {"entity_type": {"$eq": "person_pending"}},
            ]},
            include=["metadatas", "documents"] if strict else ["metadatas"],
        )
        ids = results.get("ids") or []
        metas = results.get("metadatas") or []
        docs = split = None         # strict only: the flag-off pass computes nothing beyond the metadata scan
        if strict:
            documents = results.get("documents") or []
            docs = dict(zip(ids, documents))
            split = _split_slugs(metas, documents)
        for mem_id, meta in zip(ids, metas):
            meta = dict(meta) if meta else {}
            result["scanned"] += 1
            name = _name_from_pending_slug(str(meta.get("entity_id") or ""))
            if not name:
                continue
            # Unambiguous match only — never guess "Sam" onto "Samantha" and
            # permanently rewrite the fact to the wrong person.
            person_uuid = await _resolve_unique_person_uuid(name, user_id, _db)
            if not person_uuid:
                continue
            if strict and not await _relink_supported(
                    name, str(person_uuid), user_id, _db, meta, str(docs.get(mem_id) or ""),
                    str(meta.get("entity_id") or "") in split):
                logger.info("link_resolver: %s kept pending - the name alone is not a link user=%s", mem_id, user_id)
                continue
            # Relink through the memory service so the metadata-only rewrite runs
            # under the SAME per-user lock as tick_access (no lost-update race).
            if await svc.relink_entity(user_id, mem_id, "person", str(person_uuid), acting=memory_actor.AUTOMATIC):
                result["relinked"] += 1
                logger.info(
                    "link_resolver: relinked %s -> person %s user=%s",
                    mem_id, person_uuid, user_id,
                )
    except Exception as exc:
        logger.warning("link_resolver: scan failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
    finally:
        if opened and _db is not None:
            try:
                await _db.close()
            except Exception:
                pass
    return result


def _count_drop(source: str, guard: str, *, gate: bool = True) -> None:
    """Put one guard / dedup drop in the reject ledger (reason ``guard_<guard>``). Never raises."""
    try:
        from memory_reject_ledger import record_guard_drop
        record_guard_drop(source, guard, gate=gate)
    except Exception:  # noqa: BLE001 - bookkeeping must never block a write path
        pass


def _passes_quality_gate(text: str) -> bool:
    """Quality gate for the digest/synthesis LLM passes, which occasionally emit
    non-facts ("The provided facts illustrate…", transcript echoes) that then
    pollute recall. Mirrors the gate the conversational writers already apply.
    Degrades to accept if the gate is unavailable so we never silently drop a
    real fact."""
    try:
        from memory_quality import is_storable_fact
        ok, reason = is_storable_fact(text)
        if not ok:
            # This gate used to drop silently (reason discarded, no log, no counter).
            from memory_reject_ledger import record_reject
            record_reject("digest", reason)
        return ok
    except Exception:
        return True


# Moved to user_filters so proactive/ can share it without importing this module.
_message_owner_expr = message_owner_expr


def _message_owner_users_sql(*, today_only: bool, lookback_hours: int | None = None,
                             cutoff: bool = False) -> str:
    """Users with chat activity, optionally windowed.

    ``lookback_hours`` selects a ROLLING window ending now and takes precedence
    over ``today_only``. With ``cutoff=True`` the window instead ends at a
    caller-supplied ``?::timestamptz`` (bound as ``(cutoff, hours, cutoff)``),
    so the nightly pass can hand the SAME instant to selection and to the
    input probe — otherwise a turn landing between the two calls reads as
    "turns exist but nobody was selected" (Greptile P2 on #1682).

    It exists because ``today_only`` is calendar-day based and the nightly
    digest fires at 03:00: "today" was therefore a three-hour-old window
    (00:00-03:00), while the conversations the job exists to digest happened the
    previous day and fell on the far side of midnight. Measured effect: 10
    consecutive nightly runs (2026-07-11..07-20) each completed cleanly and
    reported 0 users processed with all-zero effects.
    """
    owner_expr = _message_owner_expr()
    date_clause = ""
    if lookback_hours is not None and cutoff:
        date_clause = """
          AND cm.created_at::timestamptz >=
              (?::timestamptz - make_interval(hours => ?::int))
          AND cm.created_at::timestamptz < ?::timestamptz
        """
    elif lookback_hours is not None:
        # Same cast discipline as the calendar clause below: through the
        # positional-compat layer an uncast placeholder binds as "unknown" and
        # overload resolution fails, silently zeroing the result rather than
        # erroring. (Keep this SQL free of literal question marks, including in
        # comments — the compat layer counts them as placeholders.)
        date_clause = """
          AND cm.created_at::timestamptz >=
              (now()::timestamptz - make_interval(hours => ?::int))
        """
    elif today_only:
        # Casts are load-bearing. Through the asyncpg positional-compat layer, an
        # uncast timezone placeholder binds as "unknown" and the timestamp operand
        # collapses to text, so overload resolution fails ("function
        # pg_catalog.timezone(unknown, text) does not exist") and the whole
        # discovery query errors — silently zeroing out active-user detection.
        # The ::text zone cast + now()::timestamptz pin the timezone(text,
        # timestamptz) overload. (Keep this SQL free of literal question marks,
        # including in comments — the compat layer counts them as placeholders.)
        date_clause = """
          AND (cm.created_at::timestamptz AT TIME ZONE ?::text)::date =
              (now()::timestamptz AT TIME ZONE ?::text)::date
        """
    return f"""
        SELECT DISTINCT owner.user_id
        FROM (
            SELECT {owner_expr} AS user_id
            FROM chat_messages cm
            JOIN chat_sessions cs ON cm.session_id = cs.id
            WHERE cm.role = 'user'
            {date_clause}
        ) owner
        WHERE owner.user_id IS NOT NULL
        """

def _shared_rules() -> str:
    """The date-order + no-guessed-roles + reading-rule lines every fact-extraction prompt carries
    (date_locale.PROMPT_RULE, people_roles.PROMPT_RULES, memory_extraction_rules.FACT_RULES) — one source, so the turn digest,
    the nightly digest and the idle consolidation cannot drift apart."""
    from date_locale import PROMPT_RULE
    from memory_extraction_rules import FACT_RULES
    from people_roles import PROMPT_RULES

    return f"{PROMPT_RULE}\n{PROMPT_RULES}\n{FACT_RULES}\n"


_SHARED_RULES = _shared_rules()
from memory_extraction_rules import FEELING_RULES as _FEELING_RULES  # noqa: E402 - beside the shared rules it extends

_EXTRACTION_PROMPT = """\
You are extracting personal facts from a chat transcript. Only extract facts the user explicitly stated about themselves, their family, preferences, or life. Do NOT infer, assume, or add anything not stated directly.

Return ONLY a JSON array (no preamble, no explanation). Each item has:
  "type": one of "profile" | "preference" | "habit" | "event" | "relationship" | "health"
  "fact": a single concise sentence (max 150 chars) in third-person (e.g. "User is 44 years old")
  "quote": the user's OWN words that state it, copied EXACTLY from ONE chat message below (a fact about the user needs words where the user speaks about themself: "I", "my", "me"). A name that merely appears in a message is not a fact about the user.

If nothing personal was stated, return: []

""" + _SHARED_RULES + """
Chat messages (user turns only):
{chat_text}
"""


# For contradiction checks we want a single-token yes/no so the decision is
# cheap and unambiguous. The schema lets us also capture *which* existing fact
# is contradicted when multiple candidates are evaluated at once.
# Temperature=0 removes jitter.
_CONTRADICTION_PROMPT = """\
You are judging whether a NEW fact contradicts an EXISTING fact about the same person.

Two facts CONTRADICT only if they cannot both be true at the same time about the same subject
(e.g. "User lives in Sydney" vs "User lives in Melbourne" — contradiction;
 "User likes coffee" vs "User likes tea" — NOT a contradiction, both can be true).

NEW fact:
{new_fact}

EXISTING fact:
{existing_fact}

Return ONLY one JSON object, nothing else:
  {{"contradicts": true|false, "reason": "<=15 words"}}
"""


# ── Emotional memory extraction ───────────────────────────────────────────────
# Identifies emotionally significant moments from conversations. Stored with
# memory_type="emotional_moment" so the agent can surface them as relationship
# context — the emotional arc of the user's life, not just facts about it.
_EMOTIONAL_EXTRACTION_PROMPT = """\
You are identifying emotionally significant moments from a conversation.

Look for: strong emotions the person expressed, important personal news they shared, \
moments where the interaction carried real emotional weight.

Return ONLY a JSON array (or [] if nothing qualifies):
  "moment": what happened, written in third-person, max 150 chars
  "emotion": one of joy | excitement | anxiety | sadness | frustration | pride | relief | love | grief | other
  "significance": integer 1-3  (1=minor, 2=notable, 3=major life moment)

Only include moments with significance >= 2. If nothing qualifies, return [].
Only a feeling the person said counts. """ + _FEELING_RULES + """

Conversation (user turns only):
{chat_text}
"""


_TURN_EXTRACTION_PROMPT = """\
You are extracting personal facts from a single chat exchange. Only extract facts the user explicitly stated about themselves, their family, pets, preferences, or life. Do NOT infer or assume anything not stated directly.

Return ONLY a JSON array (no preamble). Each item:
  "type": one of "profile" | "preference" | "habit" | "event" | "relationship" | "health" | "pet"
  "fact": a single concise sentence in third-person (max 120 chars, e.g. "User's dog is named Teddy")

If the user said how they FEEL about it (anxious, worried, excited, sad, stressed, proud…), keep that feeling in the fact — e.g. "User is anxious about their job interview on Friday", not just "User has a job interview on Friday". Never add a feeling the user did not state.

If the user names a person AND says something is happening with them (a trip, visit, arrival, move, plan), return BOTH: one fact for who the person is, and one fact for the event that keeps who, what, where and when — e.g. for "my brother Tomás is driving down from Porto on Saturday": "User's brother is named Tomás" AND "User's brother Tomás is driving down from Porto on Saturday". Never drop the place or the day.

If nothing personal was stated, return: []

""" + _SHARED_RULES + """
User said: {user_message}
"""


# The CLAIM ROW (structural floors, ZOE_STRUCTURAL_CLAIMS shadow|enforce): each fact is also read ONCE into a structured row -
# subject, predicate, value, polarity, modality, tense, and the user's own words - so polarity / hedge / tense are decided
# here, in the model that reads every language, and never re-derived from English word lists later
# (docs/research/structural-floors-2026-10-09.md section 5.1). The fact sentence and its type are exactly as before.
def _claim_row_rules() -> str:
    import structural_claims

    return ("Each item ALSO has \"claim\": the same fact as a structured row, read ONLY from what the user said:\n"
            + structural_claims.CLAIM_FIELD_RULES
            + "A correction or a contrast (\"my mum lives in Bendigo, not Ballarat\") is TWO items: the new fact (pol affirm) and the old value (pol negate, quote \"not Ballarat\").\n\n")


def _turn_prompt_claims() -> str:
    """The ``enforce`` prompt: the legacy one with the claim-row rules added (built per call; ``shadow`` and ``off`` never use it)."""
    return _TURN_EXTRACTION_PROMPT.replace(
        "If nothing personal was stated, return: []\n", _claim_row_rules() + "If nothing personal was stated, return: []\n", 1)
_CLAIM_MAX_TOKENS = 640        # ~20 s at the brain's measured decode rate: a worst-case claim-row call stays under the timeout
_CLAIM_TIMEOUT_S = 30.0


def _turn_prompt():
    """The turn-digest prompt and its token budget: the legacy prompt, byte for byte, in ``off`` AND ``shadow``. Only ``enforce`` asks
    the extractor for the claim row in the same call (``structural_claims.inline``)."""
    import structural_claims

    if structural_claims.inline():
        return _turn_prompt_claims(), _CLAIM_MAX_TOKENS
    return _TURN_EXTRACTION_PROMPT, 256


_AFFECT_STOPWORDS = frozenset({
    "user", "users", "user's", "their", "they", "about", "with", "that", "this",
    "have", "has", "will", "from", "into", "when", "what", "been", "being",
    "honestly", "pretty", "really", "feel", "feels", "feeling", "keep",
    # time words: two facts that merely share a day are not the same topic
    # ("…interview on Friday. My sister arrives Friday" — Greptile #1762)
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "today", "tonight", "tomorrow", "yesterday", "morning", "afternoon", "evening",
    "week", "weekend", "month", "year", "next", "last", "later", "soon",
    "january", "february", "march", "april", "june", "july", "august",
    "september", "october", "november", "december",
})
_FACT_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
# The feeling words themselves say nothing about WHICH fact the feeling is
# about, so they never count toward attribution.
_AFFECT_WORDS = frozenset({
    "anxious", "anxiety", "nervous", "edge", "uneasy", "worried", "worrying",
    "dreading", "stressed", "stressing", "pressure", "scared", "afraid",
    "terrified", "frightened", "overwhelmed", "swamped", "down", "miserable",
    "heartbroken", "gutted", "upset", "lonely", "frustrated", "annoyed",
    "exhausted", "drained", "burnt", "burned", "worn", "excited", "thrilled",
    "pumped", "happy", "delighted", "proud", "relieved", "wait",
})


def _content_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9']+", (text or "").lower())
            if len(t) > 3 and t not in _AFFECT_STOPWORDS}


# Words that describe a MOOD rather than name a thing ("a bit rough lately").
# Only used to decide whether a stored fact has a topic at all.
_MOOD_FILLER_WORDS = frozenset({
    "rough", "tough", "awful", "terrible", "stressful", "lately", "quite",
    "little", "very", "much", "kind", "sort", "generally", "overall", "mood",
    "vibe", "vibes", "day", "days", "night", "nights", "bad", "hard", "long",
    "tired", "sleepy", "grumpy", "cranky", "irritable", "moody", "restless",
    "jittery", "tense", "emotional", "great", "good", "okay", "fine", "better",
    "worse", "lonely", "blue",
    # past / perfect forms of a mood report ("User felt down today", "User has
    # been feeling on edge", "User seemed tense", "User got overwhelmed") and
    # "a rough time / moment" — Greptile #1768
    "felt", "seemed", "seems", "seem", "seeming", "getting", "gotten", "became",
    "become", "becoming", "time", "times", "moment", "moments", "somewhat",
    "rather", "wasn't", "isn't", "hasn't", "feelings",
})


def fact_has_topic(text: str) -> bool:
    """True when a stored fact names SOMETHING beyond a mood — a thing a
    check-in could ask about ("…anxious about their job interview at the
    aquarium") — and False for a bare mood report ("User has been feeling a bit
    on edge today"). Content words only: stopwords, time words, feeling words
    and mood fillers never count.

    A bare mood report is usually what the user is saying RIGHT NOW (the digest
    stores today's "I'm on edge" seconds after the turn), so it must never be
    the continuity focus: "how is feeling on edge going?" is not a check-in
    (Samantha bar S4 round 3)."""
    return bool(_content_tokens(text) - _AFFECT_WORDS - _MOOD_FILLER_WORDS)


def _affect_for_fact(fact: str, affect: str, sentence: str, message: str = "") -> str:
    """The turn's first-person feeling, if this fact came from the sentence that
    carried it — else "". Sentence-level attribution, not a shared word:

    * content words only — stopwords, time words (weekdays, months, "today"…)
      and the feeling words themselves never count, so a shared "Friday" proves
      nothing;
    * the fact must share at least one content word with the feeling sentence
      (the digest often SHORTENS: "User has a job interview on Friday" keeps only
      "interview" from "…anxious about my job interview at the aquarium…");
    * and the feeling sentence must win UNIQUELY — strictly more shared words
      than any other sentence of the message. A fact that belongs to a
      neighbouring sentence ("My sister arrives Friday") loses, and a tie is
      ambiguous and attaches nothing.
    """
    if not affect or not sentence:
        return ""
    fact_tokens = _content_tokens(fact)
    overlap = len(fact_tokens & (_content_tokens(sentence) - _AFFECT_WORDS))
    if overlap < 1:
        return ""
    feel_norm = sentence.strip()
    for other in _FACT_SENTENCE_SPLIT_RE.split(message or ""):
        other = other.strip()
        if not other or other == feel_norm or feel_norm in other:
            continue
        if len(fact_tokens & (_content_tokens(other) - _AFFECT_WORDS)) >= overlap:
            return ""
    return affect


_LABELS = ("promote", "anchor", "hold")


def _closed(value: Any, allowed: tuple[str, ...]) -> str:
    """``value`` if it is one of the CLOSED set ``allowed``, else the fixed word ``other``: extractor output reaches a log
    line only through this clamp (a claim row's fields come from model JSON, and ``pred`` can carry free text after ``kin:``)."""
    return value if isinstance(value, str) and value in allowed else "other"


def _claim_label(md: dict) -> str:
    """``<pred>/<pol>/<mod>/<tense>:<lexical>><structural>`` of a row's claim row, or ``-``: what the extractor read and what
    each floor made of it. Every part is clamped to its closed vocabulary (``structural_claims.PREDICATES`` /
    ``POLARITIES`` / ``MODALITIES`` / ``TENSES``; the lexical / structural labels are promote|anchor|hold) with anything else
    logged as ``other``; a ``kin:<code>`` predicate logs as ``kin`` (its code is model text). Never the obj / subj / quote."""
    raw = md.get("claim")
    if not raw:
        return "-"
    try:
        import structural_claims as sc
        c = json.loads(raw) if isinstance(raw, str) else dict(raw)
        pred = str(c.get("pred") or "")
        pred = "kin" if pred.startswith("kin:") else _closed(pred, sc.PREDICATES)
        return "%s/%s/%s/%s:%s>%s" % (pred, _closed(c.get("pol"), sc.POLARITIES), _closed(c.get("mod"), sc.MODALITIES),
                                      _closed(c.get("tense"), sc.TENSES), _closed(md.get("claim_lexical") or "-", _LABELS + ("-",)),
                                      _closed(md.get("claim_structural") or "-", _LABELS + ("-",)))
    except Exception:  # noqa: BLE001
        return "-"


def log_row(lane: str, user_id: str, ref, outcome: str) -> None:
    """ONE INFO line per row a digest stored or parked, so a live incident can be REPLAYED instead of guessed at
    (the day-sim 6n diagnosis had no record of what the extractor wrote or how the row was classed):

        MEMORY_ROW lane=<turn_digest|digest|emotional> outcome=<stored|parked|edited|held> user=<id> id=<row id>
        class=<authority class> promoted=<yes|no> basis=<authority basis> status=<row status> type=<memory type>
        row=len=<chars> utt=<12 hex>

    ``row`` is ``log_redaction.utterance_tag`` of the stored row text - the length and an equality key, NEVER the words: the
    service log sits outside the forget cascade and rotates by size, so household memory text must not be written to it
    (privacy sweep 2026-11-14; the line used to carry ``wording='<row text>'``). Read the row itself by ``id`` from the store.

    ``promoted`` is the promotion verdict: yes = the owner's one verbatim sentence ENTAILED the fact
    (``memory_authority.VERBATIM_BASIS``), so a retraction earns the standing of the owner's own words; no = it did
    not (a candidate is parked as a dispute instead). The tag covers the row's own text, never the owner's turn (no
    ``source_excerpt`` / anchor is read here). Post-turn only (the background digest); never raises; the tag is
    hex and digits, so a newline in the text cannot forge a line."""
    try:
        if ref is None:
            return
        md = getattr(ref, "metadata", None) or {}
        basis = str(md.get("authority_basis") or "-")
        logger.info(
            "MEMORY_ROW lane=%s outcome=%s user=%s id=%s class=%s promoted=%s basis=%s status=%s type=%s row=%s",
            lane, outcome, user_id, getattr(ref, "id", "-"), md.get("authority_class") or "-",
            "yes" if basis == memory_authority.VERBATIM_BASIS else "no", basis,
            md.get("status") or "-", md.get("memory_type") or "-",
            _log_redaction.utterance_tag(getattr(ref, "text", "") or ""))
        clamped = _claim_label(md)  # every part is from a closed vocabulary (see _closed); never raw extractor text
        if clamped != "-":
            # the claim row's own line (the MEMORY_ROW format above is a pinned contract): what the extractor read, and what each
            # floor made of it
            logger.info("MEMORY_ROW_CLAIM lane=%s id=%s claim=%s", lane, getattr(ref, "id", "-"), clamped)
    except Exception:  # noqa: BLE001 - a log line must never fail a digest
        pass


def _implicit_change_cue(user_message: str, enabled: bool | None = None) -> str | None:
    """The utterance's change-of-state cue when ZOE_MEMORY_IMPLICIT_SUPERSEDE is on,
    else None (memory_supersede; off = the turn digest is unchanged). ``enabled`` is the caller's already-read flag
    (the turn digest reads it once); ``None`` = read it here."""
    try:
        if enabled is False:        # the caller already read the flag: off imports nothing
            return None
        import memory_supersede

        return memory_supersede.utterance_cue(user_message) if (memory_supersede.enabled() if enabled is None else enabled) else None
    except Exception:
        return None


_ATTRIBUTE_QUESTION_RE = re.compile(
    r"\b(?:where|live|living|work|job|employ|name|called|old|age|born|birthday|moved|stay)\w*\b", re.IGNORECASE)


@_conv_handle.accessor
async def prev_assistant_question(user_id: str, session_id: str | None, user_message: str,
                                  db=None) -> str:
    """The assistant message that immediately preceded ``user_message`` in its session, when it
    is a QUESTION about a personal attribute ("Where do you live now?") - the context a short
    elliptical answer ("no, Perth now", "it's Alex") needs. Context only: assistant text is
    never evidence for a fact about the user (memory_authority.supports). "" when there is
    none / on any failure. ``session_id``: a verified ``conversation_handle`` (a bare id reads nothing)."""
    import conversation_handle as _conv

    if not session_id or not user_message or not _conv.is_verified(session_id, "memory_digest.prev_assistant_question"):
        return ""
    sql = """
        SELECT a.content FROM chat_messages a
        WHERE a.session_id = ? AND a.role = 'assistant'
          AND a.created_at::timestamptz < (
                SELECT max(u.created_at::timestamptz) FROM chat_messages u
                WHERE u.session_id = ? AND u.role = 'user' AND u.content = ?)
        ORDER BY a.created_at::timestamptz DESC LIMIT 1
    """
    try:
        from db_pool import get_db_ctx  # type: ignore[import]

        async with get_db_ctx() as _db:
            row = await (await _db.execute(sql, (session_id, session_id, user_message))).fetchone()
        q = str(row[0] or "").strip() if row else ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("prev_assistant_question failed: %s", type(exc).__name__)
        return ""
    return q[-300:] if q.endswith("?") and _ATTRIBUTE_QUESTION_RE.search(q) else ""


async def latest_user_turn(user_id: str, *, within_minutes: int = 10, db=None) -> str:
    """The member's most recent user turn (any session) within ``within_minutes`` - the turn an
    explicit "remember ..." tool call belongs to. "" on none / failure."""
    sql = """
        SELECT cm.content FROM chat_messages cm JOIN chat_sessions cs ON cm.session_id = cs.id
        WHERE """ + _message_owner_expr() + """ = ? AND cm.role = 'user'
          AND cm.created_at::timestamptz >= (now()::timestamptz - make_interval(mins => ?::int))
        ORDER BY cm.created_at::timestamptz DESC LIMIT 1
    """
    try:
        from db_pool import get_db_ctx  # type: ignore[import]

        async with get_db_ctx() as _db:
            row = await (await _db.execute(sql, (user_id, within_minutes))).fetchone()
        return str(row[0] or "").strip() if row else ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("latest_user_turn failed: %s", type(exc).__name__)
        return ""


def _salvage_items(raw: str) -> list:
    """The complete top-level ``{...}`` items of a JSON array reply that did not parse whole (cut off mid-item)."""
    out: list = []
    depth, begin, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                begin = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and begin >= 0:
                try:
                    item = json.loads(raw[begin:i + 1])
                except (json.JSONDecodeError, ValueError):
                    item = None
                if isinstance(item, dict):
                    out.append(item)
                begin = -1
    return out


def _flat_words(text: str) -> str:
    """Lower-case words only, single-spaced: the comparison form for "is this quote in that turn"."""
    return " ".join(re.findall(r"[^\W_]+", str(text or "").lower()))


def _read_claims(facts: list) -> list:
    """The parsed claim row of each extracted item (None where absent / malformed / the flag is off)."""
    import structural_claims as sc

    if not sc.inline():
        return [None] * len(facts)
    out: list = []
    for item in facts:
        claim = None
        if isinstance(item, dict):
            claim, why = sc.parse_claim(item.get("claim"))
            sc.STATS[("claim_parse", "ok" if claim is not None else (why if item.get("claim") else "absent"))] += 1
        out.append(claim)
    if any(out):
        logger.info("STRUCTURAL_CLAIMS rows=%d with_claim=%d", len(out), sum(1 for c in out if c is not None))
    return out


def _contrast_negations(claims: list) -> set:
    """Indexes of the "not Y" halves of a contrast: a negate claim beside an affirm claim of the same subject and
    predicate with a different value. They retire Y's row by key; they are not facts to store."""
    import structural_claims as sc

    out: set = set()
    for i, c in enumerate(claims):
        if c is None or c.pol != "negate" or c.mod != "asserted":
            continue
        for j, o in enumerate(claims):
            if j != i and o is not None and o.pol == "affirm" and o.mod == "asserted" and o.subj == c.subj \
                    and o.pred == c.pred and not sc.value_match(o.obj, c.obj):
                out.add(i)
                break
    return out


def _claim_kwargs(claims: list, idx: int) -> dict:
    """``claim`` / ``claim_siblings`` keyword arguments for the write of item ``idx`` (empty when it has no claim row,
    so a write without one is byte-for-byte the call it always was)."""
    c = claims[idx] if idx < len(claims) else None
    if c is None:
        return {}
    return {"claim": c, "claim_siblings": tuple(o for j, o in enumerate(claims) if j != idx and o is not None)}


def structural_claims_post_read() -> bool:
    try:
        import structural_reader

        return structural_reader.enabled()
    except Exception:  # noqa: BLE001
        return False


async def _shadow_claims_post(svc, user_id: str, user_message: str, stored: list, result: dict) -> None:
    """``ZOE_STRUCTURAL_CLAIMS=shadow``: AFTER the turn's rows are written by the unchanged legacy extraction, read the claim row of
    what was stored with ONE separate bounded call (``structural_reader``), then run the same measurement ``enforce`` runs inline:
    the structural decision beside the lexical one (``STRUCTURAL_FLOOR lane=turn_digest_post``), the would-retire log and the
    off-path verifier's queue. Nothing here writes, edits or retires a row. Never raises into the digest."""
    try:
        import types

        import memory_authority
        import structural_claims as sc
        import structural_reader

        rows = [(ref, fact) for ref, _c, fact in stored if ref is not None][: structural_reader.MAX_FACTS]
        if not rows:
            return
        claims = await structural_reader.read_claims(user_message, [fact for _ref, fact in rows])
        if not any(claims):
            return
        shown: list = []
        for (ref, fact), claim in zip(rows, claims):
            if claim is None:
                continue
            md = dict(getattr(ref, "metadata", None) or {})
            d = sc.decide(fact, claim, user_message, siblings=[o for o in claims if o is not None and o is not claim])
            lexical = memory_authority.label_of_meta(md)
            sc.record("support", "turn_digest_post", d.lang, lexical, d.label, reasons=d.reasons, ambiguous=d.ambiguous)
            md.update({"claim": claim.to_json(), "claim_lexical": lexical, "claim_structural": d.label})
            shown.append((types.SimpleNamespace(id=ref.id, text=getattr(ref, "text", fact), metadata=md), claim, fact))
        if shown:
            await _structural_post(svc, user_id, user_message, shown, [c for _r, c, _f in shown], set(), result)
    except Exception as exc:  # noqa: BLE001 - the measurement never costs the digest its result
        logger.warning("structural shadow reader failed for %s: %s", user_id, type(exc).__name__)


async def _structural_post(svc, user_id: str, user_message: str, stored: list, claims: list, consumed: set,
                           result: dict) -> None:
    """After the turn's rows are written: retire older rows BY CLAIM KEY (shadow logs what it would retire, enforce
    retires) and queue the ambiguous residue for the off-path verifier (shadow-only: it logs, it never decides).
    Never raises into the digest."""
    try:
        import structural_claims as sc
        import structural_verifier
        from memory_supersede import retire_by_claims

        mine = [(ref, c) for ref, c, _fact in stored if c is not None]
        # a denial has no row of its own, so nothing else checks it against the owner's turn: its quote must BE in that turn (a model-invented
        # "not a doctor" beside a valid "I am a nurse" would otherwise retire the old doctor row on the nurse row's authority)
        said = _flat_words(user_message)
        denials = [(None, c) for i, c in enumerate(claims)
                   if i in consumed and c is not None and _flat_words(c.quote) and f" {_flat_words(c.quote)} " in f" {said} "]
        sup = await retire_by_claims(svc, user_id, mine + denials)
        if sup.get("retired"):
            result["superseded"] = result.get("superseded", 0) + sup["retired"]
            from user_model_card import rebuild_user_model_card

            await rebuild_user_model_card(user_id)
        queue = []
        for ref, c, fact in stored:
            if c is None:
                continue
            d = sc.decide(fact, c, user_message, siblings=[o for o in claims if o is not None and o is not c])
            md = getattr(ref, "metadata", None) or {}
            lexical = str(md.get("claim_lexical") or "")
            if d.ambiguous or (lexical and lexical != d.label):
                queue.append(structural_verifier.Item(fact=fact, quote=c.quote, lexical=lexical, structural=d.label,
                                                      lang=d.lang, ambiguous=d.ambiguous, said=user_message))
        if queue:
            await structural_verifier.verify_post_turn(queue, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - the structural half never costs the digest its result
        logger.warning("structural post-turn step failed for %s: %s", user_id, type(exc).__name__)


#: the digest's ``source`` -> the lane the retirement judge speaks for. A source not listed here is left alone.
_QUOTE_RETIRE_LANES = {"turn_digest": "chat", "voice_turn_digest": "voice"}


async def _quote_retire_pass(result: dict, user_id: str, user_message: str, source: str, speaker_verified: "bool | None") -> dict:
    """The per-turn digest's second half: the quote-backed retirement judge (``memory_retire.distill_turn``), on BOTH lanes.

    The change of state a turn carries ("I gave up the cello") is judged HERE, after the reply was given, never in the turn. A voice
    turn is judged once the server's own speaker gate has confirmed the owner. A chat turn is judged for any named account: the
    brain's ``memory_retire`` tool is only an optional extra, because the 4B brain does not call a tool on a statement that asks it
    nothing (S10, 2026-10-09: the tool was disclosed and never called, so nothing ran, not even in shadow). ``ZOE_QUOTE_RETIRE`` =
    shadow (default: log the decision, change nothing) | enforce | off. Never raises; ``result`` is returned (with ``quote_retire`` =
    the decision's action when one was made). An off-the-record turn and a turn the digest skipped for a third-person pronoun
    subject ("she sold the Corolla") are not judged: they are not the owner stating a change of their own. A memory opt-out stops it too."""
    lane = _QUOTE_RETIRE_LANES.get(source)
    if lane and not result.get("off_record") and result.get("skipped_reason") != "pronoun_subject_no_context":
        try:
            import memory_retire
            import user_prefs

            try:                                    # an automatic memory write: the owner's opt-out stops it too
                if await user_prefs.is_memory_opted_out(user_id):
                    return result
            except Exception:  # noqa: BLE001 - an unreadable pref must not stop the walls from judging
                pass
            # the rows THIS turn just wrote are never candidates: "I've got 13.5 thousand saved now" must retire the old amount, not the
            # new one the digest stored a moment ago (QA round 8 - the judge is shown the sentence's top rows, and the new row is the
            # closest to it)
            decision = await memory_retire.distill_turn(user_id, user_message, speaker_verified=speaker_verified, lane=lane,
                                                        exclude_ids=tuple(i for i in result.get("written_ids") or () if i))
            if decision.action not in ("off", "nothing_to_offer"):
                result["quote_retire"] = decision.action
        except Exception as exc:  # noqa: BLE001 - the digest result is already in hand
            logger.debug("run_turn_digest: quote-retire pass failed (%s)", type(exc).__name__)
    return result


def _then_quote_retire(fn):
    """Run ``fn`` (the per-turn digest, unchanged), then ``_quote_retire_pass``. ``functools.wraps`` keeps ``run_turn_digest``'s own source,
    signature and name (``inspect.getsource`` follows ``__wrapped__``). Both halves run as work scheduled for ``user_id``
    (``user_erase_gate.scheduled_here``): the post-turn task's own snapshot, taken when the turn's work was queued, when it has one."""
    @functools.wraps(fn)
    async def wrapper(user_id, user_message, assistant_response="", *, session_id=None, source="turn_digest",
                      speaker_verified=None, turn_at=None, implicit_on=None):
        with erase_gate.scheduled_here(user_id):
            # ``turn_at`` / ``implicit_on`` only when the caller passed one: every other turn calls the digest exactly as before
            result = await fn(user_id, user_message, assistant_response, session_id=session_id, source=source,
                              speaker_verified=speaker_verified, **({"turn_at": turn_at} if turn_at is not None else {}),
                              **({"implicit_on": implicit_on} if implicit_on is not None else {}))
            return await _quote_retire_pass(result, user_id, user_message, source, speaker_verified)
    return wrapper


async def _known_person_names(user_id: str) -> frozenset:
    """Lower-cased names of the people this member has told Zoe about (their ``people`` rows). Empty on any failure. Bounded."""
    try:
        import person_recall_floor

        return frozenset(n.lower() for _pid, n in await person_recall_floor._known_people(user_id))
    except Exception:  # noqa: BLE001 - a read that failed means "nobody known": the lazy possessive is then left alone
        return frozenset()


@_then_quote_retire
async def run_turn_digest(
    user_id: str,
    user_message: str,
    assistant_response: str = "",
    *,
    session_id: str | None = None,
    source: str = "turn_digest",
    speaker_verified: bool | None = None,
    turn_at: float | None = None,
    implicit_on: bool | None = None,
) -> dict:
    """LLM fact extraction on a single conversation exchange.

    ``implicit_on`` is the caller's already-read answer for ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` (the voice lane reads the flag ONCE at
    arrival and passes it down); ``None`` = the caller did not read it, so the digest reads it itself, once.

    Runs in the background after every chat/voice turn. Catches nuanced facts
    that regex patterns miss without waiting for the nightly batch digest.

    Returns a summary dict: {"new": N, "skipped_duplicates": N, "error": ...}
    """
    result: dict = {"user_id": user_id, "new": 0, "skipped_duplicates": 0, "skipped_low_quality": 0}
    # When this turn was said (``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on): the caller's ``turn_at`` (the moment the user's message was
    # saved), else the moment the digest starts. Every row it writes carries it as ``said_at``, so the nightly re-read never
    # mistakes the row for a later statement. Off: nothing is stamped (the rows are exactly main's).
    if implicit_on is None:                         # the turn's one read when the caller made none (the only path that imports)
        import memory_supersede as _ms

        implicit = _ms.enabled()
    else:
        implicit = bool(implicit_on)                # off: no import, no call
    turn_said_meta = ({"said_at": float(turn_at) if turn_at else time.time()} if implicit else {})

    # Nobody identified (a guest / an unrecognised voice): nothing durable is filed, for anyone. The words cannot be attributed
    # to a member later without proof, and the shared guest bucket is not a person's memory (DISCARD; the model call is saved too).
    if is_unidentified(user_id):
        result["skipped_reason"] = "unidentified"
        _count_drop(source, "unidentified", gate=False)
        return result
    # The member was erased after this turn's work was scheduled: nothing of it is mined (the model call is saved; every store below
    # is also checked under the store's own lock, for an erase that lands while the model runs).
    if erase_gate.erased_since_scheduled(user_id):
        result["skipped_reason"] = "erased_since_scheduled"
        from memory_service import _log_erase_drop

        _log_erase_drop(source)
        return result

    # BM5: an off-the-record turn is never digested.
    try:
        import memory_provenance as _mp

        if _mp.is_off_record(user_id, user_message):
            result["off_record"] = True
            return result
    except Exception:  # noqa: BLE001
        pass

    # A pasted email / a system: line / another person's quoted speech is not the owner talking: the model reads
    # (and the facts are anchored to) the owner's own words only (own_words; ZMB I1/I2/I4).
    own = own_words.analyze(user_message)
    if own.changed:
        own_words.count_drops(source, own)
        user_message = own.text
        result["guard"] = list(own.reasons)

    prompt_text = ""
    if user_message and len(user_message.split()) < 4:
        # A SHORT answer to a personal-attribute question ("no, Perth now", "it's Alex") is a
        # fact only in the context of that question: read it with the question (context, never
        # evidence - memory_authority.supports needs the user's own words to carry the value).
        if memory_authority.enabled():
            prompt_text = await prev_assistant_question(user_id, session_id, user_message)
    if not user_message or (len(user_message.split()) < 4 and not prompt_text):
        return result
    # Skip purely procedural messages that can't contain personal facts.
    _skip_starts = ("what is", "what are", "how do", "explain", "tell me about",
                    "what time", "what's the", "search for", "play ", "set a timer",
                    "set timer", "remind me to", "add to my", "what's")
    msg_lower = user_message.lower().strip()
    if any(msg_lower.startswith(s) for s in _skip_starts):
        return result
    # Third-person pronoun subject ("she is allergic to nuts", "he's a doctor"):
    # this single-turn prompt has no antecedent context, so the LLM can only guess
    # who the fact is about — observed misattributing a friend's allergy to THE
    # USER ("The user is allergic to nuts"). The deterministic coreference path
    # (memory_extractor._pronoun_fact_candidates + session-history anchoring) owns
    # these turns; skip the context-free LLM digest rather than let it guess.
    # Possessive starts included ("her birthday is actually…" produced a guessed
    # "User's birthday is March 25." — QA review F2 evidence).
    if re.match(r"^(?:and\s+|oh[,\s]+|btw[,\s]+)?(?:she|he|they|her|his|their)\b", msg_lower):
        result["skipped_reason"] = "pronoun_subject_no_context"
        return result
    # A turn naming an entity the user asked Zoe to forget is not mined (and saves the model call).
    try:
        _kept_turn = await _skip_forgotten_turns(user_id, [user_message], "turn_digest")
    except _forget_ledger_unavailable():
        result["skipped_reason"] = "forget_ledger_unavailable"   # fail-closed; the nightly digest re-reads the day
        return result
    if not _kept_turn:
        result["skipped_reason"] = "forgotten_entity"
        return result

    # The person doubts a trait Zoe holds about them ("I'm not sure I'm a man of faith"): stop serving the row and
    # queue it for review (trait_challenge). Runs before the extractor, which only ever reads what a person IS.
    _challenged = await trait_challenge.apply_challenge(user_id, user_message, speaker_verified=speaker_verified)
    if _challenged:
        result["trait_challenged"] = len(_challenged)

    try:
        from memory_service import get_memory_service, MemoryServiceError  # type: ignore[import]
        svc = get_memory_service()

        # Numeric dates become words (household day-first order) before the model reads
        # them — its default is month-first ("7/8/1991" -> "July 8"). The stored
        # evidence excerpt below stays the user's verbatim words.
        from date_locale import normalize_numeric_dates
        _prompt_template, _max_tokens = _turn_prompt()
        prompt = _prompt_template.format(
            user_message=(f"(replying to Zoe's question: \"{prompt_text}\") " if prompt_text else "")
            + normalize_numeric_dates(user_message)[:600])
        payload = {
            "model": os.environ.get("MEMORY_DIGEST_MODEL", "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"),
            "messages": [
                {"role": "system", "content": "You are a precise fact extractor. Return ONLY valid JSON."},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": _max_tokens,
            "temperature": 0.1,
            "stream": False,
        }

        try:
            _t_llm = time.monotonic()
            async def _llm() -> str:
                async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(20.0 if _max_tokens == 256 else _CLAIM_TIMEOUT_S))) as client:
                    resp = await client.post(f"{_GEMMA_URL}/v1/chat/completions", json=payload)
                    resp.raise_for_status()
                    return resp.json()["choices"][0]["message"]["content"].strip()

            # Post-turn pass on the brain's ONE slot: waits out a hot conversation and yields to a household turn that starts
            # while it runs (brain_slot_guard.run_background) so it can neither evict nor delay the conversation.
            raw = await brain_slot_guard.run_background("turn_digest", _llm)
            if _max_tokens != 256:
                # the claim row costs output tokens on the brain's one slot: log the call so the delta is measurable
                logger.info("STRUCTURAL_EXTRACT lane=%s ms=%d max_tokens=%d", source, int((time.monotonic() - _t_llm) * 1000), _max_tokens)
        except Exception as exc:
            logger.debug("turn_digest: LLM call failed for %s: %s", user_id, _log_redaction.exc_tag(exc))
            return result

        # Parse JSON array from response
        try:
            raw = strip_code_fence(raw)
            start = raw.find("[")
            end = raw.rfind("]") + 1
            if start == -1 or end == 0:
                # the claim rows make the reply longer: a reply cut by max_tokens (no closing bracket) still yields every item that
                # COMPLETED. The legacy prompt keeps its all-or-nothing parse, byte for byte.
                facts = _salvage_items(raw) if (_max_tokens != 256 and start != -1) else None
                if not facts:
                    return result
            else:
                facts = json.loads(raw[start:end])
                if not isinstance(facts, list):
                    return result
        except (json.JSONDecodeError, ValueError):
            facts = _salvage_items(raw) if _max_tokens != 256 else None
            if not facts:
                return result

        if not facts:
            return result

        # Light dedup: load existing facts as a text blob for word-overlap check
        try:
            from zoe_agent import _mempalace_load_user_facts  # type: ignore[import]
            existing_text = await _mempalace_load_user_facts(user_id, limit=50)
        except Exception:
            existing_text = ""

        import hashlib as _hashlib
        base_turn_id = _hashlib.sha1(user_message.encode("utf-8", "ignore")).hexdigest()[:16]
        # The digest model can flatten "I'm anxious about X" to "User has X".
        # Read the feeling from the user's OWN words and store it beside the
        # fact (metadata `affect`, stored as candidate_affect) so continuity can
        # still say how they felt.
        from memory_gate import extract_affect
        turn_affect, affect_sentence = extract_affect(user_message)
        # Verbatim evidence beside each distilled fact; MemoryService scrubs
        # and caps it at the write boundary.
        turn_excerpt = " ".join(user_message.split())
        # Implicit supersede (gap #4, flag-dark ZOE_MEMORY_IMPLICIT_SUPERSEDE): None
        # unless the flag is on AND the user's own words carry a change-of-state cue.
        change_cue = _implicit_change_cue(user_message, implicit)
        changed_refs: list = []
        fresh_candidates: list = []
        existing_rows = None  # approved rows, read once, only for a cue turn
        recent_texts = None   # the owner's recent messages (newest first, this one first), read once, only for a subjectless fact

        # The claim rows the extractor attached (ZOE_STRUCTURAL_CLAIMS shadow|enforce): parsed once, validated against the
        # closed vocabularies; a fact whose claim is missing or malformed is simply judged by the lexical floor, as before.
        item_claims = _read_claims(facts)
        consumed = _contrast_negations(item_claims)
        stored_claims: list = []        # (ref, claim, fact) for every row this turn wrote or edited

        for idx, item in enumerate(facts):
            if idx in consumed:
                continue          # the "not Y" half of a contrast: it retires Y's row (below); it is not a fact to store
            fact = (item.get("fact") or "").strip()
            if not fact or len(fact) < 8:
                continue
            claim_kw = _claim_kwargs(item_claims, idx)
            # A fact that opens on "He" / "His" is about nobody: the extractor copied the pronoun from a message whose antecedent was
            # said a turn earlier. Settle it from the owner's own recent words ("my <relation>", exactly one) or hold it - never store
            # a subjectless row (found in a live review, 2026-10-12; e.g. "His roster has changed a lot.", "He has been in and out of meetings.").
            validate_text = user_message
            try:
                from memory_quality import resolve_subjectless_fact, subjectless_pronoun_fact
                if subjectless_pronoun_fact(fact):
                    if recent_texts is None:
                        recent_texts = [user_message]
                        if session_id:
                            try:
                                from memory_extractor import _load_recent_user_messages
                                recent_texts += await _load_recent_user_messages(user_id, session_id, user_message, limit=4)
                            except Exception:  # noqa: BLE001 - no history is "unresolved", not a failed digest
                                pass
                    resolved = resolve_subjectless_fact(fact, recent_texts)
                    if resolved is None:
                        result["skipped_low_quality"] += 1
                        _count_drop("turn_digest", "subjectless_pronoun")
                        logger.info("run_turn_digest: held a subjectless pronoun fact (antecedent not settled): %s", _log_redaction.utterance_tag(fact))
                        continue
                    logger.info("run_turn_digest: resolved a pronoun subject from the owner's recent words")
                    fact, validate_text = resolved, "\n".join(recent_texts)
            except Exception:  # noqa: BLE001 - the guard must never take the digest down
                pass
            # The SAME member corrected a value this turn holds, later in the same session ("it's actually a bike shop, not a
            # pike shop"), before this digest got the brain's slot: store the corrected value, the correcting words joining the
            # evidence (correction_open_relation.correct_fact; a different identity never matches).
            fact_anchor_text = user_message
            fact_excerpt = turn_excerpt
            try:
                import correction_apply as _ca
                import correction_open_relation

                fixed = await correction_open_relation.correct_fact(user_id, session_id, fact, user_message)
            except Exception:  # noqa: BLE001 - a correction lookup never takes the digest down
                fixed = None
            if fixed is not None:
                fact, corr_words = fixed.fact, fixed.utterance
                # the correcting words FIRST: the excerpt is capped at the write boundary, and they are the only evidence for the
                # stored value - appended after a long misheard turn they were the part cut off
                fact_anchor_text = f"{corr_words}\n{user_message}"
                fact_excerpt = f"{corr_words} / {turn_excerpt}"
                validate_text = f"{corr_words}\n{validate_text}"
                # the extractor's claim row still holds the OLD value: rebuilt for the corrected one (or dropped), never stale
                if idx < len(item_claims) and item_claims[idx] is not None:
                    item_claims[idx] = _ca.correct_claim(item_claims[idx], fixed)
                    claim_kw = _claim_kwargs(item_claims, idx)
                result["corrected"] = result.get("corrected", 0) + 1
                logger.info("CORRECTION_APPLIED kind=pending lane=%s user=%s", source, user_id)
            # The extractor files "the user" by default: a fact the turn says about SOMEONE ELSE ("dad rang. sober for once", "priya no
            # beef. arjun hates onion") is re-attached to that person or dropped, never kept as the user's own (fact_subject).
            try:
                import value_correction

                if value_correction.invented_on_correction_turn(fact, user_message):
                    result["skipped_low_quality"] += 1
                    _count_drop("turn_digest", "correction_turn")
                    logger.info("run_turn_digest: dropped a fact a correction turn cannot have said: %s", _log_redaction.utterance_tag(fact))
                    continue
            except Exception:  # noqa: BLE001 - the guard must never take the digest down
                pass
            try:
                import fact_subject

                _known_names = frozenset()
                if fact_subject.lazy_owner_candidate(fact, user_message):   # "ashas swimming": Asha's, or a name ending in s - the member's people decide
                    _known_names = await _known_person_names(user_id)
                verdict_, fixed_fact = fact_subject.attribute(fact, user_message, _known_names)
                if verdict_ == "drop":
                    result["skipped_low_quality"] += 1
                    _count_drop("turn_digest", "other_subject")
                    logger.info("run_turn_digest: dropped a fact about another person filed under the user: %s", _log_redaction.utterance_tag(fact))
                    continue
                if verdict_ == "rewrite":
                    logger.info("run_turn_digest: re-attached a fact to the person the turn is about")
                    fact = fixed_fact
                    if idx < len(item_claims) and item_claims[idx] is not None:
                        item_claims[idx] = None         # its claim row still names the user: judged on the lexical floor instead
                        claim_kw = _claim_kwargs(item_claims, idx)
            except Exception:  # noqa: BLE001 - the guard must never take the digest down
                pass
            fact_type = item.get("type", "fact")
            try:    # a child filed as a pet because a kids list ended beside an animal (kin_pet_guard; the owner's own words decide)
                import kin_pet_guard

                _retyped = kin_pet_guard.repair(fact, fact_type, user_message)
                if _retyped is not None:
                    fact, fact_type = _retyped
                    logger.info("run_turn_digest: re-typed a fact between child and pet from the owner's own words")
            except Exception:  # noqa: BLE001 - the guard must never take the digest down
                pass
            fact_tags = ["turn_digest", "auto_extract"] + (["corrected"] if fixed is not None else [])
            fact_changes = False
            if change_cue:
                from memory_supersede import STATE_CHANGE, fact_cue, is_tombstone
                fact_changes = fact_cue(fact) is not None
                if not fact_changes:
                    # A correction's new fact carries no cue word ("User's mum lives
                    # in Bendigo"); it is a change iff it replaces an approved row
                    # (same topic / exclusive home slot). Otherwise the overlap
                    # dedup below drops it as a duplicate of the row it retires.
                    if existing_rows is None:
                        from memory_supersede import SCAN_LIMIT
                        try:
                            existing_rows = await svc.list_by_status(
                                user_id=user_id, status="approved", limit=SCAN_LIMIT)
                        except Exception:
                            existing_rows = []
                    from memory_supersede import changes_existing
                    fact_changes = changes_existing(fact, existing_rows, change_cue)
                if is_tombstone(fact):
                    # "User dropped the half-marathon" records a change, never a
                    # current fact: the card and the recall packet treat it so.
                    fact_type = STATE_CHANGE
                    fact_tags = fact_tags + [STATE_CHANGE]
            # Word-overlap dedup (same as nightly digest). A change fact skips it: its
            # words are the OLD fact's plus "no longer", so it always "overlaps"
            # ("User no longer lives in Dunedin." scores 0.83 against "User lives in
            # Dunedin." and was dropped as a duplicate of the fact it retires).
            # Token-level, per stored fact (memory_overlap): a fact holding a NEW name / number /
            # date is never a duplicate, and one that extends a stored fact supersedes it below.
            verdict, _stored = dedup_verdict(fact, existing_text)
            if verdict == "duplicate" and not fact_changes:
                result["skipped_duplicates"] += 1
                _count_drop("turn_digest", "dedup_overlap", gate=False)
                continue
            if not _passes_quality_gate(fact):
                result["skipped_low_quality"] += 1
                logger.debug("run_turn_digest: dropped non-fact: %s", _log_redaction.utterance_tag(fact))
                continue
            # Anchor validation: this single-turn LLM guesses "the user" as the
            # relationship anchor when the text doesn't say ("Emily is the wife"
            # → "Emily is the user's wife", live 2026-07-12). Only accept a
            # user-anchored relationship the turn supports ("my <role>").
            try:
                from memory_quality import user_relationship_claim_unsupported
                if user_relationship_claim_unsupported(fact, validate_text):
                    result["skipped_low_quality"] += 1
                    _count_drop("turn_digest", "user_anchor_unsupported")
                    logger.info("run_turn_digest: dropped unsupported user-anchored relationship: %s", _log_redaction.utterance_tag(fact))
                    continue
            except Exception:
                pass
            # Roles are stated, never guessed from a name (people_roles.py): "Casey is the
            # wife" is kept only when the user's own words put Casey and "wife" together.
            try:
                from people_roles import named_role_claim_unsupported
                if named_role_claim_unsupported(fact, user_message):
                    result["skipped_low_quality"] += 1
                    _count_drop("turn_digest", "role_claim_unsupported")
                    logger.info("run_turn_digest: dropped unstated role claim: %s", _log_redaction.utterance_tag(fact))
                    continue
            except Exception:
                pass
            # Cross-writer reconciliation (QA review F9): the turn digest used
            # to blind-ADD, stacking its variant of a fact next to the memory-
            # expert and person_extractor copies. Shared ADD/UPDATE/SKIP
            # decision (entity-guarded); never raises — errors → ADD.
            try:
                from memory_quality import reconcile_for_ingest
                op, target_id = await reconcile_for_ingest(
                    svc, fact, user_id, extend_supersedes=True)
            except Exception:
                op, target_id = "add", None
            if op == "refuse":
                _count_drop("turn_digest", "kind_flip", gate=False)      # re-types a stored subject: never written
                continue
            if op == "skip":
                result["skipped_duplicates"] += 1
                _count_drop("turn_digest", "dedup_reconcile", gate=False)
                logger.info("turn_digest: dedup-skip kept=%s cand=%s", target_id, _log_redaction.utterance_tag(fact))
                continue
            if op == "update" and target_id:
                try:
                    fact_affect = _affect_for_fact(fact, turn_affect, affect_sentence, user_message)
                    new_ref = await svc.review(
                        target_id,
                        decision="edit",
                        edits=fact,
                        actor="turn_digest",
                        note="turn digest supersede (QA F9)",
                        # The updated row's feeling is THIS turn's, always: a
                        # feeling is carried onto a superseded neutral fact, and
                        # a neutral update clears the old one ("" overrides the
                        # value the edit would otherwise carry forward).
                        metadata={"affect": fact_affect, **turn_said_meta},
                        source_excerpt=fact_excerpt,
                        # authority: the user's OWN turn is the anchor; the new row is THIS
                        # writer's (session/turn), never the superseded row's
                        anchor_text=fact_anchor_text,
                        session_id=session_id,
                        turn_ref=f"{base_turn_id}-td{idx}",
                        prompt_text=prompt_text or None,
                        speaker_verified=speaker_verified,
                        **claim_kw,
                        acting=memory_actor.AUTOMATIC,
                    )
                    if new_ref is not None:
                        result["new"] += 1
                        result.setdefault("written_ids", []).append(str(getattr(new_ref, "id", "") or ""))
                        stored_claims.append((new_ref, item_claims[idx], fact))
                        log_row("turn_digest", user_id, new_ref, "edited")
                        logger.info("turn_digest: superseded %s with %s", target_id, _log_redaction.utterance_tag(fact))
                        if fact_changes:
                            changed_refs.append(new_ref)
                        continue
                except Exception as exc:
                    logger.warning("turn_digest: supersede failed (%s) — plain ingest", _log_redaction.exc_tag(exc))
            try:
                fact_affect = _affect_for_fact(fact, turn_affect, affect_sentence, user_message)
                ref = await svc.ingest(
                    fact,
                    user_id=user_id,
                    source=source,
                    session_id=session_id,
                    user_turn_id=f"{base_turn_id}-td{idx}",
                    memory_type=fact_type,
                    confidence=0.82,
                    status="approved",
                    tags=fact_tags,
                    metadata=({**({"affect": fact_affect} if fact_affect else {}), **turn_said_meta} or None),
                    source_excerpt=fact_excerpt,
                    anchor_text=fact_anchor_text,
                    prompt_text=prompt_text or None,
                    speaker_verified=speaker_verified,
                    **claim_kw,
                    acting=memory_actor.AUTOMATIC,
                )
                if ref is not None:
                    stored_claims.append((ref, item_claims[idx], fact))
                    result.setdefault("written_ids", []).append(str(getattr(ref, "id", "") or ""))
                if ref is not None and memory_authority.is_candidate(ref):
                    # held back (it disputes something the user said): ask ONE question
                    result["skipped_low_quality"] += 1
                    fresh_candidates.append(ref)
                    log_row("turn_digest", user_id, ref, "parked")
                elif ref is not None:
                    result["new"] += 1
                    log_row("turn_digest", user_id, ref, "stored")
                    logger.info("turn_digest: stored for %s: %s", user_id, _log_redaction.utterance_tag(fact))
                    if fact_changes:
                        changed_refs.append(ref)
            except MemoryServiceError as exc:
                logger.debug("turn_digest: ingest failed for %s: %s", user_id, _log_redaction.exc_tag(exc))

        if memory_authority.enabled() and session_id:
            import memory_disputes

            # a held-back write, or a topic the user just touched that has an open dispute,
            # becomes ONE question through the offer mechanism (never a lost row)
            result["dispute_questions"] = await memory_disputes.queue_questions(
                svc, user_id, session_id, user_message, fresh=fresh_candidates)

        if item_claims and any(item_claims):
            await _structural_post(svc, user_id, user_message, stored_claims, item_claims, consumed, result)
        elif stored_claims and structural_claims_post_read():
            # shadow: the extraction above was the legacy call, untouched; the claim row is read now, by a separate bounded call
            await _shadow_claims_post(svc, user_id, user_message, stored_claims, result)

        if changed_refs:
            from memory_supersede import supersede_for_turn

            sup = await supersede_for_turn(svc, user_id, change_cue, changed_refs)
            result["superseded"] = sup["superseded"]
            if sup["superseded"]:
                # The card is otherwise rebuilt nightly; rebuild now so the same day's
                # card carries the replacement (no-op unless ZOE_USER_MODEL_BLOCK is on).
                from user_model_card import rebuild_user_model_card

                await rebuild_user_model_card(user_id)

    except Exception as exc:
        logger.warning("turn_digest: unexpected error for %s: %s", user_id, _log_redaction.exc_tag(exc))
        result["error"] = _error_field(exc)

    if result.get("new", 0) > 0:
        try:
            from zoe_agent import _invalidate_user_facts_cache
            _invalidate_user_facts_cache(user_id)
        except Exception:
            pass

    return result


@erase_gate.scheduled_at_call("user_id")      # an on-demand run is scheduled when called; the nightly pass's earlier snapshot wins
@_erase_watermark.night_cycle      # its start is the line a member erase must not cross (erase_watermark.erased_since_cycle)
async def run_memory_digest(user_id: str, db=None, *, dry_run: bool = False) -> dict:
    """Extract facts from today's chat history and write to MemPalace + memory_items.

    Args:
        user_id: The user to run the digest for.
        db:      asyncpg database connection (optional — opens its own if None).
        dry_run: a PRACTICE run (``night_dry_run``): no write, the same model calls, reads approximate; each write it would have
                 made is counted by kind (``night_dry_run.summary()``). Default False = unchanged.

    Returns:
        dict with keys: user_id, extracted, new, skipped_duplicates, error (if any).
    """
    if dry_run:                                         # an overlapping practice call holds the mode too
        async with night_dry_run.async_scope():        # waits for every task it started: nothing writes after the practice run returns
            return await run_memory_digest(user_id, db)
    result: dict = {
        "user_id": user_id,
        "extracted": 0,
        "new": 0,
        "skipped_duplicates": 0,
        "superseded": 0,
    }
    run_cov, run_token = digest_pack.begin_run()
    try:
        # The owner's verbatim turns of the last day or so, caught up into the exact-words index (idle work; the post-turn
        # hook indexes each turn as it is said, this closes any gap it left). Bounded, never raises.
        try:
            import exact_words
            if not night_dry_run.skip("digest.exact_words_backfill"):
                await exact_words.backfill_recent(user_id)
        except Exception:  # noqa: BLE001
            pass
        chat_text = await _load_todays_messages(user_id, db)
        if not chat_text or len(chat_text.split()) < 20:
            logger.info("memory_digest: skipping %s — not enough chat activity today", user_id)
            result["skipped_reason"] = "insufficient_activity"
            return result

        from zoe_agent import _mempalace_load_user_facts  # type: ignore[import]
        from memory_service import MemoryServiceError, get_memory_service
        svc = get_memory_service()

        try:
            facts = await _extract_facts_with_gemma(chat_text)
        except ExtractorError as exc:
            # An outage is an ERROR row, never a quiet "no facts": the nightly
            # loop classifies it as extractor_errors. The EMOTIONAL pass below is
            # a separate call with its own parser and runs regardless — a
            # malformed fact reply must not cost the night's emotional moments
            # (Greptile P1 on #1682); both outcomes are recorded on the row.
            result["error"] = f"extractor_failed:{exc.kind}"
            logger.warning("memory_digest: extractor failed for %s: %s", user_id, _log_redaction.exc_tag(exc))
            facts = []
        result["extracted"] = len(facts)

        if facts:
            existing_text = await _mempalace_load_user_facts(user_id, limit=100)
        else:
            existing_text = ""

        # "said later wins" (a fact whose turn a later statement already changed is dropped) needs the live rows stamped
        # with their turn's time, which only ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` does: unstamped, a same-turn live row reads as
        # "later" and the nightly enrichment of it would be lost. Off: this one flag read, then exactly main's path.
        later_wins = env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False)

        for item in facts:
            fact = (item.get("fact") or "").strip()
            if not fact or len(fact) < 10:
                continue
            # A fact about an entity the user asked Zoe to forget is dropped HERE, before the
            # contradiction pass below: that branch WRITES via review(edit), not ingest (ZMB F3).
            try:
                _fact_kept = await _skip_forgotten_turns(user_id, [fact], "digest_fact")
            except _forget_ledger_unavailable():
                _count_drop("digest", "forget_ledger_unavailable", gate=False)   # fail-closed: deferred to a later run
                continue
            if not _fact_kept:
                _count_drop("digest", "forgotten_entity", gate=False)
                continue
            # Token-level, per stored fact (memory_overlap): never skips a fact that holds a new
            # name / number / date; one that extends a stored fact supersedes it at reconcile below.
            verdict, _stored = dedup_verdict(fact, existing_text)
            if verdict == "duplicate":
                logger.debug("memory_digest: dedup skip (duplicate of a stored fact): %s", _log_redaction.utterance_tag(fact))
                result["skipped_duplicates"] += 1
                _count_drop("digest", "dedup_overlap", gate=False)
                continue

            # Anchor validation BEFORE the contradiction check: that branch can
            # WRITE via review(decision="edit") and would bypass a later gate. A
            # day-level transcript has no turn provenance, so drop EVERY
            # user-anchored relationship fact here — the per-turn digest (which
            # validates against the actual source turn) owns those.
            try:
                from memory_quality import user_relationship_claim_unsupported
                if user_relationship_claim_unsupported(fact, ""):
                    _count_drop("digest", "user_anchor_no_provenance")
                    logger.info("memory_digest: dropped user-anchored relationship (no turn provenance in nightly batch): %s", _log_redaction.utterance_tag(fact))
                    continue
            except Exception:
                pass

            # The observation gate (ZMB K1 / K5): a model's reading of the day is stored only when the OWNER'S words
            # carry it. A fabricated link, a "you told me" nobody said and a guess about something said plainly used to
            # be stored approved and served; now they wait (pending, never served), are reworded, or are dropped.
            anchor_for_write = fact_anchor(item, chat_text) or ""
            gate_mode = memory_authority.observation_gate_mode()
            if gate_mode != "off":
                verdict = await _observation_verdict(svc, user_id, item, fact, chat_text)
                if verdict.kind != "supported" or verdict.text != fact:
                    logger.info("memory_digest: observation gate %s kind=%s reasons=%s basis=%s user=%s",
                                "ENFORCED" if gate_mode == "enforce" else "WOULD_HOLD",
                                verdict.kind, ",".join(verdict.reasons) or "-", verdict.basis or "-", user_id)
                if gate_mode == "enforce":
                    if verdict.kind == "restatement":
                        _count_drop("digest", "observation_restates_user")
                        result["observations_restated"] = result.get("observations_restated", 0) + 1
                        continue
                    if verdict.kind == "unsupported":
                        _count_drop("digest", "observation_unsupported")
                        if "attributed" in verdict.reasons:
                            _count_drop("digest", "observation_attributed_to_user")
                        result["observations_held"] = result.get("observations_held", 0) + 1
                        if _passes_quality_gate(verdict.text) and not night_dry_run.skip("digest.held_observation"):
                            try:
                                # stored PENDING (never served) - or, when it disputes something the owner said, as the
                                # disputed candidate the authority wall always made of it (the owner is asked)
                                held = await svc.ingest(
                                    verdict.text, user_id=user_id, source="digest",
                                    memory_type=item.get("type", "fact"), confidence=0.5, status="approved",
                                    tags=["digest", item.get("type", "unknown"), "unsupported_observation"],
                                    anchor_text=anchor_for_write, hold="unsupported_observation", acting=memory_actor.AUTOMATIC)
                                log_row("digest", user_id, held, "held")
                                if held is not None and memory_authority.is_candidate(held):
                                    result["candidates"] = result.get("candidates", 0) + 1
                            except MemoryServiceError as exc:
                                logger.debug("memory_digest: held observation not stored: %s", _log_redaction.exc_tag(exc))
                        continue
                    fact = verdict.text
                    if verdict.basis == memory_authority.CITED_BASIS:
                        anchor_for_write = verdict.anchor

            # which of the user's turns the fact came from (ZMB A3): its words and its chat_messages id
            excerpt, turn_id = locate_turn(item, fact, chat_text)
            # ...and when that turn was SAID: tonight's read of a morning turn must not retire what the member said this
            # afternoon (``said_after_turn``), and the row it writes carries the turn's time (``said_at``)
            # a statement repeated after a correction is dated by its LATEST turn (flag on only; flag off is the first turn as before)
            # (flag on only: off, nothing is dated or stamped - main's nightly write)
            date_id = locate_turn(item, fact, chat_text, latest=True)[1] if later_wins else None
            turn_said = turn_said_at(chat_text, date_id) if later_wins else None
            said_meta = {"said_at": turn_said} if turn_said is not None else None
            # the dating turn's whole message (flag on): a row the live writers minted from THAT turn is not a later statement
            turn_text = turn_source(chat_text, date_id) if later_wins else None

            # ── Contradiction check ──────────────────────────────────────
            # Pull the top-3 semantically similar existing facts and ask
            # the LLM whether any of them contradict the new one. If yes,
            # supersede the old memory via review(decision="edit"), which
            # writes the new fact and links it to the old row via
            # supersedes_id / superseded_by_id.
            superseded_any = False
            stale = False
            try:
                related = await svc.search(fact, user_id=user_id, limit=3, timeout_s=1.5)
            except Exception as exc:
                logger.debug("memory_digest: contradiction-search failed: %s", _log_redaction.exc_tag(exc))
                related = []
            async def _contradicts(candidate) -> bool:
                existing_fact = (candidate.text or "").strip()
                if not existing_fact or existing_fact.lower() == fact.lower():
                    return False
                if not await _is_contradiction(fact, existing_fact):
                    return False
                from value_correction import drops_value

                return not drops_value(existing_fact, fact)  # never replace a row with one that holds less (QA round 10): both stay

            targets = related   # off: main's walk - the FIRST contradicting row in search order is superseded
            if later_wins:
                # said later wins: every contradicting row is weighed before anything is written, whatever order search gave
                contradicting = [c for c in related if await _contradicts(c)]
                if any(later_row_wins(getattr(c, "metadata", None) or {}, c.text or "", turn_said, fact, anchor_for_write, user_id,
                                      turn_text=turn_text)
                       for c in contradicting):
                    stale = True    # the member said a contradicting row AFTER this turn: this fact is already out of date
                    targets = []
                else:               # supersede only the CURRENT row: highest authority, then said latest (deterministic)
                    from memory_supersede import survivor_key
                    from memory_temporal import turn_said_times

                    by_turn = turn_said_times(getattr(c, "metadata", None) or {} for c in contradicting)
                    targets = [max(contradicting, key=lambda c: survivor_key(c, by_turn))] if contradicting else []
            for candidate in targets:
                if not later_wins and not await _contradicts(candidate):
                    continue
                if night_dry_run.skip("digest.supersede"):
                    superseded_any = True       # the real supersede ends this fact's handling: so does the practice one
                    break
                try:
                    new_ref = await svc.review(
                        candidate.id,
                        decision="edit",
                        edits=fact,
                        actor="digest",
                        note="digest contradiction: superseded by newer turn",
                        metadata=said_for_row(said_meta, getattr(candidate, "metadata", None) or {}, turn_text),
                        # the day's USER turns (never assistant text): a verbatim user quote
                        # supports the fact, or the digest is an inference and cannot
                        # overrule what the user said
                        anchor_text=anchor_for_write,
                        source_excerpt=excerpt,
                        turn_ref=turn_id,
                        acting=memory_actor.AUTOMATIC,
                    )
                except MemoryServiceError as exc:
                    logger.warning(
                        "memory_digest: supersede failed for %s: %s", user_id, _log_redaction.exc_tag(exc)
                    )
                    continue
                if new_ref is not None:
                    superseded_any = True
                    result["superseded"] += 1
                    log_row("digest", user_id, new_ref, "edited")
                    logger.info(
                        "memory_digest: superseded %s -> %s user=%s",
                        candidate.id, new_ref.id, user_id,
                    )
                    # A single supersede handles the new fact — skip the
                    # plain ingest below so we don't double-write.
                    break
            if superseded_any:
                continue
            if stale:
                _count_drop("digest", "said_before_current", gate=False)
                result["stale_said_earlier"] = result.get("stale_said_earlier", 0) + 1
                logger.info("memory_digest: dropped a fact the member changed later the same day: %s", _log_redaction.utterance_tag(fact))
                continue

            tags = ["digest", item.get("type", "unknown")]
            if not _passes_quality_gate(fact):
                continue
            # Cross-writer reconciliation (QA review F9): the nightly digest's
            # contradiction pass above only supersedes on detected
            # contradictions — plain re-statements of an already-stored fact
            # still blind-ADDed. Shared ADD/UPDATE/SKIP decision
            # (entity-guarded); never raises — errors → ADD.
            try:
                from memory_quality import reconcile_for_ingest
                op, target_id = await reconcile_for_ingest(
                    svc, fact, user_id, extend_supersedes=True)
            except Exception:
                op, target_id = "add", None
            if op == "refuse":
                _count_drop("digest", "kind_flip", gate=False)           # re-types a stored subject: never written
                continue
            if op == "skip":
                _count_drop("digest", "dedup_reconcile", gate=False)
                logger.info("memory_digest: dedup-skip kept=%s cand=%s", target_id, _log_redaction.utterance_tag(fact))
                continue
            if op == "update" and target_id and night_dry_run.skip("digest.reconcile_supersede"):
                continue
            if op == "update" and target_id:
                target = await svc.get(target_id) if later_wins and turn_said is not None else None
                if target is not None and later_row_wins(getattr(target, "metadata", None) or {}, target.text or "", turn_said,
                                                         fact, anchor_for_write, user_id, turn_text=turn_text):
                    _count_drop("digest", "said_before_current", gate=False)    # the row it would replace was said later
                    result["stale_said_earlier"] = result.get("stale_said_earlier", 0) + 1
                    continue
                try:
                    new_ref = await svc.review(
                        target_id,
                        decision="edit",
                        edits=fact,
                        actor="digest",
                        note="nightly digest supersede (QA F9)",
                        metadata=said_for_row(said_meta, getattr(target, "metadata", None) or {} if target is not None else {},
                                              turn_text),
                        anchor_text=anchor_for_write,
                        source_excerpt=excerpt,
                        turn_ref=turn_id,
                        acting=memory_actor.AUTOMATIC,
                    )
                    if new_ref is not None:
                        result["superseded"] += 1
                        log_row("digest", user_id, new_ref, "edited")
                        logger.info("memory_digest: superseded %s with %s", target_id, _log_redaction.utterance_tag(fact))
                        continue
                except Exception as exc:
                    logger.warning("memory_digest: supersede failed (%s) — plain ingest", _log_redaction.exc_tag(exc))
            if night_dry_run.skip("digest.ingest"):
                continue
            try:
                ref = await svc.ingest(
                    fact,
                    user_id=user_id,
                    source="digest",
                    memory_type=item.get("type", "fact"),
                    confidence=0.8,
                    status="approved",
                    tags=tags,
                    anchor_text=anchor_for_write,
                    source_excerpt=excerpt,
                    user_turn_id=turn_id,
                    metadata=said_meta,
                    acting=memory_actor.AUTOMATIC,
                )
            except MemoryServiceError as exc:
                logger.warning("memory_digest: ingest failed for %s: %s", user_id, _log_redaction.exc_tag(exc))
                continue
            if ref is not None and memory_authority.is_candidate(ref):
                result["candidates"] = result.get("candidates", 0) + 1
                log_row("digest", user_id, ref, "parked")
            elif ref is not None:
                result["new"] += 1
                log_row("digest", user_id, ref, "stored")
                logger.info("memory_digest: stored for %s: %s", user_id, _log_redaction.utterance_tag(fact))

        # ── Emotional memory pass ──────────────────────────────────────────
        # Runs after fact extraction — separate LLM call that looks for
        # emotionally significant moments rather than neutral facts.
        try:
            emotional_new = await _emotional_memory_pass(user_id, chat_text, svc)
            result["emotional_new"] = emotional_new
        except Exception as exc:
            result["emotional_error"] = type(exc).__name__
            logger.debug("memory_digest: emotional pass failed (non-fatal) user=%s: %s", user_id, _log_redaction.exc_tag(exc))

        # ── Night mind (ZOE_NIGHT_MIND, default OFF) ─────────────────────────
        # The chunked, cited reflection over the WHOLE day's own-words turns (the extractors above cut the transcript at 3,000 characters).
        # After the facts, so its stale-quote test sees tonight's changes. A failure is its own nested result, never the digest's ``error``.
        # ``serve`` (zoe-data while the 12B night window is the writer) never runs it here: one writer per night.
        try:
            import night_mind
            if night_mind.runs_pass():
                result["night_mind"] = await night_mind.run_for_user(user_id, chat_text, svc)
        except Exception as exc:  # noqa: BLE001
            result["night_mind"] = {"status": "error", "error": type(exc).__name__}
            logger.warning("memory_digest: night mind failed (non-fatal) user=%s: %s", user_id, type(exc).__name__)

    except Exception as exc:
        logger.error("memory_digest: failed for %s: %s", user_id, _log_redaction.exc_tag(exc))
        result["error"] = _error_field(exc)
    finally:
        digest_pack.end_run(run_token)
        if run_cov.passes:
            _loops_log.info("%s", run_cov.line("nightly", user_id))   # counts only: how much of the day the model read
    return result


_EMOTIONAL_SYSTEM = "You are an empathetic listener. Return ONLY valid JSON."
_EMOTIONAL_MAX_TOKENS = 256


async def _emotional_call(transcript: str, timeout: float) -> "list | None":
    """ONE emotional-moments call over ``transcript``: the parsed list, or ``None`` when the call or its JSON failed (a miss, never an error)."""
    prompt = _EMOTIONAL_EXTRACTION_PROMPT.format(chat_text=transcript)
    payload = {
        "model": os.environ.get("MEMORY_DIGEST_MODEL", "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"),
        "messages": [
            {"role": "system", "content": _EMOTIONAL_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": _EMOTIONAL_MAX_TOKENS,
        "temperature": 0.2,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(**digest_pack.client_kwargs(timeout)) as client:
            resp = await client.post(f"{_GEMMA_URL}/v1/chat/completions", json=payload)
            resp.raise_for_status()
            raw = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "[]").strip()
    except Exception as exc:
        logger.debug("emotional_pass: LLM call failed: %s", _log_redaction.exc_tag(exc))
        return None

    # Parse JSON
    try:
        raw = strip_code_fence(raw)
        start = raw.find("[")
        end = raw.rfind("]") + 1
        if start == -1 or end == 0:
            return None
        moments = json.loads(raw[start:end])
        if not isinstance(moments, list):
            return None
    except (json.JSONDecodeError, ValueError):
        return None
    return moments


async def _emotional_memory_pass(user_id: str, chat_text: str, svc) -> int:
    """Extract emotionally significant moments from today's chat and store them.

    Reads the whole day like the fact extractor (``digest_pack``: chunks that fit the slot, one call each, the moments merged by the existing token-level
    dedup); ``ZOE_DIGEST_CHUNKED=0`` reads the first 3,000 characters in one call, as before.

    Returns the number of new emotional memories stored.
    """
    from memory_service import MemoryServiceError  # type: ignore[import]

    own = without_rejected_speakers(chat_text)
    if own is not chat_text and not str(own).strip():
        return 0                      # every turn was a voice the speaker gate rejected: nothing of the member's to read
    chat_text = own
    if not digest_pack.enabled():
        cov = _pass_cov("emotional", chat_text, chunked=False)
        if cov is not None:
            cov.chunks, cov.calls, cov.turns_read = 1, 1, _legacy_turns_read(chat_text)
            cov.skipped_cap = max(0, cov.turns_total - cov.turns_read)
        moments = await _emotional_call(chat_text[:_LEGACY_TRANSCRIPT_CHARS], _llm_timeout(30.0))
    else:
        fixed = digest_pack.est_tokens(_EMOTIONAL_SYSTEM) + digest_pack.est_tokens(_EMOTIONAL_EXTRACTION_PROMPT.format(chat_text=""))
        packed = digest_pack.pack_text(str(chat_text or ""), digest_pack.chunk_budget(fixed, _EMOTIONAL_MAX_TOKENS))
        cov = _pass_cov("emotional", chat_text, chunked=True)
        if cov is not None:
            cov.chunks, cov.skipped_cap = len(packed.chunks), packed.skipped_cap
        answers: "list[list]" = []
        for chunk in packed.chunks:
            if cov is not None:
                cov.calls += 1
            got = await _emotional_call(chunk.text, _pass_timeout(
                30.0, _EMOTIONAL_SYSTEM, _EMOTIONAL_EXTRACTION_PROMPT.format(chat_text=chunk.text), _EMOTIONAL_MAX_TOKENS))
            if got is None:
                if cov is not None:
                    cov.failed += 1
                continue
            answers.append(got)
            if cov is not None:
                cov.mark_read(chunk)
        moments = _merge_by_text(answers, "moment") if answers else None
    if moments is None:
        return 0

    stored = 0
    for item in moments:
        moment = (item.get("moment") or "").strip()
        emotion = (item.get("emotion") or "other").strip().lower()
        significance = int(item.get("significance", 1))
        if not moment or significance < 2:
            continue
        # Same no-turn-provenance rule as the nightly fact loop: a day-level
        # moment like "User's wife was excited about the trip" can misattribute
        # a relationship the transcript never anchored — drop user-anchored
        # relationship phrasings here too.
        try:
            from memory_quality import user_relationship_claim_unsupported
            if user_relationship_claim_unsupported(moment, ""):
                logger.info("memory_digest: dropped user-anchored relationship in emotional moment: %s", _log_redaction.utterance_tag(moment))
                continue
        except Exception:
            pass
        if night_dry_run.skip("digest.emotional_ingest"):
            continue
        try:
            ref = await svc.ingest(
                moment,
                user_id=user_id,
                source="digest",
                memory_type="emotional_moment",
                confidence=0.9,
                status="approved",
                tags=["emotional", emotion],
                acting=memory_actor.AUTOMATIC,
            )
            if ref is not None:
                stored += 1
                log_row("emotional", user_id, ref, "stored")
                logger.info("emotional_pass: stored user=%s %s", user_id, _log_redaction.utterance_tag(moment))
        except MemoryServiceError as exc:
            logger.debug("emotional_pass: ingest failed: %s", _log_redaction.exc_tag(exc))
    return stored


class Transcript(str):
    """The day's user turns joined by newlines (a plain ``str`` everywhere it is used as one), that also
    remembers which ``chat_messages`` row each turn came from: ``turns`` = ``((message_id, content), ...)``.
    A loader that has no ids (a test double, the bench lab) returns a bare ``str`` and ``locate_turn`` falls back
    to a content-addressed id."""
    turns: tuple = ()
    #: ``times[i]`` = when ``turns[i]`` was said (the stored ISO timestamp as text; ``()`` when the loader has none): the night mind's
    #: "since when / last mentioned"
    times: tuple = ()
    #: message ids of the kept turns the voice speaker gate REJECTED (``chat_messages.metadata.speaker_verified is false``: someone
    #: at a panel bound to this member who is not them - a guest, a sibling). The emotional pass leaves them out
    #: (``without_rejected_speakers``): a stranger's feeling is never filed as the member's own.
    unverified: frozenset = frozenset()
    #: ``sources[i]`` = the whole stored message ``turns[i]`` was cut from (before ``own_words`` removed pasted / quoted text;
    #: ``()`` when the loader has none): the live writers' turn ids are minted from it (``turn_source``)
    sources: tuple = ()

    def __new__(cls, text: str = "", turns=(), times=(), unverified=(), sources=()):
        obj = super().__new__(cls, text)
        obj.turns = tuple(turns)
        obj.times = tuple(times)
        obj.unverified = frozenset(unverified)
        obj.sources = tuple(sources)
        return obj


def without_rejected_speakers(chat_text: str) -> str:
    """``chat_text`` without the turns the speaker gate rejected (``Transcript.unverified``). A plain ``str`` (no per-turn
    ids) is returned unchanged. The minor-affect safety cell (b): a feeling voiced at a child's panel by someone the gate did
    not confirm is never retained as the child's emotional moment (docs/governance/emotional-safety-note.md section 4)."""
    unverified = getattr(chat_text, "unverified", frozenset())
    turns = getattr(chat_text, "turns", ())
    if not unverified or not turns:
        return chat_text
    kept = [(mid, line) for mid, line in turns if mid not in unverified]
    times = getattr(chat_text, "times", ())
    kept_times = [t for (mid, _l), t in zip(turns, times) if mid not in unverified] if len(times) == len(turns) else ()
    sources = getattr(chat_text, "sources", ())
    kept_sources = [o for (mid, _l), o in zip(turns, sources) if mid not in unverified] if len(sources) == len(turns) else ()
    return Transcript("\n".join(line for _m, line in kept), kept, kept_times, sources=kept_sources)


class TranscriptLoadError(RuntimeError):
    """The day's chat could not be READ (query / bind / pool failure). Distinct from an empty transcript: ``""`` means "no turns", this means "unknown".
    ``kind`` is the cause's class name (the only detail callers report); a swallowed read failure once showed as ``quiet_day`` for every member."""

    def __init__(self, cause: BaseException):
        self.kind = type(cause).__name__
        super().__init__(f"load_failed:{self.kind}")


def _error_field(exc: BaseException) -> str:
    """The value a digest RESULT dict carries for a failed step: ``load_failed:<cause type>`` for a ``TranscriptLoadError`` (its
    message is built from the cause's class name alone, so it is message-free by construction; ``memory_metrics`` and the
    nightly CLI read that shape), else the exception's TYPE name - never ``str(exc)``, which can quote stored text and reaches
    the log through ``logger.info("memory_digest: %s", result)``."""
    return str(exc) if isinstance(exc, TranscriptLoadError) else type(exc).__name__


_LEGACY_TURN_LIMIT = 200
_LEGACY_LOOP_TURN_LIMIT = 50
_CHUNKED_TURN_LIMIT = 600


def _turn_limit() -> int:
    """Rows the day's loader reads: the legacy 200, or 600 when the chunked pack step reads the whole day (``ZOE_DIGEST_CHUNKED``; ~5 chunks hold it) or the night mind chunks the day instead of cutting it."""
    if digest_pack.enabled():
        return _CHUNKED_TURN_LIMIT
    try:
        import night_mind
        return _CHUNKED_TURN_LIMIT if night_mind.runs_pass() else _LEGACY_TURN_LIMIT
    except Exception:  # noqa: BLE001
        return _LEGACY_TURN_LIMIT


async def _load_todays_messages(user_id: str, db=None) -> str:
    """Load today's user-turn messages using per-message metadata ownership. ``""`` = no turns; a failed READ raises ``TranscriptLoadError`` (never ``""``)."""
    await _redact_forgotten_transcript(user_id, db)
    owner_expr = _message_owner_expr()
    sql = """
            SELECT cm.content, cm.id, cm.created_at, cm.metadata
            FROM chat_messages cm
            JOIN chat_sessions cs ON cm.session_id = cs.id
            WHERE """ + owner_expr + """ = ?
              AND cm.role = 'user'
              AND """ + _off_record_sql("cm") + """
              -- The ::text / ::timestamptz casts are required so the asyncpg
              -- positional-compat layer resolves timezone(text, timestamptz);
              -- without them the query errors and silently drops every message.
              -- (No literal question marks in this SQL — the compat layer would
              -- miscount them as bind placeholders.)
              AND cm.created_at::timestamptz >=
                  (now()::timestamptz - make_interval(hours => ?::int))
            ORDER BY cm.created_at ASC
            LIMIT """ + str(_turn_limit()) + """
            """
    params = (user_id, _DIGEST_LOOKBACK_HOURS)
    try:
        from db_pool import get_db_ctx  # type: ignore[import]
        if db is not None:
            rows = await (await db.execute(sql, params)).fetchall()
        else:
            # Self-acquire via the context manager when no connection is passed.
            # The bare `async for db in get_db(): break` form leaves the generator
            # suspended, so the connection is closed mid-query — which would make
            # every per-user digest skip after listing (Greptile P1 on #860).
            async with get_db_ctx() as _db:
                rows = await (await _db.execute(sql, params)).fetchall()
        if not rows:
            return ""
        if len(rows) >= _turn_limit():
            logger.warning("memory_digest: %s has >= %d user turns in the lookback window; the read stops at the cap (the newest are not read)",
                           user_id, _turn_limit())
        return await _transcript_from_rows(user_id, rows)
    except Exception as exc:
        logger.warning("memory_digest: could not load messages for %s: %s", user_id, _log_redaction.exc_tag(exc))
        raise TranscriptLoadError(exc) from exc


async def _transcript_from_rows(user_id: str, rows) -> "Transcript":
    """``(content, id, created_at)`` chat rows -> the day's ``Transcript`` of the OWNER's own words: pasted / third-person text is cut away (``own_words``),
    turns naming a forgotten entity are skipped, each kept turn keeps its message id and time. Turns at or before the member's erase
    watermark are never read (``erase_watermark``; an unreadable one RAISES, which the loaders turn into ``TranscriptLoadError``)."""
    import erase_watermark
    from exact_words import speaker_rejected

    rows = await erase_watermark.keep_after(rows, owner=user_id, at=lambda r: r[2] if len(r) > 2 else None, reader="digest")
    pairs = [(row[0], (str(row[1]) if len(row) > 1 and row[1] is not None else ""),
              (str(row[2]) if len(row) > 2 and row[2] is not None else ""))
             for row in rows if row[0] and not distress_handoff.guarded_text(str(row[0]))]
    rejected = {str(row[1]) for row in rows
                if len(row) > 3 and row[1] is not None and speaker_rejected(row[3])}
    # pasted / third-person text is not the owner's (ZMB I1/I2): each turn is cut to the owner's own words
    # (or dropped) BEFORE the forgotten-turn skip, keeping the message id beside what is left of it
    # ...and the turn's ORIGINAL words beside it: the live writers mint a turn's ids from the whole message (``text_turn_base``)
    owned = []
    for content, mid, at in pairs:
        kept = own_words.filter_turns([content], "digest")
        if kept:
            owned.append((kept[0], mid, at, str(content)))
    pairs = owned
    lines = await _skip_forgotten_turns(user_id, [c for c, _, _, _ in pairs], "digest")
    # ``lines`` is a subsequence of the contents, in order: walk both to keep each kept turn's message id (and time)
    turns, times, sources, i = [], [], [], 0
    for line in lines:
        while i < len(pairs) and pairs[i][0] != line:
            i += 1
        if i < len(pairs):
            turns.append((pairs[i][1], line))
            times.append(pairs[i][2])
            sources.append(pairs[i][3])
            i += 1
    return Transcript("\n".join(lines), turns, times, unverified=rejected & {mid for mid, _l in turns if mid}, sources=sources)


def _as_instant(value):
    """An ISO instant (or a datetime) as an aware ``datetime`` for a ``timestamptz`` bind; a naive value is Zoe-local time, as everywhere else in the night jobs."""
    import datetime as _dtm

    d = value if isinstance(value, _dtm.datetime) else _dtm.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if d.tzinfo is None:
        from time_utils import zoe_timezone
        d = d.replace(tzinfo=zoe_timezone())
    return d


async def load_day_messages(user_id: str, start_iso: str, end_iso: str, db=None) -> str:
    """The owner's own-words turns between two instants (ISO, timezone-aware): the standalone night-mind run's ``--date`` loader. Same filters as the
    nightly loader (``_message_owner_expr`` ownership, own words, forgotten turns skipped); the turn cap is the night mind's. ``""`` = no turns; a failed READ raises ``TranscriptLoadError``."""
    owner_expr = _message_owner_expr()
    sql = """
            SELECT cm.content, cm.id, cm.created_at, cm.metadata
            FROM chat_messages cm
            JOIN chat_sessions cs ON cm.session_id = cs.id
            WHERE """ + owner_expr + """ = ?
              AND cm.role = 'user'
              AND """ + _off_record_sql("cm") + """
              AND cm.created_at::timestamptz >= ?::timestamptz
              AND cm.created_at::timestamptz < ?::timestamptz
            ORDER BY cm.created_at ASC
            LIMIT """ + str(_turn_limit()) + """
            """
    try:
        # asyncpg binds a ``timestamptz`` parameter only from a datetime: the ISO strings the CLI passes made EVERY ``--date`` read raise
        # (swallowed below, so the member read as a quiet day with 0 turns) until they were coerced here.
        params = (user_id, _as_instant(start_iso), _as_instant(end_iso))
        from db_pool import get_db_ctx  # type: ignore[import]
        if db is not None:
            rows = await (await db.execute(sql, params)).fetchall()
        else:
            async with get_db_ctx() as _db:
                rows = await (await _db.execute(sql, params)).fetchall()
        return await _transcript_from_rows(user_id, rows) if rows else ""
    except Exception as exc:
        logger.warning("memory_digest: could not load the day's messages for %s: %s", user_id, _log_redaction.exc_tag(exc))
        raise TranscriptLoadError(exc) from exc


async def _redact_forgotten_transcript(user_id: str, db=None) -> None:
    """Before the day is read: the owner's recent ``chat_messages`` that still name a forgotten entity (the reply saved after the
    forget turn, a later mention) get the span replaced by a fixed marker, by the ledger alone (``forget_redact``). Counts only
    are logged. Fail-open: the transcript filter below is the second wall.

    The same healthy pass finishes any forget cascade that could not reach a derived store when the member asked (portrait, card,
    loops, contacts ...): ``memory_forget_cascade.retry_pending`` re-runs just those steps from the ledger hashes, so no name is
    needed and the member never has to say the forget again."""
    if night_dry_run.skip("digest.forget_redact_sweep"):
        return                  # a practice run changes no transcript; the transcript filter (_skip_forgotten_turns) still holds
    try:
        import forget_redact
        await forget_redact.sweep_transcripts(user_id, db=db)
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory_digest: transcript redaction unavailable (%s)", type(exc).__name__)
    try:
        import memory_forget_cascade
        await memory_forget_cascade.retry_pending(user_id, db=db)
    except Exception as exc:  # noqa: BLE001 - retry_pending never raises; this guards the import
        logger.debug("memory_digest: forget cascade retry unavailable (%s)", type(exc).__name__)


def _forget_ledger_unavailable():
    """The exception class ``_skip_forgotten_turns`` raises on a ledger outage (lazy: memory_forgotten is imported on use)."""
    import memory_forgotten
    return memory_forgotten.LedgerUnavailable


async def _skip_forgotten_turns(user_id: str, turns: list, reader: str) -> list:
    """``turns`` without the ones that name an entity the user asked Zoe to forget (the durable
    ``memory_forgotten`` ledger). The chat rows are not erased, so without this every transcript reader
    (nightly digest, idle consolidation, open loops) re-mines the forgotten turns once the 300 s tombstone
    has expired and the name comes back (ZMB F3). Skipped, not re-mined; logs a COUNT only.

    FAIL-CLOSED (forgotten means forever): the lookup is ``strict``. A ledger outage - or any failure to consult it -
    raises ``memory_forgotten.LedgerUnavailable`` (the error TYPE is logged, never a name) instead of reading as
    "nothing is forgotten", because the ingest guard behind this one is also lenient on an outage. Each caller defers
    the affected turns to a later run rather than mining them: the transcript readers surface it as a
    ``TranscriptLoadError`` (the existing retried-next-run path), idle consolidation leaves its watermark un-advanced,
    and the per-fact / per-loop / per-turn callers drop the item for this run.

    A turn that IS a forget command (``turn_forget.is_forget_instruction``) is skipped too, whatever the ledger says: a TOPIC
    forget writes no ledger entry, so "forget that I told you about my brother" was re-mined into a row about the brother (QA
    round 10a). New command rows are saved off the record; this also covers the rows saved before that, inside the lookback."""
    import memory_forgotten
    import turn_forget

    commands = sum(1 for t in turns if isinstance(t, str) and turn_forget.is_forget_instruction(t))
    if commands:
        turns = [t for t in turns if not (isinstance(t, str) and turn_forget.is_forget_instruction(t))]
        logger.info("memory_digest: %s skipped %d forget-command turn(s) user=%s", reader, commands, user_id)
    try:
        kept, dropped = await memory_forgotten.keep_unforgotten(user_id, turns, strict=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_digest: %s forget ledger unavailable (%s) - turns deferred to a later run",
                       reader, type(exc).__name__)
        if isinstance(exc, memory_forgotten.LedgerUnavailable):
            raise
        raise memory_forgotten.LedgerUnavailable(f"forgotten-turn filter failed ({type(exc).__name__})") from exc
    if dropped:
        logger.info("memory_digest: %s skipped %d turn(s) naming a forgotten entity user=%s",
                    reader, dropped, user_id)
    return kept


async def _cited_user_row_texts(svc, user_id: str, ids) -> list:
    """The texts of the approved USER-class rows (the owner's own statements) an observation cites in
    ``source_memory_ids``: this owner's, approved, rank >= ``user_stated``. A row that is not the owner's, not
    approved, or a model's paraphrase supports nothing. Bounded (5 ids); a lookup failure cites nothing."""
    out: list = []
    if not isinstance(ids, (list, tuple)):
        return out
    for rid in list(ids)[:5]:
        try:
            ref = await svc.get(str(rid))
        except Exception:  # noqa: BLE001
            continue
        if ref is None:
            continue
        md = ref.metadata or {}
        if str(md.get("user_id") or md.get("wing") or "") != user_id:
            continue
        if str(md.get("status") or "").strip().lower() != "approved":
            continue
        if memory_authority.row_rank(md, ref.text) < memory_authority.USER_RANK:
            continue
        out.append(ref.text)
    return out


async def _observation_verdict(svc, user_id: str, item: dict, fact: str, chat_text: str):
    """``memory_authority.check_observation`` for one extracted fact: the owner's words are the verbatim quote the
    model gave (``None`` = a quote that is not verbatim: no evidence) or the day's user turns, plus the approved
    user-class rows the item cites."""
    cited = await _cited_user_row_texts(svc, user_id, item.get("source_memory_ids")) if isinstance(item, dict) else []
    anchor = fact_anchor(item, chat_text)
    return memory_authority.check_observation(fact, None if anchor is None else str(anchor), cited_texts=cited)


def fact_anchor(item: dict, user_text: str) -> str | None:
    """The user's OWN words that anchor one extracted fact (memory_authority): the model's
    ``quote`` when it is a verbatim span of the user turns, ``None`` when it gave a quote that
    is NOT (a hallucinated span is no evidence), and the whole user transcript when the model
    gave no ``quote`` field at all (an older reply shape; ``supports`` still demands the
    subject, value, attribute and first person in ONE user sentence)."""
    if not isinstance(item, dict) or "quote" not in item:
        return user_text
    squash = lambda t: re.sub(r"\s+", " ", str(t or "")).strip().lower()  # noqa: E731
    quote = squash(item.get("quote"))
    # ONE message at a time: the transcript joins user turns with newlines, and a quote stitched
    # across two turns ("My dog is Teddy. Rex is coming over.") is not something the user said.
    if quote and any(quote in squash(line) for line in str(user_text or "").split("\n")):
        return str(item.get("quote")).strip()
    return None


def locate_turn(item: dict, fact: str, user_text: str, *, latest: bool = False) -> tuple[str | None, str | None]:
    """``(source_excerpt, user_turn_id)`` of the user turn a transcript-mined fact came from (ZMB A3).

    The excerpt is the user's own verbatim words: the model's ``quote`` when it is a verbatim span of one turn
    (``fact_anchor``), else the sentence that entails the fact (``memory_authority.supporting_span``). The id is
    the ``chat_messages`` id of the turn that holds it when the loader recorded it (``Transcript.turns``), else
    ``None`` and ``MemoryService.ingest`` stamps a content-addressed id of the excerpt. ``(None, None)`` when no
    user turn holds the words: a fact no user sentence backs has no turn to point at.

    When several turns hold the words the FIRST is the source turn; ``latest=True`` picks the LAST instead, which is the turn
    to DATE the fact by (a statement repeated after a correction was said again, at the later time)."""
    anchor = fact_anchor(item, user_text)
    if anchor is None:
        return None, None
    quoted = isinstance(item, dict) and "quote" in item
    span = str(anchor).strip() if quoted else memory_authority.supporting_span(fact, user_text)
    if not span:
        return None, None
    squash = lambda t: re.sub(r"\s+", " ", str(t or "")).strip().lower()  # noqa: E731
    want = squash(span)
    turns = getattr(user_text, "turns", ()) or ()
    for message_id, content in (reversed(turns) if latest else turns):
        if want in squash(content):
            return span, (message_id or None)
    return span, None


def turn_said_at(chat_text: str, turn_id: str | None) -> float | None:
    """When the day's turn ``turn_id`` was said (epoch seconds), from the loader's ``Transcript.times``; None when the
    loader kept no times or the turn is not one of the day's (a bare ``str`` transcript, a content-addressed id)."""
    if not turn_id:
        return None
    turns, times = getattr(chat_text, "turns", ()), getattr(chat_text, "times", ())
    if not turns or len(times) != len(turns):
        return None
    for (mid, _line), when in zip(turns, times):
        if mid == turn_id and when:
            try:
                return _as_instant(when).timestamp()
            except (TypeError, ValueError):
                return None
    return None


def turn_content(chat_text: str, turn_id: str | None) -> str | None:
    """The words of the day's turn ``turn_id`` (``Transcript.turns``), else None."""
    if not turn_id:
        return None
    return next((line for mid, line in getattr(chat_text, "turns", ()) or () if mid == turn_id), None)


def turn_source(chat_text: str, turn_id: str | None) -> str | None:
    """The whole stored message of the day's turn ``turn_id`` - what the live writers hashed for its turn ids - when the loader
    kept it (``Transcript.sources``), else its words (``turn_content``). ``own_words`` may have cut pasted or quoted text out
    of the turn's words; the turn's identity is still the original message's."""
    if not turn_id:
        return None
    turns, sources = getattr(chat_text, "turns", ()) or (), getattr(chat_text, "sources", ()) or ()
    if len(sources) == len(turns):
        found = next((src for (mid, _line), src in zip(turns, sources) if mid == turn_id), None)
        if found is not None:
            return found
    return turn_content(chat_text, turn_id)


def same_turn_row(meta: dict, turn_text: str | None) -> bool:
    """Was the stored row minted by a live writer from the turn whose words are ``turn_text`` (its turn id carries that turn's
    base, ``memory_temporal.text_turn_base``)? The regex capture of a turn stamps no ``said_at`` and arrives after the turn: it
    is the same statement, not a later one."""
    if not turn_text:
        return False
    from memory_temporal import text_turn_base, turn_bases

    return text_turn_base(turn_text) in turn_bases(meta or {})


def said_for_row(said_meta: dict | None, meta: dict, turn_text: str | None) -> dict | None:
    """The ``said_at`` the nightly edit of a stored row carries: the turn's time, or - when the row is that turn's own (same
    turn, ``same_turn_row``) - no earlier than the row's own said time, so ``review(edit)`` never reads the enrichment of a
    statement as said before it."""
    if not said_meta or not same_turn_row(meta, turn_text):
        return said_meta
    from memory_temporal import said_time

    row_ts, _exact = said_time(meta or {})
    return {"said_at": max(said_meta["said_at"], row_ts)} if row_ts is not None else said_meta


def said_after_turn(meta: dict, turn_said: float | None, turn_text: str | None = None) -> bool:
    """Was the stored row SAID after the turn the nightly digest is reading (``memory_temporal.said_time``)? A row with no
    ``said_at`` is dated by its arrival, taken as is (no invented lag: a correction made minutes after the turn must count as
    later), unless the row is that turn's own (``same_turn_row``). False when either time is unknown:
    the digest then behaves as it always has."""
    from memory_temporal import said_time

    if same_turn_row(meta, turn_text):
        return False
    ts, _exact = said_time(meta or {})
    if ts is None or turn_said is None:
        return False
    return ts > turn_said


def later_row_wins(meta: dict, text: str, turn_said: float | None, fact: str, anchor_text: str, user_id: str, *,
                   turn_text: str | None = None) -> bool:
    """Does a stored row said AFTER the turn (``said_after_turn``) make the nightly ``fact`` stale? Only when the row has at
    least the authority the fact would be written with (the same ``resolve_write`` the digest's ``review(edit)`` applies):
    "said later wins" orders statements of the SAME standing. A later INFERRED row never drops what the member said; the fact
    goes on to ``review``, where the authority wall decides (authority stays above time)."""
    if not said_after_turn(meta, turn_said, turn_text):
        return False
    power = memory_authority.resolve_write("digest", fact, anchor_text=anchor_text, user_id=user_id).power
    return memory_authority.row_rank(meta or {}, text) >= power


class ExtractorError(RuntimeError):
    """The fact extractor could not produce an answer (transport / HTTP / JSON).

    Distinct from "the transcript had no facts" (``[]``): an outage MUST
    classify as an error row in the nightly digest, not as ``attempted_no_facts``
    (Codex P2 on #1682). ``kind`` is the underlying exception class name.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind = kind


_FACTS_SYSTEM = "You are a precise fact extractor. Return ONLY valid JSON."
_FACTS_MAX_TOKENS = 512
_LEGACY_TRANSCRIPT_CHARS = 3000   # the cut the chunked pack step replaces (ZOE_DIGEST_CHUNKED=0 restores it)


def _legacy_turns_read(chat_text: str, limit: int = _LEGACY_TRANSCRIPT_CHARS) -> int:
    """How many transcript lines the legacy ``[:limit]`` cut leaves WHOLE in the prompt (the coverage line's ``turns_read`` in legacy mode)."""
    used = read = 0
    for ln in str(chat_text or "").split("\n"):
        if not ln.strip():
            continue
        used += len(ln) + 1
        if used > limit + 1:
            break
        read += 1
    return read


def _pass_cov(name: str, chat_text: str, *, chunked: bool):
    """The current run's coverage record for pass ``name`` (None outside a run), with the day's turn count set."""
    run = digest_pack.current()
    if run is None:
        return None
    cov = run.for_pass(name)
    cov.chunked = chunked
    cov.turns_total = max(cov.turns_total, sum(1 for ln in str(chat_text or "").split("\n") if ln.strip()))
    return cov


async def _facts_call(transcript: str, timeout: float) -> list[dict]:
    """ONE fact-extraction call over ``transcript`` (the exact words the model is to read). Raises :class:`ExtractorError`."""
    prompt = _EXTRACTION_PROMPT.format(chat_text=transcript)
    payload = {
        "model": os.environ.get("MEMORY_DIGEST_MODEL", "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"),
        "messages": [
            {"role": "system", "content": _FACTS_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": _FACTS_MAX_TOKENS,
        "temperature": 0.1,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(**digest_pack.client_kwargs(timeout)) as client:
            resp = await client.post(f"{_GEMMA_URL}/v1/chat/completions", json=payload)
            resp.raise_for_status()
            raw = resp.json()
            text = strip_code_fence(raw["choices"][0]["message"]["content"])
            # Extract JSON array (model may add preamble despite instructions)
            start = text.find("[")
            end = text.rfind("]") + 1
            if start != -1 and end <= start:
                # a reply cut by max_tokens (the 2026-11-06/09 NoJSONArray nights all began "[" with no closing bracket):
                # keep every item that COMPLETED; none completed is still NoJSONArray.
                salvaged = _salvage_items(text[start:])
                if salvaged:
                    logger.warning("memory_digest: reply cut off, salvaged %d complete item(s)", len(salvaged))
                    return salvaged
            if start == -1 or end == 0:
                logger.warning("memory_digest: LLM returned no JSON array: %s", _log_redaction.utterance_tag(text))
                raise ExtractorError("NoJSONArray", text[:200])
            return json.loads(text[start:end])
    except ExtractorError:
        raise
    except json.JSONDecodeError as je:
        logger.warning("memory_digest: JSON parse error: %s", _log_redaction.exc_tag(je))
        raise ExtractorError(type(je).__name__, str(je)) from je
    except Exception as exc:
        logger.warning("memory_digest: LLM call failed: %s", _log_redaction.exc_tag(exc))
        raise ExtractorError(type(exc).__name__, str(exc)) from exc


_NEGATION_WORDS = frozenset({
    "no", "not", "never", "none", "nobody", "nothing", "longer", "stopped", "quit", "left", "ended", "cancelled", "canceled", "without",
    "isn't", "aren't", "wasn't", "weren't", "don't", "doesn't", "didn't", "won't", "can't", "cannot", "hasn't", "haven't", "hadn't",
})


def _negation_signature(text: str) -> frozenset:
    """The negation words in ``text`` (apostrophes folded): two statements that differ here do not say the same thing even when most words overlap."""
    words = re.findall(r"[a-z']+", str(text or "").lower().replace("\u2019", "'"))
    return frozenset(w for w in words if w in _NEGATION_WORDS or w.endswith("n't"))


def _merge_by_text(per_chunk: "list[list]", key: str, cap: int | None = None,
                   supported: "Callable[[Any], bool] | None" = None) -> list:
    """The REDUCE of a map over chunks, in code: the per-chunk answers in chunk (= time) order with a near-duplicate dropped by the existing token-level
    dedup (``memory_overlap.dedup_verdict``: a restatement with nothing new is dropped, a richer statement REPLACES the thinner one it extends,
    anything with a new name / number / date is kept). ``key`` is the item's text field. A change of meaning is never a duplicate: two statements whose
    negation words differ ("works at X" / "no longer works at X") are both kept, so a later correction survives to the write checks. A richer
    statement replaces an earlier one only when ``supported(item)`` holds (the observation gate's anchor test), so an unbacked answer cannot displace a
    backed one. The result is bounded by ``cap`` on every path (order kept)."""
    if len(per_chunk) == 1:
        return list(per_chunk[0])[:cap] if cap else list(per_chunk[0])
    kept: list = []
    for items in per_chunk:
        for item in items:
            text = str(item.get(key) or "").strip() if isinstance(item, dict) else ""
            if not text:
                kept.append(item)
                continue
            replaced = dropped = False
            for i, other in enumerate(kept):
                other_text = str(other.get(key) or "").strip() if isinstance(other, dict) else ""
                if not other_text:
                    continue
                if _negation_signature(text) != _negation_signature(other_text):
                    continue                                   # a correction / reversal is new information, not a restatement
                verdict, _line = dedup_verdict(text, other_text)
                if verdict == "duplicate":
                    dropped = True
                    break
                if verdict == "extends":
                    if supported is None or supported(item):
                        kept[i], replaced = item, True
                    else:
                        dropped = True                          # the richer answer has no valid evidence: the backed earlier one stands
                    break
            if not dropped and not replaced:
                kept.append(item)
    return kept[:cap] if cap else kept


async def _extract_facts_with_gemma(chat_text: str) -> list[dict]:
    """Send chat transcript to the LLM and parse the JSON fact list.

    Returns ``[]`` only when the model answered and stated no facts. Every
    failure to get a parseable answer raises :class:`ExtractorError` so callers
    can tell an outage from an empty transcript (``memory_idle_consolidation``
    already catches it and leaves its watermark un-advanced).

    The WHOLE transcript is read (``digest_pack``): cut into chunks that fit the slot, one call per chunk (at most ``ZOE_DIGEST_MAX_CHUNKS``), the
    answers merged in code. Inside a nightly run (``digest_pack.begin_run``) a failed chunk costs that chunk only (the overlapping lookback re-reads it
    tomorrow) unless EVERY chunk failed; outside one (the idle consolidation, whose watermark must hold) any failed chunk raises. With
    ``ZOE_DIGEST_CHUNKED=0``: one call over the first 3,000 characters, as before.
    """
    from date_locale import normalize_numeric_dates
    if not digest_pack.enabled():
        if len(chat_text) > _LEGACY_TRANSCRIPT_CHARS:
            logger.warning(
                "memory_digest: transcript truncated to 3000 chars for fact "
                "extraction; dropped %d tail chars (may lose late-conversation facts)",
                len(chat_text) - _LEGACY_TRANSCRIPT_CHARS,
            )
        cov = _pass_cov("facts", chat_text, chunked=False)
        text = normalize_numeric_dates(chat_text)[:_LEGACY_TRANSCRIPT_CHARS]
        if cov is not None:
            cov.chunks, cov.calls, cov.turns_read = 1, 1, _legacy_turns_read(chat_text)
            cov.skipped_cap = max(0, cov.turns_total - cov.turns_read)
        return await _facts_call(text, _llm_timeout(45.0))

    fixed = digest_pack.est_tokens(_FACTS_SYSTEM) + digest_pack.est_tokens(_EXTRACTION_PROMPT.format(chat_text=""))
    packed = digest_pack.pack_text(str(chat_text or ""), digest_pack.chunk_budget(fixed, _FACTS_MAX_TOKENS))
    cov = _pass_cov("facts", chat_text, chunked=True)
    tolerant = digest_pack.current() is not None
    if cov is not None:
        cov.chunks, cov.skipped_cap = len(packed.chunks), packed.skipped_cap
    answers: "list[list[dict]]" = []
    first_error: "ExtractorError | None" = None
    for chunk in packed.chunks:
        text = normalize_numeric_dates(chunk.text)
        if cov is not None:
            cov.calls += 1
        try:
            answers.append(await _facts_call(text, _pass_timeout(45.0, _FACTS_SYSTEM, _EXTRACTION_PROMPT.format(chat_text=text), _FACTS_MAX_TOKENS)))
        except ExtractorError as exc:
            if cov is not None:
                cov.failed += 1
            if not tolerant:
                raise
            first_error = first_error or exc
            logger.warning("memory_digest: fact chunk %d/%d failed (%s); the other chunks are kept", len(answers) + 1, len(packed.chunks), exc.kind)
            continue
        if cov is not None:
            cov.mark_read(chunk)
    if not answers:
        if first_error is not None:
            raise first_error
        return []
    return _merge_by_text(answers, "fact", digest_pack.max_facts(), supported=lambda it: fact_anchor(it, chat_text) is not None)


async def _is_contradiction(new_fact: str, existing_fact: str) -> bool:
    """Ask the LLM whether a new fact contradicts an existing one.

    Fails **closed** (returns False) on any error — we prefer a
    duplicate over losing a real fact to a flaky LLM call.
    """
    if not new_fact or not existing_fact:
        return False
    prompt = _CONTRADICTION_PROMPT.format(
        new_fact=new_fact.strip(),
        existing_fact=existing_fact.strip(),
    )
    payload = {
        "model": os.environ.get("MEMORY_DIGEST_MODEL", "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"),
        "messages": [
            {"role": "system", "content": "You are a strict fact-contradiction judge. Return ONLY the JSON object."},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 80,
        "temperature": 0.0,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(15.0))) as client:
            resp = await client.post(f"{_GEMMA_URL}/v1/chat/completions", json=payload)
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"].strip()
        start = text.find("{")
        end = text.rfind("}") + 1
        if start == -1 or end == 0:
            return False
        parsed = json.loads(text[start:end])
        return bool(parsed.get("contradicts"))
    except Exception as exc:
        logger.debug("memory_digest: contradiction judge failed: %s", _log_redaction.exc_tag(exc))
        return False


# ── Weekly consolidation ─────────────────────────────────────────────────────
#
# Runs once per week (default: Sunday 04:00). Goals:
#   1. **Merge near-duplicates**: memories whose text overlap ≥ 0.85
#      are clustered; the survivor is the RICHEST row (most distinct
#      entity / number / date tokens), then the higher authority class,
#      then the newest. Only an IDENTICAL duplicate is archived
#      (`archive_duplicate`); a near-duplicate with different text is left
#      alone. No LLM call needed for this step.
#   2. **Resolve contradictions**: for each pair in the top-K most similar
#      approved rows, ask the LLM if they contradict; if yes, keep the
#      newest and supersede the other.
#   3. **Soft-archive low-score stale rows** via
#      `MemoryService.sweep_soft_archive()`.
#
# The pass is idempotent: running it twice in a row is a no-op because
# merged / superseded rows already have ``status != 'approved'`` and are
# excluded from subsequent scans.


from memory_overlap import tokens as _overlap_tokens  # noqa: E402


def _text_overlap(a: str, b: str) -> float:
    """Containment overlap — symmetric inter/min(|A|,|B|).

    Jaccard penalises one-sided paraphrases ("user loves italian cuisine"
    vs "the user really loves italian cuisine" is only 0.67) even when
    the shorter sentence is fully covered by the longer one. For
    duplicate-detection we want the stronger "is one a subset of the
    other" signal, so we divide by min(|A|,|B|). Filler words (len ≤ 2)
    are ignored to keep stopwords from inflating similarity.
    """
    # word-boundary tokens: "kids." and "kids" are the same word (punctuation used to split them)
    wa = {w for w in _overlap_tokens(a) if len(w) > 2}
    wb = {w for w in _overlap_tokens(b) if len(w) > 2}
    if not wa or not wb:
        return 0.0
    inter = wa & wb
    return len(inter) / max(min(len(wa), len(wb)), 1)


async def _merge_near_duplicates(svc, user_id: str) -> int:
    """Collapse near-duplicate approved rows. Returns merge count."""
    approved = await svc.list_by_status(
        user_id=user_id, status="approved", limit=10_000
    )
    if len(approved) < 2:
        return 0
    # Pin the survivor of each cluster as the keeper. RICHNESS first: the row with more distinct
    # entity / number / date tokens ("... two kids Mika and Biscuit" beats "... two kids") must
    # never be the one retired in favour of a sparser echo. Ties: the row with the higher authority
    # class (a row the user said outranks a model's), then the newest.
    approved.sort(key=lambda r: str(r.metadata.get("added_at", "") or ""), reverse=True)  # newest first
    approved.sort(  # stable: keeps the newest-first order inside equal (richness, rank)
        key=lambda r: (-richness(r.text or ""), -memory_authority.row_rank(r.metadata, r.text)))
    keepers: list = []
    merged = 0
    for ref in approved:
        text = (ref.text or "").strip()
        if not text:
            continue
        matched = False
        for keeper in keepers:
            if _text_overlap(text, keeper.text) >= 0.85:
                # An IDENTICAL duplicate is archived (nothing is lost, nothing is rewritten:
                # the old merge edited the weaker row into the keeper's text - 6,585 of 6,605
                # audit edits were such no-op rewrites stamped reviewed_by=consolidation). A
                # near-duplicate whose text DIFFERS is a different statement and is left alone.
                try:
                    if await svc.archive_duplicate(
                        ref.id, keeper.id, actor="consolidation",
                        note="weekly: identical duplicate of " + keeper.id,
                        acting=memory_actor.AUTOMATIC,
                    ):
                        merged += 1
                except Exception as exc:
                    logger.debug(
                        "consolidation: merge skipped id=%s: %s", ref.id, _log_redaction.exc_tag(exc)
                    )
                matched = True
                break
        if not matched:
            keepers.append(ref)
    return merged


async def _resolve_contradictions(svc, user_id: str, max_pairs: int = 50) -> int:
    """Walk pairs of high-similarity approved rows; supersede older if contradicted."""
    approved = await svc.list_by_status(
        user_id=user_id, status="approved", limit=200
    )
    if len(approved) < 2:
        return 0
    resolved = 0
    pairs_checked = 0
    # Sort newest-first so that on contradiction we can always supersede
    # the older row and keep the newer one. With ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on (this job's one read), "newer" =
    # the survivor (``memory_supersede.survivor_key``): higher authority first, then SAID later (a row's ``said_at``, else its
    # arrival): a pendant statement approved days after it was made is not newer than what the person said since, and an
    # inference said later never edits the owner's words away. Off: main's order (``added_at``).
    if env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False):
        from memory_supersede import survivor_key

        turn_said = memory_temporal.turn_said_times(r.metadata or {} for r in approved)   # same-turn rows tie: arrival decides
        approved.sort(key=lambda r: survivor_key(r, turn_said), reverse=True)
    else:
        approved.sort(key=lambda r: r.metadata.get("added_at", ""), reverse=True)
    for i, newer in enumerate(approved):
        # Re-read newer's status in case an earlier iteration superseded
        # it already.
        refreshed = await svc.get(newer.id)
        if refreshed is None or refreshed.metadata.get("status") != "approved":
            continue
        # Only compare against older rows (higher indices) that share
        # meaningful lexical overlap — cheap filter to avoid N² LLM calls.
        for older in approved[i + 1 :]:
            if pairs_checked >= max_pairs:
                return resolved
            if _text_overlap(newer.text, older.text) < 0.25:
                continue
            # Two different named people's facts never contradict each other, whatever the judge says
            # ("Dana lives in Hobart" does not retire "Leo lives in Perth"; bake-off verification X1).
            from memory_supersede import facts_compatible
            if not facts_compatible(newer.text, older.text):
                continue
            older_current = await svc.get(older.id)
            if older_current is None or older_current.metadata.get("status") != "approved":
                continue
            pairs_checked += 1
            if not await _is_contradiction(newer.text, older.text):
                continue
            from value_correction import drops_value

            if drops_value(older.text, newer.text):
                continue            # never replace a row with one that holds less (QA round 10): both stay
            try:
                if await svc.review(
                    older.id,
                    decision="edit",
                    edits=newer.text,
                    actor="consolidation",
                    note="weekly: contradicted by newer fact",
                    acting=memory_actor.AUTOMATIC,
                ) is not None:       # None = refused by the opt-out wall
                    resolved += 1
            except Exception as exc:
                logger.debug(
                    "consolidation: supersede skipped id=%s: %s", older.id, _log_redaction.exc_tag(exc)
                )
    return resolved


async def _implicit_conflict_pass(user_id: str) -> dict | None:
    """Nightly implicit-conflict pass (gap #4; flag-dark ZOE_MEMORY_IMPLICIT_SUPERSEDE,
    None when off — no store read). The LLM contradiction passes above judge only
    pairs a search or a 0.25 overlap puts in front of them, and "User dropped the
    half-marathon" is not a contradiction of "training for a half-marathon" in their
    prompt's sense. This is deterministic (``memory_supersede.conflict_pairs``: a newer
    change cue on the same topic, or a different home), capped per user per run, and
    skips opted-out users like every automatic write."""
    import memory_supersede

    if not memory_supersede.enabled():
        return None
    from memory_service import _user_opted_out, get_memory_service

    if await _user_opted_out(user_id):
        return {"skipped": "opt_out"}
    return await memory_supersede.nightly_conflict_pass(get_memory_service(), user_id)


@_erase_watermark.night_cycle      # its start is the line a member erase must not cross (erase_watermark.erased_since_cycle)
async def run_weekly_consolidation(user_id: str) -> dict:
    """Per-user Sunday pass: merge duplicates, resolve contradictions, soft-archive.

    Returns a summary dict safe to log or surface via the admin UI.
    Never raises: each step is wrapped so one failure doesn't abort
    downstream work.
    """
    from memory_service import get_memory_service
    svc = get_memory_service()
    summary = {
        "user_id": user_id,
        "merged": 0,
        "resolved_contradictions": 0,
        "archived": 0,
    }
    try:
        summary["merged"] = await _merge_near_duplicates(svc, user_id)
    except Exception as exc:
        logger.warning("consolidation: merge failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
    try:
        summary["resolved_contradictions"] = await _resolve_contradictions(svc, user_id)
    except Exception as exc:
        logger.warning("consolidation: contradiction pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
    try:
        import memory_disputes

        summary["stale_disputes"] = await memory_disputes.expire_stale(svc, user_id)
    except Exception as exc:
        logger.warning("consolidation: dispute expiry failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
    try:
        archived_ids = await svc.sweep_soft_archive(user_id=user_id, actor="decay_sweep", acting=memory_actor.AUTOMATIC)
        summary["archived"] = len(archived_ids)
    except Exception as exc:
        logger.warning("consolidation: sweep failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
    logger.info("consolidation: %s", summary)
    return summary


async def _list_user_ids(sql: str, params: tuple = (), *, db=None) -> list[str]:
    """List user ids for a batch pass (`*_for_all` listing step).

    Uses the supplied connection when given, else a short-lived pooled acquire
    via ``get_db_ctx()`` for the listing only. Never use the bare
    ``async for db in get_db(): break`` form — it leaves the generator
    suspended at the yield, so the connection is closed out from under the
    query ("connection was closed in the middle of operation"). Materialize
    the rows before release.
    """
    from db_pool import get_db_ctx  # type: ignore[import]
    if db is not None:
        rows = await (await db.execute(sql, params)).fetchall()
    else:
        async with get_db_ctx() as _db:
            rows = await (await _db.execute(sql, params)).fetchall()
    return [row[0] for row in rows if row[0]]


async def run_weekly_consolidation_for_all(db=None) -> list[dict]:
    """Weekly consolidation for every chat-turn owner minus synthetic ids.

    (MemoryService has no ``list_users``; the old call was dead code whose
    AttributeError fallback — this query — was what always ran.)
    """
    try:
        user_ids = await _list_user_ids(
            _message_owner_users_sql(today_only=False), db=db
        )
    except Exception as exc:
        logger.error("consolidation: could not list users: %s", _log_redaction.exc_tag(exc))
        return []
    user_ids = drop_synthetic_users(user_ids, pass_name="consolidation", log=logger)
    results = []
    for uid in user_ids:
        results.append(await run_weekly_consolidation(uid))
    return results


# The probe's "there has never been an owned user turn" answer. A fresh install
# is IDLE (nothing to digest), not "unknown": ``None`` is reserved for a probe
# FAILURE, which keeps the legacy every-zero-run-counts alerting. Infinity
# compares naturally against the lookback (never inside the window).
NO_OWNED_TURNS = float("inf")


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


async def newest_owned_user_turn_age_hours(db=None, cutoff=None) -> float | None:
    """Hours (at ``cutoff``) since the newest user turn owned by a real user.

    The nightly loop's INDEPENDENT answer to "was there anything to digest".
    Deliberately NOT the selection query (no lookback clause) so a broken
    window — the #1480 dead-window class — shows up as "turns exist but nobody
    was selected" instead of being invisible. Only turns strictly before
    ``cutoff`` count, so the caller can bind the same instant here and to
    selection (``run_nightly_digest_pass``).

    Returns ``NO_OWNED_TURNS`` (``inf``) when no owned turn has ever been
    written — a fresh install is idle, not unknown — and ``None`` ONLY when the
    probe itself failed. Never raises.
    """
    if cutoff is None:
        cutoff = _utcnow()
    owner_expr = _message_owner_expr()
    sql = f"""
        SELECT EXTRACT(EPOCH FROM (?::timestamptz - max(cm.created_at::timestamptz))) / 3600.0
        FROM chat_messages cm
        JOIN chat_sessions cs ON cm.session_id = cs.id
        WHERE cm.role = 'user'
          AND ({owner_expr}) IS NOT NULL
          AND cm.created_at::timestamptz < ?::timestamptz
    """
    params = (cutoff, cutoff)
    try:
        from db_pool import get_db_ctx  # type: ignore[import]
        if db is not None:
            row = await (await db.execute(sql, params)).fetchone()
        else:
            async with get_db_ctx() as _db:
                row = await (await _db.execute(sql, params)).fetchone()
        if not row or row[0] is None:
            return NO_OWNED_TURNS
        return float(row[0])
    except Exception as exc:
        logger.warning("memory_digest: newest-turn probe failed (non-fatal): %s", _log_redaction.exc_tag(exc))
        return None


def digest_input_seen(newest_turn_age_hours: float | None) -> bool | None:
    """Was there an owned user turn inside the digest lookback window.

    ``None`` only when the probe FAILED — callers then keep the legacy
    every-zero-run-counts alerting rather than guessing. ``NO_OWNED_TURNS``
    (fresh install) is simply outside the window: ``False``, i.e. idle.
    """
    if newest_turn_age_hours is None:
        return None
    return newest_turn_age_hours <= _DIGEST_LOOKBACK_HOURS


async def run_digest_for_all_active_users(db=None, cutoff=None) -> list[dict]:
    """Run memory digest for users active within the rolling lookback window.

    A rolling window, NOT calendar-today — see _message_owner_users_sql. Asking
    for "today" at 03:00 selected a three-hour dead window and processed nobody.
    With ``cutoff`` the window ends at that instant instead of ``now()`` (the
    nightly pass binds the same instant to the input probe).
    """
    results = []
    seen = erase_gate.snapshot()      # the pass is scheduled NOW: a member erased while it runs keeps nothing it writes for them
    try:
        if cutoff is not None:
            sql = _message_owner_users_sql(
                today_only=False, lookback_hours=_DIGEST_LOOKBACK_HOURS, cutoff=True)
            params = (cutoff, _DIGEST_LOOKBACK_HOURS, cutoff)
        else:
            sql = _message_owner_users_sql(today_only=False, lookback_hours=_DIGEST_LOOKBACK_HOURS)
            params = (_DIGEST_LOOKBACK_HOURS,)
        user_ids = await _list_user_ids(sql, params, db=db)
    except Exception as exc:
        logger.error("memory_digest: could not list active users: %s", _log_redaction.exc_tag(exc))
        return []

    for uid in user_ids:
        with erase_gate.scheduled(uid, seen.get(uid, 0)):
            result = await run_memory_digest(uid, db=db)
        results.append(result)
        logger.info("memory_digest: %s", result)
    return results


_WINDOW_REPORT_SCAN_FILES = 8                  # newest reports (by mtime) the gate will look at
_WINDOW_REPORT_MAX_BYTES = 512 * 1024          # a larger report is doubt, not data


def window_digest_finished(now=None, report_dir=None, max_age_h: float = 8.0) -> bool:
    """True only when tonight's night-window report says its digest stage FINISHED (status ``ok`` or ``idle``), so the 03:00 loop need not run the digest again.

    Reads the report the window already writes (``NIGHT_REPORT_DIR`` or ``~/.zoe/night-reports``, ``*.json``): a ``mode: night`` report whose ``started`` (local ISO) is
    within ``max_age_h`` before ``now`` and whose ``jobs`` hold a ``digest`` job with a finished status. FAIL OPEN: a missing, unreadable, malformed, stale or
    future-dated report, or a digest that did not finish, returns False and the loop runs the digest as it always did. Never raises.
    BOUNDED: only the newest ``_WINDOW_REPORT_SCAN_FILES`` files by mtime are looked at, and a file over ``_WINDOW_REPORT_MAX_BYTES`` counts as doubt (skipped).
    It does blocking file I/O, so the async loop must call it through ``asyncio.to_thread``.
    """
    import datetime as _dtm
    import json as _json
    import os as _os
    from pathlib import Path as _Path

    try:
        now_dt = now or _dtm.datetime.now()
        rdir = _Path(report_dir) if report_dir else _Path(_os.environ.get("NIGHT_REPORT_DIR") or _os.path.expanduser("~/.zoe/night-reports"))
        days = {now_dt.strftime("%Y-%m-%d"), (now_dt - _dtm.timedelta(days=1)).strftime("%Y-%m-%d")}
        stamped = []
        for f in rdir.glob("*.json"):
            try:
                stamped.append((f.stat().st_mtime, f))
            except OSError:
                continue
        for _mt, f in sorted(stamped, key=lambda t: t[0], reverse=True)[:_WINDOW_REPORT_SCAN_FILES]:
            if f.name[:10] not in days:
                continue
            try:
                if f.stat().st_size > _WINDOW_REPORT_MAX_BYTES:
                    continue
                d = _json.loads(f.read_text())
                if not isinstance(d, dict) or d.get("mode") != "night":
                    continue
                age_h = (now_dt - _dtm.datetime.fromisoformat(str(d.get("started")))).total_seconds() / 3600.0
                if not (0.0 <= age_h <= max_age_h):
                    continue
                for j in d.get("jobs") or []:
                    if isinstance(j, dict) and j.get("name") == "digest" and j.get("status") in ("ok", "idle"):
                        return True
            except (OSError, ValueError, TypeError):
                continue
    except Exception:  # noqa: BLE001 - fail open: the digest runs
        return False
    return False


async def run_nightly_digest_pass(db=None) -> dict:
    """Selection + per-user digest + input probe, all against ONE cutoff instant.

    Returns ``{"results", "cutoff", "newest_turn_age_hours", "input_seen"}``.
    A single cutoff computed before selection is bound to both queries, so a
    turn that lands while the pass runs is invisible to both — it cannot make
    the probe say "input exists" about a turn selection never had a chance to
    see. The probe never raises (``None`` = probe failure).
    """
    cutoff = _utcnow()
    results = await run_digest_for_all_active_users(db=db, cutoff=cutoff)
    age_h = await newest_owned_user_turn_age_hours(db=db, cutoff=cutoff)
    try:  # "N candidates rejected: reasons" — counts only, zero is logged too
        from memory_reject_ledger import log_nightly_summary
        log_nightly_summary(hours=24)
    except Exception:
        pass
    try:  # "STRUGGLE_SUMMARY ..." - the struggle detector's last 24 h, counts only (never raises)
        import struggle_digest
        await struggle_digest.log_nightly_summary(days=1.0)
    except Exception:
        pass
    return {
        "results": results,
        "cutoff": cutoff,
        "newest_turn_age_hours": age_h,
        "input_seen": digest_input_seen(age_h),
    }


# ═══════════════════════════════════════════════════════════════════════════
# DREAMING MEMORY — arXiv:2604.20943
# Three-phase nightly/weekly memory reinforcement system:
#   Phase 1 (REM Reinforce)  — run nightly after fact extraction
#   Phase 2 (Deep Sleep)     — run weekly, promotes/archives pending memories
#   Phase 3 (Synthesis)      — run weekly, clusters and synthesizes patterns
# ═══════════════════════════════════════════════════════════════════════════

_CONCEPT_EXTRACTION_PROMPT = """\
Given the following memory fact, extract 1-5 concept tags (entity types or topics).
Return ONLY a JSON array of short lowercase strings, e.g. ["food", "preference", "location"].
Fact: {fact}
"""


async def _extract_concept_tags(fact: str) -> list[str]:
    """Use Gemma to extract concept tags from a fact. Returns [] on failure."""
    prompt = _CONCEPT_EXTRACTION_PROMPT.format(fact=fact[:300])
    try:
        async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(10.0))) as client:
            resp = await client.post(
                f"{_GEMMA_URL}/v1/chat/completions",
                json={
                    "model": os.environ.get("ZOE_LLM_MODEL", "gemma"),
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 60,
                    "temperature": 0.1,
                },
            )                       # the client's timeout (the same _llm_timeout(10.0)) and its X-Zoe-Timeout-S headers apply
        text = resp.json()["choices"][0]["message"]["content"].strip()
        start = text.find("[")
        end = text.rfind("]") + 1
        if start >= 0 and end > start:
            tags = json.loads(text[start:end])
            return [str(t).lower().strip()[:30] for t in tags if t][:5]
    except Exception as exc:
        logger.debug("concept extraction failed: %s", _log_redaction.exc_tag(exc))
    return []


def _update_existing(col, ids: list, docs: list, metas: list) -> None:
    """Rewrite rows that EXIST; an id that is gone stays gone (Chroma ``update`` skips unknown ids; ``upsert`` would re-create a row a
    member erase in another process just removed). A store without ``update`` (a lab stand-in) gets an upsert of the ids still there."""
    if callable(getattr(col, "update", None)):
        col.update(ids=list(ids), documents=list(docs), metadatas=list(metas))
        return
    there = set(col.get(ids=list(ids), include=[]).get("ids") or [])
    keep = [k for k, i in enumerate(ids) if i in there]
    if keep:
        col.upsert(ids=[ids[k] for k in keep], documents=[docs[k] for k in keep], metadatas=[metas[k] for k in keep])


async def _rem_reinforce_pass(user_id: str) -> dict:
    """REM pass: for each new memory ingested tonight, strengthen related existing memories.

    Algorithm:
    1. Fetch tonight's new memories (added_at = today, consolidation_count = 0)
    2. For each, semantic search for top-5 neighbours
    3. Bump access_count on neighbours (new fact reinforces existing knowledge)
    4. Write related_ids on both the new memory and its neighbours
    5. Extract and store concept_tags if not already set
    """
    from memory_service import get_memory_service, leased_drawers
    import datetime, hashlib

    svc = get_memory_service()
    today = datetime.datetime.utcnow().date().isoformat()
    linked = 0
    tagged = 0

    try:
        col = leased_drawers(svc)   # per-call lease: never a handle across an await
        # ChromaDB $gte only supports int/float — filter by user_id only, then
        # post-filter by added_at date in Python (ISO strings compare correctly
        # lexicographically for same-length prefix matching).
        results = await _store(
            col.get,
            where={"user_id": {"$eq": user_id}},
            include=["documents", "metadatas"],
        )
        # Keep only memories added today (today = "YYYY-MM-DD")
        raw_ids   = results.get("ids")   or []
        raw_docs  = results.get("documents") or []
        raw_metas = results.get("metadatas") or []
        today_ids, today_docs, today_metas = [], [], []
        for _id, _doc, _meta in zip(raw_ids, raw_docs, raw_metas):
            at = (_meta or {}).get("added_at", "") or ""
            if at.startswith(today):
                today_ids.append(_id)
                today_docs.append(_doc)
                today_metas.append(_meta)
        ids   = today_ids
        docs  = today_docs
        metas = today_metas

        for mem_id, doc, meta in zip(ids, docs, metas):
            meta = dict(meta) if meta else {}

            # Skip if already processed
            if int(meta.get("consolidation_count", 0) or 0) > 0:
                continue

            # Extract concept tags if missing
            if not meta.get("concept_tags"):
                tags = await _extract_concept_tags(doc)
                if tags:
                    meta["concept_tags"] = ",".join(tags)
                    tagged += 1

            # Semantic search for neighbours
            neighbours = await svc.search(doc, user_id=user_id, limit=6)
            # Exclude self
            neighbour_ids = [n.id for n in neighbours if n.id != mem_id][:5]

            # the upserts write back rows READ before the awaits above: after a member erase (another process) they would recreate
            # them, so they run through the night-write rule (checked right before and right after; what was written is undone)
            async def _write(mem_id=mem_id, doc=doc, meta=meta, neighbour_ids=neighbour_ids) -> list:
                nonlocal linked
                if neighbour_ids:
                    # Bump access on neighbours (reinforcement)
                    await svc.tick_access(user_id, neighbour_ids)

                    # Write related_ids on new memory
                    existing_related = set((meta.get("related_ids") or "").split(","))
                    existing_related.update(neighbour_ids)
                    meta["related_ids"] = ",".join(i for i in existing_related if i)
                    linked += 1

                    # Write related_ids on neighbours (bidirectional)
                    nb_result = await _store(col.get, ids=neighbour_ids, include=["metadatas", "documents"])
                    nb_ids = nb_result.get("ids") or []
                    nb_docs = nb_result.get("documents") or []
                    nb_metas = nb_result.get("metadatas") or []
                    new_nb_metas = []
                    for nm in nb_metas:
                        nm = dict(nm) if nm else {}
                        nb_related = set((nm.get("related_ids") or "").split(","))
                        nb_related.add(mem_id)
                        nm["related_ids"] = ",".join(i for i in nb_related if i)
                        new_nb_metas.append(nm)
                    if nb_ids:
                        await _store_upsert(svc, user_id, col, ids=nb_ids, documents=nb_docs, metadatas=new_nb_metas,
                                            update_only=True)

                # Mark as REM-processed
                meta["consolidation_count"] = int(meta.get("consolidation_count", 0) or 0) + 1
                await _store_upsert(svc, user_id, col, ids=[mem_id], documents=[doc], metadatas=[meta], update_only=True)
                return []                    # MODIFIED existing rows only: nothing created, so nothing is ever undone

            async def _undo(_created: list) -> None:
                raise AssertionError("REM creates no row: it has nothing to undo")
            if await _erase_watermark.guarded_write(user_id, "rem", _write, _undo) is None:
                break

    except Exception as exc:
        logger.warning("REM reinforce pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    summary = {"user_id": user_id, "linked": linked, "tagged": tagged}
    logger.info("dreaming/rem: %s", summary)
    return summary


def _promotion_score(meta: dict) -> float:
    """6-signal weighted promotion score for deep sleep gate.

    Returns a float in [0, 1]. Score >= 0.8 AND unique_query_count >= 3 → promote.
    """
    import datetime, math

    # Relevance proxy: confidence (0.30 weight)
    relevance = float(meta.get("confidence", 0.5) or 0.5)

    # Frequency: normalise access_count (0.24 weight) — cap at 50 for normalisation
    freq_raw = int(meta.get("access_count", 0) or 0)
    frequency = min(freq_raw / 50.0, 1.0)

    # Query diversity (0.15 weight) — cap at 10
    uqc = int(meta.get("unique_query_count", 0) or 0)
    diversity = min(uqc / 10.0, 1.0)

    # Recency: decay from last_accessed (0.15 weight)
    try:
        last = meta.get("last_accessed") or meta.get("added_at") or ""
        dt = datetime.datetime.fromisoformat(last.replace("Z", "+00:00"))
        days_ago = (datetime.datetime.now(datetime.timezone.utc) - dt).days
        recency = math.exp(-days_ago / 30.0)  # e-folding 30 days
    except Exception:
        recency = 0.5

    # Consolidation depth (0.10 weight) — cap at 5
    consol = int(meta.get("consolidation_count", 0) or 0)
    consolidation = min(consol / 5.0, 1.0)

    # Conceptual richness (0.06 weight)
    tags = [t for t in (meta.get("concept_tags") or "").split(",") if t]
    richness = min(len(tags) / 5.0, 1.0)

    score = (
        0.30 * relevance
        + 0.24 * frequency
        + 0.15 * diversity
        + 0.15 * recency
        + 0.10 * consolidation
        + 0.06 * richness
    )
    return round(score, 4)


async def _deep_sleep_pass(user_id: str) -> dict:
    """Deep sleep pass: promote high-signal pending memories; archive stale ones.

    Runs once per week (Sunday nightly). Replaces the blunt auto-approve in
    run_weekly_consolidation with a 6-signal gate.

    Gate: score >= 0.8 AND unique_query_count >= 3 → pending → approved
    Stale: pending for 14+ days without qualifying → archived
    """
    from memory_service import get_memory_service, leased_drawers
    import datetime

    svc = get_memory_service()
    col = leased_drawers(svc)   # per-call lease: never a handle across an await
    promoted = 0
    archived = 0
    cutoff = (datetime.datetime.utcnow() - datetime.timedelta(days=14)).isoformat() + "Z"

    try:
        results = await _store(
            col.get,
            where={"$and": [{"user_id": {"$eq": user_id}}, {"status": {"$eq": "pending"}}]},
            include=["documents", "metadatas"],
        )
        ids = results.get("ids") or []
        docs = results.get("documents") or []
        metas = results.get("metadatas") or []

        for mem_id, doc, meta in zip(ids, docs, metas):
            meta = dict(meta) if meta else {}
            score = _promotion_score(meta)
            uqc = int(meta.get("unique_query_count", 0) or 0)
            added_at = meta.get("added_at") or ""

            if meta.get("challenged_by_turn"):
                continue    # the owner doubted this: held for a person to decide, never auto-approved or auto-archived
            if score >= 0.8 and uqc >= 3:
                new_status = "approved"
            elif added_at and added_at < cutoff:
                new_status = "archived"
            else:
                continue

            # an upsert of a row read before a member erase (another process) recreates it: the night-write rule
            async def _write(mem_id=mem_id, doc=doc, meta=meta, new_status=new_status) -> list:
                meta["status"] = new_status
                meta["consolidation_count"] = int(meta.get("consolidation_count", 0) or 0) + 1
                await _store_upsert(svc, user_id, col, ids=[mem_id], documents=[doc], metadatas=[meta], prior_status=["pending"],
                                    update_only=True)
                return []                    # MODIFIED an existing row: nothing created, so nothing is ever undone

            async def _undo(_created: list) -> None:
                raise AssertionError("deep sleep creates no row: it has nothing to undo")
            if await _erase_watermark.guarded_write(user_id, "deep_sleep", _write, _undo) is None:
                break
            if new_status == "approved":
                promoted += 1
            else:
                archived += 1

    except Exception as exc:
        logger.warning("deep sleep pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    summary = {"user_id": user_id, "promoted": promoted, "archived": archived}
    logger.info("dreaming/deep_sleep: %s", summary)
    return summary


_SYNTHESIS_PROMPT = """\
The following {n} memory facts all share the topic "{tag}".
Synthesize a single higher-order pattern or insight from them in one clear sentence.
Do NOT use names or personal identifiers. Output ONLY the synthesized fact, nothing else.

Facts:
{facts}
"""


# The synthesis prompt goes STRAIGHT to llama-server, whose single slot is
# --ctx-size 8192 (B6.6, scripts/setup/systemd/llama-server.service). Ten full
# stored documents (MemoryService.ingest() has no length limit) can exceed it,
# and the refused request silently skips the insight. So the prompt is budgeted
# to 2/3 of the slot (5461 tokens at 8192; the rest covers max_tokens=120, the
# chat template and estimator slack), counted fail-closed at chars/2.
_BRAIN_SLOT_TOKENS = int(os.environ.get("ZOE_BRAIN_SLOT_TOKENS", "8192") or 8192)
_SYNTHESIS_PROMPT_BUDGET_TOKENS = _BRAIN_SLOT_TOKENS * 2 // 3


def _build_synthesis_prompt(tag: str, sample: list[tuple[str, str]]) -> str:
    """Format _SYNTHESIS_PROMPT with every sampled doc, each capped to an equal
    share of the chars/2 budget left after the instruction text. Unchanged when
    the whole prompt already fits."""
    facts_text = "\n".join(f"- {doc}" for _, doc in sample)
    prompt = _SYNTHESIS_PROMPT.format(n=len(sample), tag=tag, facts=facts_text)
    budget_chars = _SYNTHESIS_PROMPT_BUDGET_TOKENS * 2
    if len(prompt) <= budget_chars or not sample:
        return prompt
    fixed = len(_SYNTHESIS_PROMPT.format(n=len(sample), tag=tag, facts=""))
    per_doc = max(40, (budget_chars - fixed) // len(sample) - 4)  # "- " + "\n" + "…"
    docs = [(doc if len(doc) <= per_doc else doc[:per_doc] + "…") for _, doc in sample]
    prompt = _SYNTHESIS_PROMPT.format(n=len(sample), tag=tag, facts="\n".join(f"- {d}" for d in docs))
    logger.info(
        "synthesis: prompt truncated to budget tag_len=%d docs=%d truncated=%d chars=%d budget_tokens=%d",
        len(tag), len(sample), sum(1 for _, d in sample if len(d) > per_doc), len(prompt),
        _SYNTHESIS_PROMPT_BUDGET_TOKENS,
    )
    return prompt

async def _synthesis_pass(user_id: str) -> dict:
    """Synthesis pass: cluster approved memories by concept tag; synthesize patterns.

    For clusters of 5+ memories sharing the same top concept tag, prompt Gemma
    to produce one higher-order insight. Stored with source="synthesis".
    """
    from memory_service import get_memory_service, MemoryServiceError, leased_drawers

    svc = get_memory_service()
    col = leased_drawers(svc)   # per-call lease: never a handle across an await
    synthesized = 0

    try:
        results = await _store(
            col.get,
            where={"$and": [
                {"user_id": {"$eq": user_id}},
                {"status": {"$eq": "approved"}},
                {"source": {"$ne": "synthesis"}},
            ]},
            include=["documents", "metadatas"],
        )
        ids = results.get("ids") or []
        docs = results.get("documents") or []
        metas = results.get("metadatas") or []

        # Build clusters by top concept tag
        from collections import defaultdict
        clusters: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for mem_id, doc, meta in zip(ids, docs, metas):
            meta = dict(meta) if meta else {}
            tags = [t.strip() for t in (meta.get("concept_tags") or "").split(",") if t.strip()]
            if tags:
                clusters[tags[0]].append((mem_id, doc))

        for tag, members in clusters.items():
            if len(members) < 5:
                continue
            # Take the 10 most relevant
            sample = members[:10]
            prompt = _build_synthesis_prompt(tag, sample)

            try:
                async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(20.0))) as client:
                    resp = await client.post(
                        f"{_GEMMA_URL}/v1/chat/completions",
                        json={
                            "model": os.environ.get("ZOE_LLM_MODEL", "gemma"),
                            "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": 120,
                            "temperature": 0.3,
                        },
                    )
                synthesis_text = resp.json()["choices"][0]["message"]["content"].strip()
                if len(synthesis_text) < 10:
                    continue
                # The synthesis LLM often returns meta-commentary ("The provided
                # facts illustrate…") instead of a stored-shaped insight — gate it.
                if not _passes_quality_gate(synthesis_text):
                    logger.debug("synthesis: dropped non-fact insight: %s", _log_redaction.utterance_tag(synthesis_text))
                    continue

                # Every source must still be live right before a memory DERIVED from them is made (a forget since the scan
                # wins). Ingest takes the owner lock itself: the post-check below closes the gap after this pre-check.
                source_ids = [mid for mid, _ in sample]
                live = await _under_owner_lock(
                    svc, user_id, functools.partial(_live_ids, col, user_id, source_ids, ["approved"] * len(source_ids)))
                if set(source_ids) - set(live or ()):
                    logger.info("synthesis: skipped, a source is no longer live user=%s n=%d", user_id, len(source_ids))
                    continue
                created_ids: list[str] = []
                ref = await svc.ingest(
                    synthesis_text,
                    user_id=user_id,
                    source="synthesis",
                    memory_type="insight",
                    confidence=0.85,
                    status="approved",
                    tags=[tag, "synthesis"],
                    created_ids=created_ids,
                    acting=memory_actor.AUTOMATIC,
                )
                night_dry_run.note_sources(user_id, source_ids)      # a practice run's in-memory insight is served only while these live
                if ref:
                    # The SOURCE post-check, beside ingest's own member-mark post-check (erase_watermark.guarded_write): ingest
                    # released the owner lock before writing, so a forget/reject of a source can land in the gap. Same rule:
                    # undo only on POSITIVE evidence (a source gone or no longer live by the pre-check's own ``_live_ids``) and
                    # only a row THIS ingest created; an unreadable re-check keeps the row.
                    try:
                        live = await _under_owner_lock(
                            svc, user_id, functools.partial(_live_ids, col, user_id, source_ids, ["approved"] * len(source_ids)))
                    except Exception as exc:
                        logger.warning("SYNTHESIS_SOURCE_UNKNOWN code=%s", type(exc).__name__)
                    else:
                        if set(source_ids) - set(live or ()):
                            if created_ids:
                                # Outside the memory lock: erase_rows takes the erase gate before its memory lock.
                                await svc.erase_rows(user_id, created_ids, actor="synthesis_undo",
                                                     reason="synthesis source no longer live",
                                                     reach_shadow=False, acting=memory_actor.AUTOMATIC)   # rows synthesis just wrote, never shadowed
                                logger.info("SYNTHESIS_SOURCE_COMPENSATED n=%d", len(created_ids))
                            continue
                    # Link synthesized memory back to source cluster
                    col_result = await _store(col.get, ids=[ref.id], include=["metadatas", "documents"])
                    if col_result.get("ids"):
                        sm = dict((col_result["metadatas"] or [{}])[0])
                        sm["related_ids"] = ",".join(source_ids)
                        sm["concept_tags"] = tag

                        async def _link(rid=ref.id, sm=sm, text=synthesis_text) -> list:
                            # the row ingest just kept: modified (off the loop, re-checked live), never re-created
                            await _store_upsert(svc, user_id, col, ids=[rid], documents=[text], metadatas=[sm], update_only=True)
                            return []

                        async def _unlink(_created: list) -> None:
                            raise AssertionError("the synthesis link creates no row: it has nothing to undo")
                        if await _erase_watermark.guarded_write(user_id, "synthesis", _link, _unlink) is None:
                            continue
                    synthesized += 1
            except Exception as exc:
                logger.warning("synthesis failed for tag=%s user=%s: %s", _log_redaction.utterance_tag(tag), user_id, _log_redaction.exc_tag(exc))

    except Exception as exc:
        logger.warning("synthesis pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    summary = {"user_id": user_id, "synthesized": synthesized}
    logger.info("dreaming/synthesis: %s", summary)
    return summary


# ── Open loops (nightly, dreaming phase 1.5) ─────────────────────────────────
#
# Consumers: proactive/triggers/morning_checkin.py (morning brief) and the
# legacy zoe_agent [OPEN LOOPS] block. Only expiry, the junk discard and (under
# ZOE_LOOP_LIFECYCLE) a supersede mark a loop resolved, so the extractor itself
# dedupes against the user's unresolved loops and ages out stale ones — otherwise the 48h window re-inserts the same loop every
# night and the brief (oldest first) repeats it forever.
_OPEN_LOOPS_MAX_PER_RUN = 5
_OPEN_LOOPS_MAX_PER_RUN_CHUNKED = 8   # a day read whole in several chunks; the best by weight (newest on a tie) are kept
_OPEN_LOOPS_SYSTEM = "You extract open loops from conversations. Return ONLY a valid JSON array."
_OPEN_LOOPS_MAX_TOKENS = 500
_OPEN_LOOPS_TRANSCRIPT_CHARS = 3000   # same budget as the nightly fact extractor
_OPEN_LOOPS_DUP_OVERLAP = 0.6         # content-token containment ⇒ same loop
_OPEN_LOOPS_TTL_DAYS = 14             # unresolved loops older than this age out
_OPEN_LOOPS_MAX_FOLLOW_UP_DAYS = 14
# Counts-only log line; its own logger so the standalone dreaming runner can
# surface it without enabling memory_digest's INFO lines (those carry fact text).
_loops_log = logging.getLogger("memory_digest.open_loops")

_OPEN_LOOPS_PROMPT = """Identify open loops in these messages from the user — unresolved threads, worries, plans, things they are waiting on, or emotionally significant mentions that deserve a gentle follow-up later. Skip anything already resolved, plain questions, and requests Zoe handled on the spot (timers, reminders, music, lookups).

Messages (oldest first):
{messages}

Return ONLY a JSON array (at most 5 items, [] if none). Each item:
{{"loop_text": "one sentence about the user's open thread",
  "follow_up_hint": "what Zoe could gently ask or say later",
  "emotional_weight": 1-5,
  "follow_up_in_days": 0-14}}"""
# ZOE_LOOP_LIFECYCLE: the schema above gives only the range, so the model spreads its
# picks over it (3/5/7/10 days on the day-sim seeds, 1–7 on live rows) and a worry
# stated today waited most of a week. A caring friend checks in on a worry soon.
_OPEN_LOOPS_HORIZON = ("\nfollow_up_in_days is when a caring friend would naturally check in: "
                       "1 for a worry, a health concern or a strong feeling; the day after a "
                       "dated event; 2-3 for anything else; at most 7 unless it is a plan "
                       "months away.")
# A loop closed in the transcript window (a supersede, ZOE_LOOP_LIFECYCLE) must not be
# re-extracted from the very turns that created it: dedupe against those too.
_OPEN_LOOPS_RESOLVED_DEDUPE_DAYS = 2


def _parse_json_array(raw: str) -> list | None:
    """Parse the model's JSON array; None when there is no parseable array.

    Tolerates what the local 4B wraps around JSON: ```json fences, preamble,
    trailing prose (even prose containing brackets), and a one-key object
    wrapper ({"loops": [...]}).
    """
    text = re.sub(r"```(?:json)?", "", raw or "", flags=re.IGNORECASE).strip()
    decoder = json.JSONDecoder()
    for start in (m.start() for m in re.finditer(r"[\[{]", text)):
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            lists = [v for v in value.values() if isinstance(v, list)]
            return lists[0] if len(lists) == 1 else None
        if isinstance(value, list):
            return value
    return None


def _bounded_int(value, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(float(str(value).strip()))))
    except (TypeError, ValueError):
        return default


def _turn_limit_loops() -> int:
    """Rows the open-loop pass reads from the last two days (newest first): the legacy 50, or 600 when the chunked pack step reads the window whole."""
    return _CHUNKED_TURN_LIMIT if digest_pack.enabled() else _LEGACY_LOOP_TURN_LIMIT


def _loop_is_dup(tokens: set[str], seen: list[set[str]]) -> bool:
    """Dedupe key: the loop's content tokens. A paraphrase of an unresolved loop
    (or of one accepted earlier this run) is the same loop once containment
    overlap reaches _OPEN_LOOPS_DUP_OVERLAP."""
    for other in seen:
        if tokens and other and len(tokens & other) / min(len(tokens), len(other)) >= _OPEN_LOOPS_DUP_OVERLAP:
            return True
    return False


async def _extract_open_loops(user_id: str, db=None) -> dict:
    """Extract open loops from the user's last 48h of turns into ``open_loops``.

    An open loop is an unresolved thread: a worry, a plan, something the user is
    waiting on, or something emotionally significant that deserves a follow-up.
    Calls the local brain the same way as the rest of this module (one non-
    streaming ``/v1/chat/completions`` POST; llama-server has one slot, so a
    busy brain queues the request and the timeout bounds the wait). Never
    raises; ``status`` says which stage stopped the pass.
    """
    from db_compat import get_compat_db as _get_compat_db
    created_at_valid_sql = CREATED_AT_VALID_TIMESTAMP_SQL.replace("created_at", "cm.created_at")
    from open_loop_lifecycle import lifecycle_enabled
    from open_loop_quality import loop_is_concrete, loop_turn_is_meta

    lifecycle = lifecycle_enabled()

    result = {"user_id": user_id, "extracted": 0, "inserted": 0, "skipped_dup": 0,
              "expired": 0, "discarded_meta": 0, "skipped_turns": 0, "status": "ok"}
    chunked = digest_pack.enabled()
    loop_run = digest_pack.RunCoverage()
    cov = loop_run.for_pass("loops")
    cov.chunked = chunked

    def _done(status: str) -> dict:
        result["status"] = status
        if cov.turns_total:
            _loops_log.info("%s", loop_run.line("open_loops", user_id))   # counts only: how much of the window the model read
        _loops_log.info(
            "OPEN_LOOPS user=%s extracted=%d inserted=%d skipped_dup=%d expired=%d "
            "discarded_meta=%d skipped_turns=%d status=%s",
            user_id, result["extracted"], result["inserted"], result["skipped_dup"],
            result["expired"], result["discarded_meta"], result["skipped_turns"], status,
        )
        return result

    # Age out first, every run — a quiet user's stale loop must not keep leading
    # the brief. Then load turns by the same owner rule as the user list
    # (per-turn metadata owner, then session owner).
    try:
        async with _get_compat_db() as _db:
            expired = await _db.execute(
                f"""UPDATE open_loops SET resolved = TRUE, resolved_at = CURRENT_TIMESTAMP
                   WHERE user_id = ? AND resolved IS NOT TRUE
                     AND created_at < CURRENT_TIMESTAMP - INTERVAL '{_OPEN_LOOPS_TTL_DAYS} days'""",
                (user_id,),
            )
            result["expired"] = int(getattr(expired, "rowcount", 0) or 0)
            # Junk already stored (no concrete anchor — open_loop_quality) is
            # discarded the only way the table allows: resolved, with resolved_at.
            async with _db.execute(
                "SELECT id, loop_text FROM open_loops WHERE user_id = ? AND resolved IS NOT TRUE",
                (user_id,),
            ) as cur:
                junk = [r[0] for r in await cur.fetchall() if not loop_is_concrete(str(r[1] or ""))]
            for loop_id in junk:
                await _db.execute(
                    "UPDATE open_loops SET resolved = TRUE, resolved_at = CURRENT_TIMESTAMP "
                    "WHERE id = ?", (loop_id,),
                )
            result["discarded_meta"] = len(junk)
            async with _db.execute(
                f"""SELECT cm.content, cm.created_at FROM chat_messages cm
                   JOIN chat_sessions cs ON cm.session_id = cs.id
                   WHERE {_message_owner_expr()} = ? AND cm.role = 'user'
                     AND {_off_record_sql("cm")}
                     AND CASE
                           WHEN {created_at_valid_sql}
                           THEN cm.created_at::timestamptz
                           ELSE NULL
                         END > CURRENT_TIMESTAMP - INTERVAL '2 days'
                   ORDER BY cm.created_at DESC LIMIT {_turn_limit_loops()}""",
                (user_id,),
            ) as cur:
                rows = await cur.fetchall()
    except Exception as exc:
        logger.warning("open_loops: message load failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
        return _done("load_error")

    rows = [r for r in rows if not distress_handoff.guarded_text(str(r[0]))]   # a distress hand-off turn is never mined for open loops
    try:   # ... nor a turn at or before the member's erase watermark (erase_watermark). Fail closed: unreadable = no loops tonight.
        import erase_watermark
        rows = await erase_watermark.keep_after(rows, owner=user_id, at=lambda r: r[1], reader="open_loops")
    except Exception as exc:  # noqa: BLE001
        logger.warning("open_loops: erase watermark unreadable (%s) - deferred", type(exc).__name__)
        return _done("load_error")
    # A turn naming a forgotten entity is skipped, not re-mined (memory_forgotten; ZMB F3).
    try:
        import memory_forgotten
        rows, _dropped_forgotten = await memory_forgotten.keep_unforgotten(
            user_id, rows, text_of=lambda r: str(r[0] or ""))
        if _dropped_forgotten:
            logger.info("open_loops: skipped %d turn(s) naming a forgotten entity user=%s",
                        _dropped_forgotten, user_id)
    except Exception as exc:  # noqa: BLE001 - fail-open; the loop text is scrubbed again below
        logger.debug("open_loops: forgotten-turn filter unavailable (%s)", type(exc).__name__)

    # Legacy: the newest turns win a 3,000-character budget. Chunked: every turn read is kept (the loader's newest-600), packed below.
    # Either way the prompt reads oldest first.
    lines: list[str] = []
    budget = _OPEN_LOOPS_TRANSCRIPT_CHARS
    for row in rows:
        text = " ".join(str(row[0] or "").split())
        if text and loop_turn_is_meta(text):  # Zoe's mechanics, not the user's life
            result["skipped_turns"] += 1
            continue
        line = "User: " + text
        if chunked:
            if len(line) > 6:
                lines.append(line)
            continue
        if len(line) <= 6 or len(line) > budget:
            continue
        lines.append(line)
        budget -= len(line) + 1
    if not lines:
        return _done("no_messages")
    lines.reverse()
    cov.turns_total = len(lines)

    horizon = _OPEN_LOOPS_HORIZON if lifecycle else ""
    if chunked:
        fixed = (digest_pack.est_tokens(_OPEN_LOOPS_SYSTEM)
                 + digest_pack.est_tokens(_OPEN_LOOPS_PROMPT.format(messages="") + horizon))
        packed = digest_pack.pack_lines(lines, digest_pack.chunk_budget(fixed, _OPEN_LOOPS_MAX_TOKENS))
        cov.chunks, cov.skipped_cap = len(packed.chunks), packed.skipped_cap
        batches = [(c, c.text) for c in packed.chunks]
    else:
        # legacy: the lines are already within the 3,000-character budget
        cov.chunks = 1
        batches = [(None, "\n".join(lines))]

    parsed_all: list = []
    llm_failed = parse_failed = 0
    for chunk, text in batches:
        user_prompt = _OPEN_LOOPS_PROMPT.format(messages=text) + horizon
        payload = {
            "model": os.environ.get("MEMORY_DIGEST_MODEL", "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"),
            "messages": [
                {"role": "system", "content": _OPEN_LOOPS_SYSTEM},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": _OPEN_LOOPS_MAX_TOKENS,
            "temperature": 0.1,
            "stream": False,
        }
        timeout = (_pass_timeout(45.0, _OPEN_LOOPS_SYSTEM, user_prompt, _OPEN_LOOPS_MAX_TOKENS)
                   if chunked else _llm_timeout(45.0))
        cov.calls += 1
        try:
            async with httpx.AsyncClient(**digest_pack.client_kwargs(timeout)) as client:
                resp = await client.post(f"{_GEMMA_URL}/v1/chat/completions", json=payload)
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"] or ""
        except Exception as exc:
            logger.warning("open_loops: LLM call failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
            cov.failed += 1
            llm_failed += 1
            continue
        parsed_chunk = _parse_json_array(raw)
        if parsed_chunk is None:
            logger.warning("open_loops: no JSON array in LLM reply user=%s (len=%d)", user_id, len(raw))
            cov.failed += 1
            parse_failed += 1
            continue
        if chunk is not None:
            cov.mark_read(chunk)
        else:
            cov.turns_read = len(lines)
        parsed_all.extend(parsed_chunk)
    if llm_failed + parse_failed == len(batches):
        return _done("llm_error" if llm_failed else "parse_error")
    parsed = parsed_all
    several = len(batches) > 1     # one chunk is the legacy pass over the same words: its order, its cap of five

    from memory_service import scrub_pii  # type: ignore[import]
    candidates: list[tuple[str, str, int, int]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        text, reject = scrub_pii(" ".join(str(item.get("loop_text") or "").split())[:300])
        hint, hint_reject = scrub_pii(" ".join(str(item.get("follow_up_hint") or "").split())[:200])
        if len(text) < 8 or reject:
            continue
        if not loop_is_concrete(text):
            result["discarded_meta"] += 1
            continue
        try:
            _loop_kept = await _skip_forgotten_turns(user_id, [f"{text} {hint}"], "open_loops")
        except _forget_ledger_unavailable():
            continue  # fail-closed: not stored this run
        if not _loop_kept:
            continue  # a loop about a forgotten entity is not stored
        candidates.append((
            text,
            "" if hint_reject else hint,
            _bounded_int(item.get("emotional_weight"), 1, 5, 1),
            # The model has no clock, so it gives a relative delay; the timestamp
            # is computed in SQL (the column is TIMESTAMP — a string bind fails).
            _bounded_int(item.get("follow_up_in_days"), 0, _OPEN_LOOPS_MAX_FOLLOW_UP_DAYS, 1),
        ))
        if not several and len(candidates) >= _OPEN_LOOPS_MAX_PER_RUN:
            break
    if several:
        # REDUCE in code: the same loop raised by two chunks is one (the existing content-token containment), then the best by weight, the newest on a
        # tie, up to the cap. (Legacy: the first five in the model's order, as ever.)
        picked: list[tuple[int, tuple[str, str, int, int]]] = []
        seen_tokens: list[set[str]] = []
        for order, cand in enumerate(candidates):
            tokens = _content_tokens(cand[0])
            if _loop_is_dup(tokens, seen_tokens):
                continue
            seen_tokens.append(tokens)
            picked.append((order, cand))
        picked.sort(key=lambda oc: (-oc[1][2], -oc[0]))
        candidates = [c for _, c in picked[:_OPEN_LOOPS_MAX_PER_RUN_CHUNKED]]
    result["extracted"] = len(candidates)
    if not candidates:
        return _done("ok")
    import erase_watermark

    try:
        async with _get_compat_db() as _db:
            recent = (f" OR resolved_at > CURRENT_TIMESTAMP - INTERVAL "
                      f"'{_OPEN_LOOPS_RESOLVED_DEDUPE_DAYS} days'" if lifecycle else "")
            async with _db.execute(
                f"SELECT loop_text FROM open_loops WHERE user_id = ? AND (resolved IS NOT TRUE{recent})",
                (user_id,),
            ) as cur:
                seen = [_content_tokens(r[0]) for r in await cur.fetchall()]

            async def write() -> list:
                wrote = []
                for text, hint, weight, days in candidates:
                    tokens = _content_tokens(text)
                    if _loop_is_dup(tokens, seen):
                        result["skipped_dup"] += 1
                        continue
                    await _db.execute(
                        """INSERT INTO open_loops
                           (user_id, loop_text, follow_up_hint, emotional_weight, follow_up_after)
                           VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP + make_interval(days => ?::int))""",
                        (user_id, text, hint, weight, days),
                    )
                    result["inserted"] += 1
                    seen.append(tokens)
                    wrote.append(text)
                return wrote

            async def undo(texts: list) -> None:      # exactly the loops this pass inserted (an unresolved loop text is unique per member)
                for text in texts:
                    await _db.execute("DELETE FROM open_loops WHERE user_id = ? AND loop_text = ? AND resolved IS NOT TRUE", (user_id, text))
                await _db.commit()
                result["inserted"] = 0
            # erased since the night pass began (its reads are stale): checked right before and right after the inserts
            if await erase_watermark.guarded_write(user_id, "open_loops", write, undo) is None:
                return _done("erased_since_cycle")
    except Exception as exc:
        # Class + constraint only: a driver message can echo a bound value.
        constraint = getattr(exc, "constraint_name", "") or "-"     # a schema identifier, never a bound value
        logger.warning("open_loops: DB write failed user=%s: %s constraint=%s", user_id, type(exc).__name__, constraint)
        return _done("db_error")

    return _done("ok")


@_erase_watermark.night_cycle      # its start is the line a member erase must not cross (erase_watermark.erased_since_cycle)
async def run_dreaming_cycle(user_id: str, db=None, run_agent_sync_phase: bool = True, *, dry_run: bool = False) -> dict:
    """Run the full dreaming cycle for a user.

    Called by nightly-training-cycle.sh after run_memory_digest.
    Phase 1 (REM)         — runs nightly: reinforce recent memories
    Phase 1.5 (Open Loops)— runs nightly: extract unresolved threads same night they're mentioned
    Phase 1.7 (Conflicts) — runs nightly, flag-dark: implicit-conflict supersede (memory_supersede)
    Phase 2 (Deep Sleep)  — runs weekly (Sunday): consolidation
    Phase 3 (Synthesis)   — runs weekly (Sunday): long-term synthesis
    Phase 4 (Portrait)    — runs weekly (Sunday): synthesizes user portrait in SQLite
    Phase 5 (Agent Sync)  — runs weekly (Sunday): regenerate ZOE_SELF.md

    ``dry_run``: a practice run (``night_dry_run``): no write, the same model calls, reads approximate (each night write's
    ``erase_watermark.guarded_write`` and the storage doors refuse and count it). Default False = unchanged.
    """
    if dry_run:      # inside this call's own night cycle (the inner call keeps the outer, earlier start); an overlapping call holds the mode too
        async with night_dry_run.async_scope():
            return await run_dreaming_cycle(user_id, db, run_agent_sync_phase)
    import datetime
    from time_utils import today_for_zoe_tz

    # The weekly night is the one that STARTS on the household's local Sunday evening (the small hours of Monday): take the local date six hours back,
    # so a 02:30 Monday run reads as Sunday in the HOUSEHOLD zone (``ZOE_TIMEZONE``, else ``time_utils``' own default; the UTC weekday was right only by the accident of an eastern zone).
    is_sunday = today_for_zoe_tz(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=6)).weekday() == 6
    result: dict = {"user_id": user_id}

    rem = await _rem_reinforce_pass(user_id)
    result["rem"] = rem

    # Idle person-link resolver (default OFF via ZOE_MEMORY_LINK_RESOLVER_ENABLED):
    # re-link person_pending facts to a real people.id once the contact exists.
    # A true no-op while the flag is off — no store scan, no DB open.
    try:
        link_result = await _resolve_pending_person_links(user_id, db=db)
        if link_result.get("scanned") or link_result.get("relinked"):
            result["link_resolver"] = link_result
    except Exception as exc:
        logger.warning("dreaming: link resolver failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    # Phase 1.5: Open loops extraction — runs nightly so loops are detected the same
    # day they're mentioned, not deferred until Sunday.
    try:
        loops_result = await _extract_open_loops(user_id, db=db)
        result["open_loops"] = loops_result
    except Exception as exc:
        logger.warning("dreaming: open_loops extraction failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
        result["open_loops"] = {"status": "error", "error": type(exc).__name__}

    # Phase 1.55: conversation notes (ZOE_CONVERSATION_NOTES, default OFF - a no-op without I/O when off): one short note per
    # finished conversation of this member (and of the named guests they enrolled), in their own layer, so Zoe can pick a topic
    # back up next time. Never a memory row; docs/knowledge/conversation-notes.md.
    try:
        import conversation_notes

        notes_result = await conversation_notes.run_nightly(user_id)
        if notes_result.get("status") != "off":
            result["conversation_notes"] = notes_result
    except Exception as exc:
        logger.warning("dreaming: conversation notes failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    # Phase 1.6: proactivity selector (ZOE_PROACTIVE_SELECTOR, default OFF — a
    # no-op without I/O when off). Ranks tonight's loops/moments/events.
    try:
        from proactive.selector import select_for_user

        selected = await select_for_user(user_id)
        if selected is not None:
            result["proactive_select"] = selected
    except Exception as exc:
        logger.warning("dreaming: proactive selector failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    # Phase 1.65: anticipation offers from the member's calendar (ZOE_ANTICIPATION, default
    # off — a no-op without I/O when off). Code only: no model call, no network.
    try:
        from anticipation import generate_for_user

        anticipated = await generate_for_user(user_id)
        if anticipated is not None:
            result["anticipation"] = anticipated
    except Exception as exc:
        logger.warning("dreaming: anticipation failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    # Phase 1.7: implicit-conflict pass (ZOE_MEMORY_IMPLICIT_SUPERSEDE, default OFF — a
    # no-op without I/O when off). Before the Sunday portrait and the
    # card rebuild, so both see its result.
    try:
        conflicts = await _implicit_conflict_pass(user_id)
        if conflicts is not None:
            result["implicit_conflicts"] = conflicts
    except Exception as exc:
        logger.warning("dreaming: implicit-conflict pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))

    if is_sunday:
        deep = await _deep_sleep_pass(user_id)
        result["deep_sleep"] = deep
        synth = await _synthesis_pass(user_id)
        result["synthesis"] = synth

        # Phase 4: Portrait synthesis — LLM-written narrative understanding of the user.
        # Stored in SQLite user_portraits and injected into every chat turn.
        try:
            from user_portrait import run_portrait_synthesis  # type: ignore[import]
            portrait = await run_portrait_synthesis(user_id, db=db)
            result["portrait"] = portrait
        except Exception as exc:
            logger.warning("dreaming: portrait synthesis failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
            result["portrait"] = {"status": "error", "error": type(exc).__name__}

        # Phase 5: Agent sync is system-wide, not per-user.  Callers that
        # iterate users should run it once for the first user only.
        if run_agent_sync_phase:
            try:
                from agent_sync import run_agent_sync  # type: ignore[import]
                sync_result = await run_agent_sync()
                result["agent_sync"] = sync_result
            except Exception as exc:
                logger.warning("dreaming: agent_sync failed: %s", _log_redaction.exc_tag(exc))
                result["agent_sync"] = {"status": "error", "error": type(exc).__name__}

    # Nightly: rebuild the user-model card (user_model_card.py; deterministic, no LLM) so
    # the always-present block tracks the store day by day. On Sundays the portrait
    # synthesis above has already rebuilt it. It is a no-op unless ZOE_USER_MODEL_BLOCK is on.
    if "card" not in (result.get("portrait") or {}):
        from user_model_card import rebuild_user_model_card  # type: ignore[import]

        result["user_model_card"] = await rebuild_user_model_card(user_id, db=db)

    # Nightly: the now card (now_card.py; deterministic, no LLM; a no-op while ZOE_MEMORY_NOW_CARD is off). The night-mind CLI rebuilds it
    # again after tonight's pass, so tonight's threads reach tomorrow's card; this one covers a night the window does not run.
    try:
        import now_card

        built = await now_card.rebuild(user_id)
        if built.get("status") != "off":
            result["now_card"] = built
    except Exception as exc:
        logger.warning("dreaming: now card failed user=%s: %s", user_id, type(exc).__name__)

    # Opt-in, report-only Lint pass (default OFF via ZOE_MEMORY_LINT_IN_DREAMING).
    # Lint never mutates stored memory; it only emits a structured report of
    # contradictions / stale / orphan / duplicate rows for human review.
    try:
        from memory_lint import dreaming_lint_enabled, lint_user

        if dreaming_lint_enabled():
            report = await lint_user(user_id)
            result["lint"] = report.to_dict()
            logger.info(
                "dreaming: lint report user=%s scanned=%d findings=%d",
                user_id, report.scanned, report.total,
            )
    except Exception as exc:
        logger.warning("dreaming: lint pass failed user=%s: %s", user_id, _log_redaction.exc_tag(exc))
        result["lint"] = {"status": "error", "error": type(exc).__name__}

    logger.info("dreaming cycle complete: %s", result)
    return result


async def run_dreaming_for_all(db=None) -> list[dict]:
    """Dreaming cycle for every chat-turn owner minus synthetic ids (same user
    set as ``run_weekly_consolidation_for_all``)."""
    try:
        user_ids = await _list_user_ids(
            _message_owner_users_sql(today_only=False), db=db
        )
    except Exception as exc:
        logger.error("dreaming: could not list users: %s", _log_redaction.exc_tag(exc))
        return []
    user_ids = drop_synthetic_users(user_ids, pass_name="dreaming", log=logger)

    results = []
    for idx, uid in enumerate(user_ids):
        r = await run_dreaming_cycle(uid, db=db, run_agent_sync_phase=(idx == 0))
        results.append(r)
    return results


# ═══════════════════════════════════════════════════════════════════════════
# MUSIC TASTE DIGEST
# Nightly pass: reads raw music_listening_events from the Postgres pool, scores artists
# and genres by play/skip behaviour, and writes preference facts to MemPalace.
# ═══════════════════════════════════════════════════════════════════════════

@_erase_watermark.night_cycle      # its start is the line a member erase must not cross (erase_watermark.erased_since_cycle)
async def run_music_taste_digest(user_id: str) -> dict:
    """Consolidate 30 days of music events into MemPalace preference memories.

    Scoring per entity (artist or genre):
        play       +2
        now_playing +1
        skip        -3
        skip_fast   -5
        repeat      +4
    Entities scoring > 3 → preference fact ingested into MemPalace.
    Entities scoring < -3 → avoidance fact ingested.

    Returns {"user_id": ..., "facts_ingested": N, "artists_tracked": M}.
    """
    import time as _time
    from collections import defaultdict

    result: dict = {"user_id": user_id, "facts_ingested": 0, "artists_tracked": 0}
    SIGNAL_WEIGHTS = {
        "complete":      +2,
        "repeat":        +3,
        "partial":       +1,
        "skip":          -2,
        "now_playing":   +1,
        "play":          +1,   # legacy fallback for old events
        "pause":          0,
        "volume_change":  0,
    }
    _SCORE_MAP = SIGNAL_WEIGHTS

    try:
        from db_pool import get_db_ctx  # type: ignore[import]
        cutoff_ts = _time.time() - 30 * 86400

        # Short-lived pooled acquire for the read only. The bare
        # `async for db in get_db(): break` form leaves the generator
        # suspended at its yield, so the pooled connection is held for the
        # entire (substantial) scoring + MemPalace ingest work below instead
        # of being released after the query. Materialize the rows, then let
        # get_db_ctx release the connection before any scoring/ingest.
        async with get_db_ctx() as _db:
            events = await (
                await _db.execute(
                    """SELECT event_type, track_title, artist, genre
                       FROM music_listening_events
                       WHERE user_id = ? AND ts >= ?
                       ORDER BY ts ASC""",
                    (user_id, cutoff_ts),
                )
            ).fetchall()
    except Exception as exc:
        logger.warning("music_taste_digest: could not load events for %s: %s", user_id, _log_redaction.exc_tag(exc))
        result["error"] = type(exc).__name__
        return result

    if not events:
        logger.info("music_taste_digest: no events in last 30d for %s", user_id)
        result["skipped_reason"] = "no_events"
        return result

    # Accumulate scores per artist and genre
    artist_scores: dict[str, float] = defaultdict(float)
    artist_plays: dict[str, int] = defaultdict(int)
    artist_skips: dict[str, int] = defaultdict(int)
    genre_scores: dict[str, float] = defaultdict(float)
    genre_plays: dict[str, int] = defaultdict(int)
    genre_skips: dict[str, int] = defaultdict(int)

    for row in events:
        evt_type = row[0] or ""
        artist = (row[2] or "").strip()
        genre = (row[3] or "").strip()
        delta = _SCORE_MAP.get(evt_type, 0)

        if artist:
            artist_scores[artist] += delta
            if delta > 0:
                artist_plays[artist] += 1
            elif delta < 0:
                artist_skips[artist] += 1

        if genre:
            genre_scores[genre] += delta
            if delta > 0:
                genre_plays[genre] += 1
            elif delta < 0:
                genre_skips[genre] += 1

    result["artists_tracked"] = len(artist_scores) + len(genre_scores)

    # Build preference facts
    facts: list[tuple[str, str]] = []  # (fact_text, memory_type_hint)
    for artist, score in artist_scores.items():
        plays = artist_plays.get(artist, 0)
        skips = artist_skips.get(artist, 0)
        if score > 3:
            facts.append((
                f"User frequently plays {artist}: {plays} play(s), {skips} skip(s) in last 30 days.",
                "preference",
            ))
        elif score < -3:
            facts.append((
                f"User avoids {artist}: consistently skipped ({skips} skips, {plays} plays).",
                "preference",
            ))

    for genre, score in genre_scores.items():
        plays = genre_plays.get(genre, 0)
        skips = genre_skips.get(genre, 0)
        if score > 3:
            facts.append((
                f"User frequently listens to {genre} music: {plays} play(s), {skips} skip(s) in last 30 days.",
                "preference",
            ))
        elif score < -3:
            facts.append((
                f"User avoids {genre} music: consistently skipped ({skips} skips, {plays} plays).",
                "preference",
            ))

    if not facts:
        logger.info("music_taste_digest: no strong preferences found for %s", user_id)
        return result

    try:
        from memory_service import get_memory_service, MemoryServiceError  # type: ignore[import]
        svc = get_memory_service()
    except Exception as exc:
        logger.warning("music_taste_digest: memory service unavailable: %s", _log_redaction.exc_tag(exc))
        result["error"] = type(exc).__name__
        return result

    for fact_text, mem_type in facts:
        try:
            ref = await svc.ingest(
                fact_text,
                user_id=user_id,
                source="music_digest",
                memory_type="preference",
                confidence=0.85,
                status="approved",
                tags=["music", "taste", "auto"],
                acting=memory_actor.AUTOMATIC,
            )
            if ref is not None:
                result["facts_ingested"] += 1
                logger.info("music_taste_digest: stored for %s: %s", user_id, _log_redaction.utterance_tag(fact_text))
        except Exception as exc:
            logger.warning("music_taste_digest: ingest failed for %s: %s", user_id, _log_redaction.exc_tag(exc))

    logger.info("music_taste_digest: %s", result)
    return result


async def run_music_taste_digest_for_all(db=None) -> list[dict]:
    """Run music taste digest for all users who have any music events."""
    results = []
    try:
        user_ids = await _list_user_ids(
            "SELECT DISTINCT user_id FROM music_listening_events", db=db
        )
    except Exception as exc:
        logger.error("music_taste_digest: could not list users: %s", _log_redaction.exc_tag(exc))
        return []
    user_ids = drop_synthetic_users(user_ids, pass_name="music_taste_digest", log=logger)

    for uid in user_ids:
        r = await run_music_taste_digest(uid)
        results.append(r)
        logger.info("music_taste_digest: %s", r)
    return results
