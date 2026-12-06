"""Permissions P0 with ``identity`` listed in ``ZOE_PERMISSIONS``: one vocabulary, the child-as-guest fix (D33), the admin-name
misses (D17, D35, D36) and the internal-token caller's real account (D34). Invented ids only.

The flag-off half (every site equals ``main`` bar one flag read, the resolver never imported) is
``test_permissions_flag_off.py``."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import auth
import comm_prefs
import dream_window
import guest_policy
import manner_block
import memory_curation
import permissions_identity as pi
from routers import panel_auth, portrait

pytestmark = pytest.mark.ci_safe

ADMIN_SPELLINGS = ("admin", "family-admin", "super_admin", "owner")
NEWLY_ADMIN = ("super_admin", "owner")  # missed by auth / memory_curation / comm_prefs / panel_auth / portrait today


@pytest.fixture
def identity_on(monkeypatch):
    monkeypatch.setenv("ZOE_PERMISSIONS", "identity")


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.delenv("ZOE_PERMISSIONS", raising=False)


# -- the vocabulary (register 7.1 -> spec 2.3) -----------------------------------------------------

VOCABULARY = {
    # zoe-auth auth_users.role
    "admin": "admin", "user": "adult", "family_member": "adult", "child": "child", "guest": "visitor", "custom": "visitor",
    "super_admin": "admin",
    # zoe-data users mirror / guest_policy aliases
    "member": "adult", "family-admin": "admin", "administrator": "admin",
    # manner_block CHILD_ROLES / ADULT_ROLES
    "kid": "child", "minor": "child", "teenager": "child", "teen": "child", "housemate": "adult",
    # household_authority ROLES / os_shadow ROSTER_ROLES
    "owner": "admin", "adult": "adult", "unrecognised_voice": "visitor",
    # list_sharing / service identities / blanks
    "kiosk": "visitor", "agent": "visitor", "": "visitor", None: "visitor", 7: "visitor",
}


@pytest.mark.parametrize("role,template", list(VOCABULARY.items()))
def test_every_vocabulary_maps_to_one_template(role, template):
    assert pi.template_of(role) == template


def test_case_and_space_do_not_matter():
    assert pi.template_of(" Super_Admin ") == "admin" and pi.template_of("CHILD") == "child"


@pytest.mark.parametrize("role", ["admin", "super_admin", "user", "housemate", "custom", None])
def test_a_minor_is_a_child_whatever_the_role(role):
    assert pi.template_of(role, minor=True) == "child"
    assert pi.template_of(role, mode="kid") == "child"


@pytest.mark.parametrize("role,row", [("admin", "admin"), ("super_admin", "admin"), ("family_member", "user"),
                                      ("child", "user"), ("kid", "user"), ("guest", "guest"), ("custom", "guest"), (None, "guest")])
def test_matrix_row_per_template(role, row):
    assert pi.matrix_role(role) == row


def test_the_unified_sets_cover_every_old_set():
    """Drift pin: no old spelling is lost (each old set is a subset of the one vocabulary)."""
    assert auth._ADMIN_ROLES <= pi.ADMIN_ACCOUNT_ROLES
    assert memory_curation.ADMIN_ROLES <= pi.ADMIN_ACCOUNT_ROLES
    assert comm_prefs.OWNER_ROLES <= pi.ADMIN_ACCOUNT_ROLES
    assert panel_auth._REFUSED_TOKEN_ROLES <= pi.ADMIN_ACCOUNT_ROLES
    assert set(dream_window.ADULT_ROLES) <= pi.ADMIN_ACCOUNT_ROLES
    assert {k for k, v in guest_policy._ROLE_ALIAS.items() if v == "admin"} <= pi.ADMIN_ACCOUNT_ROLES
    assert manner_block.ADULT_ROLES <= pi.ADULT_ACCOUNT_ROLES
    assert manner_block.CHILD_ROLES == pi.CHILD_ACCOUNT_ROLES
    assert manner_block.MINOR_MODES == pi.MINOR_MODES
    assert not (pi.ADULT_ACCOUNT_ROLES & pi.CHILD_ACCOUNT_ROLES)


def test_the_flag_is_a_registered_list_defaulting_to_empty():
    import flag_registry

    s = flag_registry.spec("ZOE_PERMISSIONS")
    assert s.type == "list" and tuple(s.default) == ()
    assert len(set(pi.PERMISSION_ELEMENTS)) == 17 and "identity" in pi.PERMISSION_ELEMENTS
    assert len(pi.PERMISSION_ELEMENTS) == 17


def test_the_flag_reads_its_elements(monkeypatch):
    import typed_env

    monkeypatch.delenv("ZOE_PERMISSIONS", raising=False)
    assert typed_env.flag("ZOE_PERMISSIONS") == ()
    monkeypatch.setenv("ZOE_PERMISSIONS", "compare, identity")
    assert typed_env.flag("ZOE_PERMISSIONS") == ("compare", "identity")


def test_who_never_makes_a_person_of_a_sentinel():
    for uid in ("guest", "voice-guest", "anonymous", "voice-daemon", "family-admin", "household", ""):
        assert pi.who({"user_id": uid, "role": "admin"}, strength="session").person is None
    assert pi.who({"user_id": "member-a", "role": "guest"}, strength="session") == pi.Who(None, "none")
    assert pi.who({"user_id": "member-a", "role": "user"}, strength="voice") == pi.Who("member-a", "voice")
    assert pi.who({"user_id": "member-a", "role": "user"}, strength="bogus") == pi.Who(None, "none")
    assert pi.who(None).person is None


# -- D33: a signed-in child is a member, not a guest -----------------------------------------------

class _NoRowDB:
    async def execute(self, *_a, **_k):
        return self

    async def fetchone(self):
        return None


@pytest.mark.parametrize("role", ["child", "kid", "family_member", "housemate"])
def test_identity_on_a_child_account_gets_the_member_matrix(identity_on, role):
    got = asyncio.run(guest_policy.get_matrix_for_role(_NoRowDB(), role))
    assert got == guest_policy.default_capability_matrix()["user"]
    assert guest_policy.role_from_user({"user_id": "kid-b", "role": role}) == "user"


def test_flag_off_the_child_is_still_folded_into_guest(flag_off):
    """Documents the D33 fault P0 fixes only under the flag."""
    got = asyncio.run(guest_policy.get_matrix_for_role(_NoRowDB(), "child"))
    assert got == guest_policy.default_capability_matrix()["guest"]


def test_identity_on_guests_stay_guests(identity_on):
    assert guest_policy.role_from_user({"user_id": "guest", "role": "guest"}) == "guest"
    assert guest_policy.role_from_user(None) == "guest"
    assert guest_policy._canonical_role("custom") == "guest"


# -- D17 / D35 / D36: every admin spelling passes every admin check --------------------------------

@pytest.mark.parametrize("role", ADMIN_SPELLINGS)
def test_identity_on_every_admin_spelling_passes_every_admin_check(identity_on, role):
    import mcp_server

    user = {"user_id": "member-a", "role": role}
    assert auth.is_admin_role(role)
    assert asyncio.run(auth.require_admin(user)) is user
    assert auth.admin_role_or(role, ("admin",))
    assert dream_window.may_change(role)
    assert comm_prefs.defaults_for_role(role) is not None
    portrait._require_self_or_admin(user, "member-b")  # no raise
    assert panel_auth.is_refused_token_role(role)
    assert mcp_server._is_admin_actor({"role": role})
    assert role in memory_curation._admin_roles()


@pytest.mark.parametrize("role", NEWLY_ADMIN)
def test_flag_off_the_old_misses_are_still_there(flag_off, role):
    assert not auth.is_admin_role(role)
    with pytest.raises(HTTPException):
        asyncio.run(auth.require_admin({"user_id": "member-a", "role": role}))
    assert not dream_window.may_change("family-admin")  # D35 today


@pytest.mark.parametrize("role", ["user", "child", "guest", "custom", "", None, 3])
def test_identity_on_a_non_admin_fails_every_admin_check(identity_on, role):
    user = {"user_id": "member-a", "role": role}
    assert not auth.is_admin_role(role)
    with pytest.raises(HTTPException):
        asyncio.run(auth.require_admin(user))
    assert not auth.admin_role_or(role, ("admin",))
    assert not dream_window.may_change(role)
    assert comm_prefs.defaults_for_role(role) is None
    with pytest.raises(HTTPException):
        portrait._require_self_or_admin(user, "member-b")
    assert not panel_auth.is_refused_token_role(role)


def test_identity_on_dream_window_voice_still_needs_verification(identity_on):
    assert not dream_window.may_change("family-admin", via_voice=True, voice_verified=False)
    assert dream_window.may_change("family-admin", via_voice=True, voice_verified=True)


class _RoleDB:
    """member_modes: no row; auth_users: the given role."""

    def __init__(self, role):
        self.role, self._sql = role, ""

    async def execute(self, sql, *_a):
        self._sql = sql
        return self

    async def fetchone(self):
        return (self.role,) if "auth_users" in self._sql else None


@pytest.mark.parametrize("role,on,off", [("super_admin", True, False), ("owner", True, False), ("adult", True, False),
                                         ("user", True, True), ("child", False, False), ("custom", False, False)])
def test_manner_block_adult_reads_the_resolver_only_under_the_flag(monkeypatch, role, on, off):
    monkeypatch.setenv("ZOE_PERMISSIONS", "identity")
    assert asyncio.run(manner_block._account_is_adult("member-a", db=_RoleDB(role))) is on
    monkeypatch.delenv("ZOE_PERMISSIONS")
    assert asyncio.run(manner_block._account_is_adult("member-a", db=_RoleDB(role))) is off


# -- D34: the internal-token caller acts as the real account ---------------------------------------

def _token_request(uid="kid-b"):
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "client": ("127.0.0.1", 1),
                    "headers": [(b"x-zoe-user-id", uid.encode()), (b"x-internal-token", b"test-token")]})


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", "test-token")


@pytest.mark.parametrize("account,minor,role", [
    ("child", False, "child"), ("kid", False, "child"), ("user", True, "child"), (None, True, "child"),
    ("user", False, "user"), ("family_member", False, "user"),
    ("admin", False, "user"), ("super_admin", False, "user"),  # claimed identity is never an admin console
    ("guest", False, "guest"), (None, False, "user"), ("", False, "user"),
])
def test_identity_on_internal_token_resolves_the_real_account(identity_on, token, monkeypatch, account, minor, role):
    async def fake(uid, db=None):
        assert uid == "kid-b"
        return account, minor

    monkeypatch.setattr(pi, "account_role", fake)
    got = asyncio.run(auth.resolve_acting_user(_token_request()))
    assert got["user_id"] == "kid-b" and got["role"] == role


def test_identity_on_a_failed_lookup_keeps_todays_user(identity_on, token, monkeypatch):
    async def boom(uid, db=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(pi, "account_role", boom)
    assert asyncio.run(auth.resolve_acting_user(_token_request()))["role"] == "user"


def test_flag_off_internal_token_never_looks_the_account_up(flag_off, token, monkeypatch):
    calls = []

    async def must_not_run(uid, db=None):
        calls.append(uid)  # resolve_acting_user swallows exceptions, so record the call instead of raising
        return "admin", False

    monkeypatch.setattr(pi, "account_role", must_not_run)
    got = asyncio.run(auth.resolve_acting_user(_token_request()))
    assert calls == [], "looked the account up with the flag off"
    assert got == {"user_id": "kid-b", "role": "user", "username": "kid-b", "permissions": []}


def test_account_role_reads_auth_users_and_member_modes():
    assert asyncio.run(pi.account_role("member-a", db=_RoleDB("child"))) == ("child", False)
    assert asyncio.run(pi.account_role("member-a", db=_NoRowDB())) == (None, False)
