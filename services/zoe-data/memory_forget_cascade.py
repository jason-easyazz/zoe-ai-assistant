"""The forget cascade (memory fidelity audit P2.2): "forget Dana" also clears what was DERIVED from Dana.

Forgetting archived the palace rows and nothing else, so the user portrait, the user-model card, open
loops, proactive candidates and the ``people`` row all kept naming the person (audit 3.7). This runs
right after the sweep, with the entity name the person just spoke in hand (it is matched here and never
stored anywhere new):

  * ``user_portraits``      - the row is deleted when its text names the entity (derived text; the next
                              dreaming pass writes a fresh one from rows that no longer carry the name)
  * ``user_model_cards``    - deleted likewise; ``load_card_block`` rebuilds from the live rows
  * ``open_loops``          - an unresolved loop naming the entity is RESOLVED (archived, history kept)
  * ``proactive_candidates``- deleted (derived, rebuilt nightly from loops / moments / events)
  * ``anticipation offers`` - the calendar offers (``anticipation``, rows of ``pending_suggestions``) whose event title, place
                              or line names the entity are DELETED, whatever their state
  * ``people``              - the row is SOFT-deleted (``deleted = 1``, the row and its history are kept),
                              and the person's current relationship edges are CLOSED (``valid_to``)
  * ``contacts``            - the contact model (migration 0053, ``contacts_store.forget_entity``): the person's contact fields,
                              source-contact links, synced dates and merge reviews are DELETED, any other field or review that
                              names them too, and their synced source cards become content-free tombstones the next sync skips
  * ``voiceprints``         - the voiceprint the member's Omi tagging taught Zoe for that person (``learned_voiceprints``,
                              owner decision 2026-10-14) is DELETED (``contacts_store.forget_voiceprints``)
  * ``text_logs``           - the local JSONL logs that keep utterance text (``local_text_logs``: the router shadow log, the intent-miss
                              log): a record whose text names the entity is DROPPED, hash included
  * ``self_review``         - the nightly self-review's private records (``~/.zoe/self-review/``, ``self_review.erase_entity``): a
                              record of the member whose words or review name the entity is dropped and that night's report re-rendered
  * ``conversation_notes``  - short notes about past conversations (alembic 0074, ``conversation_notes.erase_entity``): a note of the
                              member's layer (guests' included) whose text names the entity is deleted
  * ``value_registry``      - the superseded-value registry (alembic 0080, ``memory_value_registry.erase_entity``): the entries whose
                              subject is a person the name names (by person id, live or soft-deleted) are DELETED
  * ``ambient_memory``      - room speech filed under the member (``ambient_forget.erase_entity``): a row whose transcript names the
                              entity is DELETED, and its keyword index entry with it (a generated column of the same row)
  * ``os_shadow``           - the Zoe OS list shadow's kernel record (``os_shadow.erase_entity``): the kernel erases the member's events
                              naming the entity and shields the name; a no-op unless a kernel was installed; the retry forgets the whole member
  * ``night_extract``       - the shadow night pre-pass's proposed facts (``~/.zoe/night-extract/``, ``night_extract.erase_entity``): a fact of the
                              member that names the entity is dropped
  * ``routines``            - the member's routines (alembic 0081, ``routines_store.erase_entity``): a routine whose name names the
                              entity is deleted whole; a template step or a day line naming it is deleted
  * ``event_attendees``     - on the member's OWN events (alembic 0052): an attendee linked to the forgotten person,
                              or whose name / email names the entity, loses the link AND the name and email (the row
                              stays, anonymous, so the event keeps its shape); the desktop calendar's legacy
                              ``events.metadata.attendees`` entries are dropped the same way. Undo does not relink.
  * ``calendar_events``     - the member's OWN events (``calendar_forget.redact_entity``, soft-deleted and synced copies too): the
                              name is REDACTED in place from the title, place, description, links and metadata (``[forgotten]``, the
                              chat-title marker; a title of nothing else becomes "Event"); date, time, owner, visibility, attendees
                              and alarms stay. A provider re-sync of a changed synced event can bring the provider's own text back.

Every step is independent: a missing table or a DB blip in one never blocks the others. A step that fails is retried
once, and if it still fails it is RECORDED (``CascadeResult.failed``) and logged at ERROR - never swallowed: the caller
(``memory_forget_entity``) then does not say "forgotten" (forgotten means forever; a forget that silently leaves derived
text behind is a P1). The one exception is a process that has NEVER had a database pool (a lab, a bare unit test, a script -
``db_pool.pool_ever_initialised``): there is no store to clear, so that is not a failure. A process that had a pool and lost it
(or whose pool is exhausted) is a failure. Counts only are logged, never the name.

DURABLE RETRY (no name stored): a cascade that ends incomplete leaves a marker in the forget ledger for each step that failed
(``memory_forgotten.mark_pending``: the salted hash of a fixed step label - not the name, not a hash of the name, not a regex).
The next healthy pass (``retry_pending``: the nightly digest's pre-read, and the next forget by that member) re-runs ONLY the
failed steps against the ledger's own hashes (``memory_forgotten.LedgerPattern``), which can find a forgotten word in a derived
text without the word ever having been stored, then deletes the markers. So the member never has to say the forget again, and the
name still exists nowhere but in the turn that spoke it. Without the ledger secret there is no marker and no retry: saying it again
is the only redo (the caller's answer says so).
A NAMELESS forget (``forget_derived``: a turn, a topic, a row) has no ledger words to match with, so its failed step leaves a
``derived_<step>`` marker and the retry clears that one derived store for the member whole (the safe over-forget; derived lines are
rebuilt from what remains, open loops are resolved and kept as history). ORDER: such a forget calls ``owe_derived`` BEFORE it removes
its first source (a turn's words, a row), which marks every ``derived_<step>`` pending; ``forget_derived`` clears the markers this
forget set once their stores are clear. A crash or an early return in between leaves them, and the retry finishes the erase although
the sources that would have identified the derived copies are gone.

UNDO: the people soft-delete and the edge closes are recorded in-process for ``UNDO_WINDOW_S`` so
"keep the contact" (``restore_contacts``) can put exactly those rows back. It restores the contact, not the
forgotten memories, and not past a restart (the People panel can re-add the contact after that).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

UNDO_WINDOW_S = 900.0
RETRY_DELAY_S = 0.25   # one retry of a failed step after this pause (a pool blip); tests set 0

#: The cascade's fixed step labels (what ``CascadeResult.failed`` holds and what a pending marker is keyed by). ``database`` is the
#: connection itself: when it is pending every DB step is.
DB_STEPS = frozenset(("portrait", "card", "open_loops", "proactive_candidates", "people", "edges", "contacts", "voiceprints",
                      "calendar_attendees", "calendar_events", "anticipation_offers", "value_registry"))
DB_LABELS = DB_STEPS.union(("database",))
ALL_LABELS = ("database", "portrait", "card", "open_loops", "proactive_candidates", "people", "edges", "contacts", "voiceprints",
              "calendar_attendees", "calendar_events", "anticipation_offers", "restraint_mutes", "commitments", "omi_recordings", "omi_day_review", "text_logs",
              "self_review", "night_extract", "conversation_notes", "value_registry", "value_registry_topic", "routines",
              "notifications", "ambient_memory", "os_shadow")
#: a TOPIC forget whose registry erase failed (``forget_topic``): the retracted turns' ids cannot be stored in the ledger (hashes of
#: fixed labels only), so the retry over-forgets the member's whole superseded-value registry (a 7-day shadow cache: the safe error)
VALUE_REGISTRY_TOPIC = "value_registry_topic"
#: a NAMELESS forget's derived step that failed (``forget_derived``): marker label = this prefix + the step label. Kept apart from
#: ``ALL_LABELS`` (whose retry matches the ledger's names): the forgotten words were never stored, so the retry over-forgets that store
DERIVED_PREFIX = "derived_"
DERIVED_LABELS = tuple(DERIVED_PREFIX + label for label in ("portrait", "card", "now_card", "database", "open_loops",
                                                            "proactive_candidates", "commitments", "night_mind"))

# {user_id: (recorded_at_monotonic, [person ids], closed_at_iso)}
_last_cascade: dict[str, tuple[float, list[str], str]] = {}


@dataclass
class CascadeResult:
    portrait: int = 0
    card: int = 0
    loops: int = 0
    candidates: int = 0
    people: int = 0
    edges: int = 0
    contacts: int = 0       # contact-model rows removed / tombstoned (0053)
    voiceprints: int = 0    # learned voiceprints erased
    attendees: int = 0
    events: int = 0         # calendar events whose words were redacted
    offers: int = 0         # anticipation offers deleted
    person_ids: list[str] = field(default_factory=list)
    closed_at: str = ""
    failed: list[str] = field(default_factory=list)   # labels of the stores that could NOT be cleared (after a retry)

    @property
    def complete(self) -> bool:
        """Every derived store was reached. False = the forget is NOT confirmed."""
        return not self.failed

    @property
    def summary_cleared(self) -> int:
        return self.portrait + self.card + self.loops + self.candidates

    @property
    def touched(self) -> bool:
        return bool(self.summary_cleared or self.people or self.contacts or self.voiceprints or self.attendees or self.events
                    or self.offers)


def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _name_re(name: str) -> "re.Pattern[str]":
    # the same whole-word pattern the ledger's tokenisation implies (separator-blind between the words of a name),
    # so a confirmed split alias ("Mari sol") clears "Mari-sol" in a contact or a summary too
    from memory_forgotten import name_pattern
    return name_pattern(name)


def _names(rx: "re.Pattern[str]", *texts: Any) -> bool:
    return any(t and rx.search(str(t)) for t in texts)


def attendee_forgotten(rx: Any, attendee: dict) -> bool:
    """The ``event_attendees`` rule (the step below, and the calendar feed before it writes): its name or email names the entity."""
    return _names(rx, attendee.get("display_name"), attendee.get("email"))


async def _rows(db, sql: str, params: tuple) -> list:
    cur = await db.execute(sql, params)
    return list(await cur.fetchall())


def _store_missing(exc: BaseException) -> bool:
    """True when ``exc`` only says there is nothing of that store to reach, so nothing derived can be left behind: the table does
    not exist (Postgres ``UndefinedTableError`` / SQLite "no such table"), or this process has never had a database pool at all
    (a lab, a bare unit test). Anything else - a lost or exhausted pool, a failed query - is a real failure."""
    if type(exc).__name__ == "UndefinedTableError" or "no such table" in str(exc).lower():
        return True
    if not isinstance(exc, RuntimeError):
        return False
    try:
        from db_pool import pool_ever_initialised  # type: ignore[import]
        return not pool_ever_initialised()
    except Exception:  # noqa: BLE001 - cannot tell: treat as a failure, the safe side
        return False


async def _step(label: str, fn, res: Optional[CascadeResult] = None) -> int:
    """Run one store's clear; retry once; on a second failure record ``label`` in ``res.failed`` (ERROR) and return 0."""
    exc: Optional[BaseException] = None
    for attempt in (1, 2):
        try:
            return int(await fn() or 0)
        except Exception as e:  # noqa: BLE001 - one store failing must not stop the others
            exc = e
            if _store_missing(e):
                logger.info("memory_forget_cascade: %s skipped - nothing to reach (no database in this process, or no such table)", label)
                return 0
            if attempt == 1 and RETRY_DELAY_S > 0:
                await asyncio.sleep(RETRY_DELAY_S)
    logger.error("memory_forget_cascade: %s NOT cleared (%s)", label, type(exc).__name__)
    if res is not None:
        res.failed.append(label)
    return 0


async def _shadow_first(user_id: str, name: Optional[str], res: CascadeResult) -> bool:
    """The ``os_shadow`` step, run BEFORE any other store of a pass is touched: False (and the label in ``res.failed``) when the
    kernel did not confirm, and the pass must then clear nothing else. A no-op (True) with no shadow state at all."""
    async def os_shadow_() -> int:
        import os_shadow

        # the Zoe OS list shadow's kernel record (os_shadow.py): the kernel erases the member's events naming the entity and shields the
        # name. The retry has no name (none is ever stored): it forgets the whole member in the kernel, the safe over-forget.
        return await (os_shadow.erase_entity(user_id, name) if name else os_shadow.forget_user(user_id))

    await _step("os_shadow", os_shadow_, res)
    return "os_shadow" not in res.failed


async def _clear(user_id: str, rx, mutes, res: CascadeResult, *, db=None, only: Optional[frozenset] = None,
                 recover_ids: bool = False, name: Optional[str] = None, shadow_done: bool = False) -> None:
    """One pass over the derived stores (or just the labels in ``only``). ``rx`` is a ``re.Pattern`` for the name or a
    ``memory_forgotten.LedgerPattern`` (the retry: no name); ``mutes`` is the restraint-mutes eraser for the same.
    ``shadow_done``: the caller (``cascade_forget``) already ran the ``os_shadow`` step, before its own first clear."""
    def want(label: str) -> bool:
        return only is None or label in only

    if want("os_shadow") and not shadow_done and not await _shadow_first(user_id, name, res):
        return
    db_only = None if (only is None or "database" in only) else frozenset(only.intersection(DB_STEPS))
    try:    # the in-process correction memory naming the entity (value_correction._REMEMBERED; in-process, never raises)
        import value_correction

        value_correction.forget_matching(user_id, rx)
        import correction_apply

        correction_apply.clear_pending(user_id)      # the corrections kept for a digest still in flight
    except Exception:  # noqa: BLE001
        pass

    async def database() -> int:
        if db is not None:
            await _run(db, user_id, rx, res, only=db_only, recover_ids=recover_ids)
        else:
            from db_pool import get_db_ctx  # type: ignore[import]
            async with get_db_ctx() as conn:
                await _run(conn, user_id, rx, res, only=db_only, recover_ids=recover_ids)
        return 0

    # _run records each store's own failure; this label is the connection itself (pool lost / exhausted / never there)
    if only is None or "database" in only or db_only:
        await _step("database", database, res)
    # the stores reached through their own modules: restraint mutes, commitments, pendant transcripts. strict=True so a failure
    # raises to the cascade (their default is swallow-and-log, which is what hid this).
    async def commitments_() -> int:
        import commitments

        return await commitments.erase_entity(user_id, rx, strict=True)

    async def omi() -> int:
        import omi_recordings

        return await omi_recordings.erase_entity(user_id, rx, strict=True)

    async def omi_review() -> int:
        import omi_day_review

        n = await omi_day_review.erase_entity(user_id, rx, strict=True)
        # the facts / relationships the day review learned ABOUT the forgotten people, by id (with what their approval wrote): a
        # candidate whose text no longer names them - the person was renamed since - still goes. The name pass above covers a retry.
        return n + await omi_day_review.forget_people(user_id, res.person_ids)

    async def notes_() -> int:
        import conversation_notes

        # short notes about past conversations (migration 0074): a note of the member's layer naming the entity is deleted
        return await conversation_notes.erase_entity(user_id, rx, strict=True)

    async def text_logs() -> int:
        import local_text_logs

        # the local JSONL logs that keep utterance text (router shadow log, intent misses): a record naming the entity is dropped
        return await asyncio.to_thread(local_text_logs.erase_entity, rx)

    async def self_review_() -> int:
        import self_review

        # the nightly self-review's private records (~/.zoe/self-review/): a record of the member naming the entity is dropped
        return await self_review.erase_entity(user_id, rx, strict=True)

    async def night_extract_() -> int:
        import night_extract

        # the shadow night pre-pass's proposed facts (~/.zoe/night-extract/): a fact of the member naming the entity is dropped
        return await night_extract.erase_entity(user_id, rx, strict=True)

    async def routines_() -> int:
        import routines_store

        # the member's routines (alembic 0081): a routine named for the entity, or a step / day line naming it, is deleted
        return await routines_store.erase_entity(user_id, rx, strict=True)

    async def notifications_() -> int:
        import notifications_store

        # the notification centre: a row of the member (any writer, e.g. a missed-reminder notice) whose title or words name the entity
        return await notifications_store.erase_entity(user_id, rx, strict=True)

    async def ambient_() -> int:
        import ambient_forget

        # room speech filed under the member (ambient_memory, read by the brain's ambient_search): a row naming the entity is deleted
        return await ambient_forget.erase_entity(user_id, rx, strict=True)

    if want("notifications"):
        await _step("notifications", notifications_, res)
    if want("ambient_memory"):
        await _step("ambient_memory", ambient_, res)
    if want("restraint_mutes"):
        await _step("restraint_mutes", mutes, res)
    if want("commitments"):
        await _step("commitments", commitments_, res)
    if want("omi_recordings"):
        await _step("omi_recordings", omi, res)
    if want("omi_day_review"):
        await _step("omi_day_review", omi_review, res)
    if want("conversation_notes"):
        await _step("conversation_notes", notes_, res)
    if want("text_logs"):
        await _step("text_logs", text_logs, res)
    if want("self_review"):
        await _step("self_review", self_review_, res)
    if want("night_extract"):
        await _step("night_extract", night_extract_, res)
    if want("routines"):
        await _step("routines", routines_, res)


async def cascade_forget(user_id: str, name: str, *, db=None) -> CascadeResult:
    """Clear everything derived from ``name`` for ``user_id`` and record the contact undo. Never raises; a store it could not
    clear is in ``CascadeResult.failed`` (the caller must not report the forget as complete then) AND left as a pending marker in the
    forget ledger (no name) so ``retry_pending`` finishes it on the next healthy pass. A complete cascade also finishes whatever an
    EARLIER forget left pending for this member."""
    res = CascadeResult()
    if not user_id or not (name or "").strip():
        return res
    # The Zoe OS shadow FIRST (os_shadow.py), before the first clear below: when the kernel cannot confirm, nothing derived is cleared,
    # the result is incomplete, and EVERY step is left pending (not this one alone), so the next healthy pass redoes the whole cascade
    # from the ledger - shadow first again - even if the member never repeats the forget.
    if not await _shadow_first(user_id, name, res):
        logger.error("FORGET_CASCADE_INCOMPLETE user=%s steps=os_shadow - nothing cleared, the forget is not confirmed", user_id)
        await mark_all_pending(user_id)
        return res
    rx = _name_re(name)
    import correction_marker

    _clear_markers(correction_marker, user_id)   # any forget drops the member's pending corrections ...
    try:
        return await _cascade(user_id, name, rx, res, db)
    finally:   # ... and again AFTER the cascade: a marker set while it ran must not outlive the forget
        _clear_markers(correction_marker, user_id)


def _clear_markers(correction_marker, user_id: str) -> None:
    """Never raises: a failing marker clear must not replace the cascade's own result or exception."""
    try:
        correction_marker.forget_user(user_id, reason="forget_entity")
    except Exception as exc:  # noqa: BLE001
        logger.warning("PENDING_CORRECTION clear_failed reason=forget_entity user=%s err=%s", user_id, type(exc).__name__)


async def _cascade(user_id: str, name: str, rx, res: CascadeResult, db) -> CascadeResult:
    async def mutes() -> int:
        import restraint

        return await restraint.erase_entity(user_id, name, strict=True)

    await _clear(user_id, rx, mutes, res, db=db, name=name, shadow_done=True)
    try:    # instrument (counts only, read-only): corrections naming them the in-process memory still holds (0 since #2487)
        import value_correction
        await value_correction.alog_held_after_forget("name", user_id, pattern=rx)   # returns at once; any match runs off the loop
    except Exception:  # noqa: BLE001
        pass
    if res.failed:
        logger.error("FORGET_CASCADE_INCOMPLETE user=%s steps=%s - the forget is not confirmed", user_id, ",".join(res.failed))
        await _mark_pending(user_id, res.failed)
    logger.info("memory_forget_cascade: user=%s portrait=%d card=%d loops=%d candidates=%d people=%d edges=%d contacts=%d "
                "voiceprints=%d attendees=%d events=%d", user_id, res.portrait, res.card, res.loops, res.candidates, res.people,
                res.edges, res.contacts, res.voiceprints, res.attendees, res.events)
    if res.complete:
        await retry_pending(user_id, db=db)         # an earlier forget's unfinished steps, now that the database answers
    return res


async def mark_all_pending(user_id: str) -> bool:
    """Leave EVERY step of the entity cascade pending (never the name): the next healthy ``retry_pending`` redoes the whole cascade
    from the ledger, shadow step first. For a forget that stopped before the cascade ran because the Zoe OS shadow did not confirm."""
    return await _mark_pending(user_id, [label for label in ALL_LABELS if label != VALUE_REGISTRY_TOPIC])


async def _mark_pending(user_id: str, labels) -> bool:
    """Leave the durable retry marker for ``labels`` (never the name). Never raises."""
    try:
        import memory_forgotten
        ok = await memory_forgotten.mark_pending(user_id, labels)
    except Exception as exc:  # noqa: BLE001
        logger.error("FORGET_CASCADE_RETRY_NOT_RECORDED user=%s (%s)", user_id, type(exc).__name__)
        return False
    if not ok:
        logger.error("FORGET_CASCADE_RETRY_NOT_RECORDED user=%s - no durable marker (ledger off or its table unreachable); "
                     "only the member saying the forget again will redo it", user_id)
    return ok


async def retry_pending(user_id: str, *, db=None) -> Optional[CascadeResult]:
    """Finish the cascade steps an earlier forget left pending for ``user_id``, from the forget ledger's hashes alone (no name was
    ever stored). Re-runs only the steps that have a marker, deletes the markers of the ones that succeeded, leaves (and adds) the
    markers of the ones that did not. None when nothing is pending. Idempotent and safe to call from any healthy pass; never raises.

    Does NOT record a contact undo and never touches contacts of a step that was not pending: a member who said "keep the
    contact" after a COMPLETE forget keeps it."""
    try:
        import os_shadow

        await os_shadow.nudge()      # the Zoe OS shadow's parked forgets and erases are replayed now (free when there is no shadow state)
    except Exception:  # noqa: BLE001
        pass
    try:
        import memory_forgotten
        derived = [label for label in await memory_forgotten.pending_labels(user_id, DERIVED_LABELS) if label in DERIVED_LABELS]
        if derived:
            try:
                await _retry_derived(user_id, derived, db=db)
            except Exception as exc:  # noqa: BLE001 - the markers stay for the next healthy pass
                logger.error("FORGET_DERIVED_RETRY user=%s NOT finished (%s)", user_id, type(exc).__name__)
        labels = await memory_forgotten.pending_labels(user_id, ALL_LABELS)
        if not labels:
            if derived:
                return CascadeResult()
            return None
        if VALUE_REGISTRY_TOPIC in labels:
            # needs no forgotten name (the ledger pattern may be empty: a topic forget writes no name): drain it on its own
            try:
                import memory_value_registry

                await memory_value_registry.forget_user(user_id)
                await memory_forgotten.clear_pending(user_id, [VALUE_REGISTRY_TOPIC])
                logger.info("FORGET_CASCADE_RETRY user=%s value_registry_topic=cleared", user_id)
            except Exception as exc:  # noqa: BLE001 - the marker stays for the next healthy pass
                logger.error("FORGET_CASCADE_RETRY user=%s value_registry_topic NOT cleared (%s)", user_id, type(exc).__name__)
            labels = [label for label in labels if label != VALUE_REGISTRY_TOPIC]
            if not labels:
                return CascadeResult()
        rx = await memory_forgotten.ledger_pattern(user_id)
        if rx is None:       # nothing forgotten any more (every entity was explicitly re-taught): there is nothing left to clear
            await memory_forgotten.clear_pending(user_id, labels)
            return CascadeResult()
        res = CascadeResult()

        async def mutes() -> int:
            import restraint

            return await restraint.erase_matching(user_id, lambda topic_key: bool(rx.search(topic_key)), strict=True)

        run = set(labels)
        if "people" in run:
            run.update(("edges", "calendar_attendees"))             # edges depends on people: never trust the marker set to carry both (an older build wrote one)
        await _clear(user_id, rx, mutes, res, db=db, only=frozenset(run), recover_ids=True)
        failed = set(res.failed)
        db_failed = bool(failed.intersection(DB_LABELS))
        done = []
        for label in labels:
            if "os_shadow" in failed:
                break                       # the shadow step runs first and stops the pass: no other step was attempted, so none is done
            if label == "database":
                ok = not db_failed
            elif label in DB_STEPS:
                ok = label not in failed and "database" not in failed
            else:
                ok = label not in failed
            if ok:
                done.append(label)
        if done:
            await memory_forgotten.clear_pending(user_id, done)
        if failed:
            await _mark_pending(user_id, sorted(failed))
        logger.info("FORGET_CASCADE_RETRY user=%s pending=%s cleared=%s still_pending=%s rows=%d", user_id, ",".join(labels),
                    ",".join(done), ",".join(sorted(failed)), res.summary_cleared + res.people)
        return res
    except Exception as exc:  # noqa: BLE001 - a retry pass never breaks the pass that called it
        logger.error("FORGET_CASCADE_RETRY failed user=%s (%s)", user_id, type(exc).__name__)
        return None


# ── a forget with no name: a turn, a topic, a row ────────────────────────────────────────────────────────────────────────────────────

class WordsPattern:
    """``.search(text)`` for the by-pattern erasers above, built from forgotten WORDS instead of a name: true for a derived line
    that restates them - one of the forgotten texts sits inside it (or it inside one), or at least two of its content words and
    ``SHARE`` of them are a forgotten text's (stemmed: ``exact_words.content_tokens``), or ``also`` says so (a topic forget's own
    "holds the whole topic" rule). A looser paraphrase is not matched."""

    SHARE = 0.6

    def __init__(self, texts, also=None) -> None:
        from exact_words import content_tokens

        self._tokens, self._also = content_tokens, also
        self._flat = [f for f in dict.fromkeys(" ".join(str(t or "").lower().split()) for t in texts) if len(f.split()) >= 2]
        self._words = [frozenset(content_tokens(f)) for f in self._flat]

    def search(self, text: Any) -> bool:
        flat = " ".join(str(text or "").lower().split())
        if not flat:
            return False
        if self._also is not None and self._also(str(text)):
            return True
        if any(f in flat or (len(flat.split()) >= 2 and flat in f) for f in self._flat):
            return True
        mine = frozenset(self._tokens(flat))
        return any(len(mine & w) >= 2 and len(mine & w) >= self.SHARE * len(mine) for w in self._words)


async def _with_db(db, fn):
    if db is not None:
        return await fn(db)
    from db_pool import get_db_ctx  # type: ignore[import]
    async with get_db_ctx() as conn:
        return await fn(conn)


#: (user_id, the ``derived_<step>`` markers THIS forget set in ``owe_derived``) for the running task, until ``forget_derived`` settles
#: them. Per task (a contextvar): a concurrent forget in another request never clears what this one owes.
_OWED: "contextvars.ContextVar[Optional[tuple[str, frozenset]]]" = contextvars.ContextVar("forget_derived_owed", default=None)
_DB_SUBSTEPS = frozenset(("open_loops", "proactive_candidates"))


def _derived_still_pending(step: str, failed: set) -> bool:
    """True when the derived ``step`` was NOT cleared by a pass that failed ``failed``: its own label failed, or (``database`` is
    the connection AND both of its substeps) any of the three did."""
    if step in failed:
        return True
    if step == "database":
        return bool(failed & _DB_SUBSTEPS)
    return step in _DB_SUBSTEPS and "database" in failed


async def owe_derived(user_id: str, *, join: bool = False) -> None:
    """A nameless forget is about to remove its first SOURCE (a turn's words, a row): durably mark every derived store pending
    FIRST (``DERIVED_LABELS``: fixed words, never the texts), so a crash or an early return before ``forget_derived`` has cleared
    them leaves a marker ``retry_pending`` finishes - the sources that would identify the copies may be gone by then. Remembers
    (for this task) which markers it set; ``forget_derived`` clears exactly those once their stores are clear. A marker already
    pending (an earlier forget's) is never claimed, so this forget's success never clears another's obligation. ``join``: keep a
    hold this task already took for ``user_id`` (a row forget's shared erase step, inside a forget that owed before its reject).
    Never raises and never blocks the forget: with no ledger (unconfigured) there is nothing durable to write, exactly as before."""
    if not user_id:
        return
    held = _OWED.get()
    if join and held is not None and held[0] == user_id:
        return
    _OWED.set(None)
    try:
        import memory_forgotten

        if not memory_forgotten.configured():
            return
        already = set(await memory_forgotten.pending_labels(user_id, DERIVED_LABELS))
        new = frozenset(label for label in DERIVED_LABELS if label not in already)
        if new:
            await memory_forgotten.mark_pending(user_id, new)
        _OWED.set((user_id, new))
    except Exception as exc:  # noqa: BLE001 - nothing claimed: a marker that did land stays for the retry (the safe over-forget)
        logger.error("FORGET_DERIVED_OWED_NOT_RECORDED user=%s (%s)", user_id, type(exc).__name__)


async def drop_owed(user_id: str) -> None:
    """The forget stopped before it removed any source (its first reject was refused): what it owed is void. Never raises."""
    await _settle_owed(user_id, set())


async def _settle_owed(user_id: str, failed: set) -> None:
    """Clear the markers this task's ``owe_derived`` set whose stores are now clear; a step still failing keeps its marker."""
    held = _OWED.get()
    if held is None or held[0] != user_id:
        return
    _OWED.set(None)
    done = [label for label in held[1] if not _derived_still_pending(label[len(DERIVED_PREFIX):], failed)]
    if not done:
        return
    try:
        import memory_forgotten

        await memory_forgotten.clear_pending(user_id, done)
    except Exception as exc:  # noqa: BLE001 - the markers stay: the retry over-forgets (the safe side)
        logger.warning("FORGET_DERIVED_OWED_NOT_CLEARED user=%s (%s)", user_id, type(exc).__name__)


async def forget_derived(user_id: str, texts, *, db=None, night: bool = True, also=None) -> CascadeResult:
    """A forget with NO NAME ran - a TURN ("forget that"), a TOPIC, or a ROW ("forget it" after an explanation, the Memories
    page): clear what Zoe DERIVED from the forgotten ``texts`` (the member's words and the rows written from them). Such a forget
    writes no ledger entry, so no serve-time wall can withhold a derived copy; the copies themselves go:

      * the member's portrait, model card and now card are DELETED whole - they are rebuilt from what remains (absent, never stale);
      * open loops (resolved), proactive candidates and commitments that restate the words (``WordsPattern``) are removed;
      * ``night``: the night mind's observations of those words (``night_mind.erase_words``; a caller that erased them itself passes False).

    ``also(text) -> bool`` widens the match (a topic forget: any derived line that holds the whole topic).

    Never raises. A step that could not be cleared is in ``CascadeResult.failed`` and the caller must then NOT say "forgotten"; the
    member repeats the forget to finish it. A failed step also leaves a DURABLE marker (``DERIVED_PREFIX`` + its label, a fixed
    word: never the texts), so ``retry_pending`` finishes it on the next healthy pass even if the member never repeats it."""
    res = CascadeResult()
    texts = [t for t in dict.fromkeys(str(t or "").strip() for t in texts) if t]
    if not user_id or not (texts or also):
        await _settle_owed(user_id, set())          # nothing was derived from nothing: what this forget owed is paid
        return res
    await _derived_pass(user_id, WordsPattern(texts, also), res, db=db, night_texts=texts if night else ())
    try:    # the in-process correction memory of those words (never raises)
        import value_correction

        value_correction.forget_in_texts(user_id, texts)
        import correction_apply

        correction_apply.clear_pending(user_id)
    except Exception:  # noqa: BLE001
        pass
    if res.failed:
        logger.error("FORGET_DERIVED_INCOMPLETE user=%s steps=%s - the forget is not confirmed", user_id, ",".join(res.failed))
        await _mark_pending(user_id, [DERIVED_PREFIX + label for label in res.failed])
    await _settle_owed(user_id, set(res.failed))
    return res


class _Everything:
    """The derived retry's matcher: the forgotten words were never stored, so a pending derived step clears every line of that
    store for the member (the safe over-forget, as ``VALUE_REGISTRY_TOPIC``). Derived lines only: they are rebuilt from what remains."""

    @staticmethod
    def search(text: Any) -> bool:
        return bool(str(text or "").strip())


async def _derived_pass(user_id: str, rx, res: CascadeResult, *, db=None, night_texts=(), only: Optional[frozenset] = None,
                        night_all: bool = False) -> None:
    """The derived stores of a nameless forget (or just the labels in ``only``: the retry). ``night_all``: the retry, which has no
    words, drops the member's night-mind rows whole."""
    def want(label: str) -> bool:
        return only is None or label in only

    async def portrait(conn) -> int:
        await conn.execute("DELETE FROM user_portraits WHERE user_id = ?", (user_id,))
        await conn.commit()
        return 1

    async def card(conn) -> int:
        await conn.execute("DELETE FROM user_model_cards WHERE user_id = ?", (user_id,))
        await conn.commit()
        return 1

    async def now_card_() -> int:
        import now_card

        return await now_card.forget_user(user_id)

    async def commitments_() -> int:
        import commitments

        return await commitments.erase_entity(user_id, rx, strict=True)

    if want("portrait"):
        res.portrait = await _step("portrait", lambda: _with_db(db, portrait), res)
    if want("card"):
        res.card = await _step("card", lambda: _with_db(db, card), res)
    if want("now_card"):
        await _step("now_card", now_card_, res)
    db_only = frozenset(("open_loops", "proactive_candidates"))
    if only is not None and "database" not in only:
        db_only = db_only.intersection(only)
    if db_only:
        await _step("database", lambda: _with_db(db, lambda conn: _run(conn, user_id, rx, res, only=db_only)), res)
    if want("commitments"):
        await _step("commitments", commitments_, res)
    if want("night_mind") and (night_texts or night_all):
        async def night_() -> int:
            import night_mind

            if night_all:
                return await night_mind.delete_user(user_id)
            return await night_mind.erase_words(user_id, "", *night_texts)
        await _step("night_mind", night_, res)


async def _retry_derived(user_id: str, labels, db=None) -> None:
    """Finish the derived steps a nameless forget left pending (``forget_derived``): no words were kept, so each pending store is
    cleared for the member whole (``_Everything``). Clears the markers of the steps that succeeded; the others stay."""
    import memory_forgotten

    steps = frozenset(label[len(DERIVED_PREFIX):] for label in labels)
    res = CascadeResult()
    await _derived_pass(user_id, _Everything(), res, db=db, only=steps, night_all=True)
    failed = set(res.failed)
    # a substep's failure keeps the ``database`` marker too: the connection step "succeeding" says nothing about open loops
    done = [DERIVED_PREFIX + s for s in steps if not _derived_still_pending(s, failed)]
    if done:
        await memory_forgotten.clear_pending(user_id, done)
    logger.info("FORGET_DERIVED_RETRY user=%s pending=%s still_pending=%s", user_id, ",".join(sorted(steps)),
                ",".join(sorted(failed)))


async def _run(db, user_id: str, rx, res: CascadeResult, *, only: Optional[frozenset] = None,
               recover_ids: bool = False) -> None:
    """The database stores. ``only`` limits it to those step labels (the retry); ``recover_ids`` lets the edges step find the
    people a previous pass already soft-deleted (their ids were only in that pass memory)."""
    async def portrait() -> int:
        rows = await _rows(db, "SELECT portrait_text FROM user_portraits WHERE user_id = ?", (user_id,))
        if rows and _names(rx, rows[0][0]):
            await db.execute("DELETE FROM user_portraits WHERE user_id = ?", (user_id,))
            await db.commit()
            return 1
        return 0

    async def card() -> int:
        rows = await _rows(db, "SELECT card_text, card_json FROM user_model_cards WHERE user_id = ?", (user_id,))
        if rows and _names(rx, rows[0][0], rows[0][1]):
            await db.execute("DELETE FROM user_model_cards WHERE user_id = ?", (user_id,))
            await db.commit()
            return 1
        return 0

    async def loops() -> int:
        rows = await _rows(
            db, "SELECT id, loop_text, context, follow_up_hint FROM open_loops "
                "WHERE user_id = ? AND resolved IS NOT TRUE", (user_id,))
        n = 0
        for r in rows:
            if _names(rx, r[1], r[2], r[3]):
                await db.execute(
                    "UPDATE open_loops SET resolved = TRUE, resolved_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (r[0],))
                n += 1
        if n:
            await db.commit()
        return n

    async def candidates() -> int:
        rows = await _rows(db, "SELECT id, text, hint, cue_words FROM proactive_candidates WHERE user_id = ?",
                           (user_id,))
        n = 0
        for r in rows:
            if _names(rx, r[1], r[2], r[3]):
                await db.execute("DELETE FROM proactive_candidates WHERE id = ?", (r[0],))
                n += 1
        if n:
            await db.commit()
        return n

    async def people() -> int:
        rows = await _rows(
            db, "SELECT id, name FROM people WHERE user_id = ? AND (deleted = 0 OR deleted IS NULL)", (user_id,))
        now = _now_iso()
        ids = [str(r[0]) for r in rows if _names(rx, r[1])]
        for pid in ids:
            await db.execute("UPDATE people SET deleted = 1, updated_at = ? WHERE id = ? AND user_id = ?",
                             (now, pid, user_id))
        if ids:
            await db.commit()
            res.person_ids = ids
        return len(ids)

    async def edges() -> int:
        ids = list(res.person_ids)
        if not ids and recover_ids:
            ids = [str(r[0]) for r in await _rows(db, "SELECT id, name FROM people WHERE user_id = ? AND deleted = 1", (user_id,))
                   if _names(rx, r[1])]
        if not ids:
            return 0
        closed_at = _now_iso()
        n = 0
        for pid in ids:
            cur = await db.execute(
                "UPDATE person_relationships SET valid_to = ?, updated_at = ? "
                "WHERE user_id = ? AND valid_to IS NULL AND (person_a_id = ? OR person_b_id = ?)",
                (closed_at, closed_at, user_id, pid, pid))
            n += int(getattr(cur, "rowcount", 0) or 0)
        await db.commit()
        res.closed_at = closed_at
        return n

    async def contacts() -> int:
        # independent of the people step: it finds the person rows itself (live or already soft-deleted), so a people failure
        # never makes it "succeed" over nothing
        import contacts_store

        return await contacts_store.forget_entity(db, user_id, rx)

    async def voiceprints() -> int:
        import contacts_store

        return await contacts_store.forget_voiceprints(db, user_id, rx)

    async def attendees() -> int:
        ids = set(res.person_ids)
        if not ids and recover_ids:
            ids = {str(r[0]) for r in await _rows(db, "SELECT id, name FROM people WHERE user_id = ? AND deleted = 1", (user_id,))
                   if _names(rx, r[1])}
        now = _now_iso()
        n = 0
        for r in await _rows(db, "SELECT id, person_id, display_name, email FROM event_attendees WHERE user_id = ?", (user_id,)):
            if (r[1] is not None and str(r[1]) in ids) or attendee_forgotten(rx, {"display_name": r[2], "email": r[3]}):
                await db.execute(
                    "UPDATE event_attendees SET person_id = NULL, person_link_source = NULL, display_name = NULL, "
                    "email = NULL, updated_at = ? WHERE id = ? AND user_id = ?", (now, r[0], user_id))
                n += 1
        # the desktop calendar's legacy attendee list inside events.metadata (JSON text)
        for r in await _rows(db, "SELECT id, metadata FROM events WHERE user_id = ? AND metadata LIKE ?", (user_id, "%attendees%")):
            try:
                meta = json.loads(r[1]) if r[1] else None
            except (TypeError, ValueError):
                continue
            listed = meta.get("attendees") if isinstance(meta, dict) else None
            if not isinstance(listed, list):
                continue
            keep = [a for a in listed if not (isinstance(a, dict) and (
                (a.get("person_id") is not None and str(a.get("person_id")) in ids)
                or _names(rx, a.get("name"), a.get("display_name"), a.get("email"))))]
            if len(keep) != len(listed):
                meta["attendees"] = keep
                await db.execute("UPDATE events SET metadata = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                                 (json.dumps(meta), now, r[0], user_id))
                n += len(listed) - len(keep)
        if n:
            await db.commit()
        return n

    async def calendar_events() -> int:
        import calendar_forget

        # the member's own events naming the entity: the words are redacted in place, the appointment stays
        return await calendar_forget.redact_entity(db, user_id, rx)

    async def anticipation_offers() -> int:
        import anticipation

        return await anticipation.erase_entity(db, user_id, rx)

    async def value_registry() -> int:
        # the superseded-value registry (0080): entries whose subject is a person the name names, live or soft-deleted (by id: the
        # registry holds no name). Independent of the people step, like contacts.
        import memory_value_registry

        return await memory_value_registry.erase_entity(user_id, rx, db=db, person_ids=res.person_ids)

    def want(label: str) -> bool:
        return only is None or label in only

    if want("portrait"):
        res.portrait = await _step("portrait", portrait, res)
    if want("card"):
        res.card = await _step("card", card, res)
    if want("open_loops"):
        res.loops = await _step("open_loops", loops, res)
    if want("proactive_candidates"):
        res.candidates = await _step("proactive_candidates", candidates, res)
    if want("people"):
        res.people = await _step("people", people, res)
    if want("edges"):
        res.edges = await _step("edges", edges, res)
    if want("contacts"):
        res.contacts = await _step("contacts", contacts, res)
    if want("voiceprints"):
        res.voiceprints = await _step("voiceprints", voiceprints, res)
    if want("calendar_attendees"):
        res.attendees = await _step("calendar_attendees", attendees, res)
    if want("calendar_events"):
        res.events = await _step("calendar_events", calendar_events, res)
    if want("anticipation_offers"):
        res.offers = await _step("anticipation_offers", anticipation_offers, res)
    if want("value_registry"):
        await _step("value_registry", value_registry, res)
    if "people" in res.failed and "edges" not in res.failed:
        # edges closes the relationships of the people the people step resolved; with that step failed there were no ids, so edges
        # "succeeded" over nothing. It is pending together with its parent, or the contact's open edges would stay open for good.
        res.failed.append("edges")
    if "people" in res.failed and want("calendar_attendees") and "calendar_attendees" not in res.failed:
        # the attendee step unlinks the people ids the people step resolved: same dependency as edges
        res.failed.append("calendar_attendees")
    if res.person_ids and only is None:       # a retry never arms the contact undo
        _last_cascade[user_id] = (time.monotonic(), list(res.person_ids), res.closed_at)


def pending_undo(user_id: str) -> bool:
    rec = _last_cascade.get(user_id)
    return bool(rec and time.monotonic() - rec[0] <= UNDO_WINDOW_S)


async def restore_contacts(user_id: str, *, db=None) -> Optional[int]:
    """Put back the contacts (and their edges) the last forget cascade removed. The number of people restored,
    0 when there is nothing to undo (none, expired, or already restored), None when the database was
    unreachable (nothing changed, the record is kept so the person can try again)."""
    rec = _last_cascade.get(user_id)
    if not rec or time.monotonic() - rec[0] > UNDO_WINDOW_S:
        _last_cascade.pop(user_id, None)
        return 0
    _t, ids, closed_at = rec
    now = _now_iso()

    async def go(conn) -> int:
        n = 0
        for pid in ids:
            await conn.execute("UPDATE people SET deleted = 0, updated_at = ? WHERE id = ? AND user_id = ?",
                               (now, pid, user_id))
            n += 1
            if closed_at:
                try:
                    await conn.execute(
                        "UPDATE person_relationships SET valid_to = NULL, updated_at = ? "
                        "WHERE user_id = ? AND valid_to = ? AND (person_a_id = ? OR person_b_id = ?)",
                        (now, user_id, closed_at, pid, pid))
                except Exception as exc:  # noqa: BLE001 - the contact matters more than its edges
                    logger.warning("memory_forget_cascade: edge restore failed (%s)", type(exc).__name__)
        await conn.commit()
        return n

    try:
        if db is not None:
            restored = await go(db)
        else:
            from db_pool import get_db_ctx  # type: ignore[import]
            async with get_db_ctx() as conn:
                restored = await go(conn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_forget_cascade: restore failed (%s)", type(exc).__name__)
        return None
    _last_cascade.pop(user_id, None)
    return restored


def reset_state() -> None:
    _last_cascade.clear()
