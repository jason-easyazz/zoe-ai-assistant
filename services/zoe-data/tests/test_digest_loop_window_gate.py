"""The 03:00 zoe-data digest loop skips ONLY its digest when tonight's night-window report says the window's digest finished; it fails open on any doubt.

Temp dirs only; synthetic reports; no model, no DB.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import threading

import pytest

import memory_digest
import memory_metrics
from routers import system

pytestmark = pytest.mark.ci_safe

NOW = dt.datetime(2026, 12, 14, 3, 0, 0)       # 03:00 local on the night of the report below


def _report(tmp_path, *, name="2026-12-14.json", mode="night", started="2026-12-14T02:30:00", digest_status="ok", jobs=None):
    data = {"mode": mode, "started": started, "jobs": jobs if jobs is not None else [{"name": "digest", "backend": "12B", "status": digest_status}]}
    (tmp_path / name).write_text(json.dumps(data))


def test_finished_digest_tonight_is_seen(tmp_path):
    _report(tmp_path)
    assert memory_digest.window_digest_finished(NOW, tmp_path) is True


def test_an_idle_digest_counts_as_finished(tmp_path):
    _report(tmp_path, digest_status="idle")
    assert memory_digest.window_digest_finished(NOW, tmp_path) is True


def test_an_evening_report_dated_the_day_before_is_tonight(tmp_path):
    _report(tmp_path, name="2026-12-13.json", started="2026-12-13T23:40:00")
    assert memory_digest.window_digest_finished(NOW, tmp_path) is True


@pytest.mark.parametrize("kw", [
    {"digest_status": "failed"},
    {"digest_status": "timeout"},
    {"jobs": []},
    {"jobs": [{"name": "dreaming", "backend": "12B", "status": "ok"}]},
    {"mode": "trial"},
    {"started": "2026-12-13T02:30:00", "name": "2026-12-14.json"},        # last night's window, a stale file
    {"started": "2026-12-14T05:00:00"},                                   # dated after now
    {"started": "not a time"},
])
def test_any_doubt_runs_the_digest(tmp_path, kw):
    _report(tmp_path, **kw)
    assert memory_digest.window_digest_finished(NOW, tmp_path) is False


def test_missing_dir_malformed_json_and_non_dict_run_the_digest(tmp_path):
    assert memory_digest.window_digest_finished(NOW, tmp_path / "nope") is False
    (tmp_path / "2026-12-14.json").write_text("{not json")
    assert memory_digest.window_digest_finished(NOW, tmp_path) is False
    (tmp_path / "2026-12-14.json").write_text("[1, 2]")
    assert memory_digest.window_digest_finished(NOW, tmp_path) is False


def _drive(monkeypatch, finished: bool):
    calls = []

    async def fake_pass(db=None):
        calls.append("digest")
        return {"results": [], "input_seen": False, "newest_turn_age_hours": None}

    async def fake_notice():
        calls.append("notice")
        return {}

    async def fake_measure():
        calls.append("measure")
        return {}

    import evolution_notice
    monkeypatch.setattr(memory_digest, "run_nightly_digest_pass", fake_pass)
    monkeypatch.setattr(memory_digest, "window_digest_finished", lambda *a, **k: finished)
    monkeypatch.setattr(evolution_notice, "run_evolution_notice", fake_notice)
    monkeypatch.setattr(evolution_notice, "run_measure_phase", fake_measure)
    asyncio.run(system._nightly_memory_pass())
    return calls


def test_finished_window_skips_only_the_digest_and_records_it(monkeypatch):
    memory_metrics._LAST_RUN.pop("digest", None)
    streak_before = memory_metrics._ZERO_EFFECT_STREAK.get("digest", 0)
    assert _drive(monkeypatch, True) == ["notice", "measure"]
    run = memory_metrics.memory_loop_status()["digest"]
    assert run["ever_ran"] and not run["stale"] and run["idle"] and run["skipped_by_window"]
    assert run["zero_effect_streak"] == streak_before and not run["zero_effect_alert"]


def test_unfinished_window_runs_the_digest_then_the_other_phases(monkeypatch):
    assert _drive(monkeypatch, False) == ["digest", "notice", "measure"]


def test_a_finished_report_beyond_the_newest_n_is_not_read(tmp_path):
    _report(tmp_path, name="2026-12-14-0001.json")                         # finished and tonight, but the OLDEST by mtime
    old = tmp_path / "2026-12-14-0001.json"
    os.utime(old, (1_000, 1_000))
    for i in range(memory_digest._WINDOW_REPORT_SCAN_FILES):               # N newer files, none of them a finished night
        _report(tmp_path, name=f"2026-12-10-{i}.json", mode="trial")
    assert memory_digest.window_digest_finished(NOW, tmp_path) is False
    os.utime(old, None)                                                    # newest again: seen
    assert memory_digest.window_digest_finished(NOW, tmp_path) is True


def test_an_oversized_report_is_doubt_and_the_digest_runs(tmp_path):
    _report(tmp_path)
    f = tmp_path / "2026-12-14.json"
    d = json.loads(f.read_text())
    d["pad"] = "x" * (memory_digest._WINDOW_REPORT_MAX_BYTES + 1)
    f.write_text(json.dumps(d))
    assert memory_digest.window_digest_finished(NOW, tmp_path) is False


def test_the_loop_reads_the_reports_off_the_event_loop(monkeypatch):
    seen = {}
    loop_thread = threading.get_ident()

    def fake_finished(*a, **k):
        seen["thread"] = threading.get_ident()
        return False

    async def fake_pass(db=None):
        return {"results": [], "input_seen": False, "newest_turn_age_hours": None}

    async def nop():
        return {}

    import evolution_notice
    monkeypatch.setattr(memory_digest, "run_nightly_digest_pass", fake_pass)
    monkeypatch.setattr(memory_digest, "window_digest_finished", fake_finished)
    monkeypatch.setattr(evolution_notice, "run_evolution_notice", nop)
    monkeypatch.setattr(evolution_notice, "run_measure_phase", nop)
    asyncio.run(system._nightly_memory_pass())
    assert seen["thread"] != loop_thread
