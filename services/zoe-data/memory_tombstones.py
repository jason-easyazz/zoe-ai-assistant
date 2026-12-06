"""Forget tombstones — a forget blocks in-flight/late memory writes for that name.

Memory extraction runs seconds behind the conversation (turn digest, person
extractor, LLM passes are all fire-and-forget), so a fact mentioned just before
"forget everything about X" can finish saving just AFTER the forget archived
everything — one straggler row resurrects the forgotten person (seen live
2026-07-13 during the F14 verification; pinned in docs/IDEAS.md).

``memory_forget_entity`` writes a short-lived per-user tombstone for the name;
``MemoryService.ingest`` — the single durable-write chokepoint every extractor
lane funnels through — drops name-anchored candidates while the tombstone is
live. An EXPLICIT re-teach ("remember that Delia …") clears the tombstone: the
user changing their mind beats the guard.

This is the FAST path only. The durable half is ``memory_forgotten`` (a hashed Postgres
ledger that the nightly digest and every other writer also honour: the tombstone's 300 s
expiry used to let the digest re-mine the forgotten turns the next night).

In-process on purpose (not a DB table): zoe-data is a single uvicorn process
and every extractor pass runs inside it, so the in-flight writes a tombstone
must block die with the process on restart — nothing can straggle across a
restart, and cross-process visibility buys nothing. TTL keeps the map bounded.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

logger = logging.getLogger(__name__)

# How long a forget shadows late writers. Extractor passes complete within
# seconds; minutes of margin covers a congested Gemma digest without turning
# the tombstone into a long-lived "never mention X" rule.
DEFAULT_TTL_S = 300.0

# Ingest sources that are an EXPLICIT user teach (the user dictating a fact
# right now) — these bypass the tombstone drop so a post-forget re-teach can
# store, and the teach handler then clears the tombstone AFTER the store
# succeeds. Async/mined lanes (turn_digest, chat_regex, voice_regex,
# conversation, idle_consolidation, …) are never listed here.
#
# ``brain_tool`` is NOT listed (P2.2): it is the 4B brain's own paraphrase, and an
# exemption let a model's retelling resurrect a forgotten name. When the person
# really is dictating through the brain, ``intent_router`` labels the write
# ``origin="explicit_teach"`` (their own "remember ..." turn supports the fact) and
# ``MemoryService.ingest`` exempts it on that origin, not on the source.
EXPLICIT_TEACH_SOURCES = frozenset({"voice_fact", "review_ui"})

# {user_id: {name_norm: expires_at_monotonic}}
_tombstones: dict[str, dict[str, float]] = {}


def _norm(name: str) -> str:
    return " ".join(str(name or "").split()).lower()


def _purge(user_id: str) -> dict[str, float]:
    now = time.monotonic()
    names = _tombstones.get(user_id)
    if not names:
        return {}
    live = {n: exp for n, exp in names.items() if exp > now}
    if live:
        _tombstones[user_id] = live
    else:
        _tombstones.pop(user_id, None)
    return live


def add(user_id: str, name: str, ttl_s: float = DEFAULT_TTL_S) -> None:
    """Shadow ``name`` for ``user_id``: name-anchored ingests drop until expiry."""
    name_norm = _norm(name)
    if not user_id or not name_norm:
        return
    _purge(user_id)
    _tombstones.setdefault(user_id, {})[name_norm] = time.monotonic() + ttl_s
    logger.info(
        "memory_tombstones: shadowing a forgotten entity for user=%s (ttl=%.0fs)",
        user_id, ttl_s,
    )


def matching_tombstone(user_id: str, text: str) -> Optional[str]:
    """The live tombstoned name that ``text`` mentions (whole word/phrase,
    case-insensitive), or None. Same anchoring rule as the forget sweep itself."""
    if not user_id or not text:
        return None
    for name_norm in _purge(user_id):
        if re.search(r"\b" + re.escape(name_norm) + r"\b", text, re.IGNORECASE):
            return name_norm
    return None


# An explicit fact-teach: opener + optional "that" + a clause that starts with
# the fact's subject ("Delia is …", "my friend Delia …", "Delia's birthday …").
# Reminder/task/plan phrasings are excluded by the lookahead: "… to invite",
# "… about Delia", "… we need to …", "remind me …" are tasks, not teaches, and
# must never clear a forget shadow. ONE definition, shared by the chat and
# voice extraction hooks — extend here, not in the lanes.
_TEACH_OPENER_RE = re.compile(
    r"^(?:please\s+)?(?:remember|note|don'?t\s+forget|keep\s+in\s+mind)\s+"
    r"(?:that\s+)?(?!(?:to|about|we|us|me|you|i|it|this)\b)(?P<clause>\S.*)$",
    re.IGNORECASE,
)
# The clause must actually ASSERT something: within its first few tokens there
# must be a VERB-SHAPED word (an irregular fact verb, or a lowercase token with
# a verbal suffix — goes/owns/moved/adores/likes/…) that is NOT part of a
# to-infinitive ("to call"). Structural, not an allowlist: a verb allowlist
# under-matched real teaches ("goes by Dee", "owns a red car") and a pure
# opener blocklist over-matched reminders ("remember tomorrow to call Delia")
# — both were Greptile P1s.
_IRREGULAR_VERBS = frozenset({
    "is", "are", "was", "were", "has", "had", "have", "can", "cannot",
    "won't", "will", "born", "went", "left", "kept", "means", "met",
    "isn't", "aren't", "wasn't", "doesn't", "don't", "can't",
})
# A to-infinitive/task tail right after the opener is a reminder, never a teach.
_TASK_TAIL_RE = re.compile(r"^\S+\s+to\s+\w+", re.IGNORECASE)


def _has_assertion(clause: str) -> bool:
    tokens = [t.strip(".,!?:;\"'’") .lower() for t in clause.split()]
    for i, tok in enumerate(tokens[:7]):
        if i == 0:
            continue  # the subject itself is never the verb
        if tokens[i - 1] == "to":
            continue  # to-infinitive = task, not assertion
        if tok in _IRREGULAR_VERBS:
            return True
        if len(tok) > 3 and tok.isalpha() and tok.endswith(("ed",)):
            return True
        if len(tok) > 3 and tok.isalpha() and tok.endswith("s") and not tok.endswith("ss"):
            return True
    return False


def is_explicit_teach(text: str) -> bool:
    """Does ``text`` read as the user dictating a fact (vs a reminder/task)?
    ONE definition shared by the chat and voice hooks — extend here."""
    m = _TEACH_OPENER_RE.match((text or "").strip())
    if not m:
        return False
    clause = m.group("clause")
    if _TASK_TAIL_RE.match(clause):
        return False
    return _has_assertion(clause)


def clear_matching(user_id: str, text: str) -> int:
    """Drop every tombstone whose name appears in ``text`` — called by EXPLICIT
    teach paths so 'forget Delia' → 'remember that Delia …' works immediately.
    Returns the number cleared."""
    if not user_id or not text:
        return 0
    live = _purge(user_id)
    cleared = 0
    for name_norm in list(live):
        if re.search(r"\b" + re.escape(name_norm) + r"\b", text, re.IGNORECASE):
            del live[name_norm]
            cleared += 1
    if cleared:
        if live:
            _tombstones[user_id] = live
        else:
            _tombstones.pop(user_id, None)
        logger.info(
            "memory_tombstones: cleared %d tombstone(s) for user=%s (explicit re-teach)",
            cleared, user_id,
        )
    _shield_reteach(user_id, text)
    return cleared


def clear_all(user_id: Optional[str] = None) -> None:
    """Test/maintenance helper."""
    if user_id is None:
        _tombstones.clear()
        _shields.clear()
    else:
        _tombstones.pop(user_id, None)
        _shields.pop(user_id, None)


# ── the RECALL shield: what a forget that did not finish keeps out of the member's recall ─────────────────────────────────────
# The tombstone above blocks late WRITES. A topic forget that could not finish (the Zoe OS shadow did not confirm, the store did not
# answer, a row would not archive, a read-back still found a row) told the member "I won't bring it up meanwhile", and the very next
# turn's recall served it (2026-12-06 live test). The shield is what makes that sentence true: ``MemoryService``'s recall reads (the
# ranked prompt read, the recency read, the durable hop, the semantic search) skip a shielded row for THAT member until the forget
# completes (``unshield``) or the shield expires. Two kinds of entry:
#   * a FORGET entry: the row ids the forget found AND its topic word groups (a row it never found - the store was down - is still
#     withheld while its text holds the topic). Cleared when the forget completes; an explicit re-teach drops the words part only.
#   * a HELD entry: a family-visible row ANOTHER member shared, which this member's forget may not erase: withheld from this member.
# In-process, like the tombstone (a restart drops it): the durable halves are the forget's own parked plan (os_shadow pending-erases,
# replayed) and the retry marker. Ids and word stems only, never a row's text.
SHIELD_TTL_S = 24 * 3600.0
_MAX_SHIELDS = 32
#: {user_id: [{"ids": frozenset, "groups": [[frozenset, ...], ...], "until": monotonic, "held": bool}]}
_shields: dict[str, list] = {}


def _shields_live(user_id: str) -> list:
    now = time.monotonic()
    live = [e for e in _shields.get(user_id) or () if e["until"] > now and (e["ids"] or e["groups"])]
    if live:
        _shields[user_id] = live[-_MAX_SHIELDS:]
    else:
        _shields.pop(user_id, None)
    return live


def shield(user_id: str, *, ids=(), groups=(), held: bool = False, ttl_s: float = SHIELD_TTL_S) -> None:
    """Withhold, from ``user_id``'s recall, the rows ``ids`` and every row whose text holds one of ``groups`` (each a topic as
    ``forget_topic.topic_groups`` builds it). Never raises."""
    try:
        ids = frozenset(str(i) for i in ids or () if i)
        groups = [list(g) for g in groups or () if g]
        if not user_id or not (ids or groups):
            return
        _shields_live(user_id)
        _shields.setdefault(user_id, []).append({"ids": ids, "groups": groups, "until": time.monotonic() + ttl_s, "held": held})
        logger.info("memory_tombstones: RECALL_SHIELD user=%s ids=%d topics=%d held=%d", user_id, len(ids), len(groups), int(held))
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_tombstones: RECALL_SHIELD not set (%s)", type(exc).__name__)


def unshield(user_id: str, groups=()) -> None:
    """The forget of these topic ``groups`` completed: its FORGET entries go (a HELD entry stays). Never raises."""
    try:
        want = [list(g) for g in groups or () if g]
        live = _shields_live(user_id)
        keep = [e for e in live if e["held"] or not any(g in e["groups"] for g in want)]
        if len(keep) != len(live):
            if keep:
                _shields[user_id] = keep
            else:
                _shields.pop(user_id, None)
    except Exception:  # noqa: BLE001
        pass


def unshield_rows(user_id: str, ids) -> None:
    """The shadow's replay ERASED ``ids`` (``turn_forget.finish_parked``): a FORGET entry whose rows are all among them lifts (its topic
    words with it - the forget it stood for is complete). A HELD entry, or one with a row not erased yet, stays. Never raises."""
    try:
        gone = {str(i) for i in ids or ()}
        live = _shields_live(user_id)
        keep = [e for e in live if e["held"] or not e["ids"] or not e["ids"] <= gone]
        if len(keep) != len(live):
            if keep:
                _shields[user_id] = keep
            else:
                _shields.pop(user_id, None)
    except Exception:  # noqa: BLE001
        pass


def recall_hidden(user_id: str, row_id: str, text: str) -> bool:
    """Must this row stay out of ``user_id``'s recall? Never raises: a shield that cannot be checked hides the row (fail closed)."""
    if not user_id or not _shields.get(user_id):
        return False
    try:
        live = _shields_live(user_id)
        if not live:
            return False
        rid = str(row_id or "")
        if any(rid in e["ids"] for e in live):
            return True
        import forget_topic

        return any(forget_topic.row_matches(g, text or "") for e in live for g in e["groups"])
    except Exception:  # noqa: BLE001
        return True


def _shield_reteach(user_id: str, text: str) -> None:
    """An explicit re-teach of a shielded topic: the new row must be recallable, so the topic WORDS part of a matching entry goes;
    its ids (the old rows the unfinished forget still has to erase) stay withheld."""
    try:
        live = _shields_live(user_id)
        if not live:
            return
        import forget_topic

        for e in live:
            if any(forget_topic.row_matches(g, text) for g in e["groups"]):
                e["groups"] = []
        _shields_live(user_id)
    except Exception:  # noqa: BLE001
        pass
