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
    first_try = body.index("try {")
    first_catch_return = body.index("return;", first_try)
    assert first_catch_return < body.index("/api/admin/users/"), "a failed erase must return before the sign-in delete"
    assert body.count("toast('User deleted'") == 1
    assert body.index("toast('User deleted'") > body.index("/api/admin/users/")
