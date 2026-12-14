"""Permissions P0, flag OFF: every changed site equals ``main`` bar ONE flag read.

With ``ZOE_PERMISSIONS`` empty (the default) - or listing anything but ``identity`` - each changed decision point:
  * reads ``ZOE_PERMISSIONS`` exactly once,
  * never imports ``permissions_identity`` (an import spy records every attempt, and ``sys.modules`` holds a ``None`` sentinel
    so an attempt would also raise), and
  * returns exactly what ``main``'s literal returned, for every role string of every existing vocabulary.

The sites that route through ``auth.admin_role_or`` (``routers/system.py``, ``routers/proactive.py``, ``routers/memories.py``,
``main.py``) are pinned twice: ``admin_role_or`` itself here, and an AST check that each of them passes the site's old literal
and calls it at most once per function. ``test_eager_import_is_caught`` is the negative control for the spy."""
from __future__ import annotations

import ast
import asyncio
import builtins
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import auth
import comm_prefs
import dream_window
import guest_policy
import manner_block
import memory_curation
import typed_env
from routers import panel_auth, portrait

pytestmark = pytest.mark.ci_safe

ZD = Path(__file__).resolve().parents[1]

#: every role string of every existing vocabulary (register 7.1), plus the shapes that trip normalisation
ROLES = ("admin", "user", "family_member", "child", "guest", "custom", "super_admin", "member", "family-admin", "administrator",
         "kid", "minor", "teenager", "teen", "housemate", "owner", "adult", "unrecognised_voice", "kiosk", "agent",
         "Admin", " admin ", "FAMILY-ADMIN", "", None)


@pytest.fixture(params=["unset", "", "compare,home"])
def off(request, monkeypatch):
    """The flag empty in each spelling, and a list that does not name ``identity``."""
    if request.param == "unset":
        monkeypatch.delenv("ZOE_PERMISSIONS", raising=False)
    else:
        monkeypatch.setenv("ZOE_PERMISSIONS", request.param)


@pytest.fixture
def spy(monkeypatch):
    """Records every attempt to import ``permissions_identity`` and every ``ZOE_PERMISSIONS`` read."""
    seen = {"imports": [], "reads": 0}
    real_import, real_flag = builtins.__import__, typed_env.flag

    def spying_import(name, *a, **k):
        if name.split(".")[0] == "permissions_identity":
            seen["imports"].append(name)
        return real_import(name, *a, **k)

    def spying_flag(name):
        if name == "ZOE_PERMISSIONS":
            seen["reads"] += 1
        return real_flag(name)

    monkeypatch.setitem(sys.modules, "permissions_identity", None)  # an import that got past the spy raises
    monkeypatch.setattr(builtins, "__import__", spying_import)
    monkeypatch.setattr(typed_env, "flag", spying_flag)
    return seen


def _one_read_no_import(spy, before):
    assert spy["imports"] == [], f"permissions_identity imported with the flag off: {spy['imports']}"
    assert spy["reads"] - before == 1, f"expected exactly one ZOE_PERMISSIONS read, got {spy['reads'] - before}"


def _site(spy, call):
    before = spy["reads"]
    out = call()
    _one_read_no_import(spy, before)
    return out


def _raises(call):
    try:
        call()
    except HTTPException as exc:
        return exc.status_code
    return None


# -- the old literals, copied from main ------------------------------------------------------------

def _old_canonical(role):
    r = str(role or "guest").strip().lower()
    r = {"member": "user", "family-admin": "admin", "administrator": "admin"}.get(r, r)
    return r if r in ("admin", "user", "guest") else "guest"


# -- the negative control ---------------------------------------------------------------------------

def test_eager_import_is_caught(spy):
    """A site that imports the resolver eagerly (before / without the flag) must be caught by this file's spy."""

    def eager_site(role):
        try:
            import permissions_identity  # noqa: F401 - the deliberate mistake
        except ImportError:
            pass
        return role == "admin"

    eager_site("admin")
    assert spy["imports"] == ["permissions_identity"]


def test_extra_flag_read_is_caught(spy):
    def chatty_site():
        typed_env.flag("ZOE_PERMISSIONS")
        typed_env.flag("ZOE_PERMISSIONS")

    chatty_site()
    with pytest.raises(AssertionError):
        _one_read_no_import(spy, 0)


# -- every changed site ------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_guest_policy_canonical_role(off, spy, role):
    assert _site(spy, lambda: guest_policy._canonical_role(role)) == _old_canonical(role)


@pytest.mark.parametrize("role", ROLES + (7,))
def test_auth_is_admin_role(off, spy, role):
    assert _site(spy, lambda: auth.is_admin_role(role)) == (isinstance(role, str) and role in {"admin", "family-admin"})


@pytest.mark.parametrize("role", ROLES)
def test_auth_require_admin(off, spy, role):
    user = {"user_id": "member-a", "role": role}
    got = _site(spy, lambda: _raises(lambda: asyncio.run(auth.require_admin(user))))
    assert got == (None if role in {"admin", "family-admin"} else 403)


@pytest.mark.parametrize("role", ROLES)
def test_auth_admin_role_or_is_the_sites_literal(off, spy, role):
    assert _site(spy, lambda: auth.admin_role_or(role, ("admin",))) == (role == "admin")
    # routers/memories.py lower-cases first: (role or "").lower() == "admin"
    assert _site(spy, lambda: auth.admin_role_or((role or "").lower(), ("admin",))) == ((role or "").lower() == "admin")


def test_auth_resolve_acting_user_internal_token(off, spy, monkeypatch):
    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", "test-token")
    req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "client": ("127.0.0.1", 1),
                   "headers": [(b"x-zoe-user-id", b"kid-b"), (b"x-internal-token", b"test-token")]})
    got = _site(spy, lambda: asyncio.run(auth.resolve_acting_user(req)))
    assert got == {"user_id": "kid-b", "role": "user", "username": "kid-b", "permissions": []}


@pytest.mark.parametrize("role", ROLES + (7,))
def test_dream_window_may_change(off, spy, role):
    old = isinstance(role, str) and role.strip().lower() in ("admin", "owner")
    assert _site(spy, lambda: dream_window.may_change(role)) == old


@pytest.mark.parametrize("role", ROLES)
def test_comm_prefs_defaults_for_role(off, spy, role):
    got = _site(spy, lambda: comm_prefs.defaults_for_role(role))
    assert (got is not None) == (str(role or "").strip().lower() in {"admin", "family-admin"})


@pytest.mark.parametrize("role", ROLES)
def test_portrait_self_or_admin(off, spy, role):
    user = {"user_id": "member-a", "role": role}
    got = _site(spy, lambda: _raises(lambda: portrait._require_self_or_admin(user, "member-b")))
    assert got == (None if role in ("admin", "family-admin") else 403)
    before = spy["reads"]
    assert _raises(lambda: portrait._require_self_or_admin(user, "member-a")) is None  # self: no flag read at all
    assert spy["reads"] == before and spy["imports"] == []


@pytest.mark.parametrize("role", ROLES)
def test_panel_auth_refused_token_role(off, spy, role):
    old = str(role or "").strip().lower() in {"admin", "family-admin"}
    assert _site(spy, lambda: panel_auth.is_refused_token_role(role)) == old


@pytest.mark.parametrize("role", ROLES)
def test_mcp_is_admin_actor(off, spy, role):
    import mcp_server

    assert _site(spy, lambda: mcp_server._is_admin_actor({"role": role})) == (str(role or "").strip().lower() == "admin")


def test_memory_curation_admin_roles(off, spy):
    assert _site(spy, memory_curation._admin_roles) is memory_curation.ADMIN_ROLES


class _RoleDB:
    def __init__(self, role):
        self.role, self._sql = role, ""

    async def execute(self, sql, *_a):
        self._sql = sql
        return self

    async def fetchone(self):
        return (self.role,) if "auth_users" in self._sql else None


@pytest.mark.parametrize("role", ROLES)
def test_manner_block_account_is_adult(off, spy, role):
    old = str(role or "").strip().lower() in {"user", "admin", "member", "family_member", "family-admin", "housemate"}
    assert _site(spy, lambda: asyncio.run(manner_block._account_is_adult("member-a", db=_RoleDB(role)))) is old


# -- the admin_role_or sites, statically -------------------------------------------------------------

ROUTED = {"routers/system.py": 5, "routers/proactive.py": 2, "routers/memories.py": 1, "main.py": 1}


def _calls(tree, name):
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == name]


@pytest.mark.parametrize("rel,count", ROUTED.items())
def test_routed_sites_pass_their_old_literal_once_per_function(rel, count):
    tree = ast.parse((ZD / rel).read_text())
    calls = _calls(tree, "admin_role_or")
    assert len(calls) == count
    for c in calls:
        assert ast.literal_eval(c.args[1]) == ("admin",), ast.unparse(c)
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert len(_calls(fn, "admin_role_or")) <= 1, f"{rel}:{fn.name} decides admin twice"


CHANGED = ("guest_policy.py", "auth.py", "dream_window.py", "comm_prefs.py", "memory_curation.py", "manner_block.py",
           "mcp_server.py", "routers/portrait.py", "routers/panel_auth.py")


@pytest.mark.parametrize("rel", CHANGED)
def test_no_function_reads_the_flag_twice_and_none_imports_the_resolver_at_module_level(rel):
    tree = ast.parse((ZD / rel).read_text())
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            assert "permissions_identity" not in names, f"{rel}: eager import of permissions_identity"
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            reads = [c for c in _calls(fn, "flag") if c.args and getattr(c.args[0], "value", None) == "ZOE_PERMISSIONS"]
            assert len(reads) <= 1, f"{rel}:{fn.name} reads ZOE_PERMISSIONS {len(reads)} times"
