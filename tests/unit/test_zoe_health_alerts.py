"""The health check's owner messages, the planned-window marker and its writer (docs/knowledge/health-alerts.md).
Hermetic: fakes and tmp_path only, nothing live, nothing sent; times are epoch numbers, so no time-zone dependence."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
MAINT = REPO / "scripts" / "maintenance"
WRITER = MAINT / "maintenance_window.sh"


def _load(name: str, alias: str):
    spec = importlib.util.spec_from_file_location(alias, MAINT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


health = _load("zoe_health", "zoe_health_alerts_t")
health.MAINT_MARKER = REPO / "no-such-dir" / "OPEN"
clw = _load("zoe_crash_loop_watch", "zoe_clw_alerts_t")
C = health.Check

# ── every check: its down words (alerted on the 2nd failing run, 10 minutes after the 1st) and its recovery ──────────
SELF = "Nothing for you to do yet; it normally restarts by itself, and I'll tell you when it's back."
WAIT = "Nothing for you to do yet; I'll tell you when it's back."
GONE = "It stopped about 10 minutes ago and has not come back by itself."
SEEN = "I noticed it about 10 minutes ago."
EXPECTED = [
    ("zoe-data :8000", "no-answer",
     "I'm not reachable at all. Nothing that talks to me (the panel, the app, chat) can get an answer. "
     f"{GONE} {SELF} (zoe-data: no-answer)",
     "I'm reachable again. It was out for 25 minutes."),
    ("llama-server :11434", "no-answer",
     "I can't think right now. I can hear you, but I can't answer questions or do what you ask. "
     f"{GONE} {SELF} (llama-server: no-answer)",
     "I can think again. It was out for 25 minutes."),
    ("flue-zoe-brain-2x :3579", "error-reply",
     "I can't hold a conversation right now. You may get no reply, or a short apology instead of an answer. "
     f"{GONE} {SELF} (flue-zoe-brain-2x: error-reply)",
     "I can hold a conversation again. It was out for 25 minutes."),
    ("kokoro-tts :10201", "no-answer",
     "I've lost my voice. I can still hear you and answer on screen, but I can't speak. "
     f"{GONE} {SELF} (kokoro-tts: no-answer)",
     "My voice is back. It was out for 25 minutes."),
    ("functiongemma-router :11436", "timed-out",
     "I'm slow at working out what you want. I still answer, but picking the right action is slower and less "
     f"reliable. {GONE} {SELF} (functiongemma-router: timed-out)",
     "I'm quick at working out what you want again. It was out for 25 minutes."),
    ("postgres", "not-ready",
     "I can't reach my memory. I can't remember or look anything up: lists, reminders and what I know are out of "
     f"reach. {GONE} {WAIT} (database: not-ready)",
     "I can reach my memory again. It was out for 25 minutes."),
    ("containers", "zoe-ui",
     "One of my background helpers is unwell. Most things still work, but whatever that helper does for me may be "
     f"slow or missing. {GONE} {WAIT} (containers: zoe-ui)",
     "My background helpers are all healthy again. It was out for 25 minutes."),
    ("failed units", "zoe-dreaming.service",
     "One of my scheduled jobs did not finish. Everything still works for now, but that job needs to run properly "
     f"next time. {SEEN} Nothing for you to do yet; I'll tell you once it's sorted. (jobs: zoe-dreaming.service)",
     "My scheduled jobs are all finishing again. That lasted 25 minutes."),
    ("failed units", "zoe-backup.service",
     "My latest backup did not finish. Nothing is lost, but the newest copy of your data is older than it should be. "
     f"{SEEN} Nothing for you to do yet; I'll tell you once it's sorted. (jobs: zoe-backup.service)",
     "My scheduled jobs are all finishing again. That lasted 25 minutes."),
    ("night-window timer", "inactive/enabled",
     f"My overnight routine is switched off. Tonight I won't do my overnight thinking and tidying up. {SEEN} It won't "
     "sort itself out, so it needs someone technical to look at it; nothing else breaks meanwhile. "
     "(zoe-night-window.timer: inactive/enabled)",
     "My overnight routine is switched back on. That lasted 25 minutes."),
    ("restore drill", "stale",
     "My practice restore from backup has stopped running. The backups may well be fine, but I can't promise they "
     f"would restore until one passes. {SEEN} It needs someone technical to look at it this week; nothing breaks "
     "meanwhile. (restore-drill: stale)",
     "My practice restore is running again. That lasted 25 minutes."),
    ("disk /", "93% full",
     f"I'm running out of storage. If it fills up I won't be able to save anything new. {SEEN} It won't clear by "
     "itself; some old files need tidying up, so ask someone technical soon. (disk: 93% full)",
     "I have enough storage again. That lasted 25 minutes."),
    ("memory", "650 MB free",
     "I'm running short of working memory. I may be slow to answer, or miss a request now and then. "
     f"{SEEN} {WAIT} (memory: 650 MB free)",
     "My working memory is back to normal. That lasted 25 minutes."),
    ("forget ledger", "unconfigured",
     "Forgetting isn't permanent right now. If you ask me to forget something I'll hide it, but I can't promise it's "
     f"gone for good. {SEEN} It needs a setting that someone technical can add; nothing else is affected. "
     "(forget-ledger: unconfigured)",
     "Forgetting is permanent again. That lasted 25 minutes."),
    ("owner alerts", "auth failure",
     f"My messages to you aren't getting through. Telegram is refusing them, so you may miss news from me. {GONE} "
     "I'm keeping them and will send them as soon as it works; the Telegram setup may need a look. "
     "(telegram: auth failure)",
     "My messages are getting through to you again. It was out for 25 minutes."),
]


def _episode(name: str, code: str) -> tuple[list[str], list[str], list[str]]:
    down, up = [C(name, False, "x", code=code)], [C(name, True, "x", code="ok")]
    first, st = health.transitions(down, {}, now=0.0)
    alert, st = health.transitions(down, st, now=600.0)
    back, _ = health.transitions(up, st, now=1500.0)
    return first, alert, back


@pytest.mark.parametrize("name,code,down,back", EXPECTED, ids=[f"{n}|{c}" for n, c, _d, _b in EXPECTED])
def test_every_check_has_plain_down_and_recovered_words(name, code, down, back):
    first, alert, recovered = _episode(name, code)
    assert first == []                                   # the two-consecutive-failures rule
    assert alert == [down]
    assert recovered == [back]


def test_every_probe_check_name_has_words_of_its_own():
    """A new check added to probe() without plain words would fall back to the generic sentence: catch that here."""
    def run(argv, timeout=5.0):
        return 0, ""
    names = {c.name for c in health.probe(http=lambda p: (True, "HTTP 200"), run=run, night_open=False,
                                          forget_ledger=lambda: "configured", planned=(None, None, ""))}
    names.add(health.alerting_check(lambda: None).name)
    covered = {n for n, *_ in EXPECTED}
    assert names == covered
    for n in names:
        assert health.words(C(n, False, "x"))["headline"] != health._FALLBACK["headline"], n


def test_a_recovery_is_only_ever_sent_for_something_that_was_alerted():
    down, up = [C("kokoro-tts :10201", False, "x", code="no-answer")], [C("kokoro-tts :10201", True, "x")]
    _, st = health.transitions(down, {}, now=0.0)        # one failing run: never alerted
    lines, st = health.transitions(up, st, now=300.0)
    assert lines == [] and st["kokoro-tts :10201"]["alerted"] is False


def test_several_things_at_once_are_one_message():
    trio = [C("kokoro-tts :10201", False, "x", code="no-answer"), C("llama-server :11434", False, "x", code="no-answer"),
            C("postgres", False, "x", code="not-ready")]
    _, st = health.transitions(trio, {}, now=0.0)
    lines, st = health.transitions(trio, st, now=300.0)
    assert lines == [
        "A few things went wrong at once:\n"
        "- I've lost my voice. I can still hear you and answer on screen, but I can't speak.\n"
        "- I can't think right now. I can hear you, but I can't answer questions or do what you ask.\n"
        "- I can't reach my memory. I can't remember or look anything up: lists, reminders and what I know are out "
        "of reach.\n"
        "It started about 5 minutes ago. Nothing for you to do yet; I'll tell you as each one comes back. "
        "(kokoro-tts: no-answer; llama-server: no-answer; database: not-ready)"]
    disk = C("disk /", False, "x", code="95% full")
    lines, st = health.transitions(trio + [disk], st, now=900.0)
    assert lines == []
    mixed = [C("kokoro-tts :10201", True, "x"), C("llama-server :11434", True, "x"),
             C("postgres", False, "x", code="not-ready"), disk]
    lines, _ = health.transitions(mixed, st, now=1200.0)
    assert len(lines) == 2                                               # one message: send() joins the paragraphs
    assert lines[0].startswith("I'm running out of storage.")           # the new problem first
    assert lines[1] == "My voice is back after 20 minutes.\nI can think again after 20 minutes."


def test_send_makes_one_message_through_the_unchanged_delivery_path(monkeypatch):
    got = []

    class _Ops:
        @staticmethod
        def deliver(code, text):
            got.append((code, text))
            return "delivered", "-"
    monkeypatch.delenv("ZOE_HEALTH_NO_ALERT", raising=False)
    monkeypatch.setattr(health, "_ops", lambda: _Ops)
    assert health.send(["First paragraph.", "Second paragraph."]) is True
    assert got == [("health", "First paragraph.\n\nSecond paragraph.")]
    assert health.send([]) is True and len(got) == 1


# ── dropping out again and again: said once ──────────────────────────────────────────────────────────────────────

H = 3600.0
# the owner's twelve-hour sample: the speech service dropped out five times, each back 10-30 minutes later
SAMPLE = [(1.5 * H, 15), (5 * H + 600, 20), (6 * H, 15), (8 * H + 300, 30), (12 * H + 600, 15)]


def _replay(outages, start=1 * H, end=13 * H, planned=False):
    st: dict = {}
    sent = []
    t = start
    while t <= end:
        down = any(b <= t < b + m * 60 for b, m in outages)
        if planned and down:
            check = C("kokoro-tts :10201", True, "skipped: planned test window", skipped=True)
        else:
            check = C("kokoro-tts :10201", not down, "x", code="ok" if not down else "no-answer")
        lines, st = health.transitions([check], st, now=t)
        if lines:
            sent.append((t, lines))
        t += 300
    return sent, st


def test_the_owners_twelve_hour_sample_replayed():
    """Before this change the sample was 10 messages (5 outage + 5 recovery pairs; the old code replayed the same way
    gives 10). Now: two ordinary pairs, then ONE "keeps dropping out" message, then quiet. With the planned-window
    marker written by the window tooling, the same drops send nothing."""
    sent, st = _replay(SAMPLE)
    assert len(sent) == 5
    assert sent[4][1] == [
        "My voice keeps dropping out: 3 times in the last 5 hours, for about 18 minutes each time. It is out again "
        "now. When it is out: I can still hear you and answer on screen, but I can't speak. Rather than message you "
        "every time, I'll only tell you if a drop lasts more than 60 minutes, and once it has stayed steady for 6 "
        "hours. (kokoro-tts: keeps dropping out)"]
    assert st["kokoro-tts :10201"]["flap"] is True and st["kokoro-tts :10201"]["flap_n"] == 5
    assert _replay(SAMPLE, planned=True)[0] == []


def test_dropping_out_ends_with_one_steady_line_and_a_long_drop_is_still_told():
    sent, st = _replay(SAMPLE, end=19 * H)
    assert sent[-1][1] == ["My voice has stayed steady for 6 hours now, so I think the dropouts are over. It dropped "
                           "out 5 times in all."]
    assert st["kokoro-tts :10201"]["flap"] is False
    # while it keeps dropping out, a drop that lasts more than an hour is told, and its recovery too
    long = SAMPLE[:3] + [(8 * H, 90)]
    sent, _ = _replay(long, end=10 * H)
    told = [ln for _t, lines in sent for ln in lines]
    assert told[-2].startswith("I've lost my voice. This drop has lasted 60 minutes, longer than the earlier ones.")
    assert told[-1] == "My voice is back. It was out for 90 minutes."


def test_an_undelivered_dropping_out_summary_is_said_again():
    sent, st = _replay(SAMPLE[:2] + [(6 * H, 15)], end=6 * H + 300)
    before = _replay(SAMPLE[:2] + [(6 * H, 15)], end=6 * H)[1]
    assert "keeps dropping out" in sent[-1][1][0]
    kept = health.undelivered(before, st)
    assert kept["kokoro-tts :10201"]["flap"] is False
    lines, _ = health.transitions([C("kokoro-tts :10201", False, "x", code="no-answer")], kept, now=6 * H + 600)
    assert lines and "keeps dropping out" in lines[0]


def test_an_owed_dropping_out_summary_is_still_said_after_the_check_recovers():
    """The summary failed to send (or was queued and then given up by the outbox), and the service came back before the next
    run: the summary is still said, once, as "back now", and is told only once a delivery confirms it. A queued summary that
    the outbox DOES deliver late is never said twice.
    Control run: with ``plan`` ignoring ``flap_owed`` (the old code), the recovery run sent only "My voice is back. It was
    out for 15 minutes." and the summary was never said."""
    name = "kokoro-tts :10201"
    down, up = C(name, False, "x", code="no-answer"), C(name, True, "x", code="ok")
    _sent, st0 = _replay(SAMPLE[:2] + [(6 * H, 15)], end=6 * H)          # the third drop, one failure in
    for first, settle in (("failed", None), ("queued", "gives_up")):
        box = FakeOutbox()
        st, sent, tried, _h = _cycle([down], st0, 6 * H + 300, [first], box, stored=False)
        assert sent == [] and "keeps dropping out" in tried[0] and not st[name]["flap"]
        if settle:
            getattr(box, settle)()
        st, sent, tried, held = _cycle([up], st, 6 * H + 900, ["delivered"], box)   # back before the next run
        assert not held and len(sent) == 1, first
        assert "keeps dropping out: 3 times" in sent[0] and "It is back now." in sent[0], (first, sent)
        assert st[name]["flap"] is True and not st[name].get("flap_owed") and not st[name]["owed"]
        st, sent, _t, _h = _cycle([up], st, 6 * H + 1200, [], box)
        assert sent == [], "said once"
    # queued, the service comes back while it is held, then the outbox delivers it late: nothing is said twice
    box = FakeOutbox()
    st, _s, tried, _h = _cycle([down], st0, 6 * H + 300, ["queued"], box)
    st, sent, _t, held = _cycle([up], st, 6 * H + 900, [], box)
    assert held and sent == []
    box.retry_delivers(6 * H + 1000)
    st, sent, _t, held = _cycle([up], st, 6 * H + 1200, [], box)
    assert not held and sent == [] and st[name]["flap"] is True and not st[name].get("flap_owed")
    assert sum("keeps dropping out" in m for m in box.received) == 1


# ── the planned-window marker ───────────────────────────────────────────────────────────────────────────────────

NOW = 1_800_000_000.0


def _marker(tmp_path, body) -> Path:
    p = tmp_path / "OPEN"
    p.write_text(body if isinstance(body, str) else json.dumps(body))
    return p


def test_a_valid_marker_opens_the_window(tmp_path):
    w, over, note = health.read_planned_window(NOW, _marker(tmp_path, {"until": NOW + 900, "kind": "test"}))
    assert w == {"kind": "test", "until": NOW + 900} and over is None and "skipped" in note


@pytest.mark.parametrize("body", [
    {"until": NOW - 3 * 3600, "kind": "test"},                          # expired long ago
    {"until": NOW + 2 * 3600 + 1, "kind": "test"},                      # too far ahead
    {"kind": "test"},                                                   # no until
    {"until": NOW + 900},                                               # no kind
    {"until": NOW + 900, "kind": "party"},                              # kind outside the closed set
    {"until": NOW + 900, "kind": "test", "note": "x"},                  # anything else in it
    {"until": "soon", "kind": "test"}, {"until": True, "kind": "test"}, [NOW + 900, "test"],
    "not json", '{"until": NaN, "kind": "test"}', '{"until": Infinity, "kind": "test"}',
])
def test_a_bad_or_stale_marker_is_ignored(tmp_path, body):
    w, over, note = health.read_planned_window(NOW, _marker(tmp_path, body))
    assert w is None and over is None and note.startswith("planned-window marker ignored")


def test_no_marker_is_no_window(tmp_path):
    assert health.read_planned_window(NOW, tmp_path / "OPEN") == (None, None, "")


def _db_down(argv, timeout=5.0):
    if argv[:2] == ["docker", "exec"]:
        return 1, ""
    return 0, ""


def test_a_planned_window_skips_the_speech_service_but_the_database_still_alerts():
    planned = ({"kind": "test", "until": NOW + 900}, None, "")
    st: dict = {}
    sent = []
    for i in range(3):
        checks = health.probe(http=lambda port: (False, "URLError"), run=_db_down, night_open=False, planned=planned)
        speech = [c for c in checks if c.name.startswith("kokoro-tts")]
        assert speech and speech[0].skipped and speech[0].ok
        lines, st = health.transitions(checks, st, now=NOW + 300 * i)
        sent += lines
    text = "\n".join(sent)
    assert "I can't reach my memory." in text and "I can't think right now." in text   # not expected to drop
    assert "voice" not in text


def test_a_failure_counted_before_the_window_starts_afresh():
    k = "kokoro-tts :10201"
    _, st = health.transitions([C(k, False, "x", code="no-answer")], {}, now=NOW)
    _, st = health.transitions([C(k, True, "skipped", skipped=True)], st, now=NOW + 300)
    assert st[k]["fails"] == 0
    lines, st = health.transitions([C(k, False, "x", code="no-answer")], st, now=NOW + 600)
    assert lines == [], "one failure after the window is not an outage"
    # an outage already told before the window stays told, and its recovery still comes
    _, st = health.transitions([C(k, False, "x", code="no-answer")], {}, now=NOW)
    _, st = health.transitions([C(k, False, "x", code="no-answer")], st, now=NOW + 300)
    _, st = health.transitions([C(k, True, "skipped", skipped=True)], st, now=NOW + 600)
    assert st[k]["alerted"] is True
    lines, _ = health.transitions([C(k, True, "x")], st, now=NOW + 900)
    assert lines == ["My voice is back. It was out for 15 minutes."]


def _hostile(tmp_path, kind):
    p = tmp_path / "OPEN"
    if kind == "dir":
        p.mkdir()
    elif kind == "perm":
        p.write_text(json.dumps({"until": NOW + 900, "kind": "test"}))
        p.chmod(0)
    elif kind == "bytes":
        p.write_bytes(b'{"until": 1800000900, "kind": "te\xff\xfe"}')
    elif kind == "deep":
        p.write_text("[" * 100000 + "]" * 100000)
    elif kind == "big":
        p.write_text('{"until": 1800000900, "kind": "test", "pad": "' + "x" * 100000 + '"}')
    else:
        p.write_text(kind)
    return p


HOSTILE = ['{"until":1800000900,"kind":[]}', '{"until":1800000900,"kind":{"a":{"b":[1]}}}', '{"until":1800000900,"kind":null}',
           '{"until":1800000900,"kind":3}', '{"until":1800000900,"kind":true}', '[]', '[[[[]]]]', 'null', '7', '"test"',
           '{"until":[],"kind":"test"}', '{"until":{"x":1},"kind":"test"}', '{"until":null,"kind":"test"}',
           '{"until":"1800000900","kind":"test"}', '{"until":1e999,"kind":"test"}', '{"until":-1e999,"kind":"test"}',
           '{"until":1' + "0" * 5000 + ',"kind":"test"}', '{"until":-1' + "0" * 400 + ',"kind":"test"}',
           '{"until":1800000900,"kind":"test","kind":[]}', '', '\x00\x00', 'dir', 'perm', 'bytes', 'deep', 'big']


@pytest.mark.parametrize("body", HOSTILE, ids=range(len(HOSTILE)))
def test_a_hostile_marker_never_stops_the_check_and_silences_nothing(tmp_path, monkeypatch, body):
    p = _hostile(tmp_path, body)
    monkeypatch.setattr(health, "MAINT_MARKER", p)
    try:
        planned = health.read_planned_window(NOW)           # no path given: the real call site's route
        assert planned[0] is None and planned[1] is None
        st: dict = {}
        sent = []
        for i in range(2):
            checks = health.probe(http=lambda port: (False, "URLError"), run=lambda a, timeout=5.0: (0, ""),
                                  night_open=False, planned=planned)
            speech = [c for c in checks if c.name.startswith("kokoro-tts")]
            assert speech and not speech[0].skipped and not speech[0].ok and len(checks) >= len(health.SPINE)
            lines, st = health.transitions(checks, st, now=NOW + 300 * i)
            sent += lines
        assert any("I've lost my voice." in ln for ln in sent)
    finally:
        if p.exists() and not p.is_dir():
            p.chmod(0o600)


def test_probe_reads_a_hostile_marker_itself_and_still_probes(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "MAINT_MARKER", _marker(tmp_path, '{"until":1800000900,"kind":[]}'))
    checks = health.probe(http=lambda port: (False, "URLError"), run=lambda a, timeout=5.0: (0, ""), night_open=False)
    assert [c for c in checks if c.name.startswith("kokoro-tts")][0].ok is False


def test_a_window_that_overran_says_so_in_the_first_alert(tmp_path):
    marker = _marker(tmp_path, {"until": NOW, "kind": "test"})
    st: dict = {}
    sent = []
    for t in (NOW + 300, NOW + 600):
        planned = health.read_planned_window(t, marker)
        assert planned[0] is None and planned[1] == {"kind": "test", "until": NOW}
        checks = health.probe(http=lambda port: (port != 10201, "URLError"), run=lambda a, timeout=5.0: (0, ""),
                              night_open=False, planned=planned)
        checks = [c for c in checks if c.name.startswith("kokoro-tts")]   # only the speech service is under test
        assert checks and checks[0].overrun == {"kind": "test", "until": NOW}
        lines, st = health.transitions(checks, st, now=t)
        sent += lines
    assert sent == [
        "I've lost my voice. I can still hear you and answer on screen, but I can't speak. The planned test window "
        "ended 10 minutes ago, but my voice has not come back. It may have been left switched off; if it isn't back "
        "soon, someone technical needs to start it again. (kokoro-tts: no-answer, window overran)"]


def test_several_failures_keep_each_ones_own_guidance_including_an_overrun():
    over = C("kokoro-tts :10201", False, "x", code="no-answer", overrun={"kind": "test", "until": NOW})
    db = C("postgres", False, "x", code="not-ready")
    _, st = health.transitions([over, db], {}, now=NOW + 300)
    lines, _ = health.transitions([over, db], st, now=NOW + 600)
    assert lines == [
        "A few things went wrong at once:\n"
        "- I've lost my voice. I can still hear you and answer on screen, but I can't speak. The planned test window "
        "ended 10 minutes ago, but my voice has not come back. It may have been left switched off; if it isn't back "
        "soon, someone technical needs to start it again.\n"
        "- I can't reach my memory. I can't remember or look anything up: lists, reminders and what I know are out "
        "of reach.\n"
        "It started about 5 minutes ago. Nothing for you to do yet about the rest; I'll tell you as each one comes "
        "back. (kokoro-tts: no-answer, window overran; database: not-ready)"]


def _steady_run(outage_h, extra_h):
    """One long outage then recovery; returns (state after recovery, sent lines, t of recovery)."""
    k = "kokoro-tts :10201"
    down = C(k, False, "x", code="no-answer")
    st: dict = {}
    sent: list = []
    t = 0.0
    # two earlier drops make it "keeps dropping out"
    for b, m in ((0, 10), (3600, 10), (7200, 10)):
        for tt in range(0, m * 60 + 300, 300):
            lines, st = health.transitions([down if tt < m * 60 else C(k, True, "x")], st, now=b + tt)
            sent += lines
    assert st[k]["flap"] is True
    start = 4 * H
    t = start
    while t < start + outage_h * H:
        lines, st = health.transitions([down], st, now=t)
        sent += lines
        t += 300
    rec = t
    lines, st = health.transitions([C(k, True, "x")], st, now=rec)
    sent += lines
    return st, sent, rec


def test_steady_is_counted_from_the_last_recovery_not_the_outage_start():
    k = "kokoro-tts :10201"
    st, sent, rec = _steady_run(6, 0)
    assert sent[-1].startswith("My voice is back. It was out for 6 hours.")
    assert not any("the dropouts are over" in ln for ln in sent), "a 6-hour outage that just recovered is not steady"
    assert st[k]["flap"] is True and st[k]["incidents"][-1][1] == rec, "the recovery time survives the pruning"
    for dt in (60, 3 * H, 6 * H - 300):                      # still dropping-out mode: suppression is not reset early
        lines, st = health.transitions([C(k, True, "x")], st, now=rec + dt)
        assert lines == [] and st[k]["flap"] is True
    lines, st = health.transitions([C(k, True, "x")], st, now=rec + 6 * H)
    assert lines == ["My voice has stayed steady for 6 hours now, so I think the dropouts are over. It dropped out 4 "
                     "times in all."]
    assert st[k]["flap"] is False
    # a drop right after a long one is still suppressed (not reset early): a new short drop stays in the summary
    st2, _s, rec2 = _steady_run(6, 0)
    _, st2 = health.transitions([C(k, False, "x", code="no-answer")], st2, now=rec2 + 300)
    lines, _ = health.transitions([C(k, False, "x", code="no-answer")], st2, now=rec2 + 600)
    assert lines == []


# ── combined alerts are bounded without losing a transition ──────────────────────────────────────────────────────

def _every_check_failing():
    names = [f"{n} :{p}" for n, p in health.SPINE.items()] + list(health.CHECK_WORDS)
    return [C(n, False, "x", code="failing") for n in names]


def _two_runs(checks):
    _, st = health.plan(checks, {}, now=NOW)
    items, new = health.plan(checks, st, now=NOW + 300)
    return st, items, new


def test_the_message_limit_matches_the_delivery_helpers():
    assert health.MSG_LIMIT == clw.MAX_TEXT


def test_every_failing_check_reaches_the_owner_in_messages_under_the_limit():
    checks = _every_check_failing()
    before, items, new = _two_runs(checks)
    assert len("\n\n".join(i["text"] for i in items)) > health.MSG_LIMIT, "the scenario must overflow one message"
    sent: list[str] = []
    state, got, ok = health.send_run(items, before, new, deliver=lambda t: sent.append(t) or "delivered")
    assert ok and got == sent and 1 < len(sent) <= health.MAX_MESSAGES
    assert all(len(m) <= health.MSG_LIMIT for m in sent)
    text = "\n".join(sent)
    for c in checks:
        assert health.words(c)["headline"] in text, c.name
    assert all(state[c.name]["alerted"] for c in checks)
    assert not any(_LOG_SHAPE.search(m) for m in sent)


def test_a_failed_second_message_leaves_only_what_it_carried_pending(monkeypatch):
    checks = _every_check_failing()
    before, items, new = _two_runs(checks)
    msgs, _over = health.pack(items)
    assert len(msgs) >= 3
    outcomes = iter(["delivered", "failed", "delivered"])
    tried: list[str] = []
    state, sent, ok = health.send_run(items, before, new, deliver=lambda t: tried.append(t) or next(outcomes))
    assert not ok and sent == [msgs[0][0]] and tried == [msgs[0][0], msgs[1][0]], "sending stops at the failure"
    first = {n for it in msgs[0][1] for n in it["names"]}
    assert {c.name for c in checks if state[c.name]["alerted"]} == first
    # the next run sends exactly what is pending
    nxt, st2 = health.plan(checks, state, now=NOW + 600)
    assert {n for it in nxt for n in it["names"]} == {c.name for c in checks} - first
    assert st2


class FakeOutbox:
    """The shared outbox as zoe_health sees it: at most one "health" entry (a later deliver() REPLACES its text, exactly
    as the real outbox does) and the delivered-digest record its retries leave behind."""

    def __init__(self):
        self.entry = None              # the undelivered text the outbox holds
        self.delivered: dict = {}
        self.received: list[str] = []  # everything the owner actually got, in order
        self.received_at: list = []    # (text, when it was composed, when it arrived) for each of those
        self.overwrites = 0

    def status(self):
        return {"pending_codes": ["health"] if self.entry is not None else [], "delivered": dict(self.delivered)}

    def raise_(self, text, outcome, stored=True):
        if self.entry is not None:
            self.overwrites += 1       # the bug class: an undelivered earlier message replaced by a later one
        if outcome in ("delivered", "uncertain"):
            self.entry = None
            self.received.append(text)
            self.received_at.append((text, self.now, self.now))
            self.delivered = {"health": {"digest": clw.text_digest(text[:clw.MAX_TEXT]), "ts": self.now}}
        elif outcome == "queued" or (outcome == "failed" and stored):
            self.entry, self.entry_at = text, self.now
        return outcome

    def retry_delivers(self, now):
        self.received.append(self.entry)
        self.received_at.append((self.entry, self.entry_at, now))
        self.delivered = {"health": {"digest": clw.text_digest(self.entry), "ts": now}}
        self.entry = None

    def gives_up(self):
        self.entry = None              # left the outbox WITHOUT being delivered: no delivered record


def _cycle(checks, state, now, outcomes, box, stored=True, checkpoint=None):
    """One alerting pass with scripted outcomes; returns (state, texts delivered by this pass, attempted texts, held)."""
    tried: list[str] = []
    it = iter(outcomes)
    box.now = now

    def deliver(text):
        tried.append(text)
        return box.raise_(text, next(it), stored)
    st, sent, _ok, held = health.run_cycle(checks, state, now, deliver=deliver, outbox=box.status, checkpoint=checkpoint)
    return st, sent, tried, held


def test_a_queued_batch_is_never_marked_told_nor_overwritten_and_lands_exactly_once():
    checks = _every_check_failing()
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    # run 2: the first message is only QUEUED in the outbox
    st, sent, tried, held = _cycle(checks, st, NOW + 300, ["queued"], box)
    assert len(tried) == 1 and sent == [] and not held
    q = st[health.QUEUED_KEY]["after"]
    assert q and all(not st[n]["alerted"] for n in q), "queued is not delivered: nothing in it is marked told"
    # run 3: new failure appears while the batch is still queued; nothing may be sent over the queued entry
    extra = C("extra-check", False, "x", code="failing")
    st3, sent, tried, held = _cycle(checks + [extra], st, NOW + 600, [], box)
    assert held and tried == [] and sent == [], "held: no new message"
    assert st3["extra-check"]["fails"] == 1, "but every check is still counted"
    assert all(not st3[n]["alerted"] for n in q) and st3[health.QUEUED_KEY] == st[health.QUEUED_KEY]
    # the outbox's own retries deliver the queued message; the next run releases it and sends only what is left
    box.retry_delivers(NOW + 700)
    st4, sent, tried, held = _cycle(checks + [extra], st3, NOW + 900, ["delivered"] * 4, box)
    assert not held and health.QUEUED_KEY not in st4
    assert all(st4[n]["alerted"] for n in q), "marked told only once its message was delivered"
    # nothing queued is lost, nothing is said twice, nothing was overwritten
    for c in checks:
        assert sum(health.words(c)["headline"] in m for m in box.received) == 1, c.name
    assert box.overwrites == 0
    assert st4["extra-check"]["fails"] == 2 and st4["extra-check"]["alerted"]   # counted while held, told on resuming
    assert all(len(m) <= health.MSG_LIMIT for m in box.received)


def test_a_queued_batch_that_is_delivered_on_the_retry_run_goes_through():
    checks = _every_check_failing()
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    st, _s, tried, _h = _cycle(checks, st, NOW + 300, ["queued"], box)
    first = tried[0]
    box.retry_delivers(NOW + 400)                              # drained by the outbox's retry
    st, sent, tried, held = _cycle(checks, st, NOW + 600, ["delivered"] * 4, box)
    assert not held and first not in sent
    assert all(st[c.name]["alerted"] for c in checks if health.words(c)["headline"] in first + "\n".join(sent))
    assert sum(health.words(c)["headline"] in first + "\n".join(sent) for c in checks) == len(checks)


def test_a_queued_message_that_left_the_outbox_undelivered_is_said_again():
    """Review PRRT_kwDOPZpkks634tvj / the "dropped queued alerts count as delivered" note: an entry that leaves the
    outbox by GIVING UP (or pushed out of a full outbox) was never handed over, so its checks are not told. The old
    resolve_queued marked them told as soon as the entry was gone."""
    checks = _every_check_failing()
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    st, _s, tried, _h = _cycle(checks, st, NOW + 300, ["queued"], box)
    parked = set(st[health.QUEUED_KEY]["after"])
    box.gives_up()
    st, sent, tried, held = _cycle(checks, st, NOW + 600, ["delivered"] * 4, box)
    assert not held and health.QUEUED_KEY not in st
    assert parked <= {n for t in sent for c in checks if health.words(c)["headline"] in t for n in [c.name]}, \
        "the given-up message's checks are said again"
    assert all(st[c.name]["alerted"] for c in checks)
    # a delivered record of a DIFFERENT text (an older message) proves nothing either
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    st, _s, _t, _h = _cycle(checks, st, NOW + 300, ["queued"], box)
    box.entry, box.delivered = None, {"health": {"digest": clw.text_digest("an older message"), "ts": NOW + 400}}
    st2, _h2 = health.resolve_queued(st, box.status)
    assert not any(st2[n]["alerted"] for n in parked)


def test_a_failed_send_still_held_by_the_outbox_is_never_overwritten():
    """deliver() can report "failed" after the entry was already stored (the outcome write failed): the entry is still
    in the outbox and a drain will send it. The next run must wait, not send a new message over it."""
    checks = _every_check_failing()
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    st, _s, tried, _h = _cycle(checks, st, NOW + 300, ["failed"], box, stored=True)
    assert health.QUEUED_KEY in st and not any(st[n]["alerted"] for n in st[health.QUEUED_KEY]["after"])
    st2, sent, tried2, held = _cycle(checks, st, NOW + 600, ["delivered"] * 4, box)
    assert held and tried2 == [] and box.overwrites == 0
    # a failure that never reached the outbox holds nothing: the next run simply says it again
    _, st = health.plan(checks, {}, now=NOW)
    box = FakeOutbox()
    st, _s, _t, _h = _cycle(checks, st, NOW + 300, ["failed"], box, stored=False)
    assert health.QUEUED_KEY not in st


def test_the_digest_matches_the_outbox_and_the_real_outbox_proves_delivery(tmp_path, monkeypatch):
    """End to end through the REAL outbox (a temp file): queued, then delivered by a drain = told; queued, then given up
    after 7 days = not told."""
    monkeypatch.setattr(clw, "OUTBOX_PATH", str(tmp_path / "alert-outbox.json"))
    assert health.text_digest("x" * 1500) == clw.text_digest("x" * 1000)
    quiet = {"sleep": lambda _s: None, "log": lambda _l: None}
    checks = _every_check_failing()[:2]
    for ending, told in (("drain", True), ("give_up", False)):
        (tmp_path / "alert-outbox.json").unlink(missing_ok=True)
        _, st = health.plan(checks, {}, now=NOW)
        st, _s, _ok, _h = health.run_cycle(
            checks, st, NOW + 300, outbox=clw.outbox_status,
            deliver=lambda t: clw.deliver("health", t, transport=lambda _x: "network", now=NOW + 300, **quiet)[0])
        q = st[health.QUEUED_KEY]
        if ending == "drain":
            clw.drain(transport=lambda _x: "delivered", now=NOW + 3600, **quiet)
        else:
            clw.drain(transport=lambda _x: "network", now=NOW + clw.GIVE_UP_S + 3600, **quiet)
        assert clw.outbox_status()["pending_codes"] == []
        st2, held = health.resolve_queued(st, clw.outbox_status)
        assert not held and all(bool(st2[n]["alerted"]) is told for n in q["after"]), ending


def _long_list_check(name, n):
    unit = "zoe-job-{}.service" if name == "failed units" else "zoe-helper-{}"
    return C(name, False, "x", code=", ".join(unit.format(i) for i in range(n)))


@pytest.mark.parametrize("name", ["containers", "failed units"])
def test_a_list_too_long_for_four_messages_is_shortened_told_once_and_never_resent(name):
    """Round-4 blocker (and review PRRT_kwDOPZpkks632bnf): an item bigger than the four-message cap could never finish -
    every run re-sent its first pieces and the check stayed pending forever. A long list now shows the first
    LIST_NAMES_SHOWN names and a count, so the alert is ONE message, delivered whole and told."""
    check = _long_list_check(name, 400)
    assert len(check.code) > health.MSG_LIMIT * health.MAX_MESSAGES
    box = FakeOutbox()
    st, *_ = _cycle([check], {}, NOW, [], box)
    st, sent, tried, _h = _cycle([check], st, NOW + 300, ["delivered"] * 8, box)
    shown = health.LIST_NAMES_SHOWN
    assert len(sent) == 1 and len(sent[0]) <= health.MSG_LIMIT, [len(m) for m in sent]
    assert f"and {400 - shown} more (400 in all)" in sent[0] and health.SHORTENED not in sent[0]
    assert st[name]["alerted"]
    st, sent, tried, _h = _cycle([check], st, NOW + 600, ["delivered"] * 8, box)
    assert tried == [], "a second run sends nothing"


def test_an_item_still_too_long_after_shortening_is_cut_visibly_and_told(monkeypatch):
    """The guard: if an item somehow still exceeds one message, it is cut to fit with a plain "(shortened)" marker and
    told - never left pending forever."""
    monkeypatch.setattr(health, "LIST_NAMES_SHOWN", 10 ** 6, raising=False)    # shortening does not help here
    check = _long_list_check("containers", 400)
    box = FakeOutbox()
    st, *_ = _cycle([check], {}, NOW, [], box)
    st, sent, _t, _h = _cycle([check], st, NOW + 300, ["delivered"] * 8, box)
    assert len(sent) == 1 and len(sent[0]) == health.MSG_LIMIT and sent[0].endswith("(shortened)")
    assert sent[0].startswith("One of my background helpers is unwell.") and st["containers"]["alerted"]
    _st, sent, tried, _h = _cycle([check], st, NOW + 600, ["delivered"] * 8, box)
    assert tried == []


def test_several_dropping_out_summaries_at_once_fit_the_limit():
    """The reviewer's case: three checks start "keeps dropping out" in the same run (about 1,126 characters together)."""
    names = ["kokoro-tts :10201", "functiongemma-router :11436", "llama-server :11434"]
    st: dict = {}
    for b in (0, 3600):
        for tt, ok in ((0, False), (300, False), (600, True)):
            _, st = health.plan([C(n, ok, "x", code="no-answer") for n in names], st, now=b + tt)
    _, st = health.plan([C(n, False, "x", code="no-answer") for n in names], st, now=4 * H)
    items, new = health.plan([C(n, False, "x", code="no-answer") for n in names], st, now=4 * H + 300)
    assert [i["kind"] for i in items] == ["flap"] * 3
    assert len("\n\n".join(i["text"] for i in items)) > health.MSG_LIMIT
    sent: list[str] = []
    state, _g, ok = health.send_run(items, st, new, deliver=lambda m: sent.append(m) or "delivered")
    assert ok and all(len(m) <= health.MSG_LIMIT for m in sent)
    assert all(state[n]["flap"] for n in names)


def test_an_already_dropping_out_service_still_gets_the_planned_window_guidance():
    """Review PRRT_kwDOPZpkks635W6X: the long-drop line of an already-dropping-out speech service ignored the overrun and
    said it would restart by itself; a service stopped for a planned window may need starting by hand."""
    k = "kokoro-tts :10201"
    st, _sent, rec = _steady_run(0.5, 0)
    assert st[k]["flap"]
    over = {"kind": "deploy", "until": rec + 300}
    told: list[str] = []
    t = rec + 600
    while t <= rec + 600 + 2 * H:
        lines, st = health.transitions([C(k, False, "x", code="no-answer", overrun=over)], st, now=t)
        told += lines
        t += 300
    (long_line,) = told
    assert long_line.startswith("I've lost my voice. This drop has lasted 60 minutes, longer than the earlier ones.")
    assert "The planned update window ended" in long_line and health.TODO_OVERRUN in long_line
    assert health.TODO_SELF not in long_line and long_line.endswith("(kokoro-tts: no-answer, window overran)")
    # the "keeps dropping out" summary itself, when its third drop is an overrun, carries the guidance too
    _sent, st = _replay(SAMPLE[:2], end=6 * H - 300)
    lines: list[str] = []
    for t in (6 * H, 6 * H + 300):
        out, st = health.transitions([C(k, False, "x", code="no-answer", overrun={"kind": "test", "until": 6 * H - 60})],
                                     st, now=t)
        lines += out
    assert len(lines) == 1 and "keeps dropping out" in lines[0]
    assert health.TODO_OVERRUN in lines[0] and "window overran" in lines[0]


def test_while_a_message_is_held_every_check_is_still_counted_and_told_when_sending_resumes():
    """Round-3 blocker 1: a held run used to freeze ALL state, so a database outage that began and ended while an
    unrelated message sat in the outbox was never recorded nor reported. Now only sends are held."""
    k = "kokoro-tts :10201"
    voice_down = C(k, False, "x", code="no-answer")
    db = {False: C("postgres", False, "x", code="not-ready"), True: C("postgres", True, "x")}
    for db_back in (True, False):
        box = FakeOutbox()
        _, st = health.plan([voice_down], {}, now=NOW)
        st, _s, _t, _h = _cycle([voice_down], st, NOW + 300, ["queued"], box)          # the voice alert is held
        for i, ok in enumerate((False, False, db_back)):                               # three held runs
            st, sent, tried, held = _cycle([voice_down, db[ok]], st, NOW + 600 + 300 * i, [], box)
            assert held and tried == []
        box.retry_delivers(NOW + 1400)
        st, sent, _t, held = _cycle([voice_down, db[db_back]], st, NOW + 1500, ["delivered"] * 4, box)
        assert not held and box.overwrites == 0
        said = "\n".join(box.received)
        assert "I've lost my voice." in said
        if db_back:   # began and ended while held: its recovery is still reported, with how long it lasted
            assert "I can reach my memory again. It was out for 10 minutes." in said
            assert st["postgres"]["fails"] == 0 and not st["postgres"].get("owed")
        else:         # still out when sending resumes: told then, counted from its real start
            assert "I can't reach my memory." in said and "It stopped about 15 minutes ago" in said
            assert st["postgres"]["alerted"]


def test_a_planned_window_does_not_wipe_an_outage_whose_alert_never_got_through():
    """A real outage whose alert failed to send is OWED. A planned window opening after it used to clear its start and
    incident, so afterwards only a bare "back" went out. Now the owed outage survives the window and its recovery says
    how long it was out. CONTROL: a drop that was never owed still starts afresh in the window (no message at all)."""
    k = "kokoro-tts :10201"
    skipped = C(k, True, "skipped: planned test window", skipped=True)
    owed = {k: {"fails": 2, "alerted": False, "owed": True, "since": NOW - 600, "incidents": [[NOW - 600, None, False]]}}
    items, st = health.plan([skipped], owed, now=NOW)
    assert items == [] and st[k]["owed"] and st[k]["since"] == NOW - 600 and st[k]["incidents"]
    items, st = health.plan([C(k, True, "ok")], st, now=NOW + 600)
    said = "\n".join(i["text"] for i in items)
    assert "It was out for 20 minutes" in said, said
    plain = {k: {"fails": 1, "alerted": False, "since": NOW - 300, "incidents": [[NOW - 300, None, False]]}}
    items, st = health.plan([skipped], plain, now=NOW)
    assert items == [] and st[k]["since"] is None and st[k]["fails"] == 0
    items, st = health.plan([C(k, True, "ok")], st, now=NOW + 600)
    assert items == []


def test_outages_the_owner_never_heard_about_do_not_start_dropping_out():
    """Round-3 blocker 2: an incident was recorded before its alert was delivered and kept when the alert failed, so two
    lost alerts plus a third outage went straight to "keeps dropping out" suppression. Now an incident counts toward
    the threshold only once its alert was delivered."""
    k = "kokoro-tts :10201"
    box = FakeOutbox()
    st: dict = {}
    for b in (0, H):                                                    # two outages whose alerts never got through
        for tt, ok in ((0, False), (300, False), (600, True), (900, True)):
            st, *_ = _cycle([C(k, ok, "x", code="ok" if ok else "no-answer")], st, NOW + b + tt, ["failed"] * 4, box,
                            stored=False)
    assert box.received == []
    for tt in (0, 300):                                                 # the third outage, now delivered
        st, *_ = _cycle([C(k, False, "x", code="no-answer")], st, NOW + 2 * H + tt, ["delivered"] * 4, box)
    assert len(box.received) == 1 and box.received[0].startswith("I've lost my voice."), box.received
    assert not st[k].get("flap"), "never heard about the earlier two: no suppression"
    # positive control: when the earlier two WERE delivered, the third is the dropping-out summary
    box, st = FakeOutbox(), {}
    for b in (0, H):
        for tt, ok in ((0, False), (300, False), (600, True)):
            st, *_ = _cycle([C(k, ok, "x", code="ok" if ok else "no-answer")], st, NOW + b + tt, ["delivered"] * 4, box)
    for tt in (0, 300):
        st, *_ = _cycle([C(k, False, "x", code="no-answer")], st, NOW + 2 * H + tt, ["delivered"] * 4, box)
    assert "keeps dropping out" in box.received[-1] and st[k]["flap"]


# ── THE INVARIANT: no check is marked told unless every piece of text carrying its news reached the owner whole ──────

def _cap(t: str) -> str:
    return t[:1].upper() + t[1:]


def _told(s: dict) -> bool:
    return bool(s.get("alerted") or s.get("flap"))


def _norm(t: str) -> str:
    return re.sub(r"\s", "", t)


@pytest.mark.parametrize("seed", range(6))
def test_no_check_is_marked_told_unless_its_whole_text_was_delivered(seed):
    """Randomised runs: checks drop, recover and flap (one with a code long enough to need splitting); every send is
    delivered / uncertain / queued / failed (stored or not) / gave up; between runs the outbox delivers or gives up what
    it holds. After every run: anything newly told (an outage or a dropping-out summary) and every recovery that was
    cleared has its WHOLE item text among what the owner received, no received message is over the limit, and no
    undelivered message was ever overwritten. Against the ground truth of the outages themselves: (a) no outage is
    lost - once sending is healthy again, every outage that began outside dropping-out mode was heard about (its alert,
    its recovery, or the dropping-out summary), held runs included; (b) a "keeps dropping out" summary is only ever
    received after the owner heard about at least FLAP_COUNT - 1 earlier outages in the window."""
    import random
    rnd = random.Random(seed)
    checks = [("kokoro-tts :10201", "no-answer"), ("postgres", "not-ready"), ("memory", "300 MB free"),
              ("containers", ", ".join(f"helper-{i}" for i in range(140))),
              ("failed units", ", ".join(f"zoe-job-{i}.service" for i in range(400)))]   # far past 4 messages
    down = {n: False for n, _c in checks}
    box = FakeOutbox()
    st: dict = {}
    parked_texts: dict = {}
    outages: dict = {n: [] for n in down}       # ground truth: [start, end, dropping-out mode at its start]
    cur: dict = {n: None for n in down}
    for step in range(430):
        now = NOW + 300 * step
        box.now = now
        quiet = step >= 400                      # the tail: everything healthy and every send delivered
        if box.entry is not None and quiet:
            box.retry_delivers(now - 1)
        elif box.entry is not None:
            r = rnd.random()
            if r < 0.4:
                box.retry_delivers(now - 1)
            elif r < 0.55:
                box.gives_up()
        for n in down:
            if quiet:
                down[n] = False
            elif rnd.random() < 0.25:
                down[n] = not down[n]
            if down[n]:
                cur[n] = [cur[n][0], now, cur[n][2]] if cur[n] else [now, now, bool(st.get(n, {}).get("flap"))]
            elif cur[n]:
                if cur[n][1] > cur[n][0]:        # two failing runs or more: an outage
                    outages[n].append(cur[n])
                cur[n] = None
        cs = [C(n, not down[n], "x", code=code if down[n] else "ok") for n, code in checks]
        before = st
        resolved, held = health.resolve_queued(before, box.status)
        items = [] if held else health.plan(cs, resolved, now)[0]
        outcomes = iter("delivered" if quiet else rnd.choice(["delivered", "uncertain", "queued", "failed", "gave_up",
                                                              "delivered"]) for _ in range(10))
        stored = rnd.random() < 0.5
        st, _s, _ok, _h = health.run_cycle(cs, before, now, outbox=box.status,
                                           deliver=lambda t: box.raise_(t, next(outcomes), stored))
        got = _norm("".join(box.received))
        released = set() if held else set((before.get(health.QUEUED_KEY) or {}).get("after") or {})
        for n, _c in checks:
            b, a = before.get(n, {}), st.get(n, {})
            if (_told(a) and not _told(b)) or (b.get("alerted") and a.get("alerted") is False):
                via_queue = n in released and resolved.get(n) != b      # its parked message was confirmed delivered
                texts = parked_texts.get(n, []) if via_queue else [i["text"] for i in items if n in i["names"]]
                assert texts, (seed, step, n)
                assert all(_norm(t) in got for t in texts), (seed, step, n)
        if st.get(health.QUEUED_KEY) and st.get(health.QUEUED_KEY) != before.get(health.QUEUED_KEY):
            parked_texts = {n: [i["text"] for i in items if n in i["names"]] for n in st[health.QUEUED_KEY]["after"]}
        assert all(len(m) <= health.MSG_LIMIT for m in box.received)
        assert box.overwrites == 0, (seed, step)
    assert box.entry is None
    # nothing repeats forever: long before the end of the healthy tail every piece of news has gone out once (a "stayed
    # steady" line may still come, 6 h after a last recovery)
    late = [t for t, _ct, rt in box.received_at if rt >= NOW + 300 * 415 and "stayed steady" not in t]
    assert late == [], (seed, late)
    for n, code in checks:
        w = health.words(C(n, False, "x", code=code))
        flap_said = f"{_cap(w['noun'])} keeps dropping out"

        def heard(o, until, about=(w["headline"],)):
            return any(o[0] <= ct <= until and any(a in t for a in about) for t, ct, _rt in box.received_at)

        def believes_down(at):     # the owner's view: the last thing they heard about this check said it was out
            # (a "keeps dropping out" summary is not "out": it says drops will only be told past an hour)
            said = [w["headline"] in t and w["back"][:-1] not in t for t, _ct, rt in box.received_at if rt <= at
                    and any(a in t for a in (w["headline"], w["back"][:-1], flap_said))]
            return bool(said) and said[-1]
        # (b) suppression begins only after the owner heard about the earlier outages
        for t, ct, _rt in box.received_at:
            if flap_said in t:
                earlier = [o for o in outages[n] if ct - health.FLAP_WINDOW_S <= o[0] < ct and o[1] < ct]
                assert sum(heard(o, o[1]) for o in earlier) >= health.FLAP_COUNT - 1, (seed, n, ct)
        # (a) nothing lost: every outage outside dropping-out mode was heard about (by the end of the next one, when the
        # two merged into one longer outage) or the owner already believed it was out; and at the end, all healthy and
        # delivered, the owner believes every check is back
        # Outages with no recovery line RECEIVED between them are one episode (back before its recovery was told, then
        # out again = one longer outage); each episode must be heard of before the next one begins.
        episodes: list = []
        for o in (o for o in outages[n] if not o[2]):
            back_between = episodes and any(w["back"][:-1] in t and episodes[-1][1] < rt <= o[0]
                                            for t, _ct, rt in box.received_at)
            if episodes and not back_between:
                episodes[-1][1] = o[1]
            else:
                episodes.append([o[0], o[1]])
        for k, e in enumerate(episodes):
            until = episodes[k + 1][0] if k + 1 < len(episodes) else float("inf")
            assert heard(e, until, (w["headline"], w["back"][:-1], flap_said)) or believes_down(e[0]), (seed, n, e)
        assert not believes_down(float("inf")), (seed, n)


def test_past_the_message_cap_the_overflow_is_named_and_stays_pending(monkeypatch):
    checks = _every_check_failing()
    before, items, new = _two_runs(checks)
    orig = health.pack
    monkeypatch.setattr(health, "pack", lambda it: orig(it, cap=2))
    sent: list[str] = []
    state, got, ok = health.send_run(items, before, new, deliver=lambda t: sent.append(t) or "delivered")
    assert not ok and len(sent) == 2 and all(len(m) <= health.MSG_LIMIT for m in sent)
    assert re.search(r"And \d+ more to tell you next time: ", sent[-1]) and not _LOG_SHAPE.search(sent[-1])
    pending = [c for c in checks if not state[c.name]["alerted"]]
    assert pending, "the overflow was not marked as told"
    for c in pending:                                   # each pending one is named in the summary, and told next run
        assert health.words(c)["noun"] in sent[-1]
    for c in checks:
        if state[c.name]["alerted"]:
            assert health.words(c)["headline"] in "\n".join(sent)
    nxt, _ = health.plan(checks, state, now=NOW + 600)
    assert {n for it in nxt for n in it["names"]} == {c.name for c in pending}


def test_the_reviewers_120_failed_units_are_told_in_one_message_and_never_resent():
    """Review PRRT (P1, 120 failed units): an alert bigger than the per-run cap used to re-send its first pieces every run
    and never finish. It is one message now, told, and the next run sends nothing."""
    check = _long_list_check("failed units", 120)
    box = FakeOutbox()
    st, *_ = _cycle([check], {}, NOW, [], box)
    st, sent, tried, _h = _cycle([check], st, NOW + 300, ["delivered"] * 8, box)
    assert len(tried) == 1 and sent == tried and len(sent[0]) <= health.MSG_LIMIT
    assert "and 112 more (120 in all)" in sent[0] and st["failed units"]["alerted"]
    st, sent, tried, _h = _cycle([check], st, NOW + 600, ["delivered"] * 8, box)
    assert tried == []


def test_news_past_the_cap_continues_next_run_until_done_and_nothing_is_said_twice(monkeypatch):
    """The overflow carries on where the last run stopped: every check's alert goes out exactly once, in a bounded
    number of runs, and a delivered piece is never sent again."""
    checks = _every_check_failing()
    orig = health.pack
    monkeypatch.setattr(health, "pack", lambda it: orig(it, cap=2))
    box = FakeOutbox()
    st, *_ = _cycle(checks, {}, NOW, [], box)
    runs = 0
    for runs in range(1, len(checks) + 2):
        st, sent, tried, _h = _cycle(checks, st, NOW + 300 * runs, ["delivered"] * 8, box)
        if not tried:
            break
    else:
        pytest.fail("the alert never completed")
    assert runs > 2, "the scenario must need more than one run"
    assert len(box.received) == len(set(box.received)), "a delivered message was sent again"
    text = "\n".join(box.received)
    for c in checks:
        assert text.count(health.words(c)["headline"]) == 1, c.name
        assert st[c.name]["alerted"], c.name


def test_a_slow_sender_stops_within_the_budget_and_saves_what_went_out(monkeypatch):
    """Review PRRT (P2): sequential sends could outlast the unit's TimeoutStartSec before the state was saved, so a kill
    re-sent everything. No message starts after the deadline (the rest wait for the next run), and the state is
    checkpointed after each delivered message."""
    checks = _every_check_failing()
    before, items, new = _two_runs(checks)
    msgs, _over = health.pack(items)
    assert len(msgs) >= 3
    clock = [0.0]
    sent: list[str] = []
    saved: list[dict] = []

    def slow(text):                          # each send takes 14 s, as in the review
        clock[0] += 14.0
        sent.append(text)
        return "delivered"
    state, got, ok = health.send_run(items, before, new, deliver=slow, deadline=20.0, clock=lambda: clock[0],
                                     checkpoint=saved.append)
    assert not ok and got == sent == [msgs[0][0], msgs[1][0]], "no message starts once the budget is spent"
    told = {n for _t, m in msgs[:2] for it in m for n in it["names"]}
    assert {c.name for c in checks if state[c.name]["alerted"]} == told
    first = {n for it in msgs[0][1] for n in it["names"]}
    # every send is bracketed by a save: the park BEFORE it (the message handed to the outbox is known), the told state AFTER it
    assert len(saved) == 4 and health.QUEUED_KEY in saved[0] and health.QUEUED_KEY in saved[2]
    assert health.QUEUED_KEY not in saved[1] and health.QUEUED_KEY not in saved[3]
    assert {c.name for c in checks if saved[1][c.name]["alerted"]} == first, \
        "killed after the first send, the saved state already has it told"
    assert {c.name for c in checks if saved[3][c.name]["alerted"]} == told
    nxt, _ = health.plan(checks, state, now=NOW + 600)
    assert {n for it in nxt for n in it["names"]} == {c.name for c in checks} - told
    # the first message always goes, even if the probes alone used up the budget
    clock[0] = 99.0
    sent.clear()
    _s, got, _ok = health.send_run(items, before, new, deliver=slow, deadline=20.0, clock=lambda: clock[0])
    assert got == [msgs[0][0]]


def test_main_saves_the_state_after_each_delivered_message(tmp_path, monkeypatch):
    """A kill between sends keeps what went out: main() hands run_cycle a deadline and the state writer."""
    monkeypatch.setattr(health, "STATE", tmp_path / "state.json")
    got = {}

    def fake_cycle(checks, state, now, **kw):
        got.update(kw)
        kw["checkpoint"]({"x": {"alerted": True}})
        assert json.loads((tmp_path / "state.json").read_text()) == {"x": {"alerted": True}}
        return {"x": {"alerted": True}}, [], True, False
    monkeypatch.setattr(health, "run_cycle", fake_cycle)
    monkeypatch.setattr(health, "probe", lambda **_k: [])
    monkeypatch.setattr(health, "alerting_check", lambda: C("owner alerts", True, "ok"))
    monkeypatch.setattr(health, "read_planned_window", lambda now: (None, None, ""))
    health.main([])
    assert got["deadline"] <= time.monotonic() + health.SEND_BUDGET_S and got["checkpoint"] is health._save_state


def test_a_recovery_that_was_not_delivered_is_said_again():
    k = "kokoro-tts :10201"
    down = C(k, False, "x", code="no-answer")
    _, st = health.plan([down], {}, now=NOW)
    items, st = health.plan([down], st, now=NOW + 300)
    st, _s, _ok = health.send_run(items, {}, st, deliver=lambda t: "delivered")
    items, after = health.plan([C(k, True, "x")], st, now=NOW + 900)
    kept, _s, ok = health.send_run(items, st, after, deliver=lambda t: "failed")
    assert not ok and kept[k]["alerted"] is True
    items, _ = health.plan([C(k, True, "x")], kept, now=NOW + 1200)
    assert [i["text"] for i in items] == ["My voice is back. It was out for 20 minutes."]


def test_a_planned_skip_forgets_an_untold_drop_so_the_long_drop_alert_ignores_planned_downtime():
    k = "kokoro-tts :10201"
    sent, st = _replay([(1.5 * H, 15), (5 * H + 600, 20), (6 * H, 300)], end=6 * H + 900)
    s = st[k]
    assert s["flap"] and not s["alerted"] and s["fails"] >= 2 and s["since"] is not None
    for t in (6 * H + 1200, 6 * H + 3000, 6 * H + 4800):          # a planned window covers the speech outage
        lines, st = health.transitions([C(k, True, "skipped", skipped=True)], st, now=t)
        assert lines == []
    assert st[k]["fails"] == 0 and st[k]["since"] is None
    assert not any(i[1] is None for i in st[k]["incidents"]), "the planned drop is not left open as a dropout"
    for t in (6 * H + 5100, 6 * H + 5400):                         # failing again after the window: a fresh, short drop
        lines, st = health.transitions([C(k, False, "x", code="no-answer")], st, now=t)
        assert lines == [], "planned downtime must not count toward 'a drop that lasted more than an hour'"


# ── the writer ───────────────────────────────────────────────────────────────────────────────────────────────────

def _writer(tmp_path, *args):
    env = {**os.environ, "MAINTENANCE_WINDOW_DIR": str(tmp_path / "mw")}
    return subprocess.run(["bash", str(WRITER), *args], capture_output=True, text=True, env=env, timeout=20)


def test_the_writer_opens_and_closes_a_window_the_health_check_honours(tmp_path):
    t0 = time.time()
    r = _writer(tmp_path, "open", "test", "15")
    assert r.returncode == 0, r.stderr
    marker = tmp_path / "mw" / "OPEN"
    body = json.loads(marker.read_text())
    assert set(body) == {"until", "kind"} and body["kind"] == "test"
    assert t0 + 900 - 5 <= body["until"] <= time.time() + 900 and int(r.stdout) == body["until"]
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert [p.name for p in marker.parent.iterdir()] == ["OPEN"], "no temp file left behind"
    w, _over, _note = health.read_planned_window(time.time(), marker)
    assert w == {"kind": "test", "until": float(body["until"])}
    assert _writer(tmp_path, "close").returncode == 0 and not marker.exists()
    assert _writer(tmp_path, "close").returncode == 0                   # closing twice is fine


@pytest.mark.parametrize("args", [("open", "test", "121"), ("open", "test", "0"), ("open", "party", "10"),
                                  ("open", "test", "ten"), ("open", "test"), ("bogus",), ()])
def test_the_writer_refuses_too_long_or_malformed(tmp_path, args):
    r = _writer(tmp_path, *args)
    assert r.returncode == 2 and not (tmp_path / "mw" / "OPEN").exists()
    assert _writer(tmp_path, "open", "replay", "120").returncode == 0      # exactly the bound is allowed


# ── the crash-loop watch speaks the same way ─────────────────────────────────────────────────────────────────────

def test_crash_loop_watch_words():
    assert clw.loop_text("kokoro-tts.service", 6, "in the last 15 minutes", 40, "activating") == (
        "🔴 I've lost my voice. I can still hear you and answer on screen, but I can't speak. It keeps crashing and "
        "restarting: 6 times in the last 15 minutes. It is still trying by itself; I'll tell you when it is steady "
        "again. (kokoro-tts.service crash-looping, 40 restarts in all, activating)")
    assert clw.recovery_text("kokoro-tts.service", 40) == (
        "🟢 My voice is back. It has stopped crashing. (kokoro-tts.service recovered, 40 restarts in all)")
    assert clw.loop_text("zoe-data.service", 37, "since I last checked", 37, "activating") == (
        "🔴 I'm not reachable at all. Nothing that talks to me (the panel, the app, chat) can get an answer. I keep "
        "crashing and restarting: 37 times since I last checked. I am still trying by myself; I'll tell you when I am "
        "steady again. (zoe-data.service crash-looping, 37 restarts in all, activating)")
    assert clw.recovery_text("zoe-data.service", 37) == (
        "🟢 I'm reachable again. I have stopped crashing. (zoe-data.service recovered, 37 restarts in all)")
    for unit in clw.OTHER_UNITS:
        assert clw.plain_words(unit) is not clw._GENERIC_WORDS, unit


# ── the guard: no message reads like a log ───────────────────────────────────────────────────────────────────────

_LOG_SHAPE = re.compile(r":\d{2,5}\b|\b(?:8000|11434|3579|10201|11436)\b|\b[A-Z][A-Za-z]*(?:Error|Exception|Expired)\b"
                        r"|DOWN|HTTP \d{3}|/home/|~/|journalctl|ActiveState=|\brc=")


def _all_messages() -> list[str]:
    out = []
    for name, code, _d, _b in EXPECTED:
        _f, alert, back = _episode(name, code)
        out += alert + back
    trio = [C(n, False, "x", code=c) for n, c, _d, _b in EXPECTED[:6]]
    _, st = health.transitions(trio, {}, now=0.0)
    out += health.transitions(trio, st, now=300.0)[0]
    out += [ln for _t, lines in _replay(SAMPLE, end=19 * H)[0] for ln in lines]
    out += [ln for _t, lines in _replay(SAMPLE[:3] + [(8 * H, 90)], end=10 * H)[0] for ln in lines]
    over = C("kokoro-tts :10201", False, "URLError", code="no-answer", overrun={"kind": "replay", "until": NOW})
    _, st = health.transitions([over], {}, now=NOW + 300)
    out += health.transitions([over], st, now=NOW + 600)[0]
    for unit in (clw.UNIT,) + clw.OTHER_UNITS:
        out += [clw.loop_text(unit, 6, "in the last 15 minutes", 40, "activating"), clw.recovery_text(unit, 40)]
    return out


def test_no_message_reads_like_a_log():
    msgs = _all_messages()
    assert len(msgs) > 40
    bad = [m for m in msgs if _LOG_SHAPE.search(m)]
    assert bad == []
    # the first sentence never names a unit or service
    units = [u.removesuffix(".service") for u in (clw.UNIT,) + clw.OTHER_UNITS] + list(health.SPINE)
    for m in msgs:
        head = m.split(". ")[0]
        assert not any(u in head for u in units), m


def test_the_guard_catches_the_old_messages():
    """Negative control: the strings the owner actually received trip the guard."""
    for old in ("Zoe health: DOWN: kokoro-tts :10201 (URLError)", "Zoe health: recovered: kokoro-tts :10201 (HTTP 200)",
                "DOWN: memory (MemAvailable 821 MB)", "Check: journalctl --user -u zoe-data / ~/.zoe-logs/x.log"):
        assert _LOG_SHAPE.search(old), old


def test_a_recovery_that_lands_late_closes_its_outage_so_one_new_failure_is_not_the_old_outage():
    """Review PRRT_kwDOPZpkks7EhJOz: the recovery is QUEUED, delivered between runs, and the next probe fails once. The old
    outage was closed by its recovery, so one failure says nothing (two in a row are needed) and a second starts a NEW
    outage from its own start, not "it stopped 20 minutes ago". Control: with no late recovery the outage simply continues."""
    name = _every_check_failing()[0].name
    down, up = C(name, False, "x", code="failing"), C(name, True, "x")
    box = FakeOutbox()
    st, _s, _t, _h = _cycle([down], {}, NOW, [], box)
    st, sent, _t, _h = _cycle([down], st, NOW + 300, ["delivered"], box)
    assert len(sent) == 1 and st[name]["alerted"]
    st, sent, tried, _h = _cycle([up], st, NOW + 600, ["queued"], box)          # back, but the recovery is only queued
    assert sent == [] and len(tried) == 1
    box.retry_delivers(NOW + 1020)                                              # it lands between runs
    st, sent, tried, held = _cycle([down], st, NOW + 1200, [], box)             # ONE failure after the told recovery
    assert not held and tried == [] and sent == [], "one failure after a told recovery is not an outage yet"
    s = st[name]
    assert s["fails"] == 1 and not s["alerted"] and s["since"] == NOW + 1200
    assert all(i[1] is not None for i in s["incidents"] if i[0] == NOW), "the told outage's incident is closed"
    st, sent, _t, _h = _cycle([down], st, NOW + 1500, ["delivered"], box)       # the second: a NEW outage, from its own start
    assert len(sent) == 1 and st[name]["since"] == NOW + 1200
    assert "20 minutes" not in sent[0] and "25 minutes" not in sent[0]
    assert len(box.received) == 3 and box.overwrites == 0                       # down, recovered, down again


def _two_outages_setup():
    name = _every_check_failing()[0].name
    down, up = C(name, False, "x", code="failing"), C(name, True, "x")
    box = FakeOutbox()
    st, _s, _t, _h = _cycle([down], {}, NOW, [], box)
    st, sent, _t, _h = _cycle([down], st, NOW + 300, ["delivered"], box)          # outage 1: alerted
    st, sent, tried, _h = _cycle([up], st, NOW + 600, ["queued"], box)            # its recovery is only queued
    assert sent == [] and len(tried) == 1
    return name, down, up, box, st


def test_a_second_outage_that_began_and_ended_while_the_recovery_was_held_is_still_told_once():
    """Review blocker (a): the second outage used to be merged into the old one and cleared when the old recovery landed, so
    the owner was never told. Now it keeps its own record and is told once, with its own length (15 minutes, not the first
    outage's 10). Control: with NO second outage the sequence ends silent after the recovery."""
    name, down, up, box, st = _two_outages_setup()
    for t, chk in ((900, down), (1200, down), (1800, up)):                        # the whole second outage, while held
        st, sent, tried, held = _cycle([chk], st, NOW + t, [], box)
        assert held and tried == [] and sent == []
    box.retry_delivers(NOW + 1900)                                                # the first recovery lands
    st, sent, tried, held = _cycle([up], st, NOW + 2100, ["delivered"] * 3, box)
    assert not held and len(sent) == 1 and "15 minutes" in sent[0] and "10 minutes" not in sent[0], sent
    assert len(box.received) == 3 and box.overwrites == 0                         # down, recovered, back again - each once
    assert "10 minutes" in box.received[1]
    s = st[name]
    assert not s["alerted"] and not s.get("owed") and s["fails"] == 0 and "later" not in s
    st, sent, tried, _h = _cycle([up], st, NOW + 2400, [], box)
    assert sent == [] and tried == [] and len(box.received) == 3, "nothing is said twice"
    # control: no second outage
    name, down, up, box, st = _two_outages_setup()
    for t in (900, 1200):
        st, _s, _t, held = _cycle([up], st, NOW + t, [], box)
        assert held
    box.retry_delivers(NOW + 1900)
    st, sent, tried, held = _cycle([up], st, NOW + 2100, [], box)
    assert not held and sent == [] and tried == [] and len(box.received) == 2


def test_a_second_outage_still_going_when_the_old_recovery_lands_is_told_from_its_own_start():
    name, down, up, box, st = _two_outages_setup()
    for t in (900, 1200, 1500):
        st, _s, _t, held = _cycle([down], st, NOW + t, [], box)
        assert held
    box.retry_delivers(NOW + 1600)
    st, sent, tried, held = _cycle([down], st, NOW + 1800, ["delivered"], box)
    assert not held and len(sent) == 1 and "15 minutes" in sent[0], sent       # from ITS start (+900), not the first outage's
    assert st[name]["alerted"] and st[name]["since"] == NOW + 900
    assert len(box.received) == 3 and box.overwrites == 0


def test_a_second_outage_that_ends_on_the_run_the_old_recovery_lands_is_still_told():
    """Review thread PRRT_kwDOPZpkks7EvGwR: recovery queued at minute 10, failures at 15, 20 and 25, the recovery lands at 27,
    healthy at 30. The second outage was promoted untold AND not owed, so the healthy run cleared it unsaid. Now it is owed
    and its recovery is said once, with its own length. Control run: ``_promote_later`` setting owed=False (the old code)
    -> ``sent`` was empty and this failed. Control below: a lone failed probe while held is still a blip, not owed."""
    name, down, up, box, st = _two_outages_setup()
    for t in (900, 1200, 1500):
        st, _s, _t, held = _cycle([down], st, NOW + t, [], box)
        assert held
    box.retry_delivers(NOW + 1620)
    st, sent, tried, held = _cycle([up], st, NOW + 1800, ["delivered"], box)
    assert not held and len(sent) == 1 and "15 minutes" in sent[0], sent
    assert any(i[0] == NOW + 900 and i[1] == NOW + 1800 for i in st[name]["incidents"]), "kept in the incident history"
    st, sent, tried, _h = _cycle([up], st, NOW + 2100, [], box)
    assert sent == [] and tried == [] and len(box.received) == 3 and box.overwrites == 0, "said once"
    # control: one failed probe while held, then healthy when it lands -> nothing
    name, down, up, box, st = _two_outages_setup()
    st, _s, _t, held = _cycle([down], st, NOW + 1500, [], box)
    box.retry_delivers(NOW + 1620)
    st, sent, tried, held = _cycle([up], st, NOW + 1800, [], box)
    assert sent == [] and tried == [] and len(box.received) == 2


def test_a_blip_while_the_recovery_is_held_is_not_an_outage():
    name, down, up, box, st = _two_outages_setup()
    for t, chk in ((900, down), (1200, up)):
        st, _s, _t, held = _cycle([chk], st, NOW + t, [], box)
        assert held
    box.retry_delivers(NOW + 1900)
    st, sent, tried, held = _cycle([up], st, NOW + 2100, [], box)
    assert sent == [] and tried == [] and len(box.received) == 2


def test_a_recovery_that_gives_up_folds_the_later_outages_back_into_the_old_one():
    name, down, up, box, st = _two_outages_setup()
    for t, chk in ((900, down), (1200, down), (1500, up)):
        st, _s, _t, held = _cycle([chk], st, NOW + t, [], box)
    box.gives_up()                                                             # the outbox dropped it, undelivered
    st, sent, tried, held = _cycle([up], st, NOW + 1800, ["delivered"], box)
    assert not held and len(sent) == 1 and "It was out for 25 minutes" in sent[0], sent   # one outage, told once, from its start
    assert len(box.received) == 2 and "later" not in st[name]


class _Killed(BaseException):
    """The run is killed inside deliver(): nothing after the call runs."""


def test_a_run_killed_inside_deliver_leaves_a_parked_message_the_next_run_recognises():
    """Review blocker (b): the state is saved with the message PARKED before it is handed to the outbox. Kill the run after the
    outbox stored the text: the next run (from the SAVED state) holds, then confirms the delivery, the recovery follows, nothing
    is lost or said twice. Control: without the pre-save the next run overwrites the stored entry."""
    def run(presave):
        name = _every_check_failing()[0].name
        down, up = C(name, False, "x", code="failing"), C(name, True, "x")
        box = FakeOutbox()
        st, _s, _t, _h = _cycle([down], {}, NOW, [], box)
        st, _s, _t, _h = _cycle([down], st, NOW + 300, ["delivered"], box)
        disk = [st]                                                            # what is on disk: the last saved state
        box.now = NOW + 600

        def deliver(text):
            box.raise_(text, "queued")                                         # the outbox stores it ...
            raise _Killed()                                                    # ... and the run dies before deliver() returns
        saves = disk.append if presave else (lambda _s: None)
        with pytest.raises(_Killed):
            health.run_cycle([up], st, NOW + 600, deliver=deliver, outbox=box.status, checkpoint=saves)
        st = disk[-1]
        assert box.entry is not None and "recover" not in "".join(box.received)
        return name, up, box, st, presave

    name, up, box, st, _p = run(True)
    assert health.QUEUED_KEY in st and st[name]["alerted"]                     # parked; still pending in the state
    st, sent, tried, held = _cycle([up], st, NOW + 900, [], box)
    assert held and tried == [] and box.overwrites == 0                        # recognised: held, never overwritten
    box.retry_delivers(NOW + 1000)
    st, sent, tried, held = _cycle([up], st, NOW + 1200, [], box)
    assert not held and sent == [] and tried == []
    assert not st[name]["alerted"] and st[name]["since"] is None and health.QUEUED_KEY not in st   # outage closed
    assert len(box.received) == 2 and box.overwrites == 0                      # the recovery follows, once

    name, up, box, st, _p = run(False)                                         # control: no pre-save
    assert health.QUEUED_KEY not in st
    st, sent, tried, held = _cycle([up], st, NOW + 900, ["delivered"], box)
    assert not held and box.overwrites == 1, "without the pre-save the stored entry is overwritten"


def test_a_park_whose_message_never_reached_the_outbox_is_said_again():
    """Killed before the outbox stored anything: the pre-saved park is neither pending nor delivered, so it is dropped and the
    check's news is said again."""
    name = _every_check_failing()[0].name
    down = C(name, False, "x", code="failing")
    box = FakeOutbox()
    st, _s, _t, _h = _cycle([down], {}, NOW, [], box)
    disk = [st]

    def deliver(text):
        raise _Killed()
    box.now = NOW + 300
    with pytest.raises(_Killed):
        health.run_cycle([down], st, NOW + 300, deliver=deliver, outbox=box.status, checkpoint=disk.append)
    st = disk[-1]
    assert health.QUEUED_KEY in st and not st[name]["alerted"]
    st, sent, tried, held = _cycle([down], st, NOW + 600, ["delivered"], box)
    assert not held and len(sent) == 1 and st[name]["alerted"] and len(box.received) == 1
