"""``tests/live_brain_guard.py``: no test reaches the live brain's llama-server, while a test's own fake for that URL still works."""
from __future__ import annotations

import httpx
import pytest

import live_brain_guard as gd

pytestmark = pytest.mark.ci_safe


def test_the_suite_has_the_guard_installed():
    assert gd._orig, "conftest must install the guard for the whole suite"


def test_a_real_generation_request_to_the_brain_port_is_refused():
    with pytest.raises(httpx.ConnectError, match="off limits"):
        httpx.post("http://127.0.0.1:11434/v1/chat/completions", json={}, timeout=2)


async def test_async_too():
    async with httpx.AsyncClient(timeout=2) as client:
        with pytest.raises(httpx.ConnectError, match="off limits"):
            await client.post("http://localhost:11434/completion", json={})


def test_a_mock_transport_for_the_same_url_is_untouched():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
    with httpx.Client(transport=transport) as client:
        assert client.post("http://127.0.0.1:11434/v1/chat/completions", json={}).json() == {"ok": True}


def test_only_generation_paths_on_loopback_brain_port_are_blocked():
    assert gd.blocked(httpx.URL("http://127.0.0.1:11434/v1/chat/completions"))
    assert not gd.blocked(httpx.URL("http://127.0.0.1:11434/health"))
    assert not gd.blocked(httpx.URL("http://127.0.0.1:11436/v1/chat/completions"))   # the router's own port
    assert not gd.blocked(httpx.URL("http://10.0.0.5:11434/v1/chat/completions"))
