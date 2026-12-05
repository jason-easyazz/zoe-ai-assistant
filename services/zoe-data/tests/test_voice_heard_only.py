"""An interrupted spoken reply is saved as what was HEARD, and a bare "stop" over a reply just stops (ZOE_VOICE_HEARD_ONLY).

Driven through the REAL ``/api/voice/turn_stream`` -> ``voice_command`` stream (the harness of
``test_voice_stream_speaker_verdict``: only STT, TTS, push, the brain and the chat table are faked) and the REAL Flue turn
assembly (``flue_turn_rig``). Synthetic panel ids, member ids and sentences only.

The daemon half (the ``barge`` payload key and the playback ledger) is pinned in ``tests/unit/test_voice_daemon_heard_report.py``.
Every test names the negative control that was run against it (break the code, see it fail, restore).
"""
from __future__ import annotations

import base64
import json
import time

import pytest

pytestmark = pytest.mark.ci_safe

from fastapi.testclient import TestClient

import flue_turn_rig as rig
import test_voice_stream_speaker_verdict as base
import voice_heard

PANEL = "hall-panel"
S1, S2, S3 = "The first thing is ready.", "The second thing is a longer one to say.", "The third thing never played."
FULL = f"{S1} {S2} {S3}"


class _Table:
    """A stand-in for chat_messages: the reply save appends, voice_heard reads and rewrites the newest assistant row."""

    def __init__(self):
        self.rows: list[dict] = []
        self.commits = 0

    def ctx(self):
        table = self

        class _Cur:
            def __init__(self, row):
                self._row = row

            async def fetchone(self):
                return self._row

        class _Db:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def execute(self, sql, params=()):
                if sql.startswith("SELECT id, content, metadata FROM chat_messages"):
                    hit = [r for r in table.rows if r["session_id"] == params[0] and r["role"] == "assistant"]
                    return _Cur((hit[-1]["id"], hit[-1]["content"], hit[-1]["metadata"]) if hit else None)
                assert sql.startswith("UPDATE chat_messages SET content = ?, metadata = ? WHERE id = ?"), sql
                for r in table.rows:
                    if r["id"] == params[2]:
                        r["content"], r["metadata"] = params[0], params[1]
                return _Cur(None)

            async def commit(self):
                table.commits += 1

        return _Db()

    def replies(self):
        return [r["content"] for r in self.rows if r["role"] == "assistant"]


class _World:
    def __init__(self, monkeypatch, *, flag: "str | None", sentences=(S1, S2, S3), media=False):
        import brain_dispatch
        import db_pool
        import routers.voice_tts as vt

        self.vt, self.table, self.brain_turns, self.sessions = vt, _Table(), [], []
        self.text = "tell me the three things"
        self.app = base._app(monkeypatch, [], claim_ok=False, filler=False)
        if flag is None:
            monkeypatch.delenv("ZOE_VOICE_HEARD_ONLY", raising=False)
        else:
            monkeypatch.setenv("ZOE_VOICE_HEARD_ONLY", flag)
        monkeypatch.setenv("ZOE_CONVERSATION_OPENER_ENABLED", "1")
        monkeypatch.setenv("ZOE_PROCESSING_ACK_PHRASE", "Let me check.")   # one phrase: turns compare byte for byte
        monkeypatch.setattr(voice_heard, "_SAVE_RETRY_S", (0.0,))
        voice_heard.reset()
        world = self

        async def stt(_path, **_kw):
            return world.text

        async def brain(message, session_id, user_id="", **_kw):
            world.brain_turns.append(message)
            world.sessions.append(session_id)
            for s in sentences:
                yield s + " "

        async def save(session_id, _user_text, reply, _uid, **_kw):
            world.table.rows.append({"id": f"row-{len(world.table.rows)}", "session_id": session_id, "role": "assistant",
                                     "content": reply, "metadata": json.dumps({"user_id": "member-heard-1"})})

        async def media_playing():
            return media

        monkeypatch.setattr(vt, "_transcribe_audio", stt)
        monkeypatch.setattr(brain_dispatch, "brain_streaming", brain)
        monkeypatch.setattr(vt, "_schedule_voice_chat_save", save)
        monkeypatch.setattr(vt, "_media_playing", media_playing)
        monkeypatch.setattr(db_pool, "get_db_ctx", self.table.ctx)

    def post(self, client, text, **extra):
        """One turn -> (raw frame lines, the chunk headers, the done frame)."""
        self.text = text
        payload = {"audio_base64": base64.b64encode(b"\x00\x01" * 400).decode(), "panel_id": PANEL, **extra}
        r = client.post("/api/voice/turn_stream", json=payload)
        assert r.status_code == 200, r.text
        lines = [ln for ln in r.content.split(b"\n") if ln]
        objs = [json.loads(ln) for ln in lines if ln.startswith(b"{")]
        return lines, [o for o in objs if "chunk" in o], next((o for o in objs if o.get("done")), None)


def _answered(done, heads) -> bool:
    """The turn went through as a turn (a fast path or the brain answered it); it was not swallowed as a stop."""
    return bool(done) and "skipped" not in done and bool(done.get("reply") or heads)


def _settle(table, want, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and table.replies()[:1] != [want]:
        time.sleep(0.02)


def test_a_reported_index_cuts_the_saved_reply_to_what_was_played(monkeypatch):
    """The panel played sentence 1 whole and was killed 40% into sentence 2: the saved reply becomes sentence 1 plus the heard
    part of 2, flagged interrupted, and the session's next brain turn gets one line saying so.

    NEGATIVE CONTROL (run): with ``voice_heard._apply_report`` returning before ``heard_text`` the row stays the full three
    sentences and the first assert fails; with the header keys emptied before the chunk header is built there is no ``rid`` to
    report and the header assert fails."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        _lines, heads, done = w.post(client, "tell me the three things")
        assert done["reply"] == FULL and w.table.replies() == [FULL]
        assert [h.get("seq") for h in heads] == [0, 1, 2] and len({h["rid"] for h in heads}) == 1
        report = {"v": 1, "rid": heads[0]["rid"], "played": 1, "part_seq": 1, "part_ms": 800, "part_total_ms": 2000,
                  "played_ms": 2300}
        w.post(client, "what about tomorrow", barge=report)
        heard = f"{S1} The second thing"
        _settle(w.table, f"{heard} …")
        assert w.table.replies()[0] == f"{heard} …", "the saved reply still claims sentences that never played"
        assert json.loads(w.table.rows[0]["metadata"]) == {"user_id": "member-heard-1", "interrupted": True}
        assert w.brain_turns == ["tell me the three things", "what about tomorrow"], "a barge of ordinary words is a turn"
        note = voice_heard.take_note(w.sessions[0])
        assert heard in note and "never played" not in note and "longer one" not in note
        assert voice_heard.take_note(w.sessions[0]) == "", "the note is said once"


def test_nothing_heard_is_saved_as_a_bare_cut_mark(monkeypatch):
    """Killed when sentence 1 had barely started (under 15% in): nothing counts as heard.

    NEGATIVE CONTROL (run): with ``_MIN_PART_FRACTION = 0.0`` the row keeps the first word and the assert fails."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        _l, heads, _d = w.post(client, "tell me the three things")
        w.post(client, "no wait", barge={"v": 1, "rid": heads[0]["rid"], "played": 0, "part_seq": 0, "part_ms": 220,
                                         "part_total_ms": 1500})
        _settle(w.table, "…")
        assert w.table.replies()[0] == "…"
        assert "before any of it was heard" in voice_heard.take_note(w.sessions[0])


@pytest.mark.parametrize("barge", [
    None,                                                                  # an old daemon / a lost message
    {"v": 1, "played_ms": 900},                                            # a new daemon that saw no tags (an old server's stream)
    {"v": 1, "rid": "not-this-reply", "played": 0},                        # a report for some other reply
    {"v": 1, "rid": "@", "played": 3},                                     # everything that was sent was played
    {"v": 1, "rid": "@", "played": "one"},                                 # unusable values never cut and never raise
    {"v": 1, "rid": "@", "played": -4},
    {"v": 1, "rid": "@", "played": True},
    "played 1",
])
def test_no_usable_report_leaves_the_saved_reply_as_on_main(monkeypatch, barge):
    """Flag ON, but nothing says the reply was cut short: the row, the next turn and the brain's message are untouched.

    NEGATIVE CONTROL (run): with the ``played < 0`` refusal removed from ``heard_text`` the unusable values rewrite the row
    and those cases fail."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        _l, heads, _d = w.post(client, "tell me the three things")
        if isinstance(barge, dict) and barge.get("rid") == "@":
            barge = {**barge, "rid": heads[0]["rid"]}
        extra = {} if barge is None else {"barge": barge}
        _l2, _h2, done2 = w.post(client, "what about tomorrow", **extra)
        time.sleep(0.1)
        assert done2["reply"] == FULL and w.table.replies() == [FULL, FULL]
        assert w.table.commits == 0 and voice_heard.take_note(w.sessions[0]) == ""


def test_flag_off_is_main_even_when_the_daemon_reports(monkeypatch):
    """Old server behaviour with a NEW daemon: the ``barge`` key is ignored - no header carries a tag, a marked turn is
    byte-identical to an unmarked one, nothing is rewritten, and "stop" is answered as the turn it is on main.

    NEGATIVE CONTROL (run): with ``voice_heard.enabled`` returning True this fails on the header bytes."""
    w = _World(monkeypatch, flag=None)
    with TestClient(w.app) as client:
        lines, heads, _d = w.post(client, "tell me the three things")
        first_header = next(ln for ln in lines if ln.startswith(b'{"chunk"'))
        assert first_header == json.dumps({"chunk": 0, "text": S1, "provider": "kokoro-sidecar"}).encode(), "the wire changed"
        assert all(set(h) == {"chunk", "text", "provider"} for h in heads)
        report = {"v": 1, "rid": "x", "played": 0, "part_seq": 0, "part_ms": 1, "part_total_ms": 2}
        plain, _h, _d = w.post(client, "what about tomorrow")
        barged, _h, done = w.post(client, "what about tomorrow", barge=report)
        assert barged == plain and done["reply"] == FULL
        assert w.brain_turns == ["tell me the three things", "what about tomorrow", "what about tomorrow"]
        _l, heads2, done2 = w.post(client, "stop", barge=report)
        assert _answered(done2, heads2), "flag off, and a marked stop was swallowed"
        assert w.table.replies()[:3] == [FULL, FULL, FULL] and w.table.commits == 0
        assert voice_heard._REPLIES == {} and voice_heard._NOTES == {}


def test_new_server_with_an_old_daemon_is_a_normal_turn(monkeypatch):
    """Flag ON, a daemon that sends no ``barge`` key and ignores the tags: the frames differ from main ONLY by the two extra
    header keys, and "stop" with no barge mark is answered as the turn it is on main (there a music-stop fast path).

    NEGATIVE CONTROL (run): with ``on_barge_turn`` treating a missing report as ``{}`` the bare "stop" is swallowed and the
    last assert fails."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        lines, heads, done = w.post(client, "tell me the three things")
        stripped = [json.dumps({k: v for k, v in json.loads(ln).items() if k not in ("rid", "seq")}).encode()
                    if ln.startswith(b'{"chunk"') else ln for ln in lines]
        _l, heads_stop, done = w.post(client, "stop")
        assert _answered(done, heads_stop), "an unmarked stop was swallowed"
    off = _World(monkeypatch, flag="0")
    with TestClient(off.app) as client:
        off_lines, _h, _d = off.post(client, "tell me the three things")
        assert stripped == off_lines and stripped != lines


@pytest.mark.parametrize("said,conversation", [("Stop.", False), ("That's enough, thanks", False), ("Shhh!", False),
                                                ("Zoe, be quiet", False), ("okay stop", True)])
def test_a_whole_utterance_stop_over_a_reply_ends_it_silently(monkeypatch, said, conversation):
    """The turn after a barge-in is only a stop phrase: ONE done frame (skipped=barge_stop), no audio, no brain turn, nothing
    saved - and the interrupted reply is still cut to what was heard. In an open conversation the frame also closes it.

    NEGATIVE CONTROL (run): with the ``if _barge_kind == "stop"`` branch in voice_turn_stream removed, the brain runs and
    the frame assert fails; with ``is_stop`` returning False the same."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        _l, heads, _d = w.post(client, "tell me the three things")
        extra = {"conversation": True} if conversation else {}
        lines, heads2, done = w.post(client, said, barge={"v": 1, "rid": heads[0]["rid"], "played": 1, "played_ms": 1500},
                                     **extra)
        want = {"done": True, "reply": "", "skipped": "barge_stop", "reason": "stop"}
        if conversation:
            want["conversation_end"] = True
        assert [json.loads(ln) for ln in lines] == [want] and heads2 == []
        assert w.brain_turns == ["tell me the three things"], "a stop over a reply ran a turn"
        _settle(w.table, f"{S1} …")
        assert w.table.replies() == [f"{S1} …"]


@pytest.mark.parametrize("said", ["stop the music", "stop the timer", "stop the kitchen lights flashing",
                                  "that's enough about the weather tell me the news", "be quiet for ten minutes",
                                  "don't stop", "thanks"])
def test_a_command_that_starts_with_stop_is_still_a_command(monkeypatch, said):
    """Anything longer than the stop phrase goes through as the turn it is (a fast path or the brain answers it).

    NEGATIVE CONTROL (run): with ``is_stop`` matching on the FIRST word instead of the whole utterance, "stop the music" is
    swallowed and its case fails."""
    w = _World(monkeypatch, flag="1")
    with TestClient(w.app) as client:
        _l, heads, _d = w.post(client, "tell me the three things")
        _lines, heads2, done = w.post(client, said, barge={"v": 1, "rid": heads[0]["rid"], "played": 3})
        assert _answered(done, heads2), f"{said!r} was swallowed as a stop"


def test_stop_while_media_plays_is_left_to_the_command_path(monkeypatch):
    """Music is playing: "stop" may be meant for it, so the turn runs exactly as on main.

    NEGATIVE CONTROL (run): with the ``_media_playing()`` check removed the "stop" is swallowed and this fails."""
    w = _World(monkeypatch, flag="1", media=True)
    with TestClient(w.app) as client:
        _l, heads, _d = w.post(client, "tell me the three things")
        _lines, heads2, done = w.post(client, "stop", barge={"v": 1, "rid": heads[0]["rid"], "played": 3})
        assert _answered(done, heads2), "music is playing and the stop was swallowed"


def test_each_barge_turn_logs_its_kind_and_never_the_words(monkeypatch, caplog):
    """One VOICE_BARGE line per marked turn: stop | words | noise, with no transcript in it.

    NEGATIVE CONTROL (run): with the ``logger.info("VOICE_BARGE ...")`` call removed the kinds list is empty."""
    w = _World(monkeypatch, flag="1")
    caplog.set_level("INFO", logger="voice_heard")
    with TestClient(w.app) as client:
        w.post(client, "tell me the three things")
        for said in ("stop", "what about the purple umbrella", ""):
            w.post(client, said, barge={"v": 1, "played_ms": 700})
        w.post(client, "an ordinary turn")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("VOICE_BARGE")]
    assert [ln.split()[1] for ln in lines] == ["kind=stop", "kind=words", "kind=noise"], lines
    assert not any("umbrella" in ln for ln in lines)


def test_the_cut_is_by_whole_sentences_plus_a_word_boundary():
    """``heard_text`` (pure): the in-flight sentence is cut back to a finished word; a seq that is not the next sentence is
    ignored; None when nothing is cut.

    NEGATIVE CONTROL (run): with the ``rfind(" ")`` back-off removed the 60% cut ends mid-word ("...is a lo") and fails."""
    parts = [S1, S2, S3]
    assert voice_heard.heard_text(parts, {"played": 1, "part_seq": 1, "part_ms": 1200, "part_total_ms": 2000}) == \
        f"{S1} The second thing is a"
    assert voice_heard.heard_text(parts, {"played": 2}) == f"{S1} {S2}"
    assert voice_heard.heard_text(parts, {"played": 1, "part_seq": 2, "part_ms": 900, "part_total_ms": 1000}) == S1
    assert voice_heard.heard_text(parts, {"played": 0}) == ""
    assert voice_heard.heard_text(parts, {"played": 3}) is None and voice_heard.heard_text(parts, {}) is None


@pytest.mark.asyncio
async def test_the_next_flue_turn_opens_with_the_note_once_and_the_prefix_is_untouched(monkeypatch):
    """The REAL Flue turn assembly: the turn after an interruption carries the one line (before the user's words, beside
    nothing else), the turn after that is byte-identical to a session that was never interrupted, and with the flag OFF a
    pending note is never read.

    NEGATIVE CONTROL (run): with the ``_heard_only_line`` join removed from ``_run_flue_brain_streaming_turn`` the note is
    absent from the first message and the assert fails."""
    cap = rig.install(monkeypatch)
    monkeypatch.setenv("ZOE_VOICE_HEARD_ONLY", "1")
    voice_heard.reset()
    baseline = await rig.outbound(cap, "what about tomorrow", session_id="voice-heard-rig")
    voice_heard._NOTES["voice-heard-rig"] = (voice_heard.note_line(S1), time.monotonic())
    first = await rig.outbound(cap, "what about tomorrow", session_id="voice-heard-rig")
    line = voice_heard.note_line(S1)
    assert line in first and first.replace(line + "\n", "") == baseline
    assert first.index(line) < first.index("what about tomorrow")
    assert await rig.outbound(cap, "what about tomorrow", session_id="voice-heard-rig") == baseline
    voice_heard._NOTES["voice-heard-rig"] = (line, time.monotonic())
    monkeypatch.setenv("ZOE_VOICE_HEARD_ONLY", "0")
    assert await rig.outbound(cap, "what about tomorrow", session_id="voice-heard-rig") == baseline
