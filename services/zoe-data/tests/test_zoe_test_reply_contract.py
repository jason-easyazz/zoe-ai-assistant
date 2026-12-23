"""The instrument's reply parsers (labs/zoe-test/live.py) against the REAL replies this service builds, so the two cannot
drift. Each REAL reply is built by the service's own route code, in process: capture-status from
routers.memories.memory_capture_status (memory_capture_stats underneath), and the recall packet from
routers.memories.memory_for_prompt (its guest path, which needs no store). Each real reply is then checked two ways:
* it matches the recorded shape the lab's fakes answer with (labs/zoe-test/tests/shapes.py), so no fake can disagree;
* fed through the client's parser it PARSES, and with each REQUIRED field removed in turn it is UNREADABLE.
The conversation, chat and forget-synthetic routes need a database: their contract tests are in
test_zoe_test_preflight_postgres.py (same method, real routes on scratch PostgreSQL). Offline; invented ids."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth  # noqa: E402
import memory_capture_stats  # noqa: E402
import routers.memories as memories  # noqa: E402

LAB = Path(__file__).resolve().parents[3] / "labs" / "zoe-test"
sys.path.insert(0, str(LAB))
sys.path.insert(0, str(LAB / "tests"))
import live as zt_live  # noqa: E402
import shapes  # noqa: E402

TOKEN = "tok-internal-contract"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", TOKEN)
    monkeypatch.setattr(memories, "_has_valid_internal_token", lambda request: True)
    a = FastAPI()
    a.include_router(memories.router)
    return TestClient(a, raise_server_exceptions=False)


def _client_with(body):
    """A client whose transport answers every request with this one body (the parser is what is under test)."""
    cli = zt_live.Client(token="t", transport=lambda *a: (200, body), sleep=lambda s: None)
    return cli, cli.new_user()


def _real_capture(app, uid, started=0, completed=0):
    memory_capture_stats.reset()
    for _ in range(started):
        memory_capture_stats.started(uid)
    for _ in range(completed):
        memory_capture_stats.completed(uid)
    r = app.get("/api/memories/capture-status", params={"user_id": uid}, headers={"X-Internal-Token": TOKEN})
    assert r.status_code == 200
    return r.json()


@pytest.mark.parametrize("started,completed", [(0, 0), (2, 2), (3, 1)])
def test_a_real_capture_status_matches_the_recorded_shape_and_parses(app, started, completed):
    real = _real_capture(app, "demo_ztest_0000c0de", started, completed)
    assert shapes.problems(shapes.CAPTURE, real) == []                                    # the fakes' shape
    assert "queued" not in real                                                           # the service has no queue
    cli, u = _client_with(real)
    st = cli.capture_status(u)
    assert (st.started, st.completed, st.in_flight) == (started, completed, max(0, started - completed))
    assert st.idle is (started == completed)


@pytest.mark.parametrize("field", ["started", "completed", "in_flight"])
def test_a_real_capture_status_without_a_required_field_is_unreadable(app, field):
    real = _real_capture(app, "demo_ztest_0000c0de", 1, 1)
    del real[field]
    cli, u = _client_with(real)
    assert cli.capture_status(u) is None


def test_the_recorded_capture_shape_is_exactly_the_real_key_set(app):
    real = _real_capture(app, "demo_ztest_0000c0de", 1, 0)
    assert set(real) == set(shapes.SHAPES[shapes.CAPTURE][0]["required"])
    assert set(shapes.capture_status("x")) == set(real)                                    # the fakes' builder


def _real_packet(app):
    r = app.get("/api/memories/for-prompt", params={"user_id": "guest", "message": "q"},
                headers={"X-Internal-Token": TOKEN})
    assert r.status_code == 200
    return r.json()


def test_a_real_recall_packet_matches_the_recorded_shape_and_parses(app):
    real = _real_packet(app)
    assert shapes.problems(shapes.PACKET, real) == []
    cli, u = _client_with(real)
    assert cli.packet(u, "q") == real["packet"] == ""
    assert set(shapes.packet("")) <= set(real)                                            # the builder's keys exist


def test_a_real_recall_packet_without_its_text_is_unreadable(app):
    real = _real_packet(app)
    del real["packet"]
    cli, u = _client_with(real)
    assert cli.packet(u, "q") is None


def test_negative_control_the_old_parser_rejects_the_real_capture_reply(app, monkeypatch):
    """The parser of the previous round read a `queued` field the service never sends: every real reply was unreadable."""
    real = _real_capture(app, "demo_ztest_0000c0de", 0, 0)

    def old(self, user):
        code, body = self._req("GET", f"/api/memories/capture-status?user_id={user}", None)
        vals = [zt_live.count(body.get(k)) for k in ("completed", "in_flight", "queued")]
        return None if None in vals else vals
    cli, u = _client_with(real)
    assert old(cli, u) is None and cli.capture_status(u) is not None
