"""Store and resolve proactive save offers (list, reminder, calendar, etc.)."""

from __future__ import annotations

import json
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import memory_actor
from fastapi import HTTPException

from db_pool import bounded_conn, get_db_ctx, get_pool
import own_name
from people_utils import name_covered_by_contacts

from user_filters import is_unidentified

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Default user-turn lifetime of an offer once SURFACED (QA review F5: the old
# default of 2, aged on every packet build, killed offers before a human could
# ever see them — two background folds and the offer was gone).
_DEFAULT_EXPIRE_TURNS = 6

# Names that must never become a contact proposal: the literal "User" and the
# assistant herself (QA review F5 backfill quality — both were proposed live).
_JUNK_CONTACT_NAMES = frozenset({"user", "zoe"})


# Users whose pending `person_create` offer was SHOWN to the brain (surfaced into
# a prompt) since their last per-user-turn aging tick. In-process: zoe-data runs
# a single uvicorn worker, and the tick (latent_intent_detector.detect_and_store)
# runs post-turn in that same process. It makes "shown" and "aged" one fact on
# every path: the tick may skip a DEFERRED (continuity) turn only when nothing
# showed an offer that turn — a core-brain packet, the recall_memory tool, any
# builder — so an offer that is shown always ages (Greptile #1768).
_SHOWN_SINCE_TICK: set[str] = set()


def consume_offer_shown_mark(user_id: str) -> bool:
    """True when an offer was shown to ``user_id`` since the last aging tick;
    clears the mark (the tick calls this exactly once per user turn)."""
    if user_id in _SHOWN_SINCE_TICK:
        _SHOWN_SINCE_TICK.discard(user_id)
        return True
    return False


def is_junk_contact_name(name: str) -> bool:
    """True when `name` must never be proposed/saved as a contact: the literal "User"/"Zoe", or a noun phrase the model lifted
    from a sentence ("the meaning") rather than a person's name."""
    if (name or "").strip().lower() in _JUNK_CONTACT_NAMES:
        return True
    try:
        from person_extractor import _looks_like_person_name, _plausible_name_shape

        return bool((name or "").strip()) and not (_looks_like_person_name(name) and _plausible_name_shape(name))
    except Exception:  # noqa: BLE001 - the extra gate is best-effort; the literal check above always runs
        return False


# ── the STANDING decline: "no contacts please" ────────────────────────────────────────────────────────────────────
_DECLINE_KEY = "contact_offers_off"
_DECLINE_TTL_S = 30.0
_decline_cache: dict = {}          # user_id -> (monotonic ts, declined)
#: a name whose offer was closed (declined, expired or answered) is not offered again for this long
REOFFER_BLOCK_DAYS = 30


async def contact_offers_declined(user_id: str) -> bool:
    """Has this member said no to contact offers in general? Cached for ``_DECLINE_TTL_S``; a lookup failure reads as NOT declined
    for the cache but is never cached (offers are a nicety; the member's no is also enforced where offers are stored)."""
    if is_unidentified(user_id):
        return False
    hit = _decline_cache.get(user_id)
    now = time.monotonic()
    if hit and now - hit[0] <= _DECLINE_TTL_S:
        return hit[1]
    try:
        import user_prefs

        val = bool(await user_prefs.get_pref(user_id, _DECLINE_KEY, False))
    except Exception as exc:  # noqa: BLE001
        logger.debug("pending_suggestions: decline lookup failed: %s", type(exc).__name__)
        return False
    _decline_cache[user_id] = (now, val)
    return val


async def decline_contact_offers(user_id: str) -> int:
    """Record the member's standing no and close every open contact offer. Returns the offers closed; -1 when the preference could
    not be written (the caller then keeps the offers closed this once but tells nobody it is permanent)."""
    closed = 0
    try:
        import user_prefs

        await user_prefs.set_pref(user_id, _DECLINE_KEY, True)
        _decline_cache[user_id] = (time.monotonic(), True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pending_suggestions: could not store the contact-offer decline (%s)", type(exc).__name__)
        closed = -1
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                "UPDATE pending_suggestions SET resolved = 1 WHERE user_id = $1 AND action_type = 'person_create' AND resolved = 0 "
                "RETURNING id", user_id)
        if closed != -1:
            closed = len(rows)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pending_suggestions: could not close open contact offers (%s)", type(exc).__name__)
    return closed


async def allow_contact_offers(user_id: str) -> None:
    """The member said contact offers are welcome again."""
    try:
        import user_prefs

        await user_prefs.delete_pref(user_id, _DECLINE_KEY)
        _decline_cache.pop(user_id, None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pending_suggestions: could not clear the contact-offer decline (%s)", type(exc).__name__)


async def _recently_closed_names(db, user_id: str) -> set:
    """Lower-cased names whose person_create offer was closed within ``REOFFER_BLOCK_DAYS`` (declined, expired or answered): the
    detector would otherwise re-propose the same person on a later turn once the first offer aged out (QA round 4)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REOFFER_BLOCK_DAYS)).isoformat()
    try:
        rows = await db.fetch(
            "SELECT pre_filled_slots FROM pending_suggestions WHERE user_id = $1 AND action_type = 'person_create' "
            "AND resolved = 1 AND created_at > $2", user_id, cutoff)
    except Exception:  # noqa: BLE001
        return set()
    out = set()
    for r in rows:
        try:
            out.add(" ".join(str(json.loads(r["pre_filled_slots"] or "{}").get("name") or "").split()).lower())
        except (json.JSONDecodeError, AttributeError):
            continue
    out.discard("")
    return out


async def _live_contact_names(db, user_id: str) -> list:
    """The names of this user's live contacts (bounded). [] on any failure: no list is "nobody is covered"."""
    try:
        rows = await db.fetch("SELECT name FROM people WHERE user_id = $1 AND deleted = 0 LIMIT 500", user_id)
        return [str(r["name"]) for r in rows if r["name"]]
    except Exception as exc:  # noqa: BLE001 - a missed check is a redundant offer, never a lost turn
        logger.debug("pending_suggestions: contact names read failed (%s)", type(exc).__name__)
        return []


# ── forgotten means forever: an offer that names a forgotten entity is never stored, never served ──────────────────────
#
# "Add Dana to your contacts?" used to outlive "forget Dana": the forget handler withdraws person offers by exact name only, and
# not on every exit path, and nothing stopped a later turn's detector from storing a fresh one. So every READ below drops (and
# deletes) an offer whose words name a forgotten entity, and the WRITE refuses one. The forget-alias question ("did you also mean
# ...?") is part of the forget itself and is exempt. The ledger is read BEFORE a connection is borrowed (a ledger lookup may borrow
# its own); an unreadable ledger serves and stores no offers (fail closed).

_FORGET_EXEMPT = frozenset({"forget_alias"})


async def _forgotten_filter(user_id: str):
    """A sync ``named(*texts) -> bool`` (do the texts name an entity this member forgot: the 300 s tombstone or the durable
    ledger). Raises ``memory_forgotten.LedgerUnavailable`` when the ledger cannot be read."""
    import memory_forgotten as mf
    from memory_tombstones import matching_tombstone

    wanted = await mf.active_hashes(user_id, strict=True) if mf.configured() else frozenset()

    def named(*texts) -> bool:
        text = "\n".join(str(t) for t in texts if t)
        if not text:
            return False
        if matching_tombstone(user_id, text):
            return True
        return bool(wanted) and bool(mf.spans_in(user_id, text, wanted, near=False)[0])

    return named


def _withhold_all(*_texts) -> bool:
    return True


async def _filter_or_withhold(user_id: str, where: str):
    """``_forgotten_filter``, or (ledger unreadable) a filter that withholds every non-exempt offer."""
    try:
        return await _forgotten_filter(user_id)
    except Exception as exc:  # noqa: BLE001 - LedgerUnavailable: fail closed
        logger.warning("pending_suggestions.%s: forget ledger unavailable (%s) - offers withheld", where, type(exc).__name__)
        return _withhold_all


def _offer_named(named, action_type, *texts) -> bool:
    return str(action_type or "") not in _FORGET_EXEMPT and named(*texts)


async def _drop_offer(db, offer_id) -> None:
    """Delete an offer that names a forgotten entity (its words ARE the name: resolving it would keep them)."""
    try:
        await db.execute("DELETE FROM pending_suggestions WHERE id = $1", offer_id)
    except Exception as exc:  # noqa: BLE001 - it is not served either way
        logger.warning("pending_suggestions: forgotten offer delete failed - still withheld at read time (%s)", type(exc).__name__)


async def withdraw_matching(user_id: str, matches, *, plan_only: bool = False) -> int | list[str]:
    """Delete the member's un-resolved offers whose words satisfy ``matches(text) -> bool`` (a TOPIC forget: "forget that I told
    you about my sister" left "add Bea (your sister) as a contact?" pending, QA round 9). The topic is not a name, so the
    forgotten-entity filter above never saw it. An ANTICIPATION offer goes in any state: its answered rows are kept (they are the
    learning loop's votes) and still hold the event's words. RAISES on a store failure (the forget is then not confirmed)."""
    gone = []
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                "SELECT id, action_type, description, offer_phrase, pre_filled_slots FROM pending_suggestions "
                "WHERE user_id = $1 AND (resolved = 0 OR action_type = 'anticipation')", user_id)
            for r in rows:
                if str(r["action_type"] or "") in _FORGET_EXEMPT:
                    continue
                if matches("\n".join(str(r[k] or "") for k in ("description", "offer_phrase", "pre_filled_slots"))):
                    gone.append(str(r["id"]))
                    if not plan_only:
                        await db.execute("DELETE FROM pending_suggestions WHERE id = $1", r["id"])
    except RuntimeError as exc:
        from db_pool import pool_ever_initialised

        if "not initialised" in str(exc) and not pool_ever_initialised():
            return 0            # a process that never had a database (a lab / bare unit run) holds no offers; a LOST pool raises
        raise
    return gone if plan_only else len(gone)


async def erase_ids(user_id: str, ids) -> None:
    async with get_db_ctx() as db:
        for rid in ids:
            await db.execute("DELETE FROM pending_suggestions WHERE user_id = $1 AND id = $2", user_id, rid)


def person_suggestions_enabled() -> bool:
    """Contact suggestions (`person_create` action) — default OFF.

    Gates both the executor branch below and the Phase-2 emitters, so the whole
    contacts-from-known-people bridge is dark until turned on. See
    docs/adr/ADR-contacts-from-known-people.md.
    """
    return os.environ.get("ZOE_PERSON_SUGGEST_ENABLED", "").strip().lower() in _TRUTHY


async def store_suggestions(
    user_id: str,
    session_id: str,
    suggestions: list[dict],
) -> int:
    if not suggestions or is_unidentified(user_id):
        return 0
    if await contact_offers_declined(user_id):
        # the member said "no contacts": a person offer is never created for them (other suggestion kinds are unaffected)
        suggestions = [s for s in suggestions if s.get("action_type") != "person_create"]
        if not suggestions:
            return 0
    named = await _filter_or_withhold(user_id, "store")
    suggestions = [s for s in suggestions if not _offer_named(
        named, s.get("action_type"), s.get("offer_phrase"), s.get("description"),
        json.dumps(s.get("pre_filled_slots") or {}, default=str))]
    if not suggestions:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    stored = 0
    try:
        async with get_db_ctx() as db:
            # Ensure the acting user exists: pending_suggestions.user_id FKs to
            # users(id), and the voice/tool paths that call this (propose-on-
            # mention, backfill) do NOT run the chat path's
            # _ensure_user_and_chat_session — so an identity that only has
            # memories (no users row) would FK-fail here, silently drop the
            # proposal, and the offer never appears. Same fix class as
            # people_create (#1200).
            await db.execute(
                "INSERT INTO users (id, name, role) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                user_id,
                user_id,
                "member",
            )
            _own_for_store = None
            for s in suggestions[:3]:
                sid = str(uuid.uuid4())
                slots = s.get("pre_filled_slots") or {}
                # Choke points for junk/duplicate contact proposals, regardless
                # of which emitter (LLM detector, deterministic regex, backfill)
                # produced them: never store the literal "User"/"Zoe", and never
                # store a second live offer for a name that already has an
                # un-resolved person_create offer (observed live: the detector
                # re-proposed Caitlin on a later turn, minting a duplicate).
                if s.get("action_type") == "person_create":
                    _pname = (slots.get("name") or "").strip()
                    if is_junk_contact_name(_pname):
                        continue
                    # The speaker's OWN name is not a contact to add ("add Walter (your customer)" to Walter; QA 6b, ~8% of replies).
                    if _own_for_store is None:
                        _own_for_store = await own_name.names(user_id)
                    if own_name.is_own(_pname, _own_for_store):
                        continue
                    # A bare name the user already has a contact for ("Marisol" with a Marisol Okafor and a Marisol
                    # Vance on the list) is not a new person, whichever emitter produced it (person bench P7.b).
                    if name_covered_by_contacts(_pname, await _live_contact_names(db, user_id)):
                        continue
                    existing = await db.fetch(
                        """SELECT pre_filled_slots FROM pending_suggestions
                           WHERE user_id = $1 AND action_type = 'person_create'
                             AND resolved = 0""",
                        user_id,
                    )
                    _pkey = " ".join(_pname.split()).lower()
                    if _pkey in await _recently_closed_names(db, user_id):
                        continue        # offered, then declined / expired / answered: not asked again for a month
                    dup = False
                    for _er in existing:
                        try:
                            _eslots = json.loads(_er["pre_filled_slots"] or "{}")
                        except json.JSONDecodeError:
                            continue
                        _ename = " ".join(str(_eslots.get("name") or "").split()).lower()
                        if _ename and _ename == _pkey:
                            dup = True
                            break
                    if dup:
                        continue
                await db.execute(
                    """INSERT INTO pending_suggestions
                       (id, user_id, session_id, action_type, description, list_type,
                        when_hint, amount_hint, offer_phrase, pre_filled_slots,
                        created_at, turns_elapsed, expire_after_turns, resolved)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, 0, $12, 0)""",
                    sid,
                    user_id,
                    session_id,
                    s.get("action_type", ""),
                    s.get("description", "")[:500],
                    s.get("list_type"),
                    s.get("when_hint"),
                    s.get("amount_hint"),
                    s.get("offer_phrase", "")[:300],
                    json.dumps(slots),
                    now,
                    _DEFAULT_EXPIRE_TURNS,
                )
                stored += 1
    except Exception as exc:
        # WARNING, not debug: a swallowed store error (e.g. the users FK) hid the
        # propose-on-mention failure for a long time. Any orphan users row from a
        # partial write is benign (a valid user is a prerequisite, no PII).
        logger.warning("pending_suggestions.store failed (stored=%d): %s", stored, exc)
    return stored


async def load_for_prompt(user_id: str, session_id: str, *, limit: int = 3) -> str:
    if user_id in ("guest", ""):
        return ""
    lines: list[str] = []
    named = await _filter_or_withhold(user_id, "load_for_prompt")
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, action_type, offer_phrase, turns_elapsed, expire_after_turns, description, pre_filled_slots
                   FROM pending_suggestions
                   WHERE user_id = $1 AND session_id = $2 AND resolved = 0
                   ORDER BY created_at ASC LIMIT $3""",
                user_id,
                session_id,
                limit,
            )
            for row in rows:
                if _offer_named(named, row["action_type"], row["offer_phrase"], row["description"], row["pre_filled_slots"]):
                    if named is not _withhold_all:
                        await _drop_offer(db, row["id"])
                    continue
                # person_create offers are aged per USER TURN by
                # age_person_offers_on_user_turn (QA review F5) — never age them
                # here too, or a turn that builds both packets double-ages them.
                if row["action_type"] == "person_create":
                    lines.append(f"- {row['offer_phrase']}")
                    continue
                turns = int(row["turns_elapsed"] or 0) + 1
                expire = int(row["expire_after_turns"] or _DEFAULT_EXPIRE_TURNS)
                if turns > expire:
                    await db.execute(
                        "UPDATE pending_suggestions SET resolved = 1 WHERE id = $1",
                        row["id"],
                    )
                    continue
                await db.execute(
                    "UPDATE pending_suggestions SET turns_elapsed = $1 WHERE id = $2",
                    turns,
                    row["id"],
                )
                lines.append(f"- {row['offer_phrase']}")
    except Exception as exc:
        logger.warning(
            "pending_suggestions.load_for_prompt failed for user=%s — offers "
            "not surfaced and turns_elapsed NOT aged: %s", user_id, exc)
    if not lines:
        return ""
    return "\n".join(lines)


async def list_active(user_id: str, session_id: str) -> list[dict]:
    named = await _filter_or_withhold(user_id, "list_active")
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, action_type, description, offer_phrase, pre_filled_slots
                   FROM pending_suggestions
                   WHERE user_id = $1 AND (session_id = $2 OR action_type = 'forget_alias')
                     AND resolved = 0
                   ORDER BY created_at ASC LIMIT 5""",
                user_id,
                session_id,
            )
        out = []
        for r in rows:
            if _offer_named(named, r["action_type"], r["offer_phrase"], r["description"], r["pre_filled_slots"]):
                continue
            slots = {}
            try:
                slots = json.loads(r["pre_filled_slots"] or "{}")
            except json.JSONDecodeError:
                pass
            out.append({
                "id": r["id"],
                "action_type": r["action_type"],
                "description": r["description"],
                "offer_phrase": r["offer_phrase"],
                "pre_filled_slots": slots,
            })
        return out
    except Exception as exc:
        logger.debug("pending_suggestions.list_active failed: %s", exc)
        return []


async def list_pending_contacts(user_id: str, *, limit: int = 50) -> list[dict]:
    """User-scoped, session-agnostic list of pending `person_create` proposals.

    Backfill (Phase 2b) stores proposals under a static `'backfill'` session, but
    `list_active`/`load_for_prompt` filter by `session_id`, so a live chat/panel
    (which uses a per-conversation session) never surfaces them. This parallel,
    additive review path selects across ALL sessions for the user — leaving the
    live session-scoped paths untouched. See docs/adr/ADR-contacts-from-known-people.md.
    """
    if user_id in ("guest", ""):
        return []
    named = await _filter_or_withhold(user_id, "list_pending_contacts")
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, offer_phrase, pre_filled_slots
                   FROM pending_suggestions
                   WHERE user_id = $1 AND action_type = 'person_create' AND resolved = 0
                   ORDER BY created_at ASC LIMIT $2""",
                user_id,
                limit,
            )
        out = []
        own = await own_name.names(user_id) if rows else frozenset()
        for r in rows:
            if _offer_named(named, "person_create", r["offer_phrase"], r["pre_filled_slots"]):
                continue
            slots = {}
            try:
                slots = json.loads(r["pre_filled_slots"] or "{}")
            except json.JSONDecodeError:
                pass
            if own_name.is_own(str(slots.get("name") or ""), own):
                continue
            out.append({
                "id": r["id"],
                "name": slots.get("name"),
                "relationship": slots.get("relationship"),
                "offer_phrase": r["offer_phrase"],
            })
        return out
    except Exception as exc:
        logger.debug("pending_suggestions.list_pending_contacts failed: %s", exc)
        return []


async def surface_pending_contacts_for_prompt(user_id: str, *, limit: int = 3) -> list[dict]:
    """User-scoped pending `person_create` offers for the recall packet.

    QA review F5: this used to increment ``turns_elapsed`` on EVERY packet
    build, so two folds (including background/system builds the user never saw)
    silently expired an offer before a human could act. Now the read is
    non-destructive: it only MARKS an offer as surfaced (``turns_elapsed`` goes
    0 → 1 the first time it enters a prompt). Aging happens once per real user
    turn in ``age_person_offers_on_user_turn`` — a packet build can never burn
    an offer. Returns ``[{id, name, relationship, offer_phrase}]``.
    """
    if user_id in ("guest", ""):
        return []
    if await contact_offers_declined(user_id):
        return []            # "no contacts please" holds on every surface
    out: list[dict] = []
    named = await _filter_or_withhold(user_id, "surface_pending_contacts_for_prompt")
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, pre_filled_slots, offer_phrase, turns_elapsed, expire_after_turns
                   FROM pending_suggestions
                   WHERE user_id = $1 AND action_type = 'person_create' AND resolved = 0
                   ORDER BY created_at ASC LIMIT $2""",
                user_id,
                limit,
            )
            contact_names = await _live_contact_names(db, user_id) if rows else []
            own = await own_name.names(user_id) if rows else frozenset()
            for row in rows:
                if _offer_named(named, "person_create", row["offer_phrase"], row["pre_filled_slots"]):
                    if named is not _withhold_all:
                        await _drop_offer(db, row["id"])
                    continue
                try:
                    _offered = json.loads(row["pre_filled_slots"] or "{}").get("name") or ""
                except (json.JSONDecodeError, AttributeError):
                    _offered = ""
                if _offered and own_name.is_own(str(_offered), own):
                    # the member's OWN name: an offer made before the self-check existed (or by an emitter that missed it) closes here,
                    # so "no" is never needed to clear it and it can never come back
                    await db.execute("UPDATE pending_suggestions SET resolved = 1 WHERE id = $1", row["id"])
                    continue
                if _offered and name_covered_by_contacts(str(_offered), contact_names):
                    # The person is a contact by now (or a bare name the owner already has): the offer is stale. Close
                    # it instead of asking "add Marisol as a contact?" on the owner's next unrelated turn.
                    await db.execute("UPDATE pending_suggestions SET resolved = 1 WHERE id = $1", row["id"])
                    continue
                turns = int(row["turns_elapsed"] or 0)
                if turns == 0:
                    # First surfacing: mark it so (a) the per-turn ager starts
                    # counting and (b) an affirmative reply can be matched to it.
                    await db.execute(
                        "UPDATE pending_suggestions SET turns_elapsed = 1 WHERE id = $1",
                        row["id"],
                    )
                slots = {}
                try:
                    slots = json.loads(row["pre_filled_slots"] or "{}")
                except json.JSONDecodeError:
                    pass
                out.append({
                    "id": row["id"],
                    "name": slots.get("name"),
                    "relationship": slots.get("relationship"),
                    "offer_phrase": row["offer_phrase"],
                })
    except Exception as exc:
        logger.warning(
            "pending_suggestions.surface_pending_contacts_for_prompt failed for "
            "user=%s — contact offers NOT surfaced: %s", user_id, exc)
    if out:
        _SHOWN_SINCE_TICK.add(user_id)
    return out


async def age_person_offers_on_user_turn(user_id: str) -> int:
    """Age SURFACED `person_create` offers by one USER TURN; expire stale ones.

    Called once per real user chat/voice turn (from
    ``latent_intent_detector.detect_and_store``) — never from a packet build.
    Only offers that have actually been surfaced (``turns_elapsed >= 1``) age;
    an offer the brain has never seen keeps waiting. Offers whose age exceeds
    ``expire_after_turns`` are resolved. Returns the number of offers expired.
    """
    if user_id in ("guest", ""):
        return 0
    try:
        async with get_db_ctx() as db:
            await db.execute(
                """UPDATE pending_suggestions
                   SET turns_elapsed = turns_elapsed + 1
                   WHERE user_id = $1 AND action_type = 'person_create'
                     AND resolved = 0 AND turns_elapsed >= 1""",
                user_id,
            )
            expired = await db.fetch(
                """UPDATE pending_suggestions SET resolved = 1
                   WHERE user_id = $1 AND action_type = 'person_create'
                     AND resolved = 0 AND turns_elapsed > expire_after_turns
                   RETURNING id""",
                user_id,
            )
            return len(expired)
    except Exception as exc:
        logger.warning(
            "pending_suggestions.age_person_offers_on_user_turn failed for "
            "user=%s — offers will not expire on schedule: %s", user_id, exc)
        return 0


async def surfaced_person_offers(user_id: str, *, limit: int = 5) -> list[dict]:
    """Un-resolved `person_create` offers that have been surfaced in a prompt
    (``turns_elapsed >= 1``), OLDEST FIRST — the same order the for-prompt fold
    lists its ask-this questions, so index 0 is the offer the brain asked about.
    Returns ``[{id, name, relationship, offer_phrase}]``. Used by the intent
    router's off-panel accept path (QA review F5: on Telegram, "yes add her"
    previously did nothing).
    """
    if user_id in ("guest", "") or await contact_offers_declined(user_id):
        return []
    out: list[dict] = []
    named = await _filter_or_withhold(user_id, "surfaced_person_offers")
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, pre_filled_slots, offer_phrase
                   FROM pending_suggestions
                   WHERE user_id = $1 AND action_type = 'person_create'
                     AND resolved = 0 AND turns_elapsed >= 1
                   ORDER BY created_at ASC LIMIT $2""",
                user_id,
                limit,
            )
        for row in rows:
            if _offer_named(named, "person_create", row["offer_phrase"], row["pre_filled_slots"]):
                continue
            slots = {}
            try:
                slots = json.loads(row["pre_filled_slots"] or "{}")
            except json.JSONDecodeError:
                pass
            out.append({
                "id": row["id"],
                "name": slots.get("name"),
                "relationship": slots.get("relationship"),
                "offer_phrase": row["offer_phrase"],
            })
    except Exception as exc:
        logger.debug("pending_suggestions.surfaced_person_offers failed: %s", exc)
    return out


_CARD_FIELD_CAP = 60


def _safe_card_inline(s: str, cap: int = _CARD_FIELD_CAP) -> str:
    """Neutralise user-derived text before it enters a card title: collapse all
    whitespace, drop markdown/structure chars, and cap length. Names and
    relationships come from passive extraction, so treat them as untrusted
    (mirrors routers/memories._safe_prompt_inline)."""
    s = re.sub(r"\s+", " ", (s or "")).strip()
    s = re.sub(r"[#`*_\[\]\n\r]", "", s)
    return s[:cap]


def ui_components_for_suggestions(suggestions: list[dict]) -> list[dict]:
    """Build AG-UI confirm cards for active suggestions.

    `person_create` gets a contact-specific card ("Add {name}?" / "Add {name} as
    your <relationship>?") with explicit Add + Dismiss actions (P4). `memory_dispute`
    ("earlier you told me X, I've just heard Y - which is right?") gets a card with
    BOTH answers (keep the old fact / use the new one). Every other action type keeps
    the generic single-action Save card.
    """
    comps = []
    for s in suggestions:
        if s.get("action_type") == "person_create":
            comps.append(_person_create_card(s))
            continue
        if s.get("action_type") == "memory_dispute":
            comps.append(_memory_dispute_card(s))
            continue
        if s.get("action_type") == "forget_alias":
            comps.append(_forget_alias_card(s))
            continue
        comps.append({
            "type": "action_card",
            "title": s.get("offer_phrase") or "Save this?",
            "actions": [{
                "label": "Save",
                "action": "pending_suggestion_accept",
                "suggestion_id": s["id"],
            }],
        })
    return comps


_DISPUTE_TITLE_CAP = 320


def _memory_dispute_card(s: dict) -> dict:
    """Confirm card for a `memory_dispute` question: two explicit answers on the SAME
    existing handlers (no new endpoint, same `action_card` shape as person_create).

    * "Keep what I told you" -> `pending_suggestion_dismiss`: `mark_resolved` rejects the
      held-back candidate (`memory_disputes.resolve(accept=False)`), the old fact stands.
    * "Use the new one" -> `pending_suggestion_accept`: `_execute_action` approves the
      candidate as the person's own (`resolve(accept=True)`), retiring the old fact.
    """
    title = _safe_card_inline(
        s.get("offer_phrase") or s.get("description") or "", _DISPUTE_TITLE_CAP
    ) or "Which one is right?"
    return dict(
        type="action_card",
        title=title,
        actions=[
            dict(label="Keep what I told you", action="pending_suggestion_dismiss",
                 suggestion_id=s["id"]),
            dict(label="Use the new one", action="pending_suggestion_accept",
                 suggestion_id=s["id"]),
        ],
    )


def _forget_alias_card(s: dict) -> dict:
    """Confirm card for a `forget_alias` question: Yes = the SAME permanent forget on the spelling (accept), No = leave it (dismiss)."""
    title = _safe_card_inline(
        s.get("offer_phrase") or s.get("description") or "", _DISPUTE_TITLE_CAP
    ) or "Did you also mean another spelling?"
    return dict(
        type="action_card",
        title=title,
        actions=[
            dict(label="Yes, forget it too", action="pending_suggestion_accept", suggestion_id=s["id"]),
            dict(label="No, leave it", action="pending_suggestion_dismiss", suggestion_id=s["id"]),
        ],
    )


def _person_create_card(s: dict) -> dict:
    """Contact-specific confirm card for a `person_create` proposal."""
    raw_slots = s.get("pre_filled_slots") or {}
    # A legacy/malformed row could decode pre_filled_slots as a JSON array or
    # string; guard so a non-dict can't raise (the chat caller catches and drops
    # ALL cards for the turn, hiding the confirm card).
    slots = raw_slots if isinstance(raw_slots, dict) else {}
    name = _safe_card_inline(slots.get("name") or "")
    relationship = _safe_card_inline(slots.get("relationship") or "")
    label = name or "this contact"
    if name and relationship:
        title = f"Add {label} as your {relationship}?"
    else:
        title = f"Add {label}?"
    return {
        "type": "action_card",
        "title": title,
        "actions": [
            {
                "label": "Add",
                "action": "pending_suggestion_accept",
                "suggestion_id": s["id"],
            },
            {
                "label": "Dismiss",
                "action": "pending_suggestion_dismiss",
                "suggestion_id": s["id"],
            },
        ],
    }


async def _scrub_forget_alias(suggestion_id: str, conn=None) -> None:
    """An answered `forget_alias` question must not keep the spelling it asked about: blank the text, keep the row."""
    sql = ("UPDATE pending_suggestions SET description = '', offer_phrase = '', pre_filled_slots = '{}' "
           "WHERE id = $1")
    try:
        if conn is not None:
            await conn.execute(sql, suggestion_id)
        else:
            async with get_db_ctx() as db:
                await db.execute(sql, suggestion_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pending_suggestions: could not scrub an answered forget_alias question (%s)", type(exc).__name__)


async def mark_resolved(suggestion_id: str, user_id: str, *, acting: "Optional[memory_actor.Acting]" = None) -> bool:
    """True only when a row was actually flipped — a missing/foreign suggestion
    or a DB failure returns False so callers don't report a dismissal that
    never happened.

    ``acting``: the member's snapshot when an entry point of the SAME request took one (a spoken no); a dismissed memory dispute
    carries it to its review. A caller with none gets one taken here, before the offer row is touched."""
    if acting is None:
        acting = memory_actor.member(user_id)
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                "UPDATE pending_suggestions SET resolved = 1"
                " WHERE id = $1 AND user_id = $2 AND resolved = 0"
                " RETURNING id, action_type, pre_filled_slots",
                suggestion_id,
                user_id,
            )
        for r in rows:
            if r["action_type"] == "anticipation":
                import anticipation

                await anticipation.on_dismissed(suggestion_id, user_id)  # a no: the cooldown and the outcome
            if r["action_type"] == "forget_alias":
                # "No, leave it": the spelling is a different name from here on (it passes the forget ledger's near guard); counted by
                # reason only (never the spelling), and the question row is scrubbed
                try:
                    import memory_forgotten

                    await memory_forgotten.add_distinct(user_id, str(json.loads(r["pre_filled_slots"] or "{}").get("alias") or ""))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("pending_suggestions: could not record a distinct spelling (%s)", type(exc).__name__)
                await _scrub_forget_alias(suggestion_id)
                from memory_reject_ledger import record_reject

                record_reject("forget_alias", "owner_declined", gate=False)
            if r["action_type"] == "memory_dispute":
                # a dismissal answers "which is right?" with "the old one": reject the candidate
                import memory_disputes

                try:
                    cid = json.loads(r["pre_filled_slots"] or "{}").get("candidate_id") or ""
                except json.JSONDecodeError:
                    cid = ""
                if cid:
                    await memory_disputes.resolve(user_id, cid, accept=False, acting=acting)
        return bool(rows)
    except Exception as exc:
        logger.debug("pending_suggestions.mark_resolved failed: %s", exc)
        return False


async def resolve_person_offers_by_name(user_id: str, name: str) -> int:
    """Mark pending person_create offers for `name` resolved (case-insensitive).

    The Skybridge person_confirm Add button creates the contact via a plain NL
    query that can't carry the suggestion id, so after a successful create we clear
    any matching offer here — otherwise the same "Add {name}?" card re-surfaces even
    though the contact now exists. Returns the number of offers resolved.
    """
    # Collapse internal whitespace (not just trim) so this matches the create
    # classifier's normalisation — otherwise a stored "Daniel  Smith" (double space)
    # would miss the "Daniel Smith" that was created, and the offer would re-surface.
    name_norm = " ".join(str(name or "").split()).lower()
    if user_id in ("guest", "") or not name_norm:
        return 0
    try:
        async with get_db_ctx() as db:
            rows = await db.fetch(
                """SELECT id, pre_filled_slots FROM pending_suggestions
                   WHERE user_id = $1 AND action_type = 'person_create' AND resolved = 0""",
                user_id,
            )
            resolved = 0
            for r in rows:
                try:
                    slots = json.loads(r["pre_filled_slots"] or "{}")
                except json.JSONDecodeError:
                    slots = {}
                if " ".join(str(slots.get("name") or "").split()).lower() == name_norm:
                    await db.execute("UPDATE pending_suggestions SET resolved = 1 WHERE id = $1", r["id"])
                    resolved += 1
            return resolved
    except Exception as exc:
        logger.warning(
            "pending_suggestions.resolve_person_offers_by_name failed for "
            "user=%s name=%s — offers stay unresolved and may re-ask: %s",
            user_id, _utag(name), type(exc).__name__)
        return 0


class _BriefDb:
    """A db handle for work AFTER a transaction, once its connection is back in the pool: each statement borrows a connection for
    that statement alone and gives it back before the caller goes on (the rows are already read), so nothing done through it holds
    a connection while something else (the scheduler) borrows its own."""

    def execute(self, sql, params=()):
        return _BriefStatement(sql, params)

    async def commit(self) -> None:
        return None


class _BriefStatement:
    def __init__(self, sql, params) -> None:
        self.sql, self.params = sql, params

    async def _run(self):
        from db_pool import AsyncpgCompat

        async with bounded_conn(get_pool()) as conn:
            return await AsyncpgCompat(conn).execute(self.sql, self.params)

    def __await__(self):
        return self._run().__await__()

    async def __aenter__(self):
        return await self._run()

    async def __aexit__(self, *_exc) -> bool:
        return False


def _suggested_when(title: str, slots: dict) -> tuple[str | None, str | None]:
    """(due_date, due_time) of a reminder offer. The offer's own day and time slots and its ``when_hint`` are MERGED (the producer
    keeps the model's slots and adds the hint beside them): a slot wins for its own field, and the hint fills whichever field has
    no slot ("date: friday" with the hint "3pm" is Friday at 3 pm, never Friday at the default time).

    A hint counts only when it was read ENTIRELY: by the spoken-reminder grammar with nothing of it left over, or as a readable
    day with a trailing clock time. "next week at 3pm" is not "3 pm today": a hint read in part, or not at all, leaves the offer
    open (None, None), whatever the slots say."""
    due_date = slots.get("due_date") or slots.get("date") or None
    due_time = slots.get("due_time") or slots.get("time") or None
    hint = str(slots.get("when_hint") or "").strip()
    if hint and not (due_date and due_time):
        hint_date, hint_time = _read_hint(title, hint)
        if not (hint_date or hint_time):
            return None, None       # the offer says WHEN in words nobody could read in full: it stays open, never "the slot alone"
        due_date, due_time = due_date or hint_date, due_time or hint_time
    return due_date, due_time


_HINT_JOINERS = re.compile(r"(?:\s+(?:at|on|by|for))+\s*$", re.IGNORECASE)


def _read_hint(title: str, hint: str) -> tuple[str | None, str | None]:
    """(day, time) a ``when_hint`` says, or (None, None) unless ALL of it was understood."""
    from fastapi import HTTPException as _HTTPException
    from intent_router import _extract_simple_reminder_slots
    from reminder_service import ReminderPastError, normalize_due_date

    parsed = _extract_simple_reminder_slots(f"remind me to {title} {hint}") or {}
    left = _HINT_JOINERS.sub("", str(parsed.get("title") or "")).strip().lower()
    if parsed and left == title.strip().lower() and parsed.get("date_unclear"):
        # A day this year that has only just gone ("on the 3rd of December", said on the 7th): NOT understood. Never fall through
        # to the other reading, which would roll it to next year and save that without asking.
        return None, None
    if parsed and left == title.strip().lower():
        return parsed.get("date") or None, parsed.get("time") or None      # the grammar consumed the whole hint
    # the grammar read none of it, or only a part (its date would then be a default, not what was said): the other reading
    day, due_time = _day_and_time_of_hint(hint)
    if day:
        try:
            normalize_due_date(day)
        except ReminderPastError:
            pass                                    # a real day that has gone: read, and refused later with its own sentence
        except _HTTPException:
            return None, None                       # "next week", "sometime soonish": not a day anyone can schedule
    return day, due_time


_HINT_TIME_TAIL = re.compile(r"\s*(?:\bat\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*$", re.IGNORECASE)
_HINT_TIME_WORDS = re.compile(r"\b(?:at\s+\d|\d{1,2}(?::\d{2})?\s*(?:am|pm)|noon|midnight|morning|afternoon|evening|tonight)\b", re.IGNORECASE)


def _day_and_time_of_hint(hint: str) -> tuple[str | None, str | None]:
    """A ``when_hint`` the spoken-reminder grammar declined ("friday at 3pm"): its trailing clock time is read here and the rest is
    the day. A hint carrying any other clock wording ("friday morning", "friday at 3") is NOT fully understood and is refused
    (None, None: the offer stays open) rather than accepted as a day with the time silently dropped."""
    from intent_router import _parse_time

    day, due_time = hint, None
    m = _HINT_TIME_TAIL.search(hint)
    if m:
        due_time = _parse_time(m.group(1))
        if due_time is None:
            return None, None
        day = hint[:m.start()].strip()
    if _HINT_TIME_WORDS.search(day):
        return None, None
    return (day or None), due_time


async def _create_suggested_reminder(conn, slots: dict, user_id: str, after_commit: list | None = None, *,
                                     stamps_at: "Optional[dict]" = None) -> dict:
    """An accepted reminder offer goes through the one writer (it was a raw INSERT with no date or time, which never fires).
    An offer with no day or time is refused and stays open, never stored as a reminder that cannot fire.

    It runs on the SAME connection, inside the SAME transaction, as the update that resolves the suggestion (``conn`` is the
    transaction's own connection; ``AsyncpgCompat.commit`` is a no-op, so a second connection or a bare commit is not atomic):
    both land or neither does, and a retry after a failure finds the offer still open and the reminder not made. The job, receipt
    and broadcast are handed back in ``after_commit`` for the caller to run once the transaction has committed."""
    from db_pool import AsyncpgCompat
    from intent_router import _load_direct_execution_user
    from models import ReminderCreate
    from reminder_service import create_reminder_record, stamps_now

    if stamps_at is None:         # the accept's own snapshot when it took one (``execute_suggestion``); only a direct call takes one HERE
        stamps_at = stamps_now()      # the Zoe OS reminders door is told who the reminder is for: stamped before anything is awaited
    title = str(slots.get("title") or slots.get("description") or "Reminder").strip()
    due_date, due_time = _suggested_when(title, slots)
    if not (due_date or due_time):
        raise ValueError("reminder_needs_time")
    # What a person said is read HERE, once: a day or time that cannot be read leaves the offer open under a fixed code, and only a
    # real ISO date / clock time ever reaches the store, a column or a log. (``_suggested_when`` may hand over an unreadable
    # ``when_hint`` as the day; the store's refusals quote the text they were given.)
    from reminder_service import ReminderPastError, normalize_due_date, normalize_due_time

    try:
        due_date, due_time = normalize_due_date(due_date), normalize_due_time(due_time)
    except ReminderPastError as exc:
        raise ValueError(exc.spoken) from None
    except HTTPException:
        raise ValueError("reminder_needs_time") from None
    if not (due_date or due_time):
        raise ValueError("reminder_needs_time")
    db = conn if hasattr(conn, "commit") else AsyncpgCompat(conn)
    user = await _load_direct_execution_user(db, user_id)
    if not user:
        raise ValueError("unknown_user")
    try:
        reminder = await create_reminder_record(
            ReminderCreate(title=title, due_date=due_date, due_time=due_time, visibility="personal"), user=user, db=db,
            after_commit=after_commit if after_commit is not None else [], shadow_source="suggestion", stamps_at=stamps_at)
    except HTTPException as exc:      # the door refused (a time already gone, a role): the offer stays open, said by a fixed code
        raise ValueError(getattr(exc, "spoken", None) or "reminder_not_valid") from None
    return {"reminder_id": reminder.get("id"), "title": title,
            "due_date": reminder.get("due_date"), "due_time": reminder.get("due_time")}


async def _execute_action(conn, action: str, slots: dict, user_id: str, after_commit: list | None = None, *,
                          stamps_at=..., acting: "Optional[memory_actor.Acting]" = None) -> dict:
    """``stamps_at``: the erase-stamp snapshot the CALLER took before its own first await (``execute_suggestion`` reads the
    offer first: a forget confirmed during that read must not be stamped as if the accept came after it). A caller that awaits
    nothing before this call may leave it out. ``acting``: the member of the same request, built with it (a dispute answered
    yes is a memory approval); a caller with none gets one built where it is needed."""
    import kernel_door
    import list_service

    if stamps_at is ...:           # "the caller took no snapshot" (``...``, not None: None means every door is off)
        stamps_at = kernel_door.stamps_now("lists", "calendar", "notes", "people", "reminders")  # one snapshot for the doors an accepted suggestion can reach here
    if action == "list_add":
        lt = slots.get("list_type", "shopping")
        text = slots.get("item") or slots.get("description", "")
        ln = lt.capitalize()
        lrow = await conn.fetchrow(
            "SELECT id FROM lists WHERE list_type=$1 AND name=$2 AND deleted=0"
            " AND (user_id=$3 OR visibility='family')"
            " ORDER BY CASE WHEN visibility='family' THEN 0 ELSE 1 END LIMIT 1",
            lt,
            ln,
            user_id,
        )
        if lrow:
            list_id = lrow["id"]
        else:
            list_id = str(uuid.uuid4())
            visibility = "personal" if lt in ("personal", "tasks") else "family"
            from list_service import create_list_record
            await create_list_record(conn, user_id=user_id, list_id=list_id, name=ln, list_type=lt,
                                     visibility=visibility, raw_asyncpg=True, defaults_only=True, stamps_at=stamps_at)
        item_id = str(uuid.uuid4())
        from list_service import create_item_record

        await create_item_record(
            conn, item_id=item_id, list_id=list_id, text=text,
            raw_asyncpg=True, normalize_text=False, defaults_only=True, user_id=user_id,
        )
        return {"item_id": item_id, "list_id": list_id, "text": text}

    if action == "reminder_create":
        return await _create_suggested_reminder(conn, slots, user_id, after_commit, stamps_at=stamps_at)

    if action == "calendar_create":
        eid = str(uuid.uuid4())
        title = slots.get("title") or slots.get("description") or ""      # no default name: an empty one is refused (calendar_service.BareTitle)
        start_date = slots.get("start_date") or date.today().isoformat()
        from calendar_service import suggested_create_event_record

        await suggested_create_event_record(conn, event_id=eid, user_id=user_id, title=title, start_date=start_date,
                                            stamps_at=stamps_at)
        return {"event_id": eid, "title": title, "start_date": start_date}

    if action == "note_create":
        nid = str(uuid.uuid4())
        title = slots.get("title") or "Note"
        content = slots.get("content") or slots.get("description", "")
        from note_service import suggested_note_record

        await suggested_note_record(conn, note_id=nid, user_id=user_id, title=title, content=content, stamps_at=stamps_at)
        return {"note_id": nid, "title": title}

    if action == "person_create":
        # Turn a known-but-not-a-contact person into a full, editable contact row.
        # Fails closed when the feature is off, and rejects pronoun/junk names.
        if not person_suggestions_enabled():
            raise ValueError("unsupported_action:person_create")
        name = (slots.get("name") or "").strip()
        import people_service
        from person_extractor import _looks_like_person_name  # tiny pure guard; lazy import
        if not name or not _looks_like_person_name(name):
            raise ValueError("invalid_person_name")
        # Dedup: never mint a second row for a name the user already has.
        existing = await conn.fetchrow(
            "SELECT id, is_partial, relationship FROM people"
            " WHERE user_id=$1 AND lower(name)=lower($2) AND deleted=0 LIMIT 1",
            user_id,
            name,
        )
        if existing:
            # Promote-on-confirm (Phase 3): a matching row that is still a bare
            # is_partial=1 stub (minted by the relationship extractor) becomes a
            # full, recall-visible + editable contact on confirmation — enrich in
            # place, don't mint a duplicate. A full (is_partial=0) contact is left
            # untouched, exactly as before.
            if existing["is_partial"]:
                slot_rel = (slots.get("relationship") or "").strip() or None
                # Only fill relationship when the slot supplies one and the stub
                # lacks it — never overwrite a relationship already on the row.
                fill_rel = slot_rel if (slot_rel and not existing["relationship"]) else None
                if fill_rel is not None:
                    await people_service.write_contact(conn, "offer_promote_with_relation", (fill_rel, existing["id"]), raw=True,
                                                       actor=user_id, person_id=existing["id"], owner=user_id, stamps_at=stamps_at)
                else:
                    await people_service.write_contact(conn, "offer_promote", (existing["id"],), raw=True, actor=user_id,
                                                       person_id=existing["id"], owner=user_id, stamps_at=stamps_at)
                return {
                    "person_id": existing["id"],
                    "name": name,
                    "created": False,
                    "promoted": True,
                    "relationship": fill_rel or existing["relationship"],
                }
            return {"person_id": existing["id"], "name": name, "created": False}
        relationship = (slots.get("relationship") or "").strip() or None
        import contacts_conversation as _cc

        if _cc.conversational_enabled():
            # Same merge/ask logic as a typed "add <name>" (intent_router
            # _merge_into_same_person): accepting "Caitlin" while "Caitlin Farrell"
            # exists must not mint a second row, and a stub that may be a
            # different person is asked about, never silently renamed.
            first = (name.split() or [""])[0]
            cand = [dict(r) for r in await conn.fetch(
                "SELECT id, name, relationship, phone, email, notes, birthday, how_we_met FROM people"
                " WHERE user_id=$1 AND lower(name) LIKE lower($2) ESCAPE '\\' AND deleted=0 LIMIT 20",
                user_id, f"{_cc.escape_like(first)}%")]
            stub_ids = [r["id"] for r in cand if len(str(r.get("name", "")).split()) == 1]
            linked = await _cc.linked_memory_ids(user_id, stub_ids) if stub_ids else set()
            verdict, hits = _cc.decide_same_person(name, relationship, cand, frozenset(linked))
            if verdict == "existing_fuller":
                return {"person_id": hits[0]["id"], "name": name, "created": False,
                        "existing_name": hits[0]["name"]}
            if verdict == "ambiguous":
                return {"name": name, "created": False, "ambiguous": [h["name"] for h in hits]}
            if verdict == "ask":
                return {"name": name, "created": False, "relationship": relationship,
                        "ask_same_person": {"id": hits[0]["id"], "name": hits[0]["name"]}}
            if verdict == "upgrade":
                await people_service.write_contact(
                    conn, "offer_upgrade",
                    (name, relationship, datetime.now(timezone.utc).isoformat(), hits[0]["id"], user_id), raw=True,
                    actor=user_id, person_id=hits[0]["id"], owner=user_id, stamps_at=stamps_at)
                await _cc.refresh_person_mirror(user_id, hits[0]["id"], name, relationship)
                return {"person_id": hits[0]["id"], "name": name, "created": False,
                        "upgraded_from": hits[0]["name"], "relationship": relationship}
        pid = str(uuid.uuid4())
        # circle: NULL unless a real category is supplied (never the column-name
        # literal, which would land the contact in an undefined UI bucket).
        # 'circle' is the valid middle tier (inner|circle|public), NOT a bogus
        # column-name literal — and people.circle is NOT NULL, so it must have a
        # value. (#1177 mislabelled it; NULL there broke the accept INSERT.)
        circle = (slots.get("circle") or "").strip() or "circle"
        # visibility: default PRIVATE — a contact Zoe proposes from conversation
        # may be personal (a therapist, a work colleague); don't auto-share it
        # with the whole family. Owner still sees it (people query is OR user_id).
        visibility = (slots.get("visibility") or "").strip() or "personal"
        await people_service.write_contact(conn, "offer_create", (pid, user_id, name, relationship, circle, "suggested", visibility), raw=True,
                                           actor=user_id, person_id=pid, owner=user_id, visibility=visibility, stamps_at=stamps_at)
        return {"person_id": pid, "name": name, "relationship": relationship, "created": True}

    if action == "memory_dispute":
        # The person said YES to "earlier you told me X, I've just heard Y - which is right?":
        # approving the held-back candidate is the correction (memory_disputes.resolve).
        import memory_disputes

        ok = await memory_disputes.resolve(user_id, str(slots.get("candidate_id") or ""), accept=True, acting=acting)
        if not ok:
            raise ValueError("dispute_not_applied")
        return {"candidate_id": slots.get("candidate_id"), "applied": True}

    if action == "forget_alias":
        # The person said YES to "Did you also mean <spelling>?": forget it through the same permanent path as the
        # original forget (memory_forget_alias.forget_confirmed). A forget that did not land leaves the question open.
        import memory_forget_alias

        if not await memory_forget_alias.forget_confirmed(user_id, str(slots.get("alias") or ""), acting=acting, stamps_at=stamps_at):
            raise ValueError("forget_alias_not_applied")
        return {"forgotten": True}

    raise ValueError(f"unsupported_action:{action}")


async def execute_suggestion(suggestion_id: str, user_id: str, *, acting: "Optional[memory_actor.Acting]" = None,
                             stamps_at: "Optional[dict]" = None) -> dict:
    """``acting`` / ``stamps_at``: the member's snapshot when an entry point of the SAME request (a spoken yes) already took one;
    carried unchanged to everything below. A caller that took none (the panel card's route) gets one taken here, as the first
    statements, before the offer is read."""
    import anticipation
    import kernel_door

    # BEFORE THE FIRST AWAIT. Accepting an offer reads the offer and only then writes; a member's forget confirmed while that
    # read waits would otherwise be behind the snapshot, and the accept would recreate a record that names them. (None with
    # every door this can reach off: a flag read per area, nothing copied.)
    if stamps_at is None:          # a caller of the SAME request hands its own in; None from a caller whose doors were all off re-reads the same None
        stamps_at = kernel_door.stamps_now("lists", "calendar", "notes", "people", "reminders", "memory", "alarms", "timers")
    if acting is None:
        acting = memory_actor.Member(str(user_id or ""), stamps_at)      # the member this accept is for, with that same snapshot
    if anticipation.mode() != "off":  # an anticipation offer runs its own tool (alarm / reminder / private list); off = no I/O
        mine = await anticipation.execute_if_ours(suggestion_id, user_id, stamps_at=stamps_at)
        if mine is not None:
            return mine
    try:
        import contextlib

        import kernel_door
        import os_shadow

        after_commit: list = []  # a reminder's job / receipt / broadcast: run only once the transaction below has committed
        pool = get_pool()
        # A Zoe OS door on only (ZOE_OS_LISTS=kernel, ...): a write in here asks the kernel, and its outcome is reported once THIS
        # transaction has committed (``done``) or rolled back (``failed``), never while the row could still be undone. With every
        # door off (a flag read per area) nothing of the door is entered.
        reports = kernel_door.reports_after() if os_shadow.doors_on() else contextlib.nullcontext()
        async with bounded_conn(pool) as conn:
            async with reports, conn.transaction():
                row = await conn.fetchrow(
                    """SELECT action_type, pre_filled_slots FROM pending_suggestions
                       WHERE id = $1 AND user_id = $2 AND resolved = 0""",
                    suggestion_id,
                    user_id,
                )
                if not row:
                    return {"ok": False, "error": "not_found"}
                action = row["action_type"]
                slots = json.loads(row["pre_filled_slots"] or "{}")
                result = await _execute_action(conn, action, slots, user_id, after_commit, stamps_at=stamps_at, acting=acting)
                await conn.execute(
                    "UPDATE pending_suggestions SET resolved = 1 WHERE id = $1 AND user_id = $2",
                    suggestion_id,
                    user_id,
                )
                if action == "forget_alias":
                    await _scrub_forget_alias(suggestion_id, conn)
        # Committed, and the transaction's connection is BACK IN THE POOL: only now the reminder's receipt, shadow note, job and
        # broadcast. Scheduling borrows a connection of its own; run while this one was still held, enough accepts at once would
        # each hold a connection and wait for another (a full pool, nobody able to finish).
        for later in after_commit:
            try:
                await later(_BriefDb())
            except Exception as exc:  # noqa: BLE001 - best-effort: the row is committed and the scan retries a job
                logger.warning("pending_suggestions: a reminder's after-commit step failed (%s)", type(exc).__name__)
        if action == "list_add" and isinstance(result, dict):
            # The member said yes: a real list add, so the Zoe OS shadow (os_shadow.py) hears it, AFTER the transaction committed (the row
            # is written inside it, by _execute_action). Never raises; a flag read with the shadow off.
            import os_shadow

            os_shadow.note_add(user_id, source="suggestion", list_type=slots.get("list_type", "shopping"),
                               list_name=str(slots.get("list_type", "shopping")).capitalize(), item=result.get("text"))
        return {"ok": True, "action": action, "result": result}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        from calendar_service import BareTitle

        if isinstance(exc, BareTitle):      # a calendar title that is empty or only a day: "What should I call it?" (every other refusal answers as before)
            return {"ok": False, "error": exc.line()}
        logger.warning("pending_suggestions.execute failed: %s", exc)
        return {"ok": False, "error": str(exc)}
