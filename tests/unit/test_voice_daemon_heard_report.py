"""The panel daemon tells the server how much of an interrupted reply had played (`scripts/setup/zoe_voice_daemon.py`).

After a barge-in the NEXT turn the daemon sends (the seed: the words said over Zoe) carries ``payload["barge"]``: an additive
key. The server half (``services/zoe-data/voice_heard.py``, ``ZOE_VOICE_HEARD_ONLY``) cuts the saved reply to it; a server
without it ignores the key. The REAL ``_do_single_turn_stream`` / ``_feed_pcm_chunk`` / ``_fire_barge_in`` run against a fake
server, a fake player and a fake clock - no mic, no audio, no model. Synthetic sentences only.

Every test names the negative control that was run against it (break the code, see it fail, restore).
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import types
import wave
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.ci_safe

DAEMON = Path(__file__).resolve().parents[2] / "scripts" / "setup" / "zoe_voice_daemon.py"
RID = "abc123def456"


def _load(name: str):
    stubs = {}
    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.paInt16 = 8
    fake_pyaudio.PyAudio = object
    stubs["pyaudio"] = fake_pyaudio
    fake_requests = types.ModuleType("requests")
    fake_requests.exceptions = types.SimpleNamespace(
        SSLError=type("SSLError", (Exception,), {}),
        HTTPError=type("HTTPError", (Exception,), {}),
        RequestException=type("RequestException", (Exception,), {}),
    )
    stubs["requests"] = fake_requests
    saved = {n: sys.modules.get(n) for n in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(name, DAEMON)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for n, prev in saved.items():
            if prev is not None:
                sys.modules[n] = prev


@pytest.fixture(scope="module")
def daemon():
    mp = pytest.MonkeyPatch()
    for var in ("BARGE_PLAYOUT_LATENCY_MS", "BARGE_DUCK_ENABLED"):
        mp.delenv(var, raising=False)
    try:
        yield _load("zoe_voice_daemon_heard_report_test")
    finally:
        mp.undo()


class _Clock:
    def __init__(self, t: float = 100.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _wav(ms: int, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.full(rate * ms // 1000, 3000, dtype=np.int16).tobytes())
    return buf.getvalue()


class _FakeProc:
    def __init__(self, sink):
        self.stdin = types.SimpleNamespace(write=sink.append, flush=lambda: None, close=lambda: None)
        self.pid = 4242
        self.terminated = False

    def poll(self):
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        pass


class _FakeResp:
    """``items``: (seconds that pass first, a wire line) or (seconds, a callable run at that moment - nothing is yielded)."""

    def __init__(self, items, clock):
        self._items, self._clock = items, clock

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_lines(self, decode_unicode=False):  # noqa: ARG002
        for dt, item in self._items:
            self._clock.t += dt
            if callable(item):
                item()
                continue
            yield item


class _FakePA:
    def get_sample_size(self, fmt):  # noqa: ARG002
        return 2


def _j(obj) -> bytes:
    return json.dumps(obj).encode()


def _reply_wire(daemon, *, tagged=True, barge_after_s=None):
    """Transcript, an untagged greeting chunk, then three sentences of 1.0 s / 2.0 s / 1.0 s (offered almost at once, so they
    play back to back from t=100.5: the greeting 100.5-101.0, then 101.0-102.0, 102.0-104.0, 104.0-105.0)."""
    tag = (lambda i: {"rid": RID, "seq": i}) if tagged else (lambda i: {})
    items = [
        (0.30, _j({"transcript": "tell me the three things"})),
        (0.20, _j({"chunk": 0, "text": "Good morning.", "provider": "greeting"})),
        (0.00, base64.b64encode(_wav(500))),
        (0.05, _j({"chunk": 1, "text": "The first thing is ready.", "provider": "kokoro-sidecar", **tag(0)})),
        (0.00, base64.b64encode(_wav(1000))),
        (0.05, _j({"chunk": 2, "text": "The second thing is longer.", "provider": "kokoro-sidecar", **tag(1)})),
        (0.00, base64.b64encode(_wav(2000))),
        (0.05, _j({"chunk": 3, "text": "The third thing never played.", "provider": "kokoro-sidecar", **tag(2)})),
        (0.00, base64.b64encode(_wav(1000))),
    ]
    if barge_after_s is not None:
        det = types.SimpleNamespace(threshold=0.5, elapsed_ms=lambda _now: 0, window_repr=lambda: "-")
        items.append((barge_after_s, lambda: daemon._fire_barge_in("monitor", 0.9, det, daemon._tts_process)))
    items.append((0.10, _j({"done": True, "reply": "The first thing is ready. The second thing is longer. "
                                                    "The third thing never played."})))
    return items


_ANSWER = [(0.30, _j({"transcript": "what about tomorrow"})),
           (0.20, _j({"chunk": 0, "text": "Tomorrow is clear.", "provider": "kokoro-sidecar", "rid": "ffff0000aaaa", "seq": 0})),
           (0.00, base64.b64encode(_wav(600))),
           (0.10, _j({"done": True, "reply": "Tomorrow is clear."}))]


@pytest.fixture
def world(daemon, monkeypatch):
    clock = _Clock()
    posts: list = []
    wires: list = []
    monkeypatch.setattr(daemon, "_fs_now", clock)
    monkeypatch.setattr(daemon, "_speaker_claim_to_attach", lambda _w: None)
    monkeypatch.setattr(daemon, "_is_junk_transcript", lambda _t, **_k: False)
    monkeypatch.setattr(daemon, "_do_single_turn", lambda *a, **k: pytest.fail("blocking re-POST"))
    monkeypatch.setattr(daemon, "play_follow_up_beep", lambda *a, **k: pytest.fail("a chime was played"))
    monkeypatch.setattr(daemon, "_PLATFORM", types.SimpleNamespace(
        start_pcm_stream=lambda rate, ch, width: _FakeProc([])))

    def _post(url, json=None, **kw):  # noqa: A002, ARG001
        posts.append(dict(json))
        return _FakeResp(wires.pop(0), clock)

    monkeypatch.setattr(daemon.requests, "post", _post, raising=False)
    daemon._barge_pending.clear()
    daemon._barge_sent.clear()
    daemon._HEARD.reset(None)
    daemon._barge_in_requested.clear()

    def turn(wire, **kw):
        wires.append(wire)
        kw.setdefault("prompt_on_empty", False)
        return daemon._do_single_turn_stream(_FakePA(), b"RIFFwav", **kw)

    return types.SimpleNamespace(clock=clock, posts=posts, turn=turn, daemon=daemon)


def test_the_turn_after_a_barge_in_says_how_far_the_reply_got(world):
    """Killed 1.95 s after the last sentence was offered (t=102.6, less the 100 ms playout latency = 102.5): sentence 0 had
    played whole, sentence 1 was 0.5 s into its 2.0 s. The seed turn carries exactly that; the turn after it carries nothing.

    NEGATIVE CONTROL (run): with ``_note_barge(proc)`` removed from ``_fire_barge_in`` the seed turn has no ``barge`` key;
    with the ledger starting every row at its offer time (no queueing behind the row before it) ``played`` is 2 and fails."""
    d = world.daemon
    assert world.turn(_reply_wire(d, barge_after_s=1.95), wake_turn=True) is True
    assert "barge" not in world.posts[0], "a wake turn is never a barge turn"
    assert world.turn(list(_ANSWER)) is True
    report = world.posts[1]["barge"]
    assert (report["v"], report["rid"], report["played"], report["part_seq"]) == (1, RID, 1, 1)
    assert report["part_total_ms"] == 2000 and abs(report["part_ms"] - 500) <= 2
    assert abs(report["played_ms"] - 2000) <= 2          # the greeting 0.5 s + sentence 0 1.0 s + 0.5 s of sentence 1
    assert world.turn(list(_ANSWER)) is True
    assert "barge" not in world.posts[2], "the report was sent twice"


def test_an_old_server_stream_reports_progress_without_a_reply_id(world):
    """New daemon, old server: the headers carry no ``rid`` / ``seq``. The turn is still marked as a barge turn (with the
    played time), but names no reply - so nothing can be cut by mistake.

    NEGATIVE CONTROL (run): with ``report`` adding ``rid`` / ``played`` even when no chunk was tagged, the key set differs."""
    d = world.daemon
    world.turn(_reply_wire(d, tagged=False, barge_after_s=1.95), wake_turn=True)
    world.turn(list(_ANSWER))
    report = world.posts[1]["barge"]
    assert set(report) == {"v", "played_ms"} and abs(report["played_ms"] - 2000) <= 2


def test_no_barge_no_key_and_the_tags_change_nothing(world):
    """A reply that plays to its end, tagged or not: every later payload is exactly what it was, and the same PCM is played.

    NEGATIVE CONTROL (run): with ``_attach_barge_report`` attaching ``{"v": 1}`` when nothing is pending, this fails."""
    d = world.daemon
    assert world.turn(_reply_wire(d), wake_turn=True) is True
    assert world.turn(list(_ANSWER)) is True and world.turn(list(_ANSWER), window="followup") is True
    assert world.turn(_reply_wire(d, tagged=False), wake_turn=True) is True
    assert not any("barge" in p for p in world.posts)
    assert set(world.posts[0]) == set(world.posts[3]), "the tags changed the next request"


@pytest.mark.parametrize("kw,age_s", [({"wake_turn": True}, 0.0), ({"window": "followup"}, 0.0),
                                      ({"window": "conversation", "conversation": True}, 0.0), ({}, 61.0)])
def test_a_report_never_rides_a_wake_turn_a_window_turn_or_a_late_turn(world, kw, age_s):
    """The report is for the seed turn only; a turn of another kind (or one a minute later) drops it for good.

    NEGATIVE CONTROL (run): with the ``wake_turn or window or speculative`` test removed the wake and window cases carry it;
    with the age test removed the 61 s case does."""
    d = world.daemon
    world.turn(_reply_wire(d, barge_after_s=1.95), wake_turn=True)
    world.clock.t += age_s
    world.turn(list(_ANSWER), **kw)
    world.turn(list(_ANSWER))
    assert "barge" not in world.posts[1] and "barge" not in world.posts[2]


def test_a_held_turns_merged_retry_repeats_the_report(world):
    """The server held the seed (it ended mid-clause): the merged retry is the SAME barge turn and says so again.

    NEGATIVE CONTROL (run): with the ``if not continued`` guard removed the retry loses the key."""
    d = world.daemon
    world.turn(_reply_wire(d, barge_after_s=1.95), wake_turn=True)
    assert world.turn([(0.2, _j({"done": True, "reply": "", "incomplete": True}))], can_continue=True) is False
    world.turn(list(_ANSWER), continued=True)
    assert world.posts[1]["barge"] == world.posts[2]["barge"] and world.posts[2]["barge"]["rid"] == RID


def test_a_player_the_ledger_did_not_feed_reports_no_progress(world):
    """A barge-in on some OTHER player (a one-blob reply, an announcement) after a streamed reply finished: the report must
    not describe the finished reply, or the server would cut a reply that was heard in full.

    NEGATIVE CONTROL (run): with the ``proc is not self.proc`` test removed the report names the old reply (rid, played)."""
    d = world.daemon
    world.turn(_reply_wire(d), wake_turn=True)
    det = types.SimpleNamespace(threshold=0.5, elapsed_ms=lambda _now: 0, window_repr=lambda: "-")
    d._fire_barge_in("monitor", 0.9, det, _FakeProc([]))
    d._barge_in_requested.clear()
    world.turn(list(_ANSWER))
    assert world.posts[1]["barge"] == {"v": 1}


def test_a_stop_answer_plays_nothing_and_closes_the_window(world, caplog):
    """The server answered the seed with the stop frame (``skipped=barge_stop``): no audio, no chime, and False - which is
    what ends the follow-up loop. The frame is the ``skipped`` shape an older daemon already handles the same way.

    NEGATIVE CONTROL (run): with the done frame's ``skipped`` handling removed from ``_stream_turn`` the turn falls to the
    "no transcript" path and (with prompt_on_empty) plays the retry chime, which fails the test."""
    d = world.daemon
    world.turn(_reply_wire(d, barge_after_s=1.95), wake_turn=True)
    caplog.set_level("INFO")
    stop = [(0.2, _j({"done": True, "reply": "", "skipped": "barge_stop", "reason": "stop", "conversation_end": True}))]
    assert world.turn(stop, prompt_on_empty=True) is False
    assert d._last_turn_flags.get("skipped") == "barge_stop" and d._last_turn_flags.get("conversation_end") is True
    assert any("the barge-in was a stop" in r.getMessage() for r in caplog.records)
