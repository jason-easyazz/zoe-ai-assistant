"""Architecture deep dive B9 (ops hygiene): unit tracking, the one spine health check, container memory caps,
``.env`` reaping, secret file modes, and the VAPID key move. Hermetic: temp trees and fakes, nothing live.
Every guard has a negative control that breaks it and must go red.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
MAINT = REPO / "scripts" / "maintenance"
SYSTEMD = REPO / "scripts" / "setup" / "systemd"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MAINT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


inv = _load("unit_inventory")
health = _load("zoe_health")
health.MAINT_MARKER = REPO / "no-such-dir" / "OPEN"      # hermetic: never read a live planned-window marker
reap = _load("reap_env_copies")
perms = _load("fix_secret_perms")
vapid = _load("migrate_vapid_keys")


# ── every unit installed on the box (2026-10-18) is tracked or retired with a reason ─────────────────────────────

LIVE_UNITS_2026_10_18 = """
bonsai-server.service flue-zoe-brain-2x.service flue-zoe-brain.service flue-zoe-telegram.service
flue-zoe-telegram-watchdog.service flue-zoe-telegram-watchdog.timer functiongemma-router.service github-runner.service
hermes-agent.service kokoro-tts.service llama-server-e2b-fallback.service llama-server.service openclaw-gateway.service
serena-mcp.service zoe-12b-postboot.service zoe-backup.service zoe-backup.timer zoe-backup-verify.service
zoe-backup-verify.timer zoe-brain-boot-check.service zoe-crash-loop-watch.service zoe-crash-loop-watch.timer
zoe-data.service zoe-dreaming.service zoe-dreaming.timer zoe-health.service zoe-health.timer zoe-keepwarm.service
zoe-keepwarm.timer zoe-log-rotate.service zoe-log-rotate.timer zoe-ma-idle-reap.service zoe-ma-idle-reap.timer
zoe-memory-export.service zoe-memory-export.timer zoe-merge-queue.service zoe-merge-queue.timer
zoe-multica-daemon.service zoe-multica-heartbeat.service zoe-multica-heartbeat.timer zoe-night-window.service
zoe-night-window.timer zoe-opensrc-refresh.service zoe-opensrc-refresh.timer zoe-purge-presence.service
zoe-purge-presence.timer zoe-serena-pregate-restart.service zoe-serena-pregate-restart.timer zoe-serena-reaper.service
zoe-serena-reaper.timer zoe-voice-regression.service zoe-voice-regression.timer
""".split()


def test_every_unit_installed_on_the_box_is_tracked_or_retired():
    names = inv.template_names(REPO)
    lost = [u for u in LIVE_UNITS_2026_10_18 if u not in names and u not in inv.RETIRED]
    assert not lost, f"installed on the box with no template and no retirement reason: {lost}"


def test_inventory_classifies_and_flags_untracked(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    for n in ("zoe-data.service", "zoe-dreaming.timer", "mystery.service", "llama-server.service.bak-1"):
        (live / n).write_text("[Unit]\n")
    rows = {r["unit"]: r["class"] for r in inv.inventory(live, REPO)["units"]}
    assert rows == {"zoe-data.service": "tracked", "zoe-dreaming.timer": "retired", "mystery.service": "UNTRACKED"}
    assert inv.inventory(live, REPO)["cruft"] == ["llama-server.service.bak-1"]
    # negative control: an untracked unit makes the table mode exit 1, while --summary always exits 0 (probe line)
    assert inv.main(["--live-dir", str(live)]) == 1
    assert inv.main(["--live-dir", str(live), "--summary"]) == 0
    (live / "mystery.service").unlink()
    assert inv.main(["--live-dir", str(live)]) == 0


def test_retired_units_have_no_template():
    names = inv.template_names(REPO)
    both = [u for u in inv.RETIRED if u in names and u not in ("hermes-agent.service", "openclaw-gateway.service")]
    assert not both, f"a unit cannot be tracked AND retired: {both}"


def test_ground_truth_prints_the_unit_line():
    text = (MAINT / "zoe_ground_truth.sh").read_text()
    assert "unit_inventory.py\" --summary" in text and "timeout 5" in text


# ── one health check on the canonical spine ──────────────────────────────────────────────────────────────────────


def test_health_probes_the_live_spine_and_no_retired_port():
    ports = set(health.SPINE.values())
    assert {8000, 11434, 3579, 10201, 11436} <= ports
    assert not ports & {8642, 18789, 3578}, "a retired lane (Hermes / OpenClaw / Flue 1.x) came back"


def _fake_run(argv, timeout=5.0):
    if argv[:2] == ["docker", "exec"]:
        return 0, ""
    if argv[:2] == ["docker", "ps"]:
        return 0, "zoe-ui\tUp 3 hours\nzoe-multica-backend\tRestarting (1) 3 seconds ago"
    return 0, "zoe-backup.service loaded failed failed Zoe backup"


def test_health_probe_reports_spine_containers_and_failed_units():
    checks = {c.name: c for c in health.probe(http=lambda port: (port != 3579, "x"), run=_fake_run,
                                                night_open=False)}
    assert not checks["flue-zoe-brain-2x :3579"].ok and checks["zoe-data :8000"].ok
    assert not checks["containers"].ok and "zoe-multica-backend" in checks["containers"].detail
    assert not checks["failed units"].ok and "zoe-backup.service" in checks["failed units"].detail


def test_health_ignores_desktop_session_units_but_not_zoe_ones():
    """xdg portals fail on a headless login and are not Zoe's; a failed Zoe unit beside them still alerts."""
    def run(argv, timeout=5.0):
        if argv[:2] == ["docker", "exec"]:
            return 0, ""
        if argv[:2] == ["docker", "ps"]:
            return 0, "zoe-ui\tUp 3 hours"
        return 0, ("xdg-desktop-portal.service loaded failed failed Portal\n"
                   "xdg-desktop-portal-gtk.service loaded failed failed Portal\n"
                   "pipewire.service loaded failed failed PipeWire")
    checks = {c.name: c for c in health.probe(http=lambda port: (True, "x"), run=run, night_open=False)}
    assert checks["failed units"].ok and checks["failed units"].detail == "none"
    checks = {c.name: c for c in health.probe(http=lambda port: (True, "x"), run=_fake_run, night_open=False)}
    assert not checks["failed units"].ok and "zoe-backup.service" in checks["failed units"].detail


def test_health_skips_the_spine_while_the_night_window_is_open():
    checks = health.probe(http=lambda port: (False, "down"), run=_fake_run, night_open=True)
    assert not any(":" in c.name for c in checks), "the night window stops the spine on purpose"


def _timer_run(active, enabled):
    def run(argv, timeout=5.0):
        if argv[:3] == ["systemctl", "--user", "is-active"]:
            return (0 if active == "active" else 3), active
        if argv[:3] == ["systemctl", "--user", "is-enabled"]:
            return (0 if enabled.startswith("enabled") else 1), enabled
        return _fake_run(argv, timeout)
    return run


def test_health_alarms_when_the_night_window_timer_is_not_armed():
    """One night the timer was left stopped and nothing said so (an inactive timer is not a `failed unit`)."""
    ok = health.night_timer_check(_timer_run("active", "enabled"))
    assert ok.ok and ok.name == "night-window timer"
    for active, enabled in (("inactive", "enabled"), ("active", "disabled"), ("inactive", "disabled"), ("", "")):
        c = health.night_timer_check(_timer_run(active, enabled))
        assert not c.ok and "zoe-night-window.timer" in c.detail
    # it is in the probe even while the window is open, and two failing runs send the existing Telegram alert
    checks = health.probe(http=lambda port: (True, "x"), run=_timer_run("inactive", "enabled"), night_open=True)
    bad = [c for c in checks if c.name == "night-window timer"]
    assert bad and not bad[0].ok
    _, st = health.transitions(bad, {})
    lines, _ = health.transitions(bad, st)
    assert lines and lines[0].startswith("My overnight routine is switched off.")
    assert "(zoe-night-window.timer: inactive/enabled)" in lines[0]


ZOE_DATA_DOWN = ("I'm not reachable at all. Nothing that talks to me (the panel, the app, chat) can get an answer. "
                 "It stopped about 5 minutes ago and has not come back by itself. Nothing for you to do yet; it "
                 "normally restarts by itself, and I'll tell you when it's back. (zoe-data: no-answer)")


def test_health_alerts_on_transitions_only():
    down = [health.Check("zoe-data :8000", False, "URLError", code="no-answer")]
    up = [health.Check("zoe-data :8000", True, "HTTP 200", code="ok")]
    lines, st = health.transitions(down, {}, now=1000.0)
    assert lines == []                                    # one failure = a restart window, not an outage
    lines, st = health.transitions(down, st, now=1300.0)
    assert lines == [ZOE_DATA_DOWN]
    lines, st = health.transitions(down, st, now=1600.0)
    assert lines == []                                    # no repeat every 5 minutes
    lines, st = health.transitions(up, st, now=1900.0)
    assert lines == ["I'm reachable again. It was out for 15 minutes."]
    lines, _ = health.transitions(up, st, now=2200.0)
    assert lines == []


def test_an_undelivered_down_alert_stays_pending_and_is_retried():
    """Codex review: 'alerted' was persisted before the send; a failed Telegram send meant the outage was never
    reported. An undelivered DOWN stays pending so the next run sends it."""
    down = [health.Check("zoe-data :8000", False, "URLError", code="no-answer")]
    _, st = health.transitions(down, {}, now=1000.0)
    lines, st2 = health.transitions(down, st, now=1300.0)
    assert lines and st2["zoe-data :8000"]["alerted"]
    kept = health.undelivered(st, st2)                 # the send failed
    assert kept["zoe-data :8000"]["alerted"] is False
    lines, _ = health.transitions(down, kept, now=1300.0)
    assert lines == [ZOE_DATA_DOWN], "the next run must retry the alert"
    # an alert already delivered on an earlier run is not reset by a later failed send
    assert health.undelivered(st2, st2)["zoe-data :8000"]["alerted"] is True


def test_health_unit_needs_no_secret():
    text = (SYSTEMD / "zoe-health.service").read_text()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "EnvironmentFile" not in body and "zoe_health.py" in body


# ── container memory caps: never below the measured peak + 30 %, database exempt ─────────────────────────────────

# Summed per-process VmHWM (MB), the higher of 2026-10-03 (docs/knowledge/docker-log-and-memory-limits.md) and
# 2026-10-18 (cgroup v2 on this kernel has no memory.peak, so VmHWM is the peak instrument).
MEASURED_PEAK_MB = {
    "zoe-ui": 71, "zoe-auth": 83, "homeassistant": 453, "homeassistant-mcp-bridge": 53, "cloudflared": 41,
    "music-assistant": 833, "ytmusic-potoken": 213, "multica-backend": 26, "multica-web": 98, "omnigent": 273,
    "livekit": 19,     # idle, docker stats 2026-10-18; capped in #2108 (A10)
}
EXEMPT = {
    "zoe-database": "an OOM kill is an outage of every data path; exempt by design",
    "keeper": "profile service, never run on this box: no measurement to size from",
}
COMPOSE = [REPO / "docker-compose.yml", REPO / "docker-compose.modules.yml",
           REPO / "modules" / "omnigent" / "docker-compose.module.yml"]


def _mb(v) -> float:
    m = re.fullmatch(r"(\d+)([mg])", str(v).lower())
    assert m, v
    return int(m.group(1)) * (1024 if m.group(2) == "g" else 1)


def cap_violations(services: dict) -> list[str]:
    out = []
    for name, svc in services.items():
        if name in EXEMPT:
            continue
        mem, swap = svc.get("mem_limit"), svc.get("memswap_limit")
        if mem is None:
            out.append(f"{name}: no mem_limit")
            continue
        peak = MEASURED_PEAK_MB.get(name)
        if peak is None:
            out.append(f"{name}: capped but no measured peak recorded")
        elif _mb(mem) < 1.3 * peak:
            out.append(f"{name}: {mem} < 1.3 x peak {peak} MB")
        if swap is None or _mb(swap) < _mb(mem):
            out.append(f"{name}: memswap_limit missing or below mem_limit")
    return out


@pytest.mark.parametrize("path", COMPOSE, ids=lambda p: p.name)
def test_every_container_has_a_memory_cap_above_its_peak(path):
    services = yaml.safe_load(path.read_text())["services"]
    assert cap_violations(services) == []


def test_cap_checker_negative_control():
    bad = {"homeassistant": {"mem_limit": "512m", "memswap_limit": "768m"},   # 512 < 1.3 x 453
           "zoe-auth": {"memswap_limit": "384m"},
           "zoe-ui": {"mem_limit": "256m", "memswap_limit": "128m"}}
    v = cap_violations(bad)
    assert len(v) == 3, v


def test_database_stays_uncapped():
    svc = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["zoe-database"]
    assert "mem_limit" not in svc


# ── .env reaping ─────────────────────────────────────────────────────────────────────────────────────────────────


def _w(p: Path, data: str = "K=v\n", age_days: float = 0) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data)
    if age_days:
        t = p.stat().st_mtime - age_days * 86400
        os.utime(p, (t, t))
    return p


def test_reaper_keeps_live_and_active_and_reaps_stale(tmp_path):
    home, co = tmp_path, tmp_path / "assistant"
    live = _w(co / ".env", "K=new\n")
    _w(co / "labs/flue-zoe-brain-2x/.env")
    retired = _w(co / "labs/flue-zoe-brain/.env")
    _w(co / ".env.example")
    old_bak = _w(co / "services/zoe-data/.env.bak-20260710", age_days=100)
    new_bak = _w(co / "services/zoe-data/.env.bak-20261014", age_days=3)
    wts = co / ".claude/worktrees"
    gitroot = tmp_path / "gitdirs"
    # orphaned worktree: its gitdir is gone
    _w(wts / "orphan/.git", f"gitdir: {gitroot}/orphan\n")
    orphan_env = _w(wts / "orphan/.env", "K=old\n")
    # idle worktree: gitdir untouched for 30 days
    _w(wts / "idle/.git", f"gitdir: {gitroot}/idle\n")
    for f in ("index", "HEAD"):
        _w(gitroot / "idle" / f, age_days=30)
    idle_env = _w(wts / "idle/.env")
    # active worktree, and a worktree a process is working in
    _w(wts / "active/.git", f"gitdir: {gitroot}/active\n")
    _w(gitroot / "active/index")
    _w(gitroot / "active/HEAD")
    active_env = _w(wts / "active/.env")
    _w(wts / "busy/.git", f"gitdir: {gitroot}/busy-gone\n")
    busy_env = _w(wts / "busy/.env")
    rows = reap.classify(home, co, [wts], [home / ".zoe-backups"], 7, 14, busy=[wts / "busy" / "sub"])
    by = {r.path: r for r in rows}
    assert not by[live].stale and by[live].klass == "live"
    assert by[retired].stale and by[retired].klass == "retired"
    assert by[old_bak].stale and not by[new_bak].stale
    assert by[orphan_env].stale and by[idle_env].stale
    assert not by[active_env].stale and not by[busy_env].stale
    assert by[orphan_env].same_as_live is False
    assert co / ".env.example" not in by


def test_reaper_dry_run_deletes_nothing_and_apply_deletes_only_stale(tmp_path, monkeypatch, capsys):
    co = tmp_path / "assistant"
    live = _w(co / ".env")
    old = _w(co / ".env.bak-1", age_days=40)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert reap.main(["--checkout", str(co)]) == 0
    assert old.exists() and "DRY RUN" in capsys.readouterr().out
    assert reap.main(["--checkout", str(co), "--apply"]) == 0
    assert not old.exists() and live.exists()
    assert "K=v" not in capsys.readouterr().out          # values never print


def test_reaper_apply_reports_failure_when_a_copy_survives(tmp_path, monkeypatch):
    co = tmp_path / "assistant"
    _w(co / ".env")
    old = _w(co / ".env.bak-1", age_days=40)
    monkeypatch.setenv("HOME", str(tmp_path))

    def refuse(self, *a, **k):
        raise PermissionError("read-only")
    monkeypatch.setattr(Path, "unlink", refuse)
    assert reap.main(["--checkout", str(co), "--apply"]) == 1, "a surviving secret copy must not report success"
    assert old.exists()


# ── secret file modes ────────────────────────────────────────────────────────────────────────────────────────────


def test_perms_tighten_never_loosen_and_skip_symlinks(tmp_path):
    co = tmp_path / "assistant"
    env = _w(co / ".env")
    env.chmod(0o664)
    tight = _w(co / "services/zoe-data/.env")
    tight.chmod(0o400)
    key = _w(co / "ssl/zoe.key")
    key.chmod(0o600)
    (co / "ssl/zoe.crt").symlink_to("zoe.key")
    tunnel = _w(co / "config/d417c04a-babc-48e4-85e6-a9badc20a7a6.json")
    tunnel.chmod(0o644)
    rows = {p: (cur, tgt, note) for p, cur, tgt, note in perms.plan(tmp_path, co)}
    assert rows[env][:2] == (0o664, 0o600)
    assert tight not in rows and key not in rows          # already tight: untouched, 0400 never loosened
    assert "symlink" in rows[co / "ssl/zoe.crt"][2]
    assert tunnel not in rows, "cloudflared (uid 65532) reads the tunnel credentials: 0600 would kill the tunnel"
    assert perms.main(["--checkout", str(co), "--apply"]) == 0
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and stat.S_IMODE(tight.stat().st_mode) == 0o400


# ── the VAPID key leaves the checkout ────────────────────────────────────────────────────────────────────────────

KEYS = {"public_key": "pub", "private_key": "priv"}


def test_vapid_migration_dry_run_apply_and_conflict(tmp_path):
    legacy = _w(tmp_path / "co/services/zoe-data/data/vapid_keys.json", json.dumps(KEYS))
    new = tmp_path / "home/.zoe/secrets/vapid_keys.json"
    rc, msg = vapid.migrate(legacy, new, apply=False)
    assert rc == 0 and legacy.exists() and not new.exists()
    rc, msg = vapid.migrate(legacy, new, apply=True)
    assert rc == 0 and not legacy.exists() and json.loads(new.read_text()) == KEYS
    assert stat.S_IMODE(new.stat().st_mode) == 0o600 and stat.S_IMODE(new.parent.stat().st_mode) == 0o700
    _w(legacy, json.dumps({"public_key": "OTHER", "private_key": "OTHER"}))
    rc, msg = vapid.migrate(legacy, new, apply=True)
    assert rc == 1 and "DIFFERENT" in msg and legacy.exists(), "two keys = owner decision, never overwrite"
    _w(legacy, json.dumps(KEYS))
    new.chmod(0o644)                                     # a hand-made identical copy, world-readable
    rc, _ = vapid.migrate(legacy, new, apply=True)
    assert rc == 0 and not legacy.exists()
    assert stat.S_IMODE(new.stat().st_mode) == 0o600, "the surviving copy must be tightened before the legacy goes"


def test_mempalace_refuses_a_palace_without_its_database(tmp_path):
    import subprocess
    pal = tmp_path / "palace"
    (pal / "seg").mkdir(parents=True)
    (pal / "seg" / "data_level0.bin").write_bytes(b"x")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MEMPALACE_DATA_DIR": str(pal),
           "ZOE_BACKUP_DIR": str(tmp_path / "bk")}
    r = subprocess.run(["bash", str(MAINT / "mempalace-nightly-backup.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "missing" in r.stderr
    assert not list((tmp_path / "bk" / "mempalace").glob("*")), "no archive may be published or rotated"


def _palace_backup(tmp_path, *, tar=None, tar_options=None):
    """Run the real script on an invented palace, with a recorded no-op ``sleep`` and optionally a fake ``tar`` first on PATH.
    One older archive is planted and KEEP is 1, so any rotation is visible."""
    pal = tmp_path / "palace"
    (pal / "seg").mkdir(parents=True)
    (pal / "seg" / "data_level0.bin").write_bytes(os.urandom(400_000))
    con = sqlite3.connect(pal / "chroma.sqlite3")
    con.execute("create table t (x)")
    con.commit()
    con.close()
    out = tmp_path / "bk" / "mempalace"
    out.mkdir(parents=True)
    (out / "mempalace-20200101-023000.tar.gz").write_bytes(b"older")
    os.utime(out / "mempalace-20200101-023000.tar.gz", (1, 1))
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fakes = {"sleep": f'echo "$1" >> "{tmp_path}/sleeps"\n'}
    if tar is not None:
        fakes["tar"] = f'echo run >> "{tmp_path}/tars"\nn=$(wc -l < "{tmp_path}/tars")\n{tar}\n'
    for name, body in fakes.items():
        (bindir / name).write_text("#!/usr/bin/env bash\n" + body)
        (bindir / name).chmod(0o755)
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "MEMPALACE_DATA_DIR": str(pal),
           "ZOE_BACKUP_DIR": str(tmp_path / "bk"), "ZOE_MEMPALACE_BACKUP_KEEP": "1"}
    if tar_options:
        env["TAR_OPTIONS"] = tar_options
    r = subprocess.run(["bash", str(MAINT / "mempalace-nightly-backup.sh")], env=env, capture_output=True, text=True, timeout=60)
    count = lambda f: len((tmp_path / f).read_text().splitlines()) if (tmp_path / f).exists() else 0  # noqa: E731
    return r, sorted(p.name for p in out.iterdir()), count("tars"), count("sleeps")


REAL_TAR = shutil.which("tar") or "/bin/tar"
OLDER = ["mempalace-20200101-023000.tar.gz"]


def _mutate_during_read(tmp_path, body):
    """TAR_OPTIONS that make the REAL tar run ``body`` part way through the read: a writer at the same time as the backup."""
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/sh\nF="{tmp_path}/palace/seg/data_level0.bin"\n{body}\n')
    hook.chmod(0o755)
    return f"--checkpoint=5 --checkpoint-action=exec={hook}"


def test_mempalace_real_tar_with_a_file_that_keeps_changing_fails_with_a_reason(tmp_path):
    r, files, _, sleeps = _palace_backup(tmp_path, tar_options=_mutate_during_read(tmp_path, 'printf x >> "$F"'))
    assert r.returncode == 1
    assert "changed or disappeared while it was being read" in r.stderr and "no archive was written" in r.stderr
    assert len(r.stderr.strip().splitlines()) == 3 and sleeps == 2      # one plain line per try, a wait between tries
    assert files == OLDER                                              # nothing published, no .partial, no rotation


def test_mempalace_real_tar_recovers_when_the_writer_stops(tmp_path):
    once = f'[ -e "{tmp_path}/done" ] && exit 0\n: > "{tmp_path}/done"\nprintf x >> "$F"'
    r, files, _, sleeps = _palace_backup(tmp_path, tar_options=_mutate_during_read(tmp_path, once))
    assert r.returncode == 0, r.stderr
    assert sleeps == 1 and len(files) == 1 and files != OLDER           # one new archive, then the normal rotation
    with tarfile.open(tmp_path / "bk" / "mempalace" / files[0]) as t:
        assert {"palace/chroma.sqlite3", "palace/seg/data_level0.bin"} <= set(t.getnames())


def test_mempalace_exit_one_is_retried_and_only_the_good_try_is_published(tmp_path):
    fake = f'if [ "$n" = 1 ]; then echo torn > "$2"; exit 1; fi\nexec "{REAL_TAR}" "$@"'
    r, files, tars, sleeps = _palace_backup(tmp_path, tar=fake)
    assert r.returncode == 0, r.stderr
    assert (tars, sleeps) == (2, 1) and len(files) == 1 and files != OLDER
    assert tarfile.is_tarfile(tmp_path / "bk" / "mempalace" / files[0])


def test_mempalace_each_try_takes_a_fresh_database_snapshot(tmp_path):
    """A row written during the failed first try is in the archive the second try publishes."""
    add = f"import sqlite3; c = sqlite3.connect('{tmp_path}/palace/chroma.sqlite3'); c.execute('insert into t values (7)'); c.commit()"
    fake = f'if [ "$n" = 1 ]; then "{sys.executable}" -c "{add}"; exit 1; fi\nexec "{REAL_TAR}" "$@"'
    r, files, _, _ = _palace_backup(tmp_path, tar=fake)
    assert r.returncode == 0, r.stderr
    with tarfile.open(tmp_path / "bk" / "mempalace" / files[0]) as t:
        (tmp_path / "restored.sqlite3").write_bytes(t.extractfile("palace/chroma.sqlite3").read())
    con = sqlite3.connect(tmp_path / "restored.sqlite3")
    assert con.execute("select x from t").fetchall() == [(7,)]
    con.close()


@pytest.mark.parametrize("code,tries", [(1, 3), (2, 1), (137, 1)])
def test_mempalace_tar_that_never_succeeds_says_why_and_touches_nothing(tmp_path, code, tries):
    r, files, tars, sleeps = _palace_backup(tmp_path, tar=f'echo torn > "$2"; exit {code}')
    assert r.returncode == code and (tars, sleeps) == (tries, tries - 1)
    assert "no archive was written" in r.stderr.strip().splitlines()[-1]
    assert files == OLDER


def test_mempalace_any_other_failure_names_itself(tmp_path):
    """A step that fails without a message of its own (here: the final rename) still leaves a reason."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "mv").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "bin" / "mv").chmod(0o755)
    r, files, _, _ = _palace_backup(tmp_path)
    assert r.returncode == 1 and "mempalace-nightly-backup: stopped at line" in r.stderr
    assert files == OLDER


def test_mempalace_archive_is_published_only_after_tar_succeeds():
    text = (MAINT / "mempalace-nightly-backup.sh").read_text()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert 'tar -czf "$out"' not in body and body.count('tar -czf "$part"') == 1
    assert 'mv "$part" "$out"' in body and '"$part"\' EXIT' in body


def test_health_alarms_when_the_restore_drill_has_gone_stale():
    """A drill refused week after week, or a verify timer that stopped firing, is not a failed unit (2026-11-14)."""
    def run(rc, out):
        def _r(argv, timeout=5.0):
            if argv[1:] == [str(health.DRILL), "--check-stale"]:
                return rc, out
            return _fake_run(argv, timeout)
        return _r
    ok = health.restore_drill_check(run(0, "restore drill: last pass 2026-11-08T05:31:00+08:00"))
    assert ok.ok and ok.name == "restore drill"
    bad = health.restore_drill_check(run(4, "STALE: the restore drill has never passed (13 days ...)"))
    assert not bad.ok and "never passed" in bad.detail
    assert not health.restore_drill_check(run(124, "TimeoutExpired")).ok      # a hung probe is not a pass
    # one voice: stale but the drill is still running (and alerting on its own cadence) -> report-only here (no DOWN)
    voiced = health.restore_drill_check(run(6, "STALE (the drill is running and alerting the owner itself): x"))
    assert voiced.ok and "STALE" in voiced.detail
    _, st6 = health.transitions([voiced], {})
    assert health.transitions([voiced], st6)[0] == [], "no second voice while the drill is speaking"
    checks = health.probe(http=lambda port: (True, "x"), run=run(4, "STALE: x"), night_open=True)
    c = [c for c in checks if c.name == "restore drill"]
    assert c and not c[0].ok                                    # in the probe even while the window is open
    _, st = health.transitions(c, {})
    lines, _ = health.transitions(c, st)
    assert lines and lines[0].startswith("My practice restore from backup has stopped running.")


def test_health_restore_drill_probe_runs_the_real_cli(tmp_path):
    env = {**os.environ, "ZOE_OFFBOX_STATE_DIR": str(tmp_path)}
    r = subprocess.run([sys.executable, str(health.DRILL), "--check-stale"], capture_output=True, text=True, env=env,
                       timeout=60)
    assert r.returncode == 4 and "ever been recorded" in r.stdout


# ── the forget ledger: red when unconfigured, unknown (never red) when unreadable; the secret is never read ───────────────

def test_health_forget_ledger_red_when_unconfigured_and_names_no_value(monkeypatch):
    monkeypatch.setenv("ZOE_FORGET_LEDGER_SALT", "planted-sentinel-value-0123456789")   # the check must never echo it
    checks = health.probe(http=lambda port: (True, "x"), run=_fake_run, night_open=False,
                          forget_ledger=lambda: "unconfigured")
    bad = [c for c in checks if c.name == "forget ledger"]
    assert bad and not bad[0].ok and not bad[0].unknown
    lines, st = health.transitions(bad, {})
    assert lines == []                                                   # the two-failing-runs rule holds
    lines, _ = health.transitions(bad, st)
    assert len(lines) == 1 and lines[0].startswith("Forgetting isn't permanent right now.")
    assert lines[0].endswith("(forget-ledger: unconfigured)")
    assert "planted-sentinel" not in lines[0] and "planted-sentinel" not in bad[0].detail
    assert "ZOE_FORGET_LEDGER_SALT\")" not in (MAINT / "zoe_health.py").read_text()   # no env read of the secret
    assert health.forget_ledger_check("configured").ok


def test_health_forget_ledger_unknown_neither_alerts_nor_recovers():
    red = [health.forget_ledger_check("unconfigured")]
    _, st = health.transitions(red, {})
    lines, st = health.transitions(red, st)
    assert lines and st["forget ledger"]["alerted"]
    unknown = [health.forget_ledger_check(None)]
    assert unknown[0].unknown and unknown[0].ok
    lines, st2 = health.transitions(unknown, st)
    assert lines == [] and st2 == st                                     # zoe-data down is not a "recovered" ledger
    # negative control: without the skip, an unknown that counts as ok would send a false "recovered"
    lines, _ = health.transitions([health.Check("forget ledger", True, "unknown")], st)
    assert lines and lines[0].startswith("Forgetting is permanent again.")


def test_health_fetch_forget_ledger_reads_only_the_enum(monkeypatch):
    class _Resp:
        def __init__(self, body):
            self._b = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._b

    for body, want in ((b'{"forget_ledger": "configured"}', "configured"),
                       (b'{"forget_ledger": "unconfigured"}', "unconfigured"),
                       (b'{"forget_ledger": "something-else"}', None), (b"{}", None), (b"not json", None)):
        monkeypatch.setattr(health.urllib.request, "urlopen", lambda *a, _b=body, **k: _Resp(_b))
        assert health.fetch_forget_ledger() == want

    def _down(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(health.urllib.request, "urlopen", _down)
    assert health.fetch_forget_ledger() is None
