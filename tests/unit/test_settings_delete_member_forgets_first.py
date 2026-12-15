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


def test_the_erase_is_called_before_the_sign_in_delete():
    body = _delete_user_body()
    forget = body.index("/api/memories/users/${encodeURIComponent(id)}/forget")
    signin = body.index("/api/admin/users/${encodeURIComponent(id)}")
    assert forget < signin


def test_a_failed_erase_stops_before_the_sign_in_delete_and_deleted_is_said_only_at_the_end():
    body = _delete_user_body()
    # Anchored on the erase call itself: the catch that follows IT must return before the sign-in delete.
    forget = body.index("/api/memories/users/${encodeURIComponent(id)}/forget")
    erase_catch = body.index("} catch (e) {", forget)
    signin = body.index("/api/admin/users/")
    assert forget < erase_catch < signin
    assert "return;" in body[erase_catch:signin], "a failed erase must return before the sign-in delete"
    assert body.count("toast('User deleted'") == 1
    assert body.index("toast('User deleted'") > body.index("/api/admin/users/")


# ── Behavioural: run the real deleteUser under node with a stubbed apiCall ──
import json
import shutil
import subprocess

_NODE = shutil.which("node")


def _run(*, me="u-admin", target="u-kid", forget="ok", whoami_fails=False, current_known=True):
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


needs_node = pytest.mark.skipif(_NODE is None, reason="node not installed")


@needs_node
@pytest.mark.parametrize("mode", ["http500", "network"])
def test_failed_erase_never_reaches_the_sign_in_delete(mode):
    r = _run(forget=mode)
    assert any(c.startswith("POST ") and c.endswith("/forget") for c in r["calls"])
    assert _deletes(r) == []
    assert not _said_deleted(r)


@needs_node
def test_successful_erase_then_exactly_one_sign_in_delete_after_it():
    r = _run()
    calls = r["calls"]
    assert len(_deletes(r)) == 1
    assert calls.index("POST /api/memories/users/u-kid/forget") < calls.index("DELETE /api/admin/users/u-kid?permanent=true")
    assert _said_deleted(r)


def test_the_sign_in_delete_is_permanent_not_a_deactivate():
    """The sign-in service only deactivates without permanent=true; the page must not say "deleted" for that."""
    body = _delete_user_body()
    assert "/api/admin/users/${encodeURIComponent(id)}?permanent=true" in body
    assert body.count("apiCall('DELETE'") == 1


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
