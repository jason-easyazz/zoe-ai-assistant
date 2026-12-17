"""Settings > Users > Delete runs the member erase before the sign-in is removed, and says "deleted" only after both."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

_HTML = (Path(__file__).resolve().parents[2] / "services" / "zoe-ui" / "dist" / "settings.html").read_text()


def _delete_user_body() -> str:
    m = re.search(r"async function deleteUser\(id\) \{(.*?)\n\}\n", _HTML, re.S)
    assert m, "deleteUser not found in settings.html"
    return m.group(1)


_FORGET = "/api/memories/users/${encodeURIComponent(id)}/forget"
_PERMANENT = "${signIn}?permanent=true"


def test_order_is_switch_off_then_erase_then_remove_for_good():
    body = _delete_user_body()
    switch_off = body.index("await apiCall('DELETE', signIn);")
    assert switch_off < body.index(_FORGET) < body.index(_PERMANENT)
    assert body.count("apiCall('DELETE'") == 2


def test_a_failed_erase_stops_before_the_permanent_delete_and_deleted_is_said_only_at_the_end():
    body = _delete_user_body()
    # Anchored on the erase call itself: the catch that follows IT must return before the permanent delete.
    forget = body.index(_FORGET)
    erase_catch = body.index("} catch (e) {", forget)
    permanent = body.index(_PERMANENT)
    assert forget < erase_catch < permanent
    assert "return;" in body[erase_catch:permanent], "a failed erase must return before the permanent delete"
    assert body.count("toast('User deleted'") == 1
    assert body.index("toast('User deleted'") > permanent


# ── Behavioural: run the real deleteUser under node with a stubbed apiCall ──
import json
import os
import shutil
import subprocess

_NODE = shutil.which("node")
if _NODE is None and os.environ.get("CI"):
    # Fail closed under CI: a missing Node must not silently skip every behavioural case (tests/AGENTS.md).
    raise RuntimeError("node is required in CI for the member-delete behavioural tests")


def _run(*, me="u-admin", target="u-kid", forget="ok", whoami_fails=False, current_known=True, switch_off="ok"):
    """Extract deleteUser from the page and run it; returns {calls, toasts}."""
    m = re.search(r"(async function deleteUser\(id\) \{.*?\n\}\n)", _HTML, re.S)
    assert m, "deleteUser not found"
    js = f"""
const calls = [], toasts = [];
const usersById = {{ {json.dumps(target)}: {{ username: 'Kid' }} }};
let currentUser = {json.dumps({"user_id": me}) if current_known else "null"};
const confirm = () => true;
const toast = (msg, type) => toasts.push([msg, type]);
const loadUsers = () => calls.push('loadUsers');
async function apiCall(method, url) {{
  calls.push(method + ' ' + url);
  if (method === 'GET' && url === '/api/auth/user') {{
    if ({json.dumps(whoami_fails)}) throw new Error('no session');
    return {{ user_id: {json.dumps(me)} }};
  }}
  if (method === 'DELETE' && !url.includes('permanent') && {json.dumps(switch_off)} !== 'ok') throw new Error('HTTP 500');
  if (url.endsWith('/forget')) {{
    if ({json.dumps(forget)} === 'http500') throw new Error('HTTP 500');
    if ({json.dumps(forget)} === 'network') throw new TypeError('Failed to fetch');
  }}
  return {{}};
}}
{m.group(1)}
deleteUser({json.dumps(target)}).then(() => console.log(JSON.stringify({{ calls, toasts }})));
"""
    out = subprocess.run([_NODE, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _deletes(r):
    return [c for c in r["calls"] if c.startswith("DELETE ")]


def _said_deleted(r):
    return any("User deleted" in t[0] for t in r["toasts"])


needs_node = pytest.mark.skipif(_NODE is None, reason="node not installed (non-CI)")


_OFF, _GONE = "DELETE /api/admin/users/u-kid", "DELETE /api/admin/users/u-kid?permanent=true"
_ERASE = "POST /api/memories/users/u-kid/forget"


@needs_node
@pytest.mark.parametrize("mode", ["http500", "network"])
def test_failed_erase_leaves_the_sign_in_switched_off_and_never_removes_it(mode):
    """Main always switched the sign-in off on Delete; a failed erase must not leave the member signed in."""
    r = _run(forget=mode)
    assert [c for c in r["calls"] if c != "loadUsers"] == [_OFF, _ERASE]
    assert not _said_deleted(r)
    assert any("switched off" in t[0] and "NOT erased" in t[0] for t in r["toasts"])


@needs_node
def test_a_failed_switch_off_stops_everything():
    r = _run(switch_off="fail")
    assert r["calls"] == [_OFF]
    assert not _said_deleted(r) and any(t[0].startswith("Not deleted") for t in r["toasts"])


@needs_node
def test_success_is_switch_off_then_erase_then_remove_for_good():
    r = _run()
    assert [c for c in r["calls"] if c != "loadUsers"] == [_OFF, _ERASE, _GONE]
    assert _said_deleted(r)


@needs_node
def test_self_delete_makes_no_erase_or_delete_call():
    r = _run(me="u-admin", target="u-admin")
    assert not [c for c in r["calls"] if c.startswith(("POST ", "DELETE "))]
    assert not _said_deleted(r)


@needs_node
def test_self_delete_is_refused_even_when_who_am_i_must_be_asked():
    r = _run(me="u-admin", target="u-admin", current_known=False)
    assert not [c for c in r["calls"] if c.startswith(("POST ", "DELETE "))]


@needs_node
def test_unknown_signed_in_user_fails_closed():
    r = _run(current_known=False, whoami_fails=True)
    assert not [c for c in r["calls"] if c.startswith(("POST ", "DELETE "))]
    assert not _said_deleted(r)


def test_the_member_list_keeps_switched_off_members_so_delete_can_be_finished():
    """After a failed erase the sign-in is off; the list must still show that member (the sign-in service hides inactive
    accounts unless asked), or "Press Delete again" has no row to press. Control: the default request would hide them."""
    body = _HTML[_HTML.index("async function loadUsers()"):_HTML.index("async function loadSystemInfo")]
    assert "'/api/admin/users?active_only=false'" in body
    assert "apiCall('GET', '/api/admin/users')" not in body
    assert "u.user_id !== 'system'" in body
