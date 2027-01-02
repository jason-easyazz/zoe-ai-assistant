"""Off-box backup, readiness for the owner's target choice: the target adapters (only a LOCAL-DIRECTORY one is new; no cloud
SDK, no network), the loud failure when the target or a key is missing, the dry-run plan (counts and sizes, never a name),
box-side retention for a target the box owns, the drill canary that proves an ENCRYPTED restore decrypts, and the two #2516
switch-on defects: a run that made no good copy is a failure to every reader, and retention is one group per tier.

Hermetic: temp trees, a fake ``age`` / ``age-keygen`` (POSIX sh stubs that keep a recipient header, so a file encrypted to
one key cannot be opened with another), ``restic`` never run (monkeypatched, or the FAKE_RESTIC stub below). The keys here are LAB keys made in tmp only.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
if "zoe_offbox" in sys.modules:
    ob = sys.modules["zoe_offbox"]
else:
    SPEC = importlib.util.spec_from_file_location("zoe_offbox", REPO / "scripts/maintenance/zoe_offbox.py")
    ob = importlib.util.module_from_spec(SPEC)
    sys.modules["zoe_offbox"] = ob
    SPEC.loader.exec_module(ob)

FAKE_AGE = r"""#!/bin/sh
mode=enc; out=""; key=""; in=""
while [ $# -gt 0 ]; do
  case "$1" in -R) key="$2"; shift 2;; -i) key="$2"; shift 2;; -o) out="$2"; shift 2;; -d) mode=dec; shift;; *) in="$1"; shift;; esac
done
if [ "$mode" = enc ]; then
  r=$(head -n1 "$key")
  { echo "age-encryption.org/v1 $r"; if [ -n "$in" ]; then cat "$in"; else cat; fi; } > "$out"
else
  want=$(grep -m1 '^# public key:' "$key" | sed 's/^# public key: //')
  [ "$(head -n1 "$in")" = "age-encryption.org/v1 $want" ] || { echo "no identity matched" >&2; exit 1; }
  if [ -n "$out" ]; then tail -n +2 "$in" > "$out"; else tail -n +2 "$in"; fi
fi
"""
FAKE_KEYGEN = r"""#!/bin/sh
[ "$1" = "-o" ] || exit 2
printf '# created: lab\n# public key: age1labdrillrecipient\nAGE-SECRET-KEY-1LABDRILLONLY\n' > "$2"
"""
OWNER_RECIPIENT = "age1labownerrecipientqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    cfgd = home / ".config/zoe-backup"
    cfgd.mkdir(parents=True)
    binp = tmp_path / "bin"
    binp.mkdir()
    (binp / "restic").write_text("#!/bin/sh\nexit 0\n")
    (binp / "age").write_text(FAKE_AGE)
    (binp / "age-keygen").write_text(FAKE_KEYGEN)
    for b in binp.iterdir():
        b.chmod(0o755)
    target = tmp_path / "external-disk"
    target.mkdir()
    (cfgd / "restic.pass").write_text("box-key")
    (cfgd / "age-recipients.txt").write_text(OWNER_RECIPIENT + "\n")
    (cfgd / "offbox.env").write_text(
        f"ZOE_BACKUP_TARGET=local\nZOE_BACKUP_TARGET_DIR={target}\nRESTIC_PASSWORD_FILE={cfgd / 'restic.pass'}\n"
        f"ZOE_BACKUP_AGE_RECIPIENTS_FILE={cfgd / 'age-recipients.txt'}\nRESTIC_BIN={binp / 'restic'}\nAGE_BIN={binp / 'age'}\n"
        "ZOE_OFFBOX_ALLOW_SAME_DEVICE=1\n")      # tmp is on the home device here; the guard has its own tests
    for f in cfgd.iterdir():
        f.chmod(0o600)
    p = ob.Paths(home=home, checkout=tmp_path / "co", config_dir=cfgd, state_dir=tmp_path / "state", stage_dir=tmp_path / "stage")
    return p, target, binp


def _no_lab_override(p):
    env = p.config_dir / "offbox.env"
    env.write_text(env.read_text().replace("ZOE_OFFBOX_ALLOW_SAME_DEVICE=1\n", ""))


def _main_env(monkeypatch, p, sent):
    monkeypatch.setenv("ZOE_OFFBOX_HOME", str(p.home))
    monkeypatch.setenv("ZOE_OFFBOX_CONFIG_DIR", str(p.config_dir))
    monkeypatch.setenv("ZOE_OFFBOX_STATE_DIR", str(p.state_dir))
    monkeypatch.setenv("ZOE_OFFBOX_STAGE_DIR", str(p.stage_dir))
    monkeypatch.setattr(ob, "alert", lambda text: sent.append(text) or True)


# ── target adapters ─────────────────────────────────────────────────────────────────────────────────────────────

def test_a_local_directory_target_loads_with_no_rest_credentials(box):
    p, target, _ = box
    cfg = ob.load_config(p)
    assert cfg.target.kind == "local" and cfg.target.prunes_on_box
    assert cfg.env["RESTIC_REPOSITORY"] == str(target)
    assert not any(k.startswith("RESTIC_REST_") for k in cfg.env)


def test_the_rest_target_is_still_the_default_and_unchanged(box):
    p, _, _ = box
    env = p.config_dir / "offbox.env"
    env.write_text(env.read_text().replace("ZOE_BACKUP_TARGET=local\n", "")
                   + "RESTIC_REPOSITORY=rest:https://backup.example/hx/\nRESTIC_REST_USERNAME=hx\nRESTIC_REST_PASSWORD=p\n")
    cfg = ob.load_config(p)
    assert cfg.target.kind == "rest" and not cfg.target.prunes_on_box
    assert cfg.env["RESTIC_REST_USERNAME"] == "hx"


def test_an_unknown_target_kind_is_not_configured(box):
    p, _, _ = box
    env = p.config_dir / "offbox.env"
    env.write_text(env.read_text().replace("ZOE_BACKUP_TARGET=local", "ZOE_BACKUP_TARGET=s3"))
    with pytest.raises(ob.NotConfigured, match="not one of"):
        ob.load_config(p)


def test_a_target_on_the_same_device_as_the_live_data_is_refused(box, monkeypatch):
    p, _, _ = box
    _no_lab_override(p)
    with pytest.raises(ob.Refused, match="not off-box"):
        ob.load_config(p)


def test_an_unmounted_disk_whose_mountpoint_is_on_the_root_disk_is_a_missing_target(box, monkeypatch):
    """Home on its own filesystem: the empty mountpoint of an unmounted disk is not on home's device, so the
    same-device check passes it. It is on the root filesystem, which is the box itself: a missing target, alerted."""
    p, target, _ = box
    _no_lab_override(p)
    real = target.stat().st_dev
    monkeypatch.setattr(ob.LocalDirTarget, "_root_dev", staticmethod(lambda: real))
    orig = type(p.home).stat

    def fake_stat(self, *a, **k):
        st = orig(self, *a, **k)
        if self == p.home:
            return os.stat_result((st.st_mode, st.st_ino, real + 1) + tuple(st)[3:])
        return st
    monkeypatch.setattr(type(p.home), "stat", fake_stat)
    with pytest.raises(ob.TargetMissing, match="root filesystem"):
        ob.load_config(p)
    # control: a target on neither home's device nor the root's is accepted
    monkeypatch.setattr(ob.LocalDirTarget, "_root_dev", staticmethod(lambda: real + 2))
    assert ob.load_config(p).target.kind == "local"


def test_retention_still_runs_when_a_tier_fails(box, monkeypatch):
    """A run that aborts while shipping (encrypt, restic, manifest) must still prune: otherwise repeated failures
    leave household snapshots past the 35-day bound. Control: a target the box does not prune is left alone."""
    p, _, _ = box
    cfg = ob.load_config(p)
    pruned = []
    monkeypatch.setattr(ob, "apply_retention", lambda c: pruned.append(1) or [])

    def boom(*a, **k):
        raise RuntimeError("shipping failed")
    monkeypatch.setattr(ob, "_ship_tiers", boom)
    with pytest.raises(RuntimeError, match="shipping failed"):
        ob.cmd_backup(p, cfg, datetime.now(timezone.utc))
    assert pruned == [1]
    monkeypatch.setattr(type(cfg.target), "prunes_on_box", False)
    with pytest.raises(RuntimeError):
        ob.cmd_backup(p, cfg, datetime.now(timezone.utc))
    assert pruned == [1]


def test_a_failing_prune_never_hides_the_tier_failure(box, monkeypatch):
    p, _, _ = box
    cfg = ob.load_config(p)

    def bad_prune(c):
        raise OSError("prune broke")
    monkeypatch.setattr(ob, "apply_retention", bad_prune)

    def boom(*a, **k):
        raise RuntimeError("shipping failed")
    monkeypatch.setattr(ob, "_ship_tiers", boom)
    with pytest.raises(RuntimeError, match="shipping failed"):
        ob.cmd_backup(p, cfg, datetime.now(timezone.utc))


# ── loud failure ────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_missing_target_disk_is_an_alerted_failure(box, monkeypatch):
    p, target, _ = box
    target.rmdir()
    with pytest.raises(ob.TargetMissing, match="not there"):
        ob.load_config(p)
    sent: list[str] = []
    _main_env(monkeypatch, p, sent)
    assert ob.main(["backup", "--ignore-window"]) == 4
    assert sent and "not there" in sent[0]


@pytest.mark.parametrize("key", ["restic.pass", "age-recipients.txt"])
def test_a_missing_key_on_a_configured_box_is_an_alerted_failure(box, monkeypatch, key):
    """Negative control: before this change a missing key file was NotConfigured -> exit 2 with NO alert."""
    p, _, _ = box
    (p.config_dir / key).unlink()
    with pytest.raises(ob.KeyMissing, match="missing") as err:
        ob.load_config(p)
    # the message is printed and alerted: it names the setting, never the path the setting holds
    assert str(p.config_dir) not in str(err.value) and key not in str(err.value)
    sent: list[str] = []
    _main_env(monkeypatch, p, sent)
    assert ob.main(["drill", "--force", "--ignore-window"]) == 4
    assert sent and str(p.config_dir) not in sent[0] and key not in sent[0]
    assert sent and "missing" in sent[0]


def test_a_box_that_was_never_configured_stays_quiet(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setenv("ZOE_OFFBOX_HOME", str(tmp_path))
    monkeypatch.setenv("ZOE_OFFBOX_CONFIG_DIR", str(tmp_path / "nope"))
    monkeypatch.setattr(ob, "alert", lambda text: sent.append(text))
    assert ob.main(["backup", "--ignore-window"]) == 2 and not sent


@pytest.mark.parametrize("kind", ["rest", "local"])
@pytest.mark.parametrize("key", ["restic.pass", "age-recipients.txt"])
@pytest.mark.parametrize("command", ["backup", "drill"])
def test_missing_key_alert_cadence_and_recovery(box, monkeypatch, kind, key, command):
    p, _, _ = box
    if kind == "rest":
        env = p.config_dir / "offbox.env"
        env.write_text(env.read_text().replace("ZOE_BACKUP_TARGET=local\n", "")
                       + "RESTIC_REPOSITORY=rest:https://backup.example/lab/\n"
                         "RESTIC_REST_USERNAME=lab\nRESTIC_REST_PASSWORD=synthetic\n")
    key_file = p.config_dir / key
    contents = key_file.read_text()
    key_file.unlink()
    sent = []
    _main_env(monkeypatch, p, sent)
    now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls):
            return now

    monkeypatch.setattr(ob, "datetime", Clock)
    monkeypatch.setattr(ob, "cmd_backup", lambda *a: 0)
    monkeypatch.setattr(ob, "cmd_drill", lambda *a: 0)
    args = [command, "--ignore-window"]
    assert ob.main(args) == 4
    assert len(sent) == 1
    for days in [0, 1, 2, 3, 4, 5, 6]:
        now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc) + timedelta(days=days)
        assert ob.main(args) == 4
        assert len(sent) == 1
    now += timedelta(days=1)
    assert ob.main(args) == 4
    assert len(sent) == 2 and "weekly reminder" in sent[-1]
    key_file.write_text(contents)
    key_file.chmod(0o600)
    assert ob.main(args) == 0
    assert len(sent) == 3 and "configuration recovered" in sent[-1]
    state = json.loads((p.state_dir / "key_alert.json").read_text())
    assert "alert_at" not in state and "alert_since" not in state
    assert ob.main(args) == 0 and len(sent) == 3
    key_file.unlink()
    assert ob.main(args) == 4 and len(sent) == 4  # new transition, even on the same day
    for text in sent:
        assert str(p.home) not in text and str(key_file) not in text
        assert key not in text and contents.strip() not in text
        assert "box-key" not in text and OWNER_RECIPIENT not in text


def test_missing_key_alert_retries_until_handed_off(box, monkeypatch):
    p, _, _ = box
    (p.config_dir / "restic.pass").unlink()
    sent = []
    _main_env(monkeypatch, p, sent)
    monkeypatch.setattr(ob, "alert", lambda text: sent.append(text) or False)
    for _ in range(2):
        assert ob.main(["backup", "--ignore-window"]) == 4
    assert len(sent) == 2
    assert not (p.state_dir / "key_alert.json").exists()


# ── dry run ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_plan_counts_and_sizes_and_never_names_a_file(box, monkeypatch, capsys):
    p, _, _ = box
    z = p.home / ".zoe"
    (z / "data").mkdir(parents=True)
    (z / "data" / "diary-of-quillon-marsh.jsonl").write_bytes(b"x" * 1000)       # synthetic name in a FILE NAME
    (z / "backups" / "old").mkdir(parents=True)
    (z / "backups" / "old" / "raw.jsonl").write_bytes(b"y" * 5000)              # excluded by policy
    (p.home / ".zoe-voice-samples").mkdir()
    (p.home / ".zoe-voice-samples" / "clip.wav").write_bytes(b"z" * 300)
    pl = ob.plan(p)
    assert pl["household"]["zoe"] == {"files": 1, "bytes": 1000, "unreadable": 0}
    assert pl["household"]["voice-samples"]["files"] == 1
    sent: list[str] = []
    _main_env(monkeypatch, p, sent)
    monkeypatch.setenv("ZOE_OFFBOX_CHECKOUT", str(p.checkout))
    assert ob.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "household:" in out and "target: local - ready" in out and "drill key: no" in out
    assert "quillon" not in out.lower() and "diary" not in out and "clip.wav" not in out
    assert not p.stage_dir.exists() and not sent                                  # wrote nothing, alerted nothing


def test_plan_reports_not_ready_without_failing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZOE_OFFBOX_HOME", str(tmp_path))
    monkeypatch.setenv("ZOE_OFFBOX_CONFIG_DIR", str(tmp_path / "nope"))
    assert ob.main(["plan"]) == 0
    assert "target: NOT READY" in capsys.readouterr().out


# ── box-side retention for a target the box owns ───────────────────────────────────────────────────────────────

def test_a_local_target_applies_the_same_retention_as_the411(box, monkeypatch):
    p, _, _ = box
    cfg = ob.load_config(p)
    calls = []

    class R:
        returncode = 0

    monkeypatch.setattr(ob, "restic", lambda c, *a, check=True, **k: calls.append(a) or R())
    assert ob.apply_retention(cfg) == []
    assert [a[2] for a in calls] == [f"zoe-{t}" for t in ob.RETENTION]
    for a, tier in zip(calls, ob.RETENTION):
        assert a[0] == "forget" and a[-1] == "--prune" and list(a[5:7]) == ["--group-by", "host,tags"] and list(a[7:-1]) == ob.forget_flags(tier)
    R.returncode = 1
    assert len(ob.apply_retention(cfg)) == len(ob.RETENTION)                    # a failed prune is a reported problem


# ── the drill canary: restore proof of the encrypted archive ──────────────────────────────────────────────────────

def test_drill_key_canary_roundtrip_and_tamper(box, monkeypatch):
    p, _, binp = box
    cfg = ob.load_config(p)
    stage = p.stage_dir / "household"
    stage.mkdir(parents=True)
    assert ob.write_canary(cfg, p, stage) is None                                 # no drill key: no canary
    f, notes = ob.verify_canary(cfg, p, stage, None)
    assert f == [] and "ciphertext only" in notes[0]
    assert ob.cmd_drill_key(p, age_keygen=str(binp / "age-keygen")) == 0
    ident, recip = ob.drill_key_paths(p)
    assert oct(ident.stat().st_mode & 0o777) == "0o600" and recip.read_text().startswith("age1")
    assert not ident.resolve().is_relative_to(p.config_dir.resolve())           # never where load_config forbids an identity
    ob.load_config(p)                                                           # and the config-dir identity guard still passes
    assert ob.cmd_drill_key(p, age_keygen=str(binp / "age-keygen")) == 2         # never overwrites
    sha = ob.write_canary(cfg, p, stage)
    assert sha and (stage / ob.DRILL_CANARY).read_bytes().startswith(b"age-encryption.org/v1 age1labdrill")
    assert ob.verify_canary(cfg, p, stage, sha)[0] == []
    assert "wrong plaintext" in ob.verify_canary(cfg, p, stage, "0" * 64)[0][0]   # a different canary is caught
    can = stage / ob.DRILL_CANARY
    can.write_bytes(can.read_bytes().replace(b"age1labdrill", b"age1tampered"))
    assert "does not decrypt" in ob.verify_canary(cfg, p, stage, sha)[0][0]
    can.unlink()
    assert "no drill canary" in ob.verify_canary(cfg, p, stage, sha)[0][0]


def test_the_drill_key_cannot_open_household_ciphertext(box, tmp_path):
    """The household tier is encrypted to the OWNER's recipients only: the box-held drill key opens the canary, nothing else."""
    p, _, binp = box
    cfg = ob.load_config(p)
    assert ob.cmd_drill_key(p, age_keygen=str(binp / "age-keygen")) == 0
    src = tmp_path / "fact.txt"
    src.write_text("a planted household line\n")
    dst = tmp_path / "fact.age"
    ob.age_encryptor(cfg.age, cfg.recipients)(src, dst)
    stage = tmp_path / "restored"
    stage.mkdir()
    (stage / ob.DRILL_CANARY).write_bytes(dst.read_bytes())                      # pretend the household file were the canary
    assert "does not decrypt" in ob.verify_canary(cfg, p, stage, None)[0][0]


# ── a night without a good copy is a failure wherever its result is read (#2516 follow-up) ──────────────────────

# Just enough restic: one JSON "repository" in the target directory. `forget` groups by host + PATHS unless told otherwise,
# as the real one does (restic v0.19.1 cmd_forget.go), and keeps what is inside the longest --keep-within-* window of each
# group's newest snapshot. `<repo>/fault` breaks the COPY while `backup` still prints its summary and exits 0.
FAKE_RESTIC = """#!%s
import json, os, sys
from datetime import datetime, timedelta
from pathlib import Path
repo = Path(os.environ["RESTIC_REPOSITORY"])
db = repo / "db.json"
snaps = json.loads(db.read_text()) if db.exists() else []
fault = (repo / "fault").read_text() if (repo / "fault").exists() else ""
cmd, args, opts, rest = sys.argv[1], sys.argv[2:], {}, []
while args:
    a = args.pop(0)
    if a in ("--json", "--no-scan", "--prune"):
        continue
    if a.startswith("--"):
        opts[a] = args.pop(0)
    else:
        rest.append(a)
if cmd == "backup":
    files = {}
    for root in map(Path, rest):
        for f in ([root] if root.is_file() else sorted(x for x in root.rglob("*") if x.is_file())):
            files[str(f)] = f.read_bytes().hex()
    if fault == "missing":
        files.pop(sorted(files)[0])
    if fault == "short":
        files[sorted(files)[0]] = ""
    if fault == "corrupt":
        files = {k: "00" * (len(v) // 2) for k, v in files.items()}
    sid = "%%064x" %% (len(snaps) + 1)
    snaps.append({"id": sid, "host": opts["--host"], "tags": [opts["--tag"]], "paths": rest, "files": files,
                  "time": datetime.now().astimezone().isoformat()})
    db.write_text(json.dumps(snaps))
    if fault == "partial":      # the real exit 3: "at least one source file could not be read"
        sys.exit(3)
    print(json.dumps({"message_type": "summary", "snapshot_id": sid}))
elif cmd in ("ls", "dump"):
    if fault == "unreachable":
        sys.exit("Fatal: unable to open repository")
    files = next(s for s in snaps if s["id"] == rest[0])["files"]
    if cmd == "dump":
        sys.stdout.buffer.write(bytes.fromhex(files[rest[1]]))
    else:
        print(json.dumps({"message_type": "snapshot"}))
        for k, v in files.items():
            print(json.dumps({"type": "file", "path": k, "size": len(v) // 2}))
elif cmd == "forget":
    days = max([int(v[:-1]) for k, v in opts.items() if k.startswith("--keep-within")] or [10000])
    groups = {}
    for s in snaps:
        if opts["--tag"] in s["tags"]:
            by = opts.get("--group-by", "host,paths").split(",")
            groups.setdefault(json.dumps([s[g] for g in by]), []).append(s)
    for g in groups.values():
        edge = max(datetime.fromisoformat(s["time"]) for s in g) - timedelta(days=days)
        snaps = [s for s in snaps if s not in g or datetime.fromisoformat(s["time"]) >= edge]
    db.write_text(json.dumps(snaps))
""" % sys.executable


@pytest.fixture
def night(box, monkeypatch):
    """A configured box with invented sources and the stub repository: ``night()`` is one nightly run's exit code."""
    p, target, binp = box
    (binp / "restic").write_text(FAKE_RESTIC)
    for rel in (".zoe-backups/postgres/zoe-1.dump.gz", ".zoe-backups/mempalace/mempalace-1.tar.gz", ".zoe/data/notes.jsonl",
                ob.PANEL_WAKE_BACKUP, "models/functiongemma-router/lab.gguf"):
        f = p.home / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"invented {rel}")
    sent: list[str] = []
    _main_env(monkeypatch, p, sent)
    monkeypatch.setenv("ZOE_OFFBOX_CHECKOUT", str(p.checkout))
    monkeypatch.setenv("ZOE_OFFBOX_ETC_SYSTEMD", str(p.home / "no-etc"))
    monkeypatch.setenv("ZOE_OFFBOX_CRONTAB_FILE", str(p.home / "no-crontab"))
    monkeypatch.setenv("ZOE_OFFBOX_SKIP_PG_GLOBALS", "1")

    def run(*args):
        return ob.main(["backup", *(args or ("--ignore-window",))])
    run.p, run.target, run.sent = p, target, sent
    run.status = lambda: json.loads((p.state_dir / "last_backup.json").read_text())
    return run


def _unit_says_success(rc: int) -> bool:
    """What systemd, and so the night flow's stage, makes of an exit code: 0, or anything SuccessExitStatus= lists."""
    unit = (REPO / "scripts/setup/systemd/zoe-offbox-backup.service").read_text()
    listed = [x for ln in unit.splitlines() if ln.startswith("SuccessExitStatus=") for x in ln.split("=", 1)[1].split()]
    return rc == 0 or str(rc) in listed


def test_a_good_night_is_verified_and_recorded_ok(night):
    assert night() == 0 and not night.sent
    st = night.status()
    assert st["ok"] is True and st["status"] == "ok" and st["last_ok"] == st["time"] and st["problems"] == []
    assert {t: s["verified"] for t, s in st["snapshots"].items()} == dict.fromkeys(ob.RETENTION, True)


@pytest.mark.parametrize("key", ["restic.pass", "age-recipients.txt"])
def test_a_missing_key_is_a_failed_night_for_the_unit_and_the_status_file(night, key):
    """The recorded defect: exit 3, which the unit listed as success, over the night before's good record."""
    assert night() == 0
    good = night.status()
    (night.p.config_dir / key).unlink()
    rc = night()
    assert not _unit_says_success(rc) and rc != ob.EXIT_REFUSED_QUIET
    st = night.status()
    assert st["ok"] is False and st["status"] == "refused" and st["snapshots"] == {}
    assert st["last_ok"] == good["time"]
    assert night.sent


def test_every_refusal_is_a_failed_unit(night, monkeypatch):
    """Low memory (loud) and the night window (quiet) copied nothing either."""
    monkeypatch.setattr(ob, "in_quiet_hours", lambda now: False)
    monkeypatch.setattr(ob, "mem_available_mb", lambda: 10)
    monkeypatch.setenv("ZOE_OFFBOX_MEM_FLOOR_MB", "1500")
    assert ob.main(["backup"]) == ob.EXIT_REFUSED_LOUD and len(night.sent) == 1
    monkeypatch.setattr(ob, "in_quiet_hours", lambda now: True)
    assert ob.main(["backup"]) == ob.EXIT_REFUSED_QUIET and len(night.sent) == 1
    assert night.status()["ok"] is False
    assert not _unit_says_success(ob.EXIT_REFUSED_LOUD) and not _unit_says_success(ob.EXIT_REFUSED_QUIET)


@pytest.mark.parametrize("fault,why", [("missing", "missing or the wrong size"), ("short", "missing or the wrong size"),
                                       ("corrupt", "does not match its checksum"), ("unreachable", "NOT verified")])
def test_a_copy_the_target_does_not_hold_is_not_a_success(night, fault, why):
    """restic said "summary" and exited 0 each time; only reading the target back shows the fault."""
    (night.target / "fault").write_text(fault)
    rc = night()
    st = night.status()
    assert rc == 1 and not _unit_says_success(rc)
    assert st["ok"] is False and st["last_ok"] is None and night.sent
    assert len(st["problems"]) == 3 and all(why in x for x in st["problems"])       # every tier still shipped and was checked
    assert not any(s["verified"] for s in st["snapshots"].values())


def test_a_partial_or_killed_run_never_leaves_the_last_good_record_standing(night, monkeypatch):
    assert night() == 0
    good = night.status()["time"]
    (night.target / "fault").write_text("partial")
    assert night() == 1
    st = night.status()
    assert st["ok"] is False and st["status"] == "failed" and st["last_ok"] == good

    def killed(*a, **k):
        raise SystemExit(143)
    monkeypatch.setattr(ob, "_ship_tiers", killed)
    with pytest.raises(SystemExit):
        night()
    assert night.status()["ok"] is False and night.status()["status"] == "running"


def test_moving_the_stage_directory_does_not_strand_old_snapshots(night):
    """The other recorded defect: restic's default grouping is per PATH, so snapshots of a former stage directory were
    never compared with the new ones and outlived the 35-day bound for ever. Each old snapshot has its own former path: two on one path would age each other out
    even with the default grouping. The one inside the window stays."""
    now = datetime.now(timezone.utc)
    (night.target / "db.json").write_text(json.dumps([
        {"id": f"old{d}", "host": ob.HOST_TAG, "tags": ["zoe-household"], "paths": [f"/former{d}/stage/household"], "files": {},
         "time": (now - timedelta(days=d)).isoformat()} for d in (60, 3)]))
    assert night() == 0
    ids = [s["id"] for s in json.loads((night.target / "db.json").read_text()) if s["tags"] == ["zoe-household"]]
    assert "old60" not in ids and "old3" in ids and len(ids) == 2
