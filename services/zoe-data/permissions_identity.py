"""One identity vocabulary for permission checks (permissions-as-settings P0).

Zoe has spelled "admin", "adult" and "child" eight different ways (``auth._ADMIN_ROLES``, ``memory_curation.ADMIN_ROLES``,
``comm_prefs.OWNER_ROLES``, ``dream_window.ADULT_ROLES``, ``mcp_server._ADMIN_ROLES``, inline ``role == "admin"``, the
``guest_policy`` matrix rows, ``manner_block``'s sets). This module is the ONE answer to "which template is this account on",
derived from today's facts exactly as ``os_shadow._roster_role`` derives the roster role, plus the one admin set.

It is consulted ONLY when ``identity`` is listed in ``ZOE_PERMISSIONS`` (``flag_registry``; read through ``typed_env.flag`` at
each decision point, BEFORE this module is imported). With the flag empty nothing imports it and every caller runs its old
literal - pinned by ``tests/test_permissions_flag_off.py``.

Pure: no I/O at import and none in the resolver functions. ``account_role`` is the one lookup, run only when called.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

#: the closed element list of ``ZOE_PERMISSIONS`` (the registry cannot carry ``allowed`` for a list flag; this is the list)
PERMISSION_ELEMENTS: tuple[str, ...] = (
    "identity", "compare",
    "home", "lists", "reminders", "calendar", "notes", "journal", "people", "alarms", "timers", "memory", "messages",
    "music", "lookups", "routines", "household",
)

#: every account-role spelling that means an administrator today, unified (register D17): ``auth`` (admin, family-admin),
#: ``dream_window`` (owner), zoe-auth's privileged set (super_admin), ``guest_policy``'s alias (administrator)
ADMIN_ACCOUNT_ROLES = frozenset({"admin", "family-admin", "super_admin", "owner", "administrator"})
#: account roles that mean a grown-up member (``manner_block.ADULT_ROLES``, the roster / household-authority ``adult``, plus
#: the admin set)
ADULT_ACCOUNT_ROLES = frozenset({"user", "member", "family_member", "housemate", "adult"}) | ADMIN_ACCOUNT_ROLES
#: account roles that mean a child (``manner_block.CHILD_ROLES``)
CHILD_ACCOUNT_ROLES = frozenset({"child", "kid", "minor", "teenager", "teen"})
#: ``member_modes.mode`` values that make a member a minor (``manner_block.MINOR_MODES``)
MINOR_MODES = frozenset({"kid"})
#: ids that are never a person (the household / guest sentinels; ``panel_principal``, ``household_authority``)
NOT_A_PERSON = frozenset({"", "guest", "voice-guest", "anonymous", "voice-daemon", "family-admin", "household"})

TEMPLATES = ("admin", "adult", "child", "visitor")
#: template -> the ``guest_policy`` capability-matrix row (spec 2.3: a child is a member, not a guest - D33)
_MATRIX_ROW = {"admin": "admin", "adult": "user", "child": "user", "visitor": "guest"}
STRENGTHS = ("none", "claimed", "pin", "voice", "session")


def _norm(role: Any) -> str:
    return role.strip().lower() if isinstance(role, str) else ""


def is_admin_account(role: Any) -> bool:
    """True only for one of the unified admin spellings; a non-string or blank role is never an admin (fail closed)."""
    return _norm(role) in ADMIN_ACCOUNT_ROLES


def template_of(role: Any, *, minor: bool = False, mode: str | None = None) -> str:
    """The template an account is on, from today's facts. A minor flag or minor mode wins over every role (as
    ``manner_block._account_is_adult`` checks it first); then the admin set; the adult roles; the child roles; anything else
    (guest, unknown, custom, blank) is a visitor."""
    r = _norm(role)
    if minor or _norm(mode) in MINOR_MODES:
        return "child"
    if r in ADMIN_ACCOUNT_ROLES:
        return "admin"
    if r in ADULT_ACCOUNT_ROLES:
        return "adult"
    if r in CHILD_ACCOUNT_ROLES:
        return "child"
    return "visitor"


def matrix_role(role: Any) -> str:
    """The ``guest_policy`` matrix row for an account role: admin -> ``admin``; adult and child -> ``user``; else ``guest``."""
    return _MATRIX_ROW[template_of(role)]


def is_grown_up(role: Any, *, minor: bool = False, mode: str | None = None) -> bool:
    """An adult or admin account that is not a minor (``manner_block.is_adult``'s role half)."""
    return template_of(role, minor=minor, mode=mode) in ("admin", "adult")


@dataclass(frozen=True)
class Who:
    person: str | None      # a person id, or None (nobody identified)
    strength: str           # one of STRENGTHS
    panel_room: str | None = None


def who(principal: Mapping[str, Any] | None, *, strength: str = "none", panel_room: str | None = None) -> Who:
    """The decision input for an already-resolved principal (``auth.get_current_user`` / ``resolve_acting_user``).

    P0 scope: it normalises, it does not resolve. A sentinel id or a guest role is nobody; nobody always has strength ``none``;
    an unknown strength reads as ``none``. Voice / PIN / session strength is supplied by the caller (wired in P2)."""
    p = principal or {}
    uid = str(p.get("user_id") or "").strip()
    if uid.lower() in NOT_A_PERSON or _norm(p.get("role")) == "guest":
        return Who(None, "none", panel_room)
    s = strength if strength in STRENGTHS else "none"
    return Who(uid if s != "none" else None, s, panel_room)


def claimed_role(account: str | None, *, minor: bool = False) -> str:
    """The role an internal-token caller (Telegram bridge) acts with (D34): the real account's template, capped below admin -
    a ``claimed`` identity is never an admin console. Child -> ``child``; a visitor account -> ``guest``; an adult or admin
    account, or no account row / a blank role (today's behaviour) -> ``user``."""
    if not account and not minor:
        return "user"
    t = template_of(account, minor=minor)
    return {"child": "child", "visitor": "guest"}.get(t, "user")


async def account_role(user_id: str, db=None) -> tuple[str | None, bool]:
    """``(auth_users.role or None, member is a minor)`` for one id. The only I/O here; raises on a failed lookup."""
    import persona_layer

    member = await persona_layer.load_member_mode(user_id, db=db)
    async with persona_layer._db(db) as conn:
        row = await (await conn.execute("SELECT role FROM auth_users WHERE user_id = ?", (user_id,))).fetchone()
    minor = bool(member.minor or member.mode in MINOR_MODES)
    return (str(row[0] or "") if row else None), minor
