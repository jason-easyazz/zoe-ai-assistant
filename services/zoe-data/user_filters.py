"""Who counts as a real user for the batch memory passes and proactive triggers.

Harnesses and probes have written synthetic ids (``test-sec-b-*``,
``test-route-probe``, ``demo-*``) to the live chat tables; 21 of the 25 ids the
dreaming pass walked on 2026-09-27 were synthetic. Stdlib-only so ``proactive/``
can import it without pulling ``memory_digest``.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable

# Sentinel owners that are never a person. The shared kiosk account ``guest`` and
# the voice daemon identities stand in for "nobody identified".
GUEST_USERS: tuple[str, ...] = ("guest", "anonymous", "voice-guest", "voice-daemon", "")

# Anchored on a separator so a real name that merely STARTS with these letters
# ("Christine", "Benchley", "Testa") cannot match: ``ci`` needs ``ci-``/``ci_``.
# Two families: the generic test/demo prefixes, and the ids our own load probes and harnesses
# mint under the ``zoe-`` prefix. Measured 2026-10-13: ``zoe-hammer-<epoch>`` and
# ``zoe-tok-<epoch>`` (July load/token probes) were walked as REAL users by the night
# passes beside ``skipped_synthetic=10``. ``zoe-`` alone can never be a prefix: the panel
# ids (``zoe-touch-pi``) and real accounts start with it, so each family is named.
SYNTHETIC_USER_RE = re.compile(
    r"^(?:(?:test|probe|demo|ci|e2e|bench)[-_]"
    r"|zoe[-_](?:hammer|tok)[-_]\d+$"
    r"|zoe-(?:mempalace-baseline|prompt-packet-measure)$)",
    re.IGNORECASE,
)


# A per-session / per-device guest principal (zoe-auth mints ``guest-<id>``): the namespace the intent, enrollment,
# provenance and guest-write guards already treat as unauthenticated.
GUEST_PREFIX = "guest-"


def is_unidentified(user_id: str | None) -> bool:
    """True when ``user_id`` names NOBODY - a guest sentinel or a ``guest-<id>`` principal (case and
    whitespace ignored).

    The durable-memory write gate: what an unrecognised voice or a guest session says is never
    filed as anyone's memory (identity comes from the account, never from the shared guest
    bucket). In-session context (the conversation history) is not durable memory."""
    uid = str(user_id or "").strip().lower()
    return uid in GUEST_USERS or uid.startswith(GUEST_PREFIX)


def synthetic_user_allowlist() -> frozenset[str]:
    """Ids that match the synthetic pattern but must still be processed.

    Read per call (cheap) so a flag flip needs no restart and tests can
    monkeypatch it. Comma-separated; blanks ignored. Default empty.
    """
    raw = os.environ.get("ZOE_SYNTHETIC_USER_ALLOWLIST", "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def is_synthetic_user(user_id: str | None) -> bool:
    """True when ``user_id`` is a sentinel or a test/demo/probe id.

    Guest sentinels are ALWAYS excluded: the allowlist only overrides the
    synthetic-name pattern (a lab opting a ``demo_*`` user back in), it can never
    turn the shared kiosk account into a person.
    """
    uid = (user_id or "").strip()
    if uid in GUEST_USERS:
        return True
    if not SYNTHETIC_USER_RE.match(uid):
        return False
    return uid not in synthetic_user_allowlist()


def drop_synthetic_users(
    user_ids: Iterable[str | None], *, pass_name: str, log: logging.Logger | None = None,
) -> list[str]:
    """Filter ``user_ids`` to real users and log ONE line with the skipped count.

    Order is preserved and duplicates are kept as given (callers already
    de-duplicate in SQL). The log line carries counts only — never ids.
    """
    kept: list[str] = []
    skipped = 0
    for uid in user_ids:
        if is_synthetic_user(uid):
            skipped += 1
        else:
            kept.append(uid)  # type: ignore[arg-type]
    (log or logging.getLogger(__name__)).info(
        "%s: users kept=%d skipped_synthetic=%d", pass_name, len(kept), skipped
    )
    return kept


def is_real_member_row(user_id: str | None, role: str | None = None, *, keep_guests: bool = False) -> bool:
    """True when a ``users`` row (``user_id`` and, when the reader has it, ``role``) is a real household member to SHOW, OFFER or
    HAND to anything: not an unidentified principal (:func:`is_unidentified`), not a synthetic / test id (:func:`is_synthetic_user`,
    which honours ``ZOE_SYNTHETIC_USER_ALLOWLIST``), and not a ``guest`` role. The ONE rule every bulk reader of ``users`` applies
    after its fetch (``real_member_rows``); a reader keyed to one id (the asker's own row) does not need it.

    ``keep_guests``: a reader that has always included guest rows (a name-collision check, a list of known ids) keeps them and
    drops only synthetic ids - the guest sentinels and ``guest-<id>`` principals are not test data."""
    uid = (user_id or "").strip()
    if keep_guests:
        return not (is_synthetic_user(uid) and uid not in GUEST_USERS)
    if is_unidentified(uid) or is_synthetic_user(uid):
        return False
    return str(role or "").strip().lower() != "guest"


def real_member_rows(rows: Iterable, *, id_of=lambda r: r[0], role_of=None, keep_guests: bool = False) -> list:
    """``rows`` (as fetched, order kept) whose id / role pass :func:`is_real_member_row`. ``id_of`` / ``role_of`` read a row;
    without ``role_of`` the role is not judged (the reader selected none)."""
    return [r for r in rows if is_real_member_row(id_of(r), role_of(r) if role_of else None, keep_guests=keep_guests)]


# The ONLY ids an internal (non-admin) caller may hard-forget through
# ``POST /api/memories/users/{id}/forget-synthetic``: the exact shapes the
# harnesses MINT — ``demo``/``test``, a family tag, then a lowercase hex nonce
# (``scripts/perf/samantha_bar.py`` mints ``demo_bar_<8 hex>``,
# ``scripts/maintenance/chroma_migrate_rehearsal.py`` ``demo_b08_<8 hex>``).
# NEVER a bare prefix: Zoe Auth derives account ids from usernames, so a real
# account can be ``demo_user`` or ``test-jason``. Deliberately NARROWER than
# SYNTHETIC_USER_RE (case-sensitive; no ``probe``/``ci``/``e2e``/``bench``).
# The route ALSO refuses any id that is a registered account. Pinned by
# tests/test_memory_forget_synthetic.py.
FORGET_SYNTHETIC_RE = re.compile(r"^(demo|test)_[a-z0-9]{1,16}_[0-9a-f]{6,32}$")


def synthetic_forget_refusal(user_id: str | None) -> str | None:
    """Why ``user_id`` may NOT be hard-forgotten by an internal caller, or None.

    Refuses guest sentinels, anything not harness-shaped (``FORGET_SYNTHETIC_RE``:
    ``demo_<tag>_<hex>`` / ``test_<tag>_<hex>``), ids with
    surrounding whitespace, and ids the operator re-admitted through
    ``ZOE_SYNTHETIC_USER_ALLOWLIST`` — an allowlisted id is treated as a real
    user, so only an admin can erase it.
    """
    uid = user_id or ""
    if uid.strip() in GUEST_USERS:
        return "guest sentinel ids are never erasable"
    if uid != uid.strip():
        return "id has surrounding whitespace"
    if not FORGET_SYNTHETIC_RE.match(uid):
        return ("not a harness-minted synthetic id (demo_<tag>_<hex> / test_<tag>_<hex>) — "
                "real users need the admin forget")
    if not is_synthetic_user(uid):
        return "id is allowlisted (ZOE_SYNTHETIC_USER_ALLOWLIST) and treated as a real user"
    return None


def is_harness_user(user_id: str | None) -> bool:
    """True for an id a test harness minted: exactly the ids ``forget-synthetic`` may erase (shape, not allowlisted)."""
    return synthetic_forget_refusal(user_id) is None


def message_owner_expr() -> str:
    """SQL expression for the owner of a ``chat_messages cm JOIN chat_sessions cs`` row: the SERVER-recorded owner.

    The owner is the conversation's owner (``chat_sessions.user_id``, written by the server from the authenticated caller);
    a conversation of a caller without an account (a guest sentinel or a ``guest-<id>`` principal, :func:`is_unidentified`)
    resolves to NULL, so no memory pass, context reader or recipient list takes it. A per-turn ``metadata.user_id`` is
    never trusted here: a client can write one into a row it saves.
    """
    guests = ", ".join("'" + user.replace("'", "''") + "'" for user in GUEST_USERS)
    owner = "LOWER(TRIM(COALESCE(cs.user_id, '')))"
    return (
        "CASE "
        f"WHEN {owner} NOT IN ({guests}) AND {owner} NOT LIKE '{GUEST_PREFIX}%' "
        "THEN cs.user_id "
        "ELSE NULL END"
    )


def _per_turn_owner_expr() -> str:
    """The pre-2026-12-22 per-turn rule (a row's own ``metadata.user_id`` first, the session owner as fallback; guest sentinels
    NULL). PRIVATE: no reader may attribute a row by it; it exists only so a forget never reaches less than it used to
    (:func:`message_forget_match_sql`)."""
    guests = ", ".join("'" + user.replace("'", "''") + "'" for user in GUEST_USERS)
    # chat_messages.metadata is TEXT and legacy rows may contain non-JSON.
    # Extract the simple {"user_id": "..."} field without a jsonb cast so one
    # malformed row cannot fail discovery for every user.
    metadata_user = (
        "CASE WHEN cm.metadata ~ '^\\s*\\{' "
        "THEN substring(cm.metadata from '\"user_id\"\\s*:\\s*\"([^\"]+)\"') "
        "ELSE NULL END"
    )
    return (
        "CASE "
        f"WHEN COALESCE({metadata_user}, '') NOT IN ({guests}) "
        f"THEN {metadata_user} "
        f"WHEN COALESCE(cs.user_id, '') NOT IN ({guests}) "
        "THEN cs.user_id "
        "ELSE NULL END"
    )


def message_forget_match_sql() -> str:
    """WHERE predicate for the rows a member's FORGET / erase reaches, with TWO placeholders (both the member's id).

    Built FROM :func:`message_owner_expr`, so a forget reaches every row any reader attributes to the member (the rule: nothing a
    reader serves as theirs survives their forget), plus every row the per-turn rule gave them before (a forget never reaches
    less than it used to). Readers stay on :func:`message_owner_expr` alone. Postgres (the per-turn part uses its regexes)."""
    return f"(({message_owner_expr()}) = ? OR ({_per_turn_owner_expr()}) = ?)"
