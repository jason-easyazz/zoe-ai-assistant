"""ui_compose — brain composition path (mocked LLM + flag gating + live probe)."""
import json
import os

import pytest

import ui_compose
from ui_compose import compose_card, compose_enabled

pytestmark = pytest.mark.ci_safe


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("boom", request=None, response=None)

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload, status=200):
        self._payload = payload
        self._status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        return _FakeResponse(self._payload, self._status)


def _llm_payload(tree):
    return {"choices": [{"message": {"content": json.dumps(tree)}}]}


VALID_TREE = {"component": "Stack", "children": [
    {"component": "Text", "text": "19° and clear", "role": "title"},
    {"component": "Badge", "text": "Geraldton", "tone": "accent"},
]}


@pytest.mark.asyncio
async def test_compose_returns_validated_card(monkeypatch):
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient",
                        lambda **kw: _FakeClient(_llm_payload(VALID_TREE)))
    card = await compose_card("what's the weather", "19 and clear in Geraldton")
    assert card and card["component"] == "compose"
    assert card["props"]["tree"]["children"][0]["text"] == "19° and clear"


@pytest.mark.asyncio
async def test_invalid_tree_from_model_returns_none(monkeypatch):
    bad = {"component": "ScriptTag", "children": [{"component": "Text", "text": "x"}]}
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient",
                        lambda **kw: _FakeClient(_llm_payload(bad)))
    assert await compose_card("q", "a") is None


@pytest.mark.asyncio
async def test_http_error_returns_none(monkeypatch):
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient",
                        lambda **kw: _FakeClient({}, status=500))
    assert await compose_card("q", "a") is None


@pytest.mark.asyncio
async def test_garbage_content_returns_none(monkeypatch):
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient",
                        lambda **kw: _FakeClient({"choices": [{"message": {"content": "not json {"}}]}))
    assert await compose_card("q", "a") is None


def test_flag_gating(monkeypatch):
    monkeypatch.delenv("ZOE_COMPOSE_UI", raising=False)
    assert compose_enabled() is False
    monkeypatch.setenv("ZOE_COMPOSE_UI", "1")
    assert compose_enabled() is True
    monkeypatch.setenv("ZOE_COMPOSE_UI", "off")
    assert compose_enabled() is False


@pytest.mark.asyncio
@pytest.mark.skipif(os.environ.get("ZOE_LIVE_TESTS") != "1",
                    reason="live llama-server probe (set ZOE_LIVE_TESTS=1)")
async def test_live_compose_against_real_brain():
    card = await compose_card("what's the weather like",
                              "It's 19 degrees and clear in Geraldton right now.")
    assert card is not None and card["component"] == "compose"


# ── AG-UI contract: the chat emission helper (repo rule: AG-UI changes get tests) ──

VALID_CARD = {"component": "compose", "props": {"tree": VALID_TREE}}


@pytest.mark.asyncio
async def test_maybe_compose_event_emits_contract_shape(monkeypatch):
    from routers import chat as chat_mod
    monkeypatch.setenv("ZOE_COMPOSE_UI", "1")
    async def fake_compose(*a, **k):
        return VALID_CARD
    monkeypatch.setattr("ui_compose.compose_card", fake_compose)
    ev = await chat_mod.maybe_compose_event("q", "a", user_id="u", emitted_domains=set())
    assert ev is not None and ev.name == "zoe.ui_component"
    assert ev.value["type"] == "compose"
    assert ev.value["card"]["component"] == "compose"
    assert ev.value["card"]["props"]["tree"] == VALID_TREE


@pytest.mark.asyncio
async def test_maybe_compose_event_flag_off_returns_none(monkeypatch):
    from routers import chat as chat_mod
    monkeypatch.delenv("ZOE_COMPOSE_UI", raising=False)
    ev = await chat_mod.maybe_compose_event("q", "a", user_id="u", emitted_domains=set())
    assert ev is None


@pytest.mark.asyncio
async def test_maybe_compose_event_skips_when_domain_card_emitted(monkeypatch):
    from routers import chat as chat_mod
    monkeypatch.setenv("ZOE_COMPOSE_UI", "1")
    called = {"n": 0}
    async def fake_compose(*a, **k):
        called["n"] += 1
        return VALID_CARD
    monkeypatch.setattr("ui_compose.compose_card", fake_compose)
    ev = await chat_mod.maybe_compose_event("q", "a", user_id="u", emitted_domains={"calendar"})
    assert ev is None and called["n"] == 0


@pytest.mark.asyncio
async def test_maybe_compose_event_respects_stream_budget(monkeypatch):
    import asyncio as _aio
    from routers import chat as chat_mod
    monkeypatch.setenv("ZOE_COMPOSE_UI", "1")
    monkeypatch.setattr(chat_mod, "_COMPOSE_STREAM_BUDGET_S", 0.05)
    async def slow_compose(*a, **k):
        await _aio.sleep(1.0)
        return VALID_CARD
    monkeypatch.setattr("ui_compose.compose_card", slow_compose)
    import time
    t0 = time.monotonic()
    ev = await chat_mod.maybe_compose_event("q", "a", user_id="u", emitted_domains=set())
    assert ev is None and (time.monotonic() - t0) < 0.6  # bounded, not 1.0s


class _QuotingClient:
    """An httpx.AsyncClient stand-in whose model answers with a tree the (patched) validator rejects."""

    content = json.dumps({"component": "Stack", "children": []})

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, *_a, **_k):
        class _R:
            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": _QuotingClient.content}}]}

        return _R()


_MARKER = "ZZ_WOMBLE_SECRET_WORDS"


def _quoting_compose(monkeypatch):
    def quoting_validator(_tree):
        # A validator (or a parser) that quotes what it rejected, as third-party ones do.
        raise ui_compose.CardContractError(f"rejected {_MARKER}")

    monkeypatch.setattr(ui_compose, "validate_component_tree", quoting_validator)
    monkeypatch.setattr(ui_compose.httpx, "AsyncClient", _QuotingClient)


@pytest.mark.asyncio
async def test_a_validation_error_never_puts_the_models_words_in_the_log(monkeypatch, caplog):
    """Panel path (``panel_compose``: ``may_decline`` / ``base_url``): the validator quotes what it rejected, and that is
    the household's words coming back from the model, so the log gets the error class only. Negative control run:
    logging ``str(exc)`` on the panel path again -> the marker assertion goes red."""
    import logging

    _quoting_compose(monkeypatch)
    for kw in ({"may_decline": True}, {"base_url": "http://127.0.0.1:9"}):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=ui_compose.logger.name):
            assert await compose_card("q", "a", **kw) is None
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert _MARKER not in text, kw
        assert "CardContractError" in text, "control: the class name is what is logged"


@pytest.mark.asyncio
async def test_the_desktop_failure_log_is_unchanged_from_main(monkeypatch, caplog):
    """Desktop chat (``ZOE_COMPOSE_UI``; neither ``may_decline`` nor ``base_url``) is a live path this PR must not change:
    its skip line keeps main's exact form, class AND message. Negative control run: the class-only form on every path
    -> this goes red."""
    import logging

    _quoting_compose(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=ui_compose.logger.name):
        assert await compose_card("q", "a") is None
    msgs = [r.getMessage() for r in caplog.records]
    assert f"compose_card skipped (non-fatal): CardContractError: rejected {_MARKER}" in msgs, msgs

    caplog.clear()

    def odd(_tree):
        raise RuntimeError(f"odd {_MARKER}")

    monkeypatch.setattr(ui_compose, "validate_component_tree", odd)
    with caplog.at_level(logging.DEBUG, logger=ui_compose.logger.name):
        assert await compose_card("q", "a") is None
    msgs = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert ("WARNING", f"compose_card unexpected failure (non-fatal): odd {_MARKER}") in msgs, msgs
