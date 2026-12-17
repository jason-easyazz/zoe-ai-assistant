"""telegram_notify.send: the bot's answer -> whether a retry is SAFE. Invented ids; the HTTP client is a fake.

The bot (labs/flue-zoe-telegram-2x/src/notify.ts) answers 502 only when a send provably did not leave and 504 when it
may have reached Telegram (a timeout or lost response after the request left). A 504 must be ``uncertain`` (never
re-sent), or a message that timed out after leaving is delivered twice.

NEGATIVE CONTROL run: with the ``status_code == 504`` branch removed from ``send``, the 504 case came back ``retry``
and ``test_status_maps_to_outcome`` failed.
"""
from __future__ import annotations

import asyncio
import types

import httpx
import pytest

pytestmark = pytest.mark.ci_safe

import telegram_notify


class _Client:
    def __init__(self, status: int | None = None, exc: Exception | None = None):
        self.status, self.exc, self.calls = status, exc, 0

    async def post(self, url, json=None, headers=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return types.SimpleNamespace(status_code=self.status)


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setenv("ZOE_INTERNAL_TOKEN", "invented-secret")
    monkeypatch.delenv("ZOE_TELEGRAM_NOTIFY_URL", raising=False)


@pytest.mark.parametrize("status,outcome", [
    (200, "sent"),
    (502, "retry"),      # definitely not sent (Telegram refused it, or the request never left)
    (429, "retry"),      # unchanged
    (503, "retry"),
    (504, "uncertain"),  # the bot's send may have reached Telegram: never re-send
    (400, "refused"),
    (403, "refused"),
])
def test_status_maps_to_outcome(status, outcome):
    client = _Client(status=status)
    assert asyncio.run(telegram_notify.send("100200300", "hello", client=client)) == outcome
    assert client.calls == 1


def test_transport_errors_split_by_whether_the_request_left():
    req = httpx.Request("POST", telegram_notify.DEFAULT_NOTIFY_URL)
    assert asyncio.run(telegram_notify.send("100200300", "hi", client=_Client(exc=httpx.ConnectError("no", request=req)))) == "retry"
    assert asyncio.run(telegram_notify.send("100200300", "hi", client=_Client(exc=httpx.ReadTimeout("slow", request=req)))) == "uncertain"
