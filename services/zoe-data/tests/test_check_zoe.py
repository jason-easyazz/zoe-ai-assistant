"""The panel's "Check Zoe" page (``check_zoe.py`` + ``routers/check_zoe.py``, flag ``ZOE_CHECK_PAGE``).

Pins:
  * every outcome maps to its own FIXED sentence; ok rows carry ``fix: none``, attention rows ``fix: adult``; every check has an
    "I couldn't check" outcome, and an unknown outcome key falls back to it (a check can never put its own words on the page);
  * a hanging check times out under its deadline and the page still returns one row per check;
  * a check that raises a secret-looking message: the message is absent from the payload AND from the log;
  * flag off = the route is absent (404); flag on = mounted;
  * WHO: an admin person or the panel; a non-admin member, a guest off the panel, and a device token bound to an admin are refused;
  * the check logic itself: the voice checks read main's readiness report (once per page), the backup age, the newest REAL night
    report, the reminders scheduler.

Negative controls run while writing these (each broke the matching test, then was restored):
  * ``_run_one`` returning ``str(exc)`` as the sentence for an error -> ``test_a_raising_check_leaks_nothing`` failed;
  * ``asyncio.wait_for`` removed from ``_run_one`` -> ``test_a_hanging_check_times_out_and_the_page_returns`` hung past its bound;
  * ``register`` mounting unconditionally -> ``test_flag_off_route_is_absent`` failed;
  * the admin test dropped from ``require_admin_or_panel`` (any member passes) -> ``test_who_may_read`` failed;
  * ``_night_key`` not skipping non-night reports -> ``test_night_jobs_reads_the_newest_real_night`` failed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import check_zoe as cz
from routers import check_zoe as cz_router

pytestmark = pytest.mark.ci_safe


def run(coro):
    return asyncio.run(coro)


def _const(key):
    async def fn(ctx):
        return key
    return fn


ALL_OK = {cid: _const("ok") for cid in cz.ORDER}


# --- the fixed sentences ---------------------------------------------------------------------------------------------------------
def test_every_outcome_maps_to_its_fixed_sentence():
    seen = set()
    for cid, (section, outcomes) in cz.OUTCOMES.items():
        assert section in cz.SECTIONS
        assert cz.UNCHECKED in outcomes, cid
        assert "ok" in outcomes, cid
        for key, o in outcomes.items():
            r = cz.row(cid, key)
            assert r == {"id": cid, "section": section, "state": o.state, "sentence": o.sentence, "fix": o.fix}
            assert (o.state, o.fix) in ((cz.OK, cz.NONE), (cz.ATTENTION, cz.ADULT)), (cid, key)
            assert o.sentence and o.sentence.endswith("."), (cid, key)
            assert not any(ch in o.sentence for ch in "/\\_{}<>"), (cid, key)   # plain words: no paths, ids or markup
            seen.add(o.sentence)
    assert len(seen) == sum(len(o) for _, o in cz.OUTCOMES.values()), "two outcomes share a sentence"
    assert set(cz.CHECKS) == set(cz.OUTCOMES) == set(cz.ORDER)


def test_an_unknown_outcome_key_is_unchecked():
    assert cz.row("disk", "something the check made up") == cz.row("disk", cz.UNCHECKED)


def test_all_ok_page_shape():
    page = run(cz.run_checks(checks=ALL_OK))
    assert page["sections"] == list(cz.SECTIONS)
    assert [r["id"] for r in page["checks"]] == list(cz.ORDER)
    assert page["attention"] == 0
    assert all(set(r) == {"id", "section", "state", "sentence", "fix"} for r in page["checks"])


# --- a failing check never fails the page ----------------------------------------------------------------------------------------
def test_a_hanging_check_times_out_and_the_page_returns():
    async def hang(ctx):
        await asyncio.sleep(3600)

    t0 = time.monotonic()
    page = run(cz.run_checks(timeout_s=0.2, checks={**ALL_OK, "music": hang}))
    assert time.monotonic() - t0 < 2.0
    rows = {r["id"]: r for r in page["checks"]}
    assert rows["music"] == cz.row("music", cz.UNCHECKED)
    assert rows["music"]["state"] == "attention" and rows["music"]["fix"] == "adult"
    assert all(r["state"] == "ok" for cid, r in rows.items() if cid != "music")
    assert page["attention"] == 1


SECRET = "postgresql://zoe:hunter2-SECRET-9f3a@10.0.0.9/zoe at /home/someone/private/thing"


def test_a_raising_check_leaks_nothing(caplog):
    async def boom(ctx):
        raise RuntimeError(SECRET)

    caplog.set_level(logging.DEBUG)
    page = run(cz.run_checks(checks={**ALL_OK, "backup": boom}))
    blob = json.dumps(page)
    assert "hunter2" not in blob and "SECRET" not in blob and "/home/" not in blob
    assert "hunter2" not in caplog.text and "SECRET" not in caplog.text
    assert {r["id"]: r for r in page["checks"]}["backup"] == cz.row("backup", cz.UNCHECKED)
    assert "check=backup" in caplog.text                     # the log names the check and the exception CLASS only


def test_a_check_returning_a_non_string_is_unchecked():
    async def weird(ctx):
        return {"raw": SECRET}

    page = run(cz.run_checks(checks={**ALL_OK, "disk": weird}))
    assert "hunter2" not in json.dumps(page)


# --- flag + route + who ----------------------------------------------------------------------------------------------------------
def test_flag_off_route_is_absent(monkeypatch):
    monkeypatch.delenv("ZOE_CHECK_PAGE", raising=False)
    app = FastAPI()
    assert cz_router.register(app) is False
    assert TestClient(app).get("/api/check-zoe").status_code == 404
    monkeypatch.setenv("ZOE_CHECK_PAGE", "0")
    assert cz_router.register(FastAPI()) is False


def _app(monkeypatch, user, *, panel=False):
    monkeypatch.setenv("ZOE_CHECK_PAGE", "1")

    real = cz.run_checks

    async def fake_checks(**kw):
        return await real(checks=ALL_OK)

    monkeypatch.setattr(cz, "run_checks", fake_checks)
    import panel_principal as pp

    async def mop(request, u):
        return panel
    monkeypatch.setattr(pp, "member_or_panel", mop)
    app = FastAPI()
    assert cz_router.register(app) is True
    app.dependency_overrides[auth.get_current_user] = lambda: user
    return TestClient(app)


ADMIN = {"user_id": "u-admin-1", "role": "admin", "username": "invented-admin"}
MEMBER = {"user_id": "u-member-2", "role": "user", "username": "invented-member"}
GUEST = {"user_id": "guest", "role": "guest"}


def test_who_may_read(monkeypatch):
    r = _app(monkeypatch, ADMIN).get("/api/check-zoe")
    assert r.status_code == 200 and len(r.json()["checks"]) == len(cz.ORDER)
    assert _app(monkeypatch, GUEST, panel=True).get("/api/check-zoe").status_code == 200       # the panel itself
    assert _app(monkeypatch, MEMBER).get("/api/check-zoe").status_code == 403                  # a non-admin member
    assert _app(monkeypatch, MEMBER, panel=True).get("/api/check-zoe").status_code == 403      # ...even at the panel
    assert _app(monkeypatch, GUEST).get("/api/check-zoe").status_code == 403                   # a guest off the panel
    bound = {**ADMIN, "device_token_role": "admin", "panel_id": "panel-invented"}
    assert _app(monkeypatch, bound).get("/api/check-zoe").status_code == 403                   # a token bound to an admin


# --- the checks themselves -------------------------------------------------------------------------------------------------------
def _fake_main(monkeypatch, report, calls):
    mod = types.ModuleType("main")

    async def build():
        calls.append(1)
        return report
    mod._build_readiness_report = build
    monkeypatch.setitem(sys.modules, "main", mod)


def test_voice_checks_read_main_readiness_once(monkeypatch):
    calls = []
    _fake_main(monkeypatch, {"dependencies": {"brain": {"ok": True}, "stt": {"ok": False, "error": SECRET},
                                              "tts": {"ok": True, "degraded": True}}}, calls)
    voice = {k: cz.CHECKS[k] for k in ("brain", "speech_recognition", "speech_output")}
    page = run(cz.run_checks(checks=voice))
    rows = {r["id"]: r for r in page["checks"]}
    assert rows["brain"] == cz.row("brain", "ok")
    assert rows["speech_recognition"] == cz.row("speech_recognition", "down")
    assert rows["speech_output"] == cz.row("speech_output", "slow")
    assert calls == [1]
    assert "hunter2" not in json.dumps(page)


def test_voice_checks_without_the_app_are_unchecked(monkeypatch):
    monkeypatch.delitem(sys.modules, "main", raising=False)
    page = run(cz.run_checks(checks={"brain": cz.CHECKS["brain"]}))
    assert page["checks"][0] == cz.row("brain", cz.UNCHECKED)


def test_reminders_reads_the_scheduler(monkeypatch):
    mod = types.ModuleType("proactive.scheduler")
    mod._scheduler = types.SimpleNamespace(running=True)
    monkeypatch.setitem(sys.modules, "proactive.scheduler", mod)
    assert run(cz.check_reminders(None)) == "ok"
    mod._scheduler = types.SimpleNamespace(running=False)
    assert run(cz.check_reminders(None)) == "down"
    mod._scheduler = None
    assert run(cz.check_reminders(None)) == "down"
    monkeypatch.delitem(sys.modules, "proactive.scheduler")
    assert run(cz.check_reminders(None)) == "down"


def test_backup_age(monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_BACKUP_DIR", str(tmp_path))
    now = time.time()
    assert cz._backup_key(now) == "missing"
    m = tmp_path / "mempalace" / "mempalace-20261101-023002.tar.gz"
    m.parent.mkdir()
    m.write_bytes(b"x")
    d = tmp_path / "postgres"
    d.mkdir()
    f = d / "zoe-20261101-023000.dump.gz"
    f.write_bytes(b"x")
    os.utime(f, (now - 3600, now - 3600))
    assert cz._backup_key(now) == "missing"          # negative control: one fresh dump alone is not every database
    g = d / "multica-20261101-023001.dump.gz"
    g.write_bytes(b"x")
    os.utime(g, (now - 3600, now - 3600))
    assert cz._backup_key(now) == "ok"
    os.utime(g, (now - 40 * 3600, now - 40 * 3600))  # the later database failed: stale dump must not read "saved"
    assert cz._backup_key(now) == "old"
    os.utime(g, (now - 3600, now - 3600))
    os.utime(f, (now - 40 * 3600, now - 40 * 3600))
    assert cz._backup_key(now) == "old"
    w = d / "zoe-weekly-2026-44.dump.gz"             # a weekly copy is not the nightly dump
    w.write_bytes(b"x")
    assert cz._backup_key(now) == "old"


def test_backup_needs_the_memory_store_archive_too(monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_BACKUP_DIR", str(tmp_path))
    now = time.time()
    (tmp_path / "postgres").mkdir()
    for db in cz.BACKUP_DATABASES:
        (tmp_path / "postgres" / f"{db}-20261101-023000.dump.gz").write_bytes(b"x")
    assert cz._backup_key(now) == "missing"          # fresh dumps, no memory-store folder
    m = tmp_path / "mempalace"
    m.mkdir()
    (m / "mempalace-20261101-023000.tar.gz.partial").write_bytes(b"x")
    assert cz._backup_key(now) == "missing"          # an unfinished archive is not a backup
    a = m / "mempalace-20261031-023000.tar.gz"
    a.write_bytes(b"x")
    os.utime(a, (now - 40 * 3600, now - 40 * 3600))
    assert cz._backup_key(now) == "old"              # fresh dumps, old archive
    (m / "mempalace-20261101-023000.tar.gz").write_bytes(b"x")
    assert cz._backup_key(now) == "ok"


@pytest.mark.parametrize("stale", ["postgres/zoe", "postgres/multica", "mempalace/mempalace"])
def test_one_failed_night_shows_by_morning(monkeypatch, tmp_path, stale):
    """25 h is a healthy box just before tonight's run has finished; 27 h means a run was missed. Same limit for every part."""
    monkeypatch.setenv("ZOE_BACKUP_DIR", str(tmp_path))
    now = time.time()
    files = {"postgres/zoe": ".dump.gz", "postgres/multica": ".dump.gz", "mempalace/mempalace": ".tar.gz"}
    for name, ext in files.items():
        p = tmp_path / f"{name}-20261101-023000{ext}"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b"x")
        files[name] = p
    os.utime(files[stale], (now - 25 * 3600, now - 25 * 3600))
    assert cz._backup_key(now) == "ok"
    os.utime(files[stale], (now - 27 * 3600, now - 27 * 3600))
    assert cz._backup_key(now) == "old"


def test_night_jobs_reads_the_newest_real_night(monkeypatch, tmp_path):
    monkeypatch.setenv("NIGHT_REPORT_DIR", str(tmp_path))
    now = time.time()
    assert cz._night_key(now) == "missing"

    def put(name, rec, age_h):
        p = tmp_path / name
        p.write_text(json.dumps(rec))
        os.utime(p, (now - age_h * 3600, now - age_h * 3600))

    put("2026-11-01.json", {"mode": "night", "exit": 0}, 10)
    assert cz._night_key(now) == "ok"
    put("2026-11-01-rehearse.json", {"mode": "rehearse", "exit": 3}, 2)    # newer, but not a real night
    assert cz._night_key(now) == "ok"
    put("2026-11-02.json", {"mode": "night", "exit": 2, "outcome": SECRET}, 1)
    assert cz._night_key(now) == "failed"
    for p in tmp_path.glob("*.json"):
        os.utime(p, (now - 60 * 3600, now - 60 * 3600))
    assert cz._night_key(now) == "missing"


def test_night_jobs_real_night_not_hidden_by_newer_rehearsals(monkeypatch, tmp_path):
    monkeypatch.setenv("NIGHT_REPORT_DIR", str(tmp_path))
    now = time.time()
    p = tmp_path / "real.json"
    p.write_text(json.dumps({"mode": "night", "exit": 0}))
    os.utime(p, (now - 20 * 3600, now - 20 * 3600))
    for i in range(20):                               # far more than the old 12-file window
        q = tmp_path / f"rehearse-{i}.json"
        q.write_text(json.dumps({"mode": "rehearse", "exit": 1}))
        os.utime(q, (now - 3600 - i, now - 3600 - i))
    assert cz._night_key(now) == "ok"
    p.unlink()                                        # negative control: no real night at all
    assert cz._night_key(now) == "missing"


@pytest.mark.parametrize("flag", ["0", "1"])
def test_the_panel_config_says_check_zoe_only_when_the_flag_is_on(monkeypatch, flag):
    """The kiosk learns the flag from the panel config it already loads: key present only when ZOE_CHECK_PAGE is on, else the
    payload is exactly as before (so the page makes no /api/check-zoe request). Control: drop the flag test in get_panel_config
    and the off case carries the key."""
    from routers import panel_config as pc

    async def none(*_a, **_k):
        return None

    async def index():
        return {}

    monkeypatch.setattr(pc, "_load_panel_row", none)
    monkeypatch.setattr(pc, "_load_room", none)
    monkeypatch.setattr(pc, "_entity_index", index)
    monkeypatch.setattr(pc, "_global_default_player", lambda: None)
    monkeypatch.setenv("ZOE_CHECK_PAGE", flag)
    out = run(pc.get_panel_config("panel-1", db=None, caller={}))
    monkeypatch.setenv("ZOE_CHECK_PAGE", "0")
    base = run(pc.get_panel_config("panel-1", db=None, caller={}))
    if flag == "1":
        assert out.pop("check_zoe") is True
    assert "check_zoe" not in out and out == base


def test_disk(monkeypatch):
    du = types.SimpleNamespace
    monkeypatch.setattr(cz.shutil, "disk_usage", lambda p: du(total=100 * 1024 ** 3, used=50 * 1024 ** 3, free=50 * 1024 ** 3))
    assert cz._disk_key() == "ok"
    monkeypatch.setattr(cz.shutil, "disk_usage", lambda p: du(total=100 * 1024 ** 3, used=95 * 1024 ** 3, free=5 * 1024 ** 3))
    assert cz._disk_key() == "low"


def test_home_and_music_use_the_self_model_probes(monkeypatch):
    import self_model

    states = {"home": "down", "music": "asleep"}

    async def probe(name):
        return states[name]
    monkeypatch.setattr(self_model, "probe", probe)
    assert run(cz.check_home_bridge(None)) == "down"
    assert run(cz.check_music(None)) == "asleep"
    states.update(home="ok", music="weird")
    assert run(cz.check_home_bridge(None)) == "ok"
    assert run(cz.check_music(None)) == "down"


def test_the_probes_run_off_the_event_loop(monkeypatch):
    """``self_model.probe`` reads its JSON from disk on every call: the handler must run it on a worker thread, so a slow
    read never stalls the loop. Negative control: calling ``self_model.probe`` directly in ``check_home_bridge`` ->
    the thread assertion and the ticker assertion both fail."""
    import threading

    import self_model

    real_neutral = self_model.neutral
    threads = []

    def slow_neutral():
        threads.append(threading.current_thread())
        time.sleep(0.4)                                   # a slow disk
        return real_neutral()
    monkeypatch.setattr(self_model, "neutral", slow_neutral)
    monkeypatch.setattr(self_model, "_probe_cache", {})

    async def main():
        loop_thread = threading.current_thread()
        ticks = []

        async def ticker():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)
        t = asyncio.ensure_future(ticker())
        await asyncio.sleep(0)
        await asyncio.gather(cz.check_home_bridge(None), cz.check_music(None))
        t.cancel()
        return loop_thread, ticks

    loop_thread, ticks = asyncio.run(main())
    assert threads and all(th is not loop_thread for th in threads)      # never read on the loop's thread
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert len(ticks) >= 5 and max(gaps) < 0.3                           # the loop kept ticking during the 0.4 s reads
