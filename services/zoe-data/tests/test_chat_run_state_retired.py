"""The retired run-state store (``openclaw_run_state``) and its replay routes stay gone (2026-11-29).

Every chat turn used to write the person's request text (and Zoe's reply) into ``openclaw_run_state``, a table no forget
reached, and ``POST /api/chat/runs/{session}/resume`` handed that text back so the chat page could send it again.

Negative controls run on ``origin/main`` (the pre-change code): ``test_a_chat_turn_writes_its_words_only_to_the_transcript``
fails there (``openclaw_run_state`` receives the request words, twice: status running, then completed) and
``test_the_run_routes_are_gone`` fails there (each route answers 200). Invented words and ids only.
"""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db_pool
import forget_reach
from auth import get_current_user
from routers import chat as chat_router

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]
WORDS = "plink the zorbet lamp twice"


class _Cur:
    def __init__(self, row=None):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return []


class _RecordingDb:
    """Records every statement the turn sends; answers every read with nothing - except that a conversation it was asked to
    create reads back as created (get-or-create-then-verify re-reads the row after its insert)."""

    def __init__(self, log):
        self.log = log

    async def execute(self, sql, params=()):
        self.log.append((sql, tuple(params or ())))
        if sql.startswith("SELECT user_id, updated_at, metadata FROM chat_sessions"):
            made = [p for q, p in self.log if q.startswith("INSERT INTO chat_sessions") and p[0] == params[0]]
            if made:
                return _Cur({"user_id": made[0][1], "updated_at": None, "metadata": None})
        return _Cur()

    async def execute_fetchall(self, sql, params=()):
        self.log.append((sql, tuple(params or ())))
        return []

    async def commit(self):
        return None


def _recording_db(monkeypatch):
    log: list[tuple[str, tuple]] = []

    @contextlib.asynccontextmanager
    async def ctx():
        yield _RecordingDb(log)

    monkeypatch.setattr(chat_router, "get_db_ctx", ctx)
    monkeypatch.setattr(db_pool, "get_db_ctx", ctx)       # _save_chat_message imports it from db_pool at call time
    return log


def _table(sql: str) -> str:
    m = re.search(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", sql, re.I)
    return m.group(1) if m else "?"


def _local_brain_turn(monkeypatch):
    """Drive the plain local-brain branch with a fake brain; every persistence helper stays REAL over the recorder."""
    async def _anoop(*a, **k):
        return None

    async def _empty(*a, **k):
        return ""

    async def fake_brain_streaming(*a, **k):
        yield "Hello"
        yield " world"

    monkeypatch.setattr(chat_router, "_persist_memory_candidates", _anoop)   # fire-and-forget extraction, not under test
    monkeypatch.setattr(chat_router, "_check_frustration", lambda *a, **k: None)
    monkeypatch.setattr(chat_router, "_INTENT_FAST_PATH_ENABLED", False)
    monkeypatch.setattr(chat_router, "_WHATSAPP_FLOW_ENABLED", False)
    monkeypatch.setattr(chat_router, "classify_query", lambda *a, **k: "chat")
    monkeypatch.setattr(chat_router, "_USE_LOCAL_BRAIN", True)
    monkeypatch.setattr(chat_router, "_mempalace_load_user_facts", _empty)
    monkeypatch.setattr(chat_router, "_brain_streaming", fake_brain_streaming)


@pytest.mark.asyncio
async def test_a_chat_turn_writes_its_words_only_to_the_transcript(monkeypatch):
    log = _recording_db(monkeypatch)
    _local_brain_turn(monkeypatch)
    user = {"user_id": "member-quill", "role": "member", "username": "quill"}

    frames = [f async for f in chat_router.chat_stream_generator(WORDS, "sess-zorbet", user)]
    assert any("RUN_FINISHED" in f for f in frames), "the turn did not finish: the test did not reach the brain branch"

    writes = [(sql, p) for sql, p in log if re.match(r"\s*(INSERT|UPDATE|DELETE)", sql, re.I)]
    with_words = sorted({_table(sql) for sql, p in writes if any(isinstance(v, str) and "zorbet" in v for v in p)})
    # Only the transcript stores: chat_messages, the session title chat_sessions takes from the turn, and the recorded AG-UI
    # event stream chat_ag_ui_runs. The last two are ledgered forget-reach gaps of their own (forget_reach.GAPS), not this fix.
    assert set(with_words) <= {"chat_messages", "chat_sessions", "chat_ag_ui_runs"}, with_words
    assert set(with_words) - {"chat_messages"} <= set(forget_reach.GAPS), with_words
    assert "chat_messages" in with_words, "the request is no longer saved to the transcript at all"
    assert not [sql for sql, _ in log if "openclaw_run_state" in sql]


def test_the_run_routes_are_gone(monkeypatch):
    _recording_db(monkeypatch)
    app = FastAPI()
    app.include_router(chat_router.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "member-quill", "role": "member"}
    client = TestClient(app)
    assert client.get("/api/chat/runs/sess-zorbet/latest").status_code == 404
    assert client.post("/api/chat/runs/sess-zorbet/resume").status_code == 404
    assert client.post("/api/chat/runs/sess-zorbet/cancel").status_code == 404


def test_no_runtime_code_names_the_table():
    """Only the migrations that create and drop it, and the forget/text inventories that ledger it, may name it."""
    allowed = {
        "alembic/versions/0001_initial_schema.py",
        "alembic/versions/0088_drop_openclaw_run_state.py",
        "forget_reach.py",
        "household_text.py",
    }
    hits = sorted(
        str(p.relative_to(SVC)) for p in SVC.rglob("*.py")
        if not ({"tests", "data", "node_modules"} & set(p.relative_to(SVC).parts))
        and not any(part.startswith((".", "venv")) for part in p.relative_to(SVC).parts)
        and "openclaw_run_state" in p.read_text(encoding="utf-8", errors="ignore")
    )
    assert set(hits) <= allowed, sorted(set(hits) - allowed)
