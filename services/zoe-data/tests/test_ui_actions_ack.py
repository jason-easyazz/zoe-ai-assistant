"""Tests for touch UI action acknowledgement."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import routers.ui_actions as ui_actions  # noqa: E402
from routers.ui_actions import ack_ui_action  # noqa: E402

pytestmark = pytest.mark.ci_safe


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    async def fetchone(self):
        return self._row


class _AckDb:
    """The ack's lookups: the row's OWNER (a member's own sign-in only), else what this panel's poll may be SERVED (ui_orchestrator.served_to_poll_sql)."""

    def __init__(self, row, panel_owner="browser-user"):
        self.row, self.panel_owner = row, panel_owner
        self.selects, self.updated, self.ledger = [], [], []
        self.commits = 0

    async def execute(self, sql, params=()):
        u = " ".join(sql.split())
        if "FROM ui_panel_sessions" in u:
            return _Cursor({"user_id": self.panel_owner, "owner_stale": False})
        if "FROM ui_actions" in u:
            self.selects.append((u, params))
            row = self.row
            if "_voice_panel" in u:   # (id, id, panel, own identity, guest rows, panel, window)
                # a device token is the device, not the member it may be bound to: it owns nothing
                assert params[2:] == ("zoe-touch-pi", "", True, "zoe-touch-pi", 120)
                ok = row["panel_id"] == params[2] and (row["user_id"] == "guest" or row.get("marked_recent"))
                return _Cursor(row if ok else None)
            assert "EXISTS" not in u and params == ("action-1", "action-1", "browser-user")
            return _Cursor(row if row["user_id"] == params[2] else None)
        if "UPDATE ui_actions" in u:
            self.updated.append((sql, params))
            assert "CAST(? AS boolean)" in sql
            assert params[-2:] == (row_user(self.row), "action-1")        # update_ui_actions: (..., owner, id)
            return _Cursor()
        if "INSERT INTO ui_action_ledger" in u:
            self.ledger.append((sql, params))
            assert params[2] == row_user(self.row) and params[3] == "zoe-touch-pi" and params[4].startswith("ack:")
            return _Cursor()
        raise AssertionError(f"unexpected SQL: {sql}")

    async def commit(self):
        self.commits += 1


def row_user(row):
    return row["user_id"]


DEVICE = {"user_id": "browser-user", "role": "member", "panel_id": "zoe-touch-pi"}   # the panel's own poller


class _LocalReq:
    """A request on the home network (no public-tunnel header): a device token's proof counts only for such a request."""
    client = type("C", (), {"host": "127.0.0.1"})()
    headers: dict = {}
    cookies: dict = {}


def _patch(monkeypatch):
    async def allow(*_args, **_kwargs):
        return None

    class Broadcaster:
        async def broadcast(self, *_args, **_kwargs):
            return 1

        def note_panel_ack(self, *_a):
            return None

    monkeypatch.setattr(ui_actions, "require_feature_access", allow)
    monkeypatch.setattr(ui_actions, "broadcaster", Broadcaster())


@pytest.mark.asyncio
async def test_a_panel_acks_another_persons_voice_delivery_it_was_served(monkeypatch):
    """A voice card filed under the speaker, marked for this panel within the window: the panel's poll is served it, so its
    DELIVERY ack lands (on the row's own owner, in the ledger too)."""
    _patch(monkeypatch)
    db = _AckDb({"id": "action-1", "user_id": "speaker", "panel_id": "zoe-touch-pi", "status": "queued", "marked_recent": True})
    result = await ack_ui_action("action-1", {"status": "success", "panel_id": "zoe-touch-pi"}, user=DEVICE, db=db, request=_LocalReq())
    assert result == {"status": "ok", "action_id": "action-1", "state": "success"}
    assert len(db.selects) == 1 and len(db.updated) == 1 and len(db.ledger) == 1 and db.commits == 1


@pytest.mark.asyncio
async def test_a_panel_cannot_ack_another_persons_row_it_is_not_served(monkeypatch):
    """Control: the same row, not a recent voice delivery for this panel (another person's older or unmarked row): the
    registered panel user is not served it, so may not ack it - no update, no ledger."""
    _patch(monkeypatch)
    db = _AckDb({"id": "action-1", "user_id": "panel-owner", "panel_id": "zoe-touch-pi", "status": "queued"})
    result = await ack_ui_action("action-1", {"status": "failed", "panel_id": "zoe-touch-pi"}, user=DEVICE, db=db, request=_LocalReq())
    assert result == {"status": "already_acked", "action_id": "action-1"}
    assert len(db.selects) == 1 and db.updated == [] and db.ledger == [] and db.commits == 0


@pytest.mark.asyncio
async def test_the_owner_acks_their_own_row_at_any_time(monkeypatch):
    _patch(monkeypatch)
    db = _AckDb({"id": "action-1", "user_id": "browser-user", "panel_id": "zoe-touch-pi", "status": "queued"})
    result = await ack_ui_action("action-1", {"status": "success"}, user={"user_id": "browser-user", "role": "member"}, db=db)
    assert result["status"] == "ok" and len(db.selects) == 1 and len(db.updated) == 1


class _RowsCursor:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = rows or []

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return self._rows


class _PendingDb:
    def __init__(self):
        self.executes = []
        self.commits = 0

    async def execute(self, sql, params=()):
        self.executes.append((sql, params))
        if "FROM ui_panel_sessions" in sql:
            return _RowsCursor(row={"user_id": "guest"})
        if "UPDATE ui_actions" in sql:
            return _RowsCursor()
        if "FROM ui_actions" in sql:
            return _RowsCursor(rows=[{
                "id": "new-card",
                "panel_id": "zoe-touch-pi",
                "chat_session_id": None,
                "action_type": "show_card",
                "payload": '{"source":"voice:skybridge","cards":[]}',
                "status": "queued",
                "requires_confirmation": 0,
                "confirmation_token": None,
                "retry_count": 0,
                "max_retries": 3,
                "created_at": "2026-06-14T00:00:00Z",
                "updated_at": "2026-06-14T00:00:00Z",
            }])
        raise AssertionError(f"unexpected SQL: {sql}")

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_pending_actions_skips_superseded_skybridge_voice_cards(monkeypatch):
    async def allow(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ui_actions, "require_feature_access", allow)

    db = _PendingDb()
    # Since the panel-hijack fix (#921) /actions/pending is gated by
    # _authorize_panel: the poller must be the panel's own device-token
    # daemon (user dict carries panel_id) or a bound human session.
    result = await ui_actions.get_pending_ui_actions(
        panel_id="zoe-touch-pi",
        limit=10,
        user={"user_id": "guest", "role": "guest", "panel_id": "zoe-touch-pi"},
        db=db,
        request=_LocalReq(),          # the panel's token, on the home network (a token proves nothing through the tunnel)
    )

    cleanup_sql, cleanup_params = next(
        (sql, params)
        for sql, params in db.executes
        if "Superseded by newer Skybridge voice card" in sql
    )
    assert "payload::jsonb->>'source' = 'voice:skybridge'" in cleanup_sql
    # panel first; the poller's own mailbox, or a voice delivery marked for this panel (whoever it is filed under)
    # owner-partitioned: the poller's OWN mailbox's older cards, superseded by its own newest (update_ui_actions: owner first)
    assert cleanup_params == ("guest", "zoe-touch-pi", "guest", "zoe-touch-pi")
    assert result["count"] == 1
    assert result["actions"][0]["id"] == "new-card"
    assert db.commits == 2
