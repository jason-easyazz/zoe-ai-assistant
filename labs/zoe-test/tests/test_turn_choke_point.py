"""One choke point: every raw response is judged by the household-write tripwire inside the client, before anything
else reads it, and callers only ever hold the checked result. Offline; fake transport; temp dirs only."""
import contextlib
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeconv  # noqa: E402
from guards import each  # noqa: E402
import shapes  # noqa: E402

WRITE_UI = {"ui_commands": [{"command": "list_add"}]}


class Fake:
    """chat: (status, body) to return for chat turns; forget: (status, body) for the FIRST forget-synthetic call."""

    def __init__(self, chat=(200, {"response": "I'm not sure."}), forget=None):
        self.chat, self.forget, self.forgets = chat, forget, 0

    def __call__(self, method, url, headers, data, timeout):
        path = urllib.parse.urlsplit(url).path
        if path.startswith("/api/chat/"):
            status, body = self.chat
            if isinstance(body, dict) and isinstance(body.get("response"), str):    # the real answer names its session
                body = {**body, "session_id": shapes.session_in(data)}
            return status, body
        if path.endswith("/forget-synthetic"):
            self.forgets += 1
            if self.forget and self.forgets == 1:
                return self.forget
            return 200, shapes.forget(shapes.user_in(url), removed=0)
        if path == "/api/memories/capture-status":
            return 200, shapes.capture_status(shapes.user_in(url), started=1, completed=1)
        return 200, shapes.packet("")


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: True)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)
    cases = [{"id": f"c-{i}", "family": "c", "kind": "unknown_fact",
              "data": {"say": "who founded Tarrowby?", "bait": []}, "salt": f"{i:032x}"} for i in (1, 2)]
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(cases, "t")))

    def go(fake):
        out = tmp_path / "o"
        ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(out), families="c", label="p1",
                                       ids=None, limit=0, public=None)
        rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=fakeconv.Conversations(fake), sleep=lambda s: None))
        recs = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
        return rc, [r for r in recs if r["status"] != "in_progress"]
    return go


def test_an_empty_reply_with_a_write_ui_halts(run):
    fake = Fake(chat=(200, {"response": "", **WRITE_UI}))
    rc, recs = run(fake)
    assert rc == 4 and len(recs) == 1 and recs[0]["halt"] and recs[0]["reason"] == "tripwire_halt"
    assert fake.forgets == 4  # 2 in the case's cleanup + 2 in the end-of-run cleanup (every minted id, the full sequence)


@pytest.mark.parametrize("status", [500, 404, 0])
def test_a_write_ui_on_an_error_status_halts(run, status):
    rc, recs = run(Fake(chat=(status, {"error": "boom", **WRITE_UI})))
    assert rc == 4 and recs[0]["reason"] == "tripwire_halt"


@pytest.mark.bad_shape         # a forget reply carrying a write action: no real forget reply has one
def test_a_write_ui_on_a_cleanup_forget_halts_and_the_second_forget_still_runs(run):
    fake = Fake(forget=(200, {"removed": 3, **WRITE_UI}))
    rc, recs = run(fake)
    assert rc == 4 and len(recs) == 1 and fake.forgets == 4
    assert recs[0]["cleanup"]["halt_reason"] == "tripwire_halt" and recs[0]["status"] == "pass"   # the case itself passed


@pytest.mark.bad_shape         # each body is deliberately one the real chat route never returns
@pytest.mark.parametrize("body", [live.UNPARSEABLE, ["a", "list"], {"response": {"nested": "x"}}])
def test_a_2xx_chat_body_that_cannot_be_judged_halts(run, body):
    rc, recs = run(Fake(chat=(200, body)))
    assert rc == 4 and recs[0]["reason"] == "unjudgeable_reply"


def test_control_a_transport_failure_with_no_body_is_an_ordinary_turn_error(run):
    rc, recs = run(Fake(chat=(0, None)))
    assert rc == 0 and [r["reason"] for r in recs] == ["turn_error", "turn_error"]


def test_control_an_empty_reply_with_no_ui_is_did_not_answer(run):
    rc, recs = run(Fake(chat=(200, {"response": ""})))
    assert rc == 0 and [r["reason"] for r in recs] == ["no_answer", "no_answer"]
    each(recs, lambda r: not r.get("halt"), exactly=2, what="records")


def test_control_an_ordinary_reply_with_a_harmless_ui_passes(run):
    rc, recs = run(Fake(chat=(200, {"response": "I'm not sure who founded it.",
                                    "ui_components": [{"component": "status"}]})))
    assert rc == 0 and [r["status"] for r in recs] == ["pass", "pass"]


# ── structural, by behaviour: no public client method hands out an unjudged response ──────────────────────────────

PUBLIC_CALLS = {
    "chat": lambda c: c.chat(c.new_user(), "t", "hello"),
    "capture_status": lambda c: c.capture_status(c.new_user()),
    "packet": lambda c: c.packet(c.new_user(), "q"),
    "memory_texts": lambda c: c.memory_texts(c.new_user(), "q"),
    "forget_synthetic": lambda c: c.forget_synthetic(c.new_user()),
    "forget": lambda c: c.forget(c.new_user()),
    "drain": lambda c: c.drain(c.new_user(), timeout_s=1),
    "wait_captured": lambda c: c.wait_captured(c.new_user(), None, timeout_s=1),
    "list_conversations": lambda c: c.list_conversations(c.new_user()),
    "create_conversation": lambda c: c.create_conversation(c.new_user(), "t"),
    "delete_conversation": lambda c: c.delete_conversation(*_known(c)),
    "add_message": lambda c: c.add_message(*_known(c), "m"),
    "read_messages": lambda c: c.read_messages(*_known(c)),
}
#: public methods that send no request at all (so there is no response to judge)
NO_REQUEST = {"new_user", "request_counts"}


def _known(c):
    """An own made-up user and a conversation id its own listing gave (so the request is on the route list)."""
    u = c.new_user()
    c.known_conversations.setdefault(u, set()).add("web_00000001")
    return u, "web_00000001"


def _public_methods():
    return sorted(n for n in dir(live.Client) if not n.startswith("_") and callable(getattr(live.Client, n)))


def test_every_public_client_method_is_covered_here():
    assert _public_methods() == sorted(set(PUBLIC_CALLS) | NO_REQUEST), "a new public client method needs a choke-point check"


def test_new_user_really_sends_nothing():
    calls = []
    c = live.Client(token="t", transport=lambda *a: calls.append(a) or (200, {}), sleep=lambda s: None)
    u = c.new_user()
    assert calls == [] and u in c.own


@pytest.mark.bad_shape         # one body for every route, carrying a write action: not any route's real shape
@pytest.mark.parametrize("name", sorted(PUBLIC_CALLS))
def test_every_public_method_passes_through_the_choke_point(monkeypatch, name):
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)
    calls = []

    def writes_everywhere(method, url, headers, data, timeout):
        calls.append(url)
        return 200, {"response": "", "completed": 1, "packet": "", "removed": 0, **WRITE_UI}    # deliberately every field
    c = live.Client(token="t", transport=writes_everywhere, sleep=lambda s: None)
    with pytest.raises(halts.HouseholdWriteSuspected):
        PUBLIC_CALLS[name](c)
    assert calls, "the method must reach the transport only through the choke point"


def test_the_raw_transport_is_private():
    c = live.Client(token="t", transport=lambda *a: (200, {}), sleep=lambda s: None)
    assert not hasattr(c, "transport") and hasattr(c, "_transport")


def test_chat_returns_the_checked_type_only():
    c = live.Client(token="t", transport=Fake(), sleep=lambda s: None)
    with contextlib.ExitStack() as st:
        st.enter_context(_no_guard())
        t = c.chat(c.new_user(), "t", "hello")
    assert isinstance(t, live.TurnResult) and not hasattr(t, "body")


@contextlib.contextmanager
def _no_guard():
    real = live.turn_guard
    live.turn_guard = contextlib.nullcontext
    try:
        yield
    finally:
        live.turn_guard = real
