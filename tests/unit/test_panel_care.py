"""scripts/setup/panel_care.py against a FAKE panel - nothing here reaches a network or a real panel.

A fake ``ssh`` on PATH runs each remote command with bash inside a temp "panel home", beside a fake
``systemctl`` (a restart "starts" the daemon file now in place and writes /health + log lines the way
the real daemon would) and a fake ``curl``. Markers inside the deployed daemon file choose its fate:
FAKE_NO_START, FAKE_NO_HEALTH, FAKE_TRACEBACK, FAKE_NO_LISTEN, FAKE_DEGRADED. The backup copy never
carries a marker, so a revert really brings back a healthy daemon. The fake ssh refuses any command
naming /etc or /opt, so no test can read this box's real files. Each failure test has a control: the
same assertion fails on the happy path, or the opposite run passes.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
SETUP = REPO / "scripts" / "setup"
spec = importlib.util.spec_from_file_location("panel_care", SETUP / "panel_care.py")
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)
ALIAS = "test-panel-alias"

FAKE_SSH = r"""#!/usr/bin/env bash
while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; -*) shift;; *) break;; esac; done
host="$1"; shift
printf '%s\n' "$*" >> "$FAKE_STATE/ssh.log"
[ "${FAKE_SSH_DOWN:-0}" = 1 ] && exit 255
[ "$host" = "test-panel-alias" ] || { echo "unknown host" >&2; exit 255; }
case "$*" in *" /etc/"*|*" /opt/"*|*"/etc/"*|*"/opt/"*) echo "fake ssh: refused a real-host path" >&2; exit 99;; esac
cd "$FAKE_HOME" || exit 255
export HOME="$FAKE_HOME" PATH="$FAKE_RBIN:$PATH"
if [ "${FAKE_CORRUPT_STAGE:-0}" = 1 ] && [[ "$*" == "cat > "*"/new."* ]]; then
  { cat; echo "# corrupted in transit"; } | bash -c "$*"; exit $?
fi
if [[ "$*" == *".panel-care.new"* ]] && [ -n "${FAKE_DROP_PUSH_AT:-}" ]; then   # the Nth settings write: connection drops
  n=$(( $(cat "$FAKE_STATE/pushes" 2>/dev/null || echo 0) + 1 )); echo $n > "$FAKE_STATE/pushes"
  [ "$n" = "$FAKE_DROP_PUSH_AT" ] && { cat >/dev/null; exit 255; }
fi
pre=""
if [[ "$*" == *"mv -f "*"zoe_voice_daemon.py"* ]] && [ ! -e "$FAKE_STATE/swapped" ]; then   # the FIRST deploy swap only
  touch "$FAKE_STATE/swapped"
  [ "${FAKE_DROP_AFTER_MV:-0}" = 1 ] && pre='mv(){ command mv "$@"; exit 255; }; export -f mv; '
  [ "${FAKE_HANG_AFTER_MV:-0}" = 1 ] && pre='mv(){ command mv "$@"; sleep 30; }; export -f mv; '
  # a remote writer that OUTLIVES the local ssh: the first rename now, every later one 12 s later, in the background
  [ "${FAKE_LINGER_MV:-0}" = 1 ] && pre='mv(){ if [ -e "$FAKE_STATE/first_mv" ]; then ( data=$(cat "$2"); sleep 12; printf "%s\n" "$data" > "$3" ) >/dev/null 2>&1 </dev/null & else touch "$FAKE_STATE/first_mv"; command mv "$@"; fi; }; export -f mv; '
fi
if [ -n "${FAKE_TAMPER:-}" ] && [[ "$*" == *"mv -f "*".panel-care.new"* ]] \
   && { [ "${FAKE_TAMPER_ALWAYS:-0}" = 1 ] || [ ! -e "$FAKE_STATE/tampered" ]; }; then   # a rename that lands WRONG (content or mode)
  touch "$FAKE_STATE/tampered"
  [ "$FAKE_TAMPER" = content ] && pre='mv(){ command mv "$@"; echo tampered >> "$3"; }; export -f mv; '
  [ "$FAKE_TAMPER" = mode ] && pre='mv(){ command mv "$@"; chmod 666 "$3"; }; export -f mv; '
fi
exec bash -c "$pre$*"
"""

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
S="$FAKE_STATE"; d="$HOME/.zoe-voice/zoe_voice_daemon.py"; log="$HOME/.zoe-voice/voice.log"
case "$2" in
  list-jobs)
    [ "${FAKE_LISTJOBS_FAILS:-0}" = 1 ] && exit 1                # the manager cannot be asked (bus down): no output, exit 1
    # the user manager's queue: FAKE_MANAGER_JOB keeps a restart of the unit queued there (a killed client does not cancel it)
    [ "${FAKE_MANAGER_JOB:-0}" = 1 ] && echo "42 zoe-voice.service restart running"
    exit 0 ;;                                                    # like the real one: an empty queue is exit 0
  is-active)
    n=$(( $(cat "$S/isactive_n" 2>/dev/null || echo 0) + 1 )); echo $n > "$S/isactive_n"
    if [ "$n" = 2 ] && grep -q FAKE_LATE_TRACEBACK "$d"; then      # a crash just after the listening line
      printf 'Traceback (most recent call last):\n  File "x", line 9\nValueError: late\n' >> "$log"
    fi
    a="$(cat "$S/active" 2>/dev/null || echo inactive)"; echo "$a"; [ "$a" = active ] ;;
  daemon-reload)
    echo daemon-reload >> "$S/events"
    if [ "${FAKE_RELOAD_FAILS_ONCE:-0}" = 1 ] && [ ! -e "$S/reload_failed" ]; then touch "$S/reload_failed"; exit 1; fi ;;
  restart)
    echo restart >> "$S/events"; rm -f "$S/health.json"; echo 0 > "$S/isactive_n"
    if [ "${FAKE_HANG_RESTART_ALWAYS:-0}" = 1 ] || grep -q FAKE_HANG_RESTART "$d" \
       || grep -q FAKE_HANG "$HOME/.zoe-voice/.env.voice" 2>/dev/null; then echo activating > "$S/active"; sleep 30; fi
    if [ "${FAKE_RESTART_BROKEN:-0}" = 1 ] || grep -q FAKE_NO_START "$d" \
       || grep -q FAKE_BREAK "$HOME/.zoe-voice/.env.voice" 2>/dev/null; then echo failed > "$S/active"; exit 1; fi
    echo active > "$S/active"
    if grep -q FAKE_INTERLEAVED "$d"; then
      printf 'Traceback (most recent call last):\n  File "x", line 1\nINFO the words someone said\nRuntimeError: x\n' >> "$log"
    fi
    if grep -q FAKE_TRACEBACK "$d"; then
      printf 'Traceback (most recent call last):\n  File "x", line 1\nRuntimeError: words someone said\n' >> "$log"
    fi
    if ! grep -q FAKE_NO_HEALTH "$d"; then
      sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("sha","unknown"))' "$HOME/.zoe-voice/BUILD.json" 2>/dev/null || echo unknown)"
      st=ok; grep -q FAKE_DEGRADED "$d" && st=degraded
      grep -q FAKE_OTHER_BUILD "$HOME/.zoe-voice/.env.voice" 2>/dev/null && sha=someone-elses-build   # a DIFFERENT daemon answers
      code="$(sha256sum < "$d" | cut -c1-64)"; grep -q FAKE_NO_CODE_SHA "$d" && code=""
      printf '{"status": "%s", "build": "%s", "code_sha256": "%s", "uptime_s": 1}' "$st" "$sha" "$code" > "$S/health.json"
    fi
    grep -q FAKE_NO_LISTEN "$d" || echo "INFO Listening on panel=test | wake phrase: x" >> "$log"
    # the daemon came up, but the restart command itself reports failure (once)
    if [ "${FAKE_RESTART_EXIT1_ONCE:-0}" = 1 ] && [ ! -e "$S/exit1_done" ]; then touch "$S/exit1_done"; exit 1; fi ;;
esac
"""

FAKE_TIMEOUT = r"""#!/usr/bin/env bash
# the remote `timeout`: real, unless FAKE_TIMEOUT_BROKEN makes the FIRST swap job (a rename job) ignore its limit and hang
if [ "${FAKE_TIMEOUT_BROKEN:-0}" = 1 ] && [ ! -e "$FAKE_STATE/hung" ] && [[ "$*" == *"mv -f "* ]]; then
  touch "$FAKE_STATE/hung"; shift 3; "$@"; rc=$?; sleep 60; exit $rc
fi
exec /usr/bin/timeout "$@"
"""

FAKE_PGREP = r"""#!/usr/bin/env bash
[ "${FAKE_PGREP_STUCK:-0}" = 1 ] && { echo 1; exit 0; }      # a session that never seems to go away
[ "${FAKE_PGREP_BROKEN:-0}" = 1 ] && exit 3                   # pgrep itself fails (not "no match", which is exit 1)
exec /usr/bin/pgrep "$@"
"""

FAKE_CURL = r"""#!/usr/bin/env bash
[ -f "$FAKE_STATE/health.json" ] && cat "$FAKE_STATE/health.json" && exit 0
exit 7
"""


def _sources(daemon: str, req: str = "requests>=2\n") -> dict[str, str]:
    files = {n: f"# {n}\nVALUE = 1\n" for n in pc.SHIPPED_FILES if n.endswith(".py")}
    files.update({"zoe_voice_daemon.py": daemon, "zoe_speaker_resnet34_artifacts.json": '{"a": 1}\n',
                  "fetch_speaker_models.sh": "#!/usr/bin/env bash\necho fetch\n", "pi-requirements.txt": req})
    return files


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class World:
    def __init__(self, tmp: Path, monkeypatch):
        self.tmp, self.mp = tmp, monkeypatch
        self.repo, self.home, self.state = tmp / "repo", tmp / "panel", tmp / "state"
        self.setup = self.repo / "scripts" / "setup"
        for d in (self.setup, self.home / ".zoe-voice" / "venv" / "bin", self.state, tmp / "bin", tmp / "rbin"):
            d.mkdir(parents=True)
        for name, body, where in (("ssh", FAKE_SSH, "bin"), ("systemctl", FAKE_SYSTEMCTL, "rbin"), ("curl", FAKE_CURL, "rbin"),
                                  ("timeout", FAKE_TIMEOUT, "rbin"), ("pgrep", FAKE_PGREP, "rbin")):
            (tmp / where / name).write_text(body)
            (tmp / where / name).chmod(0o755)
        (self.home / ".zoe-voice" / "venv" / "bin" / "python3").symlink_to(sys.executable)
        _git(self.tmp, "init", "-q", str(self.repo))
        _git(self.repo, "config", "user.email", "t@example.invalid")
        _git(self.repo, "config", "user.name", "t")
        self.v1 = self.commit(_sources('print("v1")\n'), "v1")
        for n, body in _sources('print("v1")\n').items():       # the panel runs v1, deployed by this tool
            (self.home / ".zoe-voice" / n).write_text(body)
            (self.home / ".zoe-voice" / n).chmod(0o755 if n.endswith(".sh") else 0o644)
        (self.home / ".zoe-voice" / "BUILD.json").write_text(json.dumps({"sha": self.v1}))
        (self.home / ".zoe-voice" / "voice.log").write_text("INFO old line\n")
        for k, v in {"FAKE_STATE": self.state, "FAKE_HOME": self.home, "FAKE_RBIN": tmp / "rbin",
                     "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}"}.items():
            monkeypatch.setenv(k, str(v))
        for k in ("FAKE_SSH_DOWN", "FAKE_CORRUPT_STAGE", "FAKE_RESTART_BROKEN", "PANEL_SSH_HOST", "FAKE_DROP_PUSH_AT",
                  "FAKE_DROP_AFTER_MV", "FAKE_HANG_AFTER_MV", "FAKE_HANG_RESTART_ALWAYS", "FAKE_LINGER_MV",
                  "FAKE_TIMEOUT_BROKEN", "FAKE_PGREP_STUCK", "FAKE_RELOAD_FAILS_ONCE", "FAKE_LISTJOBS_FAILS",
                  "FAKE_PGREP_BROKEN", "FAKE_MANAGER_JOB", "FAKE_RESTART_EXIT1_ONCE", "FAKE_TAMPER", "FAKE_TAMPER_ALWAYS"):
            monkeypatch.delenv(k, raising=False)
        self.extra: list[str] = []
        self.restart_fake()

    def put_on_panel(self, daemon: str) -> str:
        """Commit a daemon version and make it the one the panel runs (deployed by this tool)."""
        sha = self.commit(_sources(daemon), "panel version")
        (self.home / ".zoe-voice" / "zoe_voice_daemon.py").write_text(daemon)
        (self.home / ".zoe-voice" / "BUILD.json").write_text(json.dumps({"sha": sha}))
        self.restart_fake()
        return sha

    def commit(self, files: dict[str, str], msg: str) -> str:
        for n, body in files.items():
            (self.setup / n).write_text(body)
            (self.setup / n).chmod(0o755 if n.endswith(".sh") else 0o644)
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", msg)
        return _git(self.repo, "rev-parse", "HEAD")

    def restart_fake(self):
        subprocess.run(["bash", str(self.tmp / "rbin" / "systemctl"), "--user", "restart", "zoe-voice"],
                       env={**os.environ, "HOME": str(self.home), "FAKE_RESTART_BROKEN": "0",
                            "FAKE_HANG_RESTART_ALWAYS": "0"}, check=True)
        (self.state / "events").write_text("")
        (self.state / "ssh.log").write_text("")

    def run(self, *args: str) -> int:
        return pc.main(["--host", ALIAS, "--repo", str(self.repo), "--health-port", "9", "--verify-timeout", "1",
                        "--ready-timeout", "1", "--log-timeout", "1", "--poll", "0.05", "--settle", "0.1",
                        "--ssh-timeout", "6", "--restart-timeout", "2", *self.extra,
                        "--backup-root", str(self.tmp / "backups"), *args])

    def panel(self, name: str = "zoe_voice_daemon.py") -> str:
        p = self.home / ".zoe-voice" / name
        return p.read_text() if p.exists() else "<missing>"

    def build(self) -> str:
        return json.loads(self.panel("BUILD.json"))["sha"]

    def restarts(self) -> int:
        return (self.state / "events").read_text().count("restart")

    def ssh_log(self) -> str:
        return (self.state / "ssh.log").read_text()

    def healthy(self) -> bool:
        return (self.state / "active").read_text().strip() == "active" and (self.state / "health.json").exists()

    def leftovers(self) -> list[str]:
        d = self.home / ".zoe-voice"
        return [p.name for p in d.iterdir() if p.name.endswith((".new", ".panel-care-tmp")) or p.name == pc.LOCK]

    def backups(self) -> list[Path]:
        root = self.home / ".zoe-voice" / pc.BACKUPS
        return sorted(root.iterdir()) if root.exists() else []


@pytest.fixture()
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _v2(w, daemon='print("v2")\n', **kw):
    return w.commit(_sources(daemon, **kw), "v2")


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────────────

def test_happy_path_ships_restarts_verifies_and_keeps_a_backup(w, capsys):
    v2 = _v2(w)
    assert w.panel() == 'print("v1")\n'                                  # control: the panel starts on v1
    assert w.run("deploy") == 0
    assert w.panel() == 'print("v2")\n' and w.build() == v2 and w.healthy() and w.restarts() == 1
    (bak,) = w.backups()
    assert sorted(p.name for p in bak.iterdir()) == ["ABSENT", "BUILD.json", "zoe_voice_daemon.py"]  # only what changed
    assert (bak / "zoe_voice_daemon.py").read_text() == 'print("v1")\n'
    assert w.leftovers() == [] and not (w.home / ".zoe-voice" / pc.LOCK).exists()
    out = capsys.readouterr().out
    assert "deployed and verified" in out and v2[:12] in out


def test_parse_failure_swaps_nothing_and_restarts_nothing(w, capsys):
    _v2(w, daemon="def broken(:\n")
    assert w.run("deploy") == 4
    assert "does not parse" in capsys.readouterr().out
    assert w.panel() == 'print("v1")\n' and w.build() == w.v1
    assert w.restarts() == 0 and w.leftovers() == [] and w.backups() == []


@pytest.mark.parametrize("marker, says", [
    ("FAKE_NO_START", "systemctl restart zoe-voice failed"),
    ("FAKE_NO_HEALTH", "/health on port 9 did not answer"),
    ("FAKE_TRACEBACK", "traceback after the restart (RuntimeError)"),
    ("FAKE_NO_LISTEN", "no 'Listening on panel=' line"),
    ("FAKE_DEGRADED", "did not reach 'ok'"),
])
def test_a_failed_verification_reverts_to_the_old_healthy_version(w, capsys, marker, says):
    (w.home / ".zoe-voice" / "zoe_enroll_flow.py").unlink()            # a file the panel never had...
    _v2(w, daemon=f'print("v2")  # {marker}\n')
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    assert says in out and "back on the previous version" in out
    assert "words someone said" not in out                               # the traceback's message is never printed
    assert w.panel() == 'print("v1")\n' and w.build() == w.v1 and w.healthy()
    assert w.panel("zoe_enroll_flow.py") == "<missing>"                 # ...is removed again by the revert
    assert w.restarts() == 2 and w.leftovers() == []


def test_control_the_same_files_without_a_marker_deploy_fine(w):
    (w.home / ".zoe-voice" / "zoe_enroll_flow.py").unlink()
    _v2(w, daemon='print("v2")  # no marker\n')
    assert w.run("deploy") == 0 and w.panel("zoe_enroll_flow.py") != "<missing>"


def test_md5_mismatch_after_copy_swaps_nothing(w, monkeypatch, capsys):
    _v2(w)
    monkeypatch.setenv("FAKE_CORRUPT_STAGE", "1")
    assert w.run("deploy") == 4
    assert "md5 mismatch after copy" in capsys.readouterr().out
    assert w.panel() == 'print("v1")\n' and w.restarts() == 0 and w.leftovers() == []


def test_a_failed_revert_is_loud_and_names_the_panel_state(w, monkeypatch, capsys):
    _v2(w)
    monkeypatch.setenv("FAKE_RESTART_BROKEN", "1")
    assert w.run("deploy") == 5
    out = capsys.readouterr().out
    assert "AND the revert failed" in out and "PANEL STATE (not recovered)" in out
    assert re.search(r"zoe_voice_daemon\.py\s+the OLD version", out)    # the files did go back...
    assert "unit zoe-voice: failed" in out and "/health: no answer" in out  # ...the daemon did not come up
    assert "by hand, on the panel" in out and f"{pc.BACKUPS}/" in out


def test_drift_refusal_protects_a_local_edit_unless_forced(w, capsys):
    _v2(w)
    (w.home / ".zoe-voice" / "zoe_voice_daemon.py").write_text('print("hand edit on the panel")\n')
    assert w.run("deploy") == 3
    assert "match no commit" in capsys.readouterr().out
    assert w.panel() == 'print("hand edit on the panel")\n' and w.restarts() == 0
    assert w.run("deploy", "--force-drift") == 0 and w.panel() == 'print("v2")\n'     # control


def test_an_older_committed_version_on_the_panel_is_not_drift(w, capsys):
    _v2(w)                                                              # the panel runs v1: known, so no refusal
    assert w.run("deploy", "--dry-run") == 0
    assert "older: matches" in capsys.readouterr().out


def test_deploying_the_same_version_again_is_a_no_op(w, capsys):
    _v2(w)
    assert w.run("deploy") == 0 and w.restarts() == 1
    capsys.readouterr()
    assert w.run("deploy") == 0
    assert "nothing to do" in capsys.readouterr().out and w.restarts() == 1


def test_dry_run_runs_only_read_only_commands(w, capsys):
    _v2(w)
    assert w.run("deploy", "--dry-run") == 0
    log = w.ssh_log()
    assert "dry run: nothing was changed" in capsys.readouterr().out
    assert w.panel() == 'print("v1")\n' and w.restarts() == 0
    writers = re.compile(r"(^|[;&|] *)(cat > |mv |cp |rm |mkdir |rmdir |systemctl --user restart)", re.M)
    assert not writers.search(log), log
    w.run("deploy")                                                     # control: a real deploy trips the pattern
    assert writers.search(w.ssh_log())


def test_uncommitted_source_is_refused_unless_allowed(w, capsys):
    _v2(w)
    (w.setup / "zoe_voice_daemon.py").write_text('print("v3 not committed")\n')
    assert w.run("deploy") == 3 and w.restarts() == 0
    assert "uncommitted changes" in capsys.readouterr().out
    head = _git(w.repo, "rev-parse", "HEAD")
    assert w.run("deploy", "--allow-dirty") == 0 and w.build() == head + "-dirty"   # control


def test_a_requirements_change_stops_before_anything_is_touched(w, capsys):
    _v2(w, req="requests>=2\nnewthing==1.0\n")
    assert w.run("deploy") == 6
    out = capsys.readouterr().out
    assert "+ newthing==1.0" in out and "--requirements-installed" in out
    assert w.panel() == 'print("v1")\n' and w.restarts() == 0
    assert w.run("deploy", "--requirements-installed") == 0                         # control
    assert "newthing" in w.panel("pi-requirements.txt")


def test_old_backup_sets_are_pruned_to_keep_n_and_nothing_else_is_touched(w):
    d = w.home / ".zoe-voice"
    for i in range(6):
        (d / pc.BACKUPS / f"2026010{i}-000000").mkdir(parents=True)
    (d / pc.BACKUPS / "notes").mkdir()
    (d / ".env.voice.bak-20260101-000000").write_text("not ours")
    _v2(w)
    assert w.run("deploy", "--keep", "3") == 0
    stamps = {p.name for p in w.backups()}
    assert len(stamps - {"notes"}) == 3 and "20260105-000000" in stamps and "20260102-000000" not in stamps
    assert "notes" in stamps and (d / ".env.voice.bak-20260101-000000").exists()


def test_a_held_lock_refuses_and_is_not_removed(w, capsys):
    _v2(w)
    (w.home / ".zoe-voice" / pc.LOCK).mkdir()
    assert w.run("deploy") == 3 and w.restarts() == 0
    assert (w.home / ".zoe-voice" / pc.LOCK).exists() and "in progress" in capsys.readouterr().out


def test_check_reports_drift_then_clean(w, capsys):
    _v2(w)
    assert w.run("check") == 1
    out = capsys.readouterr().out
    assert "DRIFT" in out and "older: matches" in out
    w.run("deploy")
    capsys.readouterr()
    assert w.run("check") == 0 and "no drift, healthy" in capsys.readouterr().out
    assert w.restarts() == 1                                            # check itself restarted nothing


def test_unreachable_panel_and_missing_alias_are_exit_2(w, monkeypatch, capsys):
    assert pc.main(["check"]) == 2 and "PANEL_SSH_HOST" in capsys.readouterr().out
    monkeypatch.setenv("FAKE_SSH_DOWN", "1")
    assert w.run("check") == 2 and "cannot reach the panel" in capsys.readouterr().out


# ── one recovery for every way out after the swap (cross-review #2792) ───────────────────────────────

def _back_on_v1(w):
    assert w.panel() == 'print("v1")\n' and w.build() == w.v1 and w.healthy() and w.leftovers() == []
    assert not (w.home / ".zoe-voice" / pc.LOCK).exists()


def test_a_connection_drop_after_the_first_file_moved_is_reverted(w, monkeypatch, capsys):
    _v2(w)
    monkeypatch.setenv("FAKE_DROP_AFTER_MV", "1")
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    assert "ssh exit 255" in out and "back on the previous version" in out
    _back_on_v1(w)


def test_control_without_the_drop_the_same_deploy_lands(w):
    _v2(w)
    assert w.run("deploy") == 0 and w.panel() == 'print("v2")\n'


def test_a_swap_that_hangs_mid_way_is_ended_by_the_remote_timeout_and_reverted(w, monkeypatch, capsys):
    _v2(w)
    monkeypatch.setenv("FAKE_HANG_AFTER_MV", "1")
    assert w.run("deploy") == 4
    assert "the swap did not complete" in capsys.readouterr().out
    _back_on_v1(w)


def _linger(w, monkeypatch):
    _v2(w)
    w.extra = ["--ssh-timeout", "3"]
    monkeypatch.setenv("FAKE_TIMEOUT_BROKEN", "1")     # the remote job outlives its limit AND the local ssh...
    monkeypatch.setenv("FAKE_LINGER_MV", "1")          # ...and still has renames queued 12 s later
    started = time.monotonic()
    return lambda: time.sleep(max(0.0, started + 14 - time.monotonic()))   # wait past the late renames


def test_a_remote_job_that_outlives_the_local_ssh_is_stopped_before_the_revert(w, monkeypatch, capsys):
    wait_out = _linger(w, monkeypatch)
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    assert "remote job stopped" in out and "back on the previous version" in out
    wait_out()
    _back_on_v1(w)                                     # still v1 after the late renames were due: they were killed


def test_control_without_the_stop_the_late_job_corrupts_the_recovered_panel(w, monkeypatch):
    wait_out = _linger(w, monkeypatch)
    monkeypatch.setattr(pc.Panel, "stop_jobs", lambda self: True)    # recovery that does not stop the job
    w.run("deploy")
    wait_out()
    assert w.build() != w.v1                           # the late rename of BUILD.json landed after the "recovery"


def test_a_job_that_cannot_be_confirmed_stopped_is_exit_5_and_nothing_is_restored(w, monkeypatch, capsys):
    wait_out = _linger(w, monkeypatch)
    monkeypatch.setenv("FAKE_PGREP_STUCK", "1")
    assert w.run("deploy") == 5
    out = capsys.readouterr().out
    assert "could NOT be confirmed stopped" in out and "nothing was restored" in out and "is KEPT" in out
    assert (w.home / ".zoe-voice" / pc.LOCK).is_dir()                    # the lock stays: a job may be alive
    assert w.panel() == 'print("v2")\n'                                  # never "recovered" without the confirmation
    wait_out()


def test_a_hung_restart_is_reverted(w, capsys):
    _v2(w, daemon='print("v2")  # FAKE_HANG_RESTART\n')
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    # the restart is a tracked remote job now: the PANEL's own timeout ends it (not just the local ssh), then the revert runs
    assert "restart" in out and "failed" in out and "DEPLOY FAILED" in out
    _back_on_v1(w)


def test_a_failed_restart_command_reverts_even_when_the_daemon_came_up(w, monkeypatch, capsys):
    v2 = _v2(w)
    monkeypatch.setenv("FAKE_RESTART_EXIT1_ONCE", "1")                   # restart exits 1, yet the new daemon is healthy
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    assert "systemctl restart zoe-voice failed" in out and "back on the previous version" in out
    assert "deployed and verified" not in out
    _back_on_v1(w)
    assert w.build() != v2


def test_control_the_same_deploy_without_a_failing_restart_lands(w):
    _v2(w)
    assert w.run("deploy") == 0


def test_control_a_restart_inside_its_timeout_is_not_a_failure(w):
    _v2(w, daemon='print("v2")  # no hang\n')
    assert w.run("deploy") == 0


def test_ctrl_c_during_the_restart_is_reverted(w, monkeypatch, capsys):
    _v2(w)
    real, calls = pc.Panel.restart, []

    def restart(self):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(self)

    monkeypatch.setattr(pc.Panel, "restart", restart)
    assert w.run("deploy") == 4
    assert "interrupted" in capsys.readouterr().out
    _back_on_v1(w)


def test_a_revert_whose_restart_hangs_is_reported_stuck(w, monkeypatch, capsys):
    _v2(w)
    monkeypatch.setenv("FAKE_HANG_RESTART_ALWAYS", "1")
    assert w.run("deploy") == 5
    out = capsys.readouterr().out
    # the revert's restart is ended by the panel's own timeout (a tracked job), so the revert then fails its verify
    assert "PANEL STATE (not recovered)" in out and "The panel needs a human now" in out
    assert re.search(r"zoe_voice_daemon\.py\s+the OLD version", out) and "by hand, on the panel" in out
    assert (w.home / ".zoe-voice" / pc.LOCK).exists()                    # an unrecovered panel KEEPS the lock (a human looks first)


def test_health_without_code_sha256_fails_the_deploy(w, capsys):
    _v2(w, daemon='print("v2")  # FAKE_NO_CODE_SHA\n')
    assert w.run("deploy") == 4
    assert "does not report code_sha256" in capsys.readouterr().out
    _back_on_v1(w)                                  # and the revert proved the OLD file by its sha256 (it reports one)


def test_an_old_daemon_without_code_sha256_can_still_be_reverted_to(w):
    old = w.put_on_panel('print("old")  # FAKE_NO_CODE_SHA\n')
    _v2(w, daemon='print("v2")  # FAKE_NO_START\n')
    assert w.run("deploy") == 4                     # not 5: the old daemon never reported the field, so it is not asked
    assert w.build() == old and w.healthy()


def test_a_traceback_just_after_the_listening_line_fails_the_deploy(w, capsys):
    _v2(w, daemon='print("v2")  # FAKE_LATE_TRACEBACK\n')
    assert w.run("deploy") == 4
    assert "traceback within 0.1s of listening (ValueError)" in capsys.readouterr().out
    _back_on_v1(w)


def test_control_without_the_settle_window_the_late_traceback_is_missed(w):
    _v2(w, daemon='print("v2")  # FAKE_LATE_TRACEBACK\n')
    w.extra = ["--settle", "0"]
    assert w.run("deploy") == 0                     # proves the window is what catches it


def test_an_interleaved_log_line_is_never_printed_as_the_exception(w, capsys):
    _v2(w, daemon='print("v2")  # FAKE_INTERLEAVED\n')
    assert w.run("deploy") == 4
    out = capsys.readouterr().out
    assert "traceback (class unreadable)" in out and "someone said" not in out and "INFO" not in out


def test_traceback_class_parsing():
    tb = "Traceback (most recent call last):\n  File \"x\", line 1\n"
    assert pc._traceback_line(tb + "requests.exceptions.ConnectionError: words\n") == "requests.exceptions.ConnectionError"
    assert pc._traceback_line(tb + "KeyboardInterrupt\n") == "KeyboardInterrupt"
    assert pc._traceback_line(tb + "2026-12-03 INFO heard: buy milk\n") == "traceback (class unreadable)"
    assert pc._traceback_line(tb + "lowercase: x\n") == "traceback (class unreadable)"


def test_an_executable_shipped_file_stays_executable_after_deploy_and_after_a_revert(w):
    sh = w.home / ".zoe-voice" / "fetch_speaker_models.sh"
    src = _sources('print("v2")  # FAKE_NO_START\n')
    src["fetch_speaker_models.sh"] = "#!/usr/bin/env bash\necho v2\n"
    w.commit(src, "v2 broken")
    assert w.run("deploy") == 4                                          # shipped .sh, then reverted
    assert sh.read_text() == "#!/usr/bin/env bash\necho fetch\n" and sh.stat().st_mode & 0o777 == 0o755
    src["zoe_voice_daemon.py"] = 'print("v3")\n'
    w.commit(src, "v3")
    assert w.run("deploy") == 0
    assert "echo v2" in sh.read_text() and sh.stat().st_mode & 0o777 == 0o755
    assert (w.home / ".zoe-voice" / "zoe_voice_daemon.py").stat().st_mode & 0o777 == 0o644


def test_control_a_lost_executable_bit_is_drift_and_a_deploy_puts_it_back(w, capsys):
    sh = w.home / ".zoe-voice" / "fetch_speaker_models.sh"
    sh.chmod(0o644)
    assert w.run("check") == 1 and "mode 644, repo 755" in capsys.readouterr().out
    assert w.run("deploy") == 0 and sh.stat().st_mode & 0o777 == 0o755    # same content, mode-only change
    assert w.run("check") == 0


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────

SECRET = "zdt_" + "k9" * 16   # made up; must never appear in any output


@pytest.fixture()
def settings(w, monkeypatch):
    """Relative stand-ins for the real paths (the fake ssh refuses /etc and /opt)."""
    env, root_env = ".zoe-voice/.env.voice", "sys/etc-standin/zoe-voice.env"
    monkeypatch.setattr(pc, "SETTINGS", (env, root_env, ".config/systemd/user/zoe-voice.service",
                                         "kiosk/config.json", ".config/autostart/*.desktop", "sys/locked.conf"))
    monkeypatch.setattr(pc, "ENV_FILES", (env, root_env))
    h = w.home
    (h / env).write_text(f"ZOE_URL=https://zoe.local\nDEVICE_TOKEN={SECRET}\nNOT_A_REAL_KEY=1\n")
    (h / env).chmod(0o600)
    (h / "sys/etc-standin").mkdir(parents=True)
    (h / root_env).write_text("PANEL_ID=x\nZOE_URL=https://zoe.local\n")
    (h / ".config/systemd/user").mkdir(parents=True)
    (h / ".config/systemd/user/zoe-voice.service").write_text("[Service]\nExecStart=x\n")
    (h / ".config/autostart").mkdir(parents=True)
    (h / ".config/autostart/a.desktop").write_text("[Desktop Entry]\n")
    (h / "kiosk").mkdir()
    (h / "kiosk/config.json").write_text('{"url": "x"}')
    (h / "sys/locked.conf").write_text("root only")
    (h / "sys/locked.conf").chmod(0o000)
    yield env
    (h / "sys/locked.conf").chmod(0o600)


def test_backup_is_private_complete_and_prints_no_values(w, settings, capsys):
    assert w.run("backup") == 0
    out = capsys.readouterr().out
    (dest,) = list((w.tmp / "backups").iterdir())
    assert (dest / "home" / settings).read_text().count(SECRET) == 1       # the value IS kept, in the private copy
    assert SECRET not in out and SECRET not in (dest / "manifest.json").read_text()
    manifest = json.loads((dest / "manifest.json").read_text())
    assert {f["path"] for f in manifest["files"]} == {settings, "sys/etc-standin/zoe-voice.env", "kiosk/config.json",
                                                      ".config/systemd/user/zoe-voice.service", ".config/autostart/a.desktop"}
    assert manifest["unreadable"] == ["sys/locked.conf"] and "NOT READABLE" in out
    for p in [dest, *dest.rglob("*")]:
        assert (p.stat().st_mode & 0o777) == (0o700 if p.is_dir() else 0o600), p
    assert (w.tmp / "backups").stat().st_mode & 0o777 == 0o700


def test_backup_refuses_a_directory_inside_the_repo(w, settings, capsys):
    assert pc.main(["--host", ALIAS, "--backup-root", str(REPO / "tmp-panel-backup"), "backup"]) == 2
    assert "inside a git work tree" in capsys.readouterr().out and not (REPO / "tmp-panel-backup").exists()


def test_backup_refuses_any_git_work_tree_found_by_a_dot_git_file(w, settings, tmp_path, capsys):
    other = tmp_path / "some-worktree"
    (other / "sub").mkdir(parents=True)
    (other / ".git").write_text("gitdir: /elsewhere\n")              # a linked worktree marks itself with a FILE
    assert pc.main(["--host", ALIAS, "--backup-root", str(other / "sub" / "b"), "backup"]) == 2
    assert "inside a git work tree" in capsys.readouterr().out and not (other / "sub" / "b").exists()
    repo_like = tmp_path / "a-repo"
    (repo_like / ".git").mkdir(parents=True)
    (repo_like / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert pc.main(["--host", ALIAS, "--backup-root", str(repo_like / "b"), "backup"]) == 2
    plain = tmp_path / "private"                                       # control: no work tree above it
    assert pc.main(["--host", ALIAS, "--backup-root", str(plain), "backup"]) == 0 and any(plain.iterdir())


def test_a_failed_daemon_reload_goes_through_the_recovery(w, settings, monkeypatch, capsys):
    dest = _two_changed(w, settings)
    monkeypatch.setenv("FAKE_RELOAD_FAILS_ONCE", "1")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4
    assert "daemon-reload failed" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n" and w.healthy()


def test_env_diff_lists_names_only(w, settings, capsys):
    w.run("backup")
    capsys.readouterr()
    assert w.run("env-diff") == 1
    out = capsys.readouterr().out
    assert SECRET not in out and "https://zoe.local" not in out
    dead = out.split("read by NO panel code")[1].splitlines()[1]
    assert "NOT_A_REAL_KEY" in dead and "ZOE_URL" in out.split("set in BOTH env files")[1]
    unset = out.split("NOT set on the panel")[1].splitlines()[1]
    assert "VERIFY_SSL" in unset and "ZOE_URL" not in unset and "DEVICE_TOKEN" not in unset


def test_env_diff_control_a_panel_matching_the_example_is_clean(w, settings, capsys):
    tmpl = pc._drift_module().parse_template((SETUP / "zoe-voice.env.example").read_text())
    (w.home / settings).write_text("".join(f"{k}=v\n" for k, e in tmpl.items() if e.active))
    (w.home / "sys/etc-standin/zoe-voice.env").unlink()
    w.run("backup")
    capsys.readouterr()
    assert w.run("env-diff") == 0 and "no drift" in capsys.readouterr().out


def test_restore_puts_settings_back_and_verifies(w, settings, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://changed\n")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 0
    assert SECRET in (w.home / settings).read_text() and w.restarts() == 1 and w.healthy()
    assert (w.home / settings).stat().st_mode & 0o777 == 0o600
    assert "restored and verified" in capsys.readouterr().out
    assert len(list((w.tmp / "backups").glob("*-pre-restore"))) == 1
    assert w.run("restore", str(dest)) == 0 and w.restarts() == 1        # idempotent: nothing to restore


@pytest.mark.parametrize("tamper", ["content", "mode"])
def test_a_kiosk_only_restore_that_lands_wrong_is_reported_failed_and_put_back(w, settings, monkeypatch, capsys, tamper):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / "kiosk/config.json").write_text('{"url": "changed"}')
    mode_before = 0o600                                                         # settings are always restored owner-only
    capsys.readouterr()
    monkeypatch.setenv("FAKE_TAMPER", tamper)
    assert w.run("restore", str(dest), "--only", "kiosk/config.json") == 4      # never 0: the file was checked
    out = capsys.readouterr().out
    assert "RESTORE FAILED" in out and "not what the backup holds" in out
    assert "previous settings are back and checked" in out
    assert (w.home / "kiosk/config.json").read_text() == '{"url": "changed"}'
    assert (w.home / "kiosk/config.json").stat().st_mode & 0o777 == mode_before and w.restarts() == 0


def test_a_voice_restore_that_lands_wrong_is_not_left_running_on_it(w, settings, monkeypatch, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://changed\n")
    capsys.readouterr()
    monkeypatch.setenv("FAKE_TAMPER", "content")
    assert w.run("restore", str(dest)) == 4
    assert "not what the backup holds" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n" and w.healthy()


def test_a_recovery_whose_settings_do_not_check_out_never_claims_they_are_back(w, settings, monkeypatch, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / "kiosk/config.json").write_text('{"url": "changed"}')
    capsys.readouterr()
    monkeypatch.setenv("FAKE_TAMPER", "content")
    monkeypatch.setenv("FAKE_TAMPER_ALWAYS", "1")                        # the recovery's own rename lands wrong too
    assert w.run("restore", str(dest), "--only", "kiosk/config.json") == 5
    out = capsys.readouterr().out
    assert "previous settings are back" not in out and "do not check out" in out
    assert (w.home / ".zoe-voice" / pc.LOCK).exists()                    # unrecovered: lock kept


def test_a_restore_restart_that_fails_after_the_daemon_came_up_is_reverted(w, settings, monkeypatch, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://changed\n")
    capsys.readouterr()
    monkeypatch.setenv("FAKE_RESTART_EXIT1_ONCE", "1")
    assert w.run("restore", str(dest)) == 4
    assert "systemctl restart zoe-voice failed" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n"


def test_a_matching_file_that_changes_before_the_lock_is_taken_refuses_the_restore(w, settings, monkeypatch, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    unit = w.home / ".config/systemd/user/zoe-voice.service"
    unit.write_text("[Service]\nExecStart=changed\n")                       # needs restoring; the env file still matches
    real_lock = pc._lock

    def racing_lock(panel):
        (w.home / settings).write_text("ZOE_URL=https://someone-else\n")      # another run changes it before the lock
        return real_lock(panel)

    monkeypatch.setattr(pc, "_lock", racing_lock)
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 3
    out = capsys.readouterr().out
    assert "REFUSED" in out and "changed on the panel between" in out
    assert "ExecStart=changed" in unit.read_text()                          # nothing was restored


def test_a_delayed_recovery_fence_cannot_take_over_a_later_runs_lock(w, tmp_path):
    """Review (P1): stop_jobs wrote a new generation without checking the lock was still the caller's, so a fence arriving late
    could overwrite a LATER run's generation and kill its jobs. Compare-and-set: it refuses and kills nothing."""
    a = pc.parser().parse_args(["--host", ALIAS, "--ssh-timeout", "6", "check"])
    panel = pc.Panel(a)
    pc._lock(panel)                                                      # this (old) run's lock, generation panel.gen
    gen_file = w.home / ".zoe-voice" / pc.LOCK / "gen"
    gen_file.write_text("gLATER-run\n")                                  # the lock was cleared and a later run took its own
    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)  # the later run's job (its own session)
    try:
        (w.home / ".zoe-voice" / pc.LOCK / "job-1.pid").write_text(f"{bystander.pid}\n")
        assert panel.stop_jobs() is False
        assert gen_file.read_text().strip() == "gLATER-run"              # not overwritten
        assert bystander.poll() is None                                  # not killed
    finally:
        bystander.kill()
        bystander.wait()


def test_control_the_fence_of_the_current_owner_still_stops_its_jobs(w):
    a = pc.parser().parse_args(["--host", ALIAS, "--ssh-timeout", "6", "check"])
    panel = pc.Panel(a)
    pc._lock(panel)
    assert panel.stop_jobs() is True


def test_a_restore_whose_restart_brings_up_a_different_daemon_is_reverted(w, settings, capsys):
    """Review (P1): restore called verify without the expected build / hashes, so any daemon answering /health ok counted."""
    (w.home / settings).write_text("FAKE_OTHER_BUILD=1\n")
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://good\n")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4
    assert "not this one" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://good\n" and w.healthy()


def test_a_restored_kiosk_file_recorded_world_writable_comes_back_owner_only(w, settings):
    """Review (P1): only the env files were forced private; other settings got the recorded mode (0666 here)."""
    (w.home / "kiosk/config.json").chmod(0o666)
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / "kiosk/config.json").write_text('{"url": "changed"}')
    assert w.run("restore", str(dest), "--only", "kiosk/config.json") == 0
    assert (w.home / "kiosk/config.json").stat().st_mode & 0o777 == 0o600


def test_restore_that_breaks_the_daemon_is_reverted(w, settings, capsys):
    (w.home / settings).write_text("FAKE_BREAK=1\n")
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://good\n")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4
    assert "previous settings are back" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://good\n" and w.healthy()


def _two_changed(w, settings):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://changed\n")
    (w.home / ".config/systemd/user/zoe-voice.service").write_text("[Service]\nExecStart=changed\n")
    return dest


def test_a_restore_that_drops_on_the_second_file_puts_the_first_back(w, settings, monkeypatch, capsys):
    dest = _two_changed(w, settings)
    monkeypatch.setenv("FAKE_DROP_PUSH_AT", "2")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4
    assert "previous settings are back and verified healthy" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n" and w.healthy()
    assert "ExecStart=changed" in (w.home / ".config/systemd/user/zoe-voice.service").read_text()
    assert not (w.home / ".zoe-voice" / pc.LOCK).exists()


def test_control_the_same_two_file_restore_without_a_drop_lands(w, settings):
    dest = _two_changed(w, settings)
    assert w.run("restore", str(dest)) == 0 and SECRET in (w.home / settings).read_text()


def test_a_restore_whose_restart_hangs_is_reverted(w, settings, capsys):
    (w.home / settings).write_text("FAKE_HANG=1\n")
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://good\n")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4
    assert "RESTORE FAILED" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://good\n" and w.healthy()


def test_a_restore_whose_recovery_also_hangs_names_the_snapshot(w, settings, monkeypatch, capsys):
    dest = _two_changed(w, settings)
    monkeypatch.setenv("FAKE_HANG_RESTART_ALWAYS", "1")
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 5
    out = capsys.readouterr().out
    assert "the pre-restore copy is" in out and "pre-restore" in out and "by hand" in out
    assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n"   # the files did go back
    assert (w.home / ".zoe-voice" / pc.LOCK).exists()                    # unrecovered (the daemon never verified): lock kept


def test_restore_dry_run_changes_nothing_and_unwritable_files_are_left_to_a_human(w, settings, capsys):
    w.run("backup")
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).write_text("ZOE_URL=https://changed\n")
    (w.home / "kiosk/config.json").write_text('{"url": "changed"}')
    (w.home / "kiosk/config.json").chmod(0o444)
    (w.home / "kiosk").chmod(0o555)
    try:
        capsys.readouterr()
        assert w.run("restore", str(dest), "--dry-run") == 0
        out = capsys.readouterr().out
        assert "NOT writable" in out and "kiosk/config.json" in out and SECRET not in out
        assert (w.home / settings).read_text() == "ZOE_URL=https://changed\n" and w.restarts() == 0
    finally:
        (w.home / "kiosk").chmod(0o755)


# ── the shipped set ─────────────────────────────────────────────────────────────────────────────────────

def test_the_shipped_set_covers_every_sibling_module_the_daemon_imports():
    siblings = {p.stem for p in SETUP.glob("*.py")} - {"zoe_voice_daemon"}
    imported = set()
    for node in ast.walk(ast.parse((SETUP / "zoe_voice_daemon.py").read_text())):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    needed = imported & siblings
    assert {"zoe_voice_announce", "zoe_voice_enroll_mode", "zoe_speaker_resnet34"} <= needed
    assert not {f"{m}.py" for m in needed} - set(pc.SHIPPED_FILES)
    assert all((SETUP / n).is_file() for n in pc.SHIPPED_FILES)
    assert "zoe-voice.service" not in pc.SHIPPED_FILES                   # the Jetson unit template never ships


def test_the_tool_names_no_address_user_or_alias():
    text = (SETUP / "panel_care.py").read_text()
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text.replace("127.0.0.1", ""))
    assert "zoe-pi" not in text and "/home/pi" not in text
    assert re.search(r'"--host", default=os\.environ\.get\("PANEL_SSH_HOST", ""\)', text)   # no baked-in target


def test_a_job_of_a_retired_generation_never_starts(tmp_path):
    """Review 5 December: a recovery removed its fence once it saw no recorded job, so a job whose ssh was cut BEFORE it
    recorded its session could still start late and rename files over the recovered version. Jobs now carry the run's
    generation and refuse to begin unless it is still the current one; a recovery writes a new generation before it kills
    anything. Control run: the generation checks removed from JOB_WRAPPER -> the late job runs and writes its marker."""
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "gen").write_text("g-new\n")                          # the recovery has retired g-old
    marker = tmp_path / "ran"
    r = subprocess.run(["bash", "-c", pc.JOB_WRAPPER, "_", str(lock), "late1", "g-old", "5", f"touch {marker}"])
    assert r.returncode == 98 and not marker.exists() and not list(lock.glob("job-*.pid"))
    r = subprocess.run(["bash", "-c", pc.JOB_WRAPPER, "_", str(lock), "now1", "g-new", "5", f"touch {marker}"])
    assert r.returncode == 0 and marker.exists()


def test_restore_staging_creates_the_file_private_before_writing(tmp_path):
    """Review 5 December (SECURITY): ``cat >`` then ``chmod`` left a secrets file world-readable while it was written.
    The staging command creates it under ``umask 077`` first, and applies the saved mode only after the md5 check."""
    import inspect

    src = inspect.getsource(pc._stage_settings)
    assert "umask 077" in src and src.index("umask 077") < src.index("cat >") < src.index("chmod")


@pytest.mark.parametrize("path, saved, staged", [(".zoe-voice/.env.voice", "644", "600"), ("/etc/zoe-voice.env", "640", "600"),
                                                 (".config/openbox/autostart", "755", "700"), (".zoe-voice/.env.voice", "600", "600"),
                                                 ("kiosk/config.json", "666", "600"), ("kiosk/launch.sh", "777", "700")])
def test_a_restored_env_file_is_never_readable_by_others(path, saved, staged):
    """Review 5 December (SECURITY): restore applied the backup's recorded mode, so an env file saved as 0644 came back
    world-readable. EVERY settings file is staged owner-only (group/other bits removed), whatever was recorded."""
    assert pc._private_mode(path, saved) == staged


def test_a_restart_still_queued_in_systemd_blocks_the_recovery(w, monkeypatch, capsys):
    """Review 5 December (3): killing the `systemctl restart` client does not cancel the restart it submitted to the user
    manager. Recovery now also waits for the manager to have no job for the unit; one still queued = not confirmed stopped:
    exit 5, nothing restored, the lock kept. Control run: the list-jobs wait removed from stop_jobs -> exit 4."""
    _v2(w, daemon='print("v2")  # FAKE_NO_START\n')
    monkeypatch.setenv("FAKE_MANAGER_JOB", "1")
    assert w.run("deploy") == 5
    assert (w.home / ".zoe-voice" / pc.LOCK).exists()


def test_the_wrapper_registers_under_the_generation_lock(tmp_path):
    """Review 5 December (1): the check and the PID registration were two steps, so a wrapper paused between them was invisible
    to a recovery. Both now happen under one flock that the recovery also takes to write the new generation."""
    assert 'flock 9' in pc.JOB_WRAPPER and pc.JOB_WRAPPER.index("flock 9") < pc.JOB_WRAPPER.index('echo $$') < pc.JOB_WRAPPER.index("flock -u 9")
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "gen").write_text("g1\n")
    r = subprocess.run(["bash", "-c", pc.JOB_WRAPPER, "_", str(lock), "j1", "g1", "5", "true"])
    assert r.returncode == 0


def test_check_counts_a_running_daemon_that_is_not_the_source_as_drift(w, capsys):
    """Review 6 December: new files copied in without a restart (or an interrupted deploy) were certified "no drift" while the
    process still ran the old daemon. `check` now compares /health's code_sha256 with the source daemon. Control: the same
    panel after a restart (the process loads the file) is clean."""
    _v2(w)
    for n, body in _sources('print("v2")\n').items():                   # the new files are on disk; no restart
        (w.home / ".zoe-voice" / n).write_text(body)
    assert w.run("check") == 1
    out = capsys.readouterr().out
    assert "RUNNING daemon is not the source daemon" in out and "DRIFT" in out
    w.restart_fake()
    assert w.run("check") == 0 and "no drift, healthy" in capsys.readouterr().out


def test_a_panel_change_between_the_plan_and_the_lock_refuses_the_deploy(w, monkeypatch, capsys):
    """Review 6 December: the panel was read BEFORE the lock, so a run that finished in between left a stale snapshot - a
    module installed meanwhile was on the rollback's deletion list and a failed deploy deleted it, still reporting exit 4.
    The panel is now re-read under the lock and a change refuses (exit 3) before anything is touched."""
    flow = w.home / ".zoe-voice" / "zoe_enroll_flow.py"
    body = flow.read_text()
    flow.unlink()
    _v2(w, daemon='print("v2")  # FAKE_NO_START\n')
    real = pc._lock

    def racing(panel):
        flow.write_text(body)                    # another run installed the module after this one read the panel
        real(panel)

    monkeypatch.setattr(pc, "_lock", racing)
    assert w.run("deploy") == 3
    assert "changed between reading them and taking the lock" in capsys.readouterr().out
    assert flow.read_text() == body and w.panel() == 'print("v1")\n' and w.restarts() == 0
    assert not (w.home / ".zoe-voice" / pc.LOCK).exists()


def test_a_settings_change_between_the_plan_and_the_lock_refuses_the_restore(w, settings, monkeypatch, capsys):
    """Review 6 December (same class, restore): the plan and the pre-restore snapshot were read before the lock. Both now
    come from under the lock; a file that changed in between refuses (exit 3) and nothing is written."""
    dest = _two_changed(w, settings)
    real = pc._lock

    def racing(panel):
        (w.home / settings).write_text("ZOE_URL=https://another-run\n")
        real(panel)

    monkeypatch.setattr(pc, "_lock", racing)
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 3
    assert "changed on the panel between reading it and taking the lock" in capsys.readouterr().out
    assert (w.home / settings).read_text() == "ZOE_URL=https://another-run\n" and w.restarts() == 0
    assert not (w.home / ".zoe-voice" / pc.LOCK).exists()


def test_a_late_staging_writer_of_an_earlier_deploy_cannot_reach_a_later_deploy(w, monkeypatch):
    """Review 6 December: a staging write whose ssh dropped can still reach the panel later. With one fixed staging path a
    later deploy's staged file was that writer's target, and the stale content was renamed live. Staging is per run now."""
    _v2(w)
    real_run, stale = pc.Panel.run, []

    def drop_stage(self, cmd, stdin=None, timeout=None):
        if stdin is not None and cmd.startswith("cat > ") and not stale:
            stale.append((cmd, stdin))
            raise pc.Fail(2, "ssh: connection dropped")
        return real_run(self, cmd, stdin=stdin, timeout=timeout)

    monkeypatch.setattr(pc.Panel, "run", drop_stage)
    assert w.run("deploy") == 2 and not (w.home / ".zoe-voice" / pc.LOCK).exists()
    monkeypatch.setattr(pc.Panel, "run", real_run)
    w.commit(_sources('print("v3")\n'), "v3")
    real_job, fired = pc.Panel.job, []

    def late_writer_then_job(self, *args, **kw):
        if not fired:                            # just before the swap, the earlier run's writer finally runs
            fired.append(1)
            cmd, data = stale[0]
            subprocess.run(["bash", "-c", cmd], cwd=w.home, input=data, capture_output=True)
        return real_job(self, *args, **kw)

    monkeypatch.setattr(pc.Panel, "job", late_writer_then_job)
    assert w.run("deploy") == 0 and fired
    assert w.panel() == 'print("v3")\n'


def test_a_symlinked_setting_is_saved_and_restored_with_its_target_mode(w, settings):
    """Review 6 December: `stat -c %a` recorded the SYMLINK's 777, and restore applied it to the regular file it renamed in
    (world-writable). The mode is now read through the link (`stat -L`)."""
    k = w.home / "kiosk"
    (k / "real.json").write_text('{"url": "x"}')
    (k / "real.json").chmod(0o640)
    (k / "config.json").unlink()
    (k / "config.json").symlink_to("real.json")
    assert w.run("backup") == 0
    (dest,) = list((w.tmp / "backups").iterdir())
    modes = {f["path"]: f["mode"] for f in json.loads((dest / "manifest.json").read_text())["files"]}
    assert modes["kiosk/config.json"] == "640"
    (k / "real.json").write_text('{"url": "changed"}')
    assert w.run("restore", str(dest), "--only", "kiosk/config.json") == 0
    assert (k / "config.json").read_text() == '{"url": "x"}' and (k / "config.json").stat().st_mode & 0o777 == 0o600   # owner-only, never the link's 777


def test_a_failed_list_jobs_is_cannot_confirm_never_stopped(w, monkeypatch, capsys):
    """Review 6 December (2): a FAILED `systemctl --user list-jobs` printed nothing, so grep found no job and the recovery
    said STOPPED while a queued restart could still run. A failed probe is now "unknown": no positive answer inside the
    window = cannot confirm (exit 5, nothing restored, the lock kept)."""
    _v2(w, daemon='print("v2")  # FAKE_NO_START\n')
    monkeypatch.setenv("FAKE_LISTJOBS_FAILS", "1")
    assert w.run("deploy") == 5
    assert "could NOT be confirmed stopped" in capsys.readouterr().out
    assert (w.home / ".zoe-voice" / pc.LOCK).is_dir() and "v2" in w.panel()


def test_a_pgrep_error_is_cannot_confirm_never_gone(w, monkeypatch, capsys):
    """Review 6 December (2, same class): pgrep failing (exit >1) read as "no such session". It is now "unknown"."""
    wait_out = _linger(w, monkeypatch)
    monkeypatch.setenv("FAKE_PGREP_BROKEN", "1")
    assert w.run("deploy") == 5
    assert "could NOT be confirmed stopped" in capsys.readouterr().out
    assert (w.home / ".zoe-voice" / pc.LOCK).is_dir()
    wait_out()


def _reloads(w) -> int:
    return (w.state / "events").read_text().count("daemon-reload")


def test_a_late_daemon_reload_of_a_failed_restore_never_runs(w, settings, monkeypatch, capsys):
    """Review 6 December (2): restore's `daemon-reload` was a plain ssh command, so one whose ssh dropped could still reach
    the panel AFTER the recovery reloaded and restarted the old settings. It is a tracked, generation-checked job now: the
    late copy refuses to start. Replay = the dropped command arriving after the recovery finished."""
    dest = _two_changed(w, settings)
    real_run, stale = pc.Panel.run, []

    def drop_reload(self, cmd, stdin=None, timeout=None):
        if "daemon-reload" in cmd and not stale:
            stale.append(cmd)
            raise pc.Fail(2, "ssh: connection dropped")
        return real_run(self, cmd, stdin=stdin, timeout=timeout)

    monkeypatch.setattr(pc.Panel, "run", drop_reload)
    capsys.readouterr()
    assert w.run("restore", str(dest)) == 4 and stale
    lock = w.home / ".zoe-voice" / pc.LOCK
    lock.mkdir()                                                         # a LATER run holds the lock with its own generation,
    (lock / "gen").write_text("g-a-later-run\n")                       # so the replay reaches the job wrapper itself
    before = _reloads(w)
    r = subprocess.run([str(w.tmp / "bin" / "ssh"), ALIAS, stale[0]], capture_output=True, timeout=30)
    assert r.returncode == 98                                            # the generation check refused it...
    assert _reloads(w) == before                                         # ...so the late reload never ran


def test_nothing_to_do_needs_the_source_daemon_running_and_healthy(w, capsys):
    """Review 6 December (3): "nothing to do" was decided from files and modes only. It now also needs the running daemon
    to be the source daemon (when /health reports it) and the panel healthy; otherwise it REFUSES (exit 1) rather than
    restarting, because with the files already matching there is no older version to revert to. Control: after a
    restart the same deploy is a no-op."""
    _v2(w)
    for n, body in _sources('print("v2")\n').items():                  # new files on disk, the process still runs v1
        (w.home / ".zoe-voice" / n).write_text(body)
    assert w.run("deploy") == 1
    assert "RUNNING daemon is not the source daemon" in capsys.readouterr().out and w.restarts() == 0
    w.restart_fake()
    (w.state / "active").write_text("failed\n")
    assert w.run("deploy") == 1 and "not healthy (unit failed" in capsys.readouterr().out
    w.restart_fake()
    assert w.run("deploy") == 0 and "nothing to do" in capsys.readouterr().out


def test_a_late_unlock_never_removes_a_later_runs_lock(w, monkeypatch):
    """Review 6 December (plain-ssh sweep): the unlock was a plain `rm -rf` of the lock dir, so one arriving late (after a cut
    ssh) could remove a LATER run's lock. It now removes the lock only while it still holds this run's generation."""
    _v2(w)
    real_run, unlocks = pc.Panel.run, []

    def record(self, cmd, stdin=None, timeout=None):
        if cmd.endswith(f"rm -rf -- .zoe-voice/{pc.LOCK}"):
            unlocks.append(cmd)
        return real_run(self, cmd, stdin=stdin, timeout=timeout)

    monkeypatch.setattr(pc.Panel, "run", record)
    assert w.run("deploy") == 0 and unlocks
    lock = w.home / ".zoe-voice" / pc.LOCK
    lock.mkdir()
    (lock / "gen").write_text("g-a-later-run\n")                       # another run holds the lock now
    subprocess.run([str(w.tmp / "bin" / "ssh"), ALIAS, unlocks[-1]], capture_output=True, timeout=30)
    assert lock.is_dir()


def _interrupt_stop_jobs(monkeypatch):
    """Ctrl-C arrives while the recovery is stopping/confirming the remote jobs (inside stop_jobs' remote call)."""
    real_out = pc.Panel.out

    def out(self, cmd, **kw):
        if "STILL_RUNNING" in cmd:
            raise KeyboardInterrupt
        return real_out(self, cmd, **kw)

    monkeypatch.setattr(pc.Panel, "out", out)


def _run_catching_interrupt(w, *args):
    try:
        return w.run(*args)
    except KeyboardInterrupt:                    # what the bug looked like: the interrupt escaped, the lock was removed
        return "interrupt escaped"


def test_ctrl_c_while_a_deploy_recovery_stops_its_jobs_is_exit_5_and_keeps_the_lock(w, monkeypatch, capsys):
    """Review 6 December (4): stop_jobs caught only Fail, so Ctrl-C while confirming the jobs escaped the recovery and the
    unlock removed the lock with changed files on the panel. An interrupt there is "not confirmed": exit 5 (like every other
    Ctrl-C after the swap: reported, never re-raised), the stuck-state report, the lock KEPT."""
    _v2(w, daemon='print("v2")  # FAKE_NO_START\n')
    _interrupt_stop_jobs(monkeypatch)
    assert _run_catching_interrupt(w, "deploy") == 5
    out = capsys.readouterr().out
    assert "PANEL STATE (not recovered)" in out and "is KEPT" in out
    assert (w.home / ".zoe-voice" / pc.LOCK).is_dir()


def test_ctrl_c_while_a_restore_recovery_stops_its_jobs_is_exit_5_and_keeps_the_lock(w, settings, monkeypatch, capsys):
    """Review 6 December (4), restore: the same interrupt in _recover_restore's stop_jobs -> exit 5, the pre-restore copy
    named, the lock KEPT."""
    dest = _two_changed(w, settings)
    monkeypatch.setenv("FAKE_RELOAD_FAILS_ONCE", "1")
    _interrupt_stop_jobs(monkeypatch)
    capsys.readouterr()
    assert _run_catching_interrupt(w, "restore", str(dest)) == 5
    out = capsys.readouterr().out
    assert "could NOT be confirmed stopped" in out and "pre-restore" in out and "is KEPT" in out
    assert (w.home / ".zoe-voice" / pc.LOCK).is_dir()


def test_a_backup_job_whose_ssh_dropped_is_stopped_before_the_unlock(w, monkeypatch):
    """Review 6 December (5): a dropped ssh during the BACKUP job (before the swap) left the job running while the unlock
    removed the lock. Every tracked job is now stopped and confirmed gone before any unlock. Here the backup job keeps
    running on the panel (and would write a marker 3 s later); the run must kill it before it releases the lock."""
    _v2(w)
    real_job, started = pc.Panel.job, []

    def job(self, script, *a, **kw):
        if "ABSENT" in script and not started:
            real_run = pc.Panel.run

            def launch_and_drop(self2, cmd, stdin=None, timeout=None):
                started.append(subprocess.Popen([str(w.tmp / "bin" / "ssh"), ALIAS, cmd],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                time.sleep(1)                                            # the job is running on the panel now...
                raise pc.Fail(2, "ssh: connection dropped")              # ...and the local side loses it

            monkeypatch.setattr(pc.Panel, "run", launch_and_drop)
            try:
                return real_job(self, script + " && sleep 3 && touch late-backup-marker", *a, **kw)
            finally:
                monkeypatch.setattr(pc.Panel, "run", real_run)
        return real_job(self, script, *a, **kw)

    monkeypatch.setattr(pc.Panel, "job", job)
    assert w.run("deploy") == 2 and started
    time.sleep(4)
    started[0].wait(timeout=10)
    assert not (w.home / "late-backup-marker").exists()                 # killed before the unlock
    assert not (w.home / ".zoe-voice" / pc.LOCK).exists() and w.panel() == 'print("v1")\n'


def test_a_surviving_child_of_a_killed_job_leader_keeps_its_pid_file(w):
    """Review 6 December (5): the waiter removed the job's pid file as soon as the session LEADER ended, so a child of that
    session that survived (its own process group) became invisible to stop_jobs, which then said STOPPED. The waiter now
    removes it only when pgrep -s says the whole session is gone."""
    panel = pc.Panel(pc.parser().parse_args(["--host", ALIAS, "--ssh-timeout", "6", "check"]))
    lock = w.home / ".zoe-voice" / pc.LOCK
    lock.mkdir()
    (lock / "gen").write_text("g1\n")
    panel.gen = "g1"
    captured = []
    panel.run = lambda cmd, stdin=None, timeout=None: captured.append(cmd) or subprocess.CompletedProcess([], 0, b"", b"")
    child = "python3 -c 'import os, time; os.setpgid(0, 0); time.sleep(30)' & sleep 30"   # a child in its own group
    panel.job(child)
    del panel.run
    waiter = subprocess.Popen([str(w.tmp / "bin" / "ssh"), ALIAS, captured[0]],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sid = None
    try:
        for _ in range(100):
            pids = list(lock.glob("job-*.pid"))
            if pids and pids[0].read_text().strip():
                sid = int(pids[0].read_text())
                if len(subprocess.run(["pgrep", "-s", str(sid)], capture_output=True, text=True).stdout.split()) >= 3:
                    break
            time.sleep(0.05)
        assert sid
        os.killpg(sid, 9)                                                # the recovery kills the leader's group
        waiter.wait(timeout=10)                                          # the waiter sees the leader end
        assert subprocess.run(["pgrep", "-s", str(sid)], capture_output=True).returncode == 0   # the child lives on
        assert panel.stop_jobs() is False                                # ...and stop_jobs still sees it
    finally:
        if sid:
            for pid in subprocess.run(["pgrep", "-s", str(sid)], capture_output=True, text=True).stdout.split():
                try:
                    os.kill(int(pid), 9)
                except OSError:
                    pass
        waiter.kill()


def test_restore_fixes_a_mode_only_drift_of_an_env_file_to_owner_only(w, settings, capsys):
    """Review 6 December (5): restore skipped a file whose CONTENT matched without looking at its MODE, so an env file left
    0644 stayed world-readable after "nothing to restore". Mode is compared too (env files: owner-only)."""
    assert w.run("backup") == 0
    (dest,) = list((w.tmp / "backups").iterdir())
    (w.home / settings).chmod(0o644)                                     # same content, world-readable
    capsys.readouterr()
    assert w.run("restore", str(dest), "--dry-run") == 0
    assert "mode only: 644 -> 600" in capsys.readouterr().out
    assert w.run("restore", str(dest)) == 0
    assert (w.home / settings).stat().st_mode & 0o777 == 0o600 and SECRET in (w.home / settings).read_text()


def test_a_mode_only_restore_that_fails_verification_reverts_the_mode(w, settings, monkeypatch):
    """Review 6 December (5): a mode-only fix goes through the same verify-or-revert as content."""
    unit = w.home / ".config/systemd/user/zoe-voice.service"
    unit.chmod(0o700)
    assert w.run("backup") == 0
    (dest,) = list((w.tmp / "backups").iterdir())
    unit.chmod(0o600)
    monkeypatch.setenv("FAKE_RELOAD_FAILS_ONCE", "1")
    assert w.run("restore", str(dest), "--only", ".config/systemd/user/zoe-voice.service") == 4
    assert unit.stat().st_mode & 0o777 == 0o600                          # reverted to what it was
    time.sleep(1.1)                                                      # backup stamps have one-second resolution
    assert w.run("restore", str(dest), "--only", ".config/systemd/user/zoe-voice.service") == 0
    assert unit.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("text, want", [
    ("null", {"sha": "unreadable"}), ("[]", {"sha": "unreadable"}), ("7", {"sha": "unreadable"}), ('"abc"', {"sha": "unreadable"}),
    ("{not json", {"sha": "unreadable"}), ("", {}), (None, {}), ('{"sha": "abc123"}', {"sha": "abc123"}),
])
def test_build_metadata_that_is_not_a_json_object_is_unreadable_never_a_crash(text, want):
    """Review: BUILD.json holding valid JSON that is not an object ("null", "[]") came back as a non-dict, and check / deploy /
    settings restore crashed on ``.get()``. It reads as an unreadable build, as the daemon's own reader treats it."""
    panel = pc.Panel.__new__(pc.Panel)
    panel.dir = "/demo/dir"
    panel.read_text = lambda path: text
    got = panel.build()
    assert got == want and isinstance(got, dict)
    got.get("sha")                                     # what every caller does


def test_the_requirements_report_never_prints_a_url_or_a_credential():
    """Review (security): the requirements-change report printed whole lines of pi-requirements.txt, which can hold a
    credential-bearing index URL or a direct reference. A plain pin is shown whole; anything else shows only the option's or
    the package's name. The secret here is invented."""
    secret = "demo-user:demo-token-123"
    old = "numpy==1.26.4\n--index-url https://%s@pkgs.example/simple\nwheelpkg @ https://%s@pkgs.example/w.whl\n" % (secret, secret)
    new = ("numpy==2.0.0\nsounddevice[extra]>=0.4,<0.6\n--extra-index-url=https://%s@other.example/simple\n"
           "wheelpkg @ https://%s@pkgs.example/w2.whl\n-r /home/someone/private/extra.txt\n# a comment\n" % (secret, secret))
    out = pc._requirements_diff(old, new)
    text = "\n".join(out)
    assert "demo-token-123" not in text and "demo-user" not in text and "https://" not in text and "example" not in text
    assert "/home/someone" not in text
    assert "- numpy==1.26.4" in out and "+ numpy==2.0.0" in out and "+ sounddevice[extra]>=0.4,<0.6" in out
    assert "- --index-url <redacted>" in out and "+ --extra-index-url <redacted>" in out and "+ -r <redacted>" in out
    assert "+ wheelpkg <redacted>" in out and "- wheelpkg <redacted>" in out
    assert pc._requirement_shown("numpy==1.26.4  # pinned") == "numpy==1.26.4"


# ── reflex-bank: a rendered sound bank, verified by the panel's own loader before anything is sent ──────────────────────────

def _rx():
    spec_ = importlib.util.spec_from_file_location("zoe_voice_reflex_for_panel_care_test", SETUP / "zoe_voice_reflex.py")
    mod = importlib.util.module_from_spec(spec_)
    sys.modules[spec_.name] = mod
    spec_.loader.exec_module(mod)
    return mod


def _take_wav(ms: int, step: int) -> bytes:
    import io
    import struct
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wv:
        wv.setnchannels(1)
        wv.setsampwidth(2)
        wv.setframerate(24000)
        wv.writeframes(b"".join(struct.pack("<h", ((i * step) % 4000) - 2000) for i in range(24 * ms)))
    return buf.getvalue()


def _bank(where: Path, voice: str = "af_sky") -> Path:
    """A REAL rendered-bank tree (synthetic takes): three takes and a manifest whose id is manifest_sha8."""
    import hashlib

    rx = _rx()
    files = {f"mm_0{i}": _take_wav(300 + 10 * i, 7 + i) for i in (1, 2, 3)}
    man = {"voice": voice, "style_len": None, "render_date": "2026-11-15",
           "takes": [{"id": k, "sha256": hashlib.sha256(v).hexdigest()} for k, v in files.items()]}
    man["bank"] = rx.manifest_sha8(man)
    d = where / "bankroot" / voice / man["bank"]
    d.mkdir(parents=True)
    for k, v in files.items():
        (d / f"{k}.wav").write_bytes(v)
    (d / "manifest.json").write_text(json.dumps(man))
    return where / "bankroot"


def _the_bank_dir(root: Path) -> Path:
    (v,) = list(root.iterdir())
    (b,) = list(v.iterdir())
    return b


def _bad_banks(where: Path) -> dict[str, Path]:
    """name -> a bank tree with exactly one defect the panel loader would refuse (or a stray entry)."""
    out = {}
    r = _bank(where / "empty_manifest"); (_the_bank_dir(r) / "manifest.json").write_text("{}"); out["empty_manifest"] = r
    r = _bank(where / "bad_json"); (_the_bank_dir(r) / "manifest.json").write_text("{not json"); out["bad_json"] = r
    r = _bank(where / "edited_manifest"); b = _the_bank_dir(r); m = json.loads((b / "manifest.json").read_text())
    m["render_date"] = "2099-01-01"; (b / "manifest.json").write_text(json.dumps(m)); out["edited_manifest"] = r
    r = _bank(where / "missing_take"); (_the_bank_dir(r) / "mm_02.wav").unlink(); out["missing_take"] = r
    r = _bank(where / "take_is_a_dir"); b = _the_bank_dir(r); (b / "mm_02.wav").unlink(); (b / "mm_02.wav").mkdir()
    out["take_is_a_dir"] = r
    r = _bank(where / "take_is_a_symlink"); b = _the_bank_dir(r); raw = (b / "mm_02.wav").read_bytes()
    (b / "mm_02.wav").unlink(); (where / "elsewhere.wav").write_bytes(raw); os.symlink(where / "elsewhere.wav", b / "mm_02.wav")
    out["take_is_a_symlink"] = r
    r = _bank(where / "tampered_take"); b = _the_bank_dir(r); raw = bytearray((b / "mm_01.wav").read_bytes()); raw[-1] ^= 1
    (b / "mm_01.wav").write_bytes(bytes(raw)); out["tampered_take"] = r
    r = _bank(where / "bad_sha8_name"); b = _the_bank_dir(r); b.rename(b.parent / "NOTASHA8"); out["bad_sha8_name"] = r
    r = _bank(where / "wrong_dir_name"); b = _the_bank_dir(r); b.rename(b.parent / "deadbeef"); out["wrong_dir_name"] = r
    r = _bank(where / "bad_voice_name"); (r / "af_sky").rename(r / "Bad Voice"); out["bad_voice_name"] = r
    r = _bank(where / "stray_file"); (r / "README").write_text("x"); out["stray_file"] = r
    r = where / "manifest_only" / "af_sky" / "3811a303"; r.mkdir(parents=True); (r / "manifest.json").write_text("{}")
    out["manifest_only"] = where / "manifest_only"
    return out


@pytest.fixture()
def bw(w):
    """The fake world with the REAL reflex module in its repo (reflex-bank imports the panel's own loader from there)."""
    (w.setup / "zoe_voice_reflex.py").write_text((SETUP / "zoe_voice_reflex.py").read_text(encoding="utf-8"))
    return w


def _panel_bank(w) -> list[str]:
    root = w.home / ".zoe-voice" / "reflex"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_a_rendered_bank_ships_verified_with_the_manifest_last_and_no_restart(bw, capsys):
    root = _bank(bw.tmp)
    b = _the_bank_dir(root)
    assert _panel_bank(bw) == []                                           # control: nothing there before
    assert bw.run("reflex-bank", str(root)) == 0
    rel = f"af_sky/{b.name}"
    assert _panel_bank(bw) == [f"{rel}/manifest.json", f"{rel}/mm_01.wav", f"{rel}/mm_02.wav", f"{rel}/mm_03.wav"]
    for n in ("manifest.json", "mm_01.wav"):
        assert (bw.home / ".zoe-voice" / "reflex" / rel / n).read_bytes() == (b / n).read_bytes()
    staged = [ln for ln in bw.ssh_log().splitlines() if ln.startswith("cat > ") and "/bank." in ln]
    (job,) = [ln for ln in bw.ssh_log().splitlines() if "mv -f " in ln and "/reflex/" in ln]   # ONE job renames them in
    assert len(staged) == 4 and job.count("mv -f ") == 4
    assert job.rindex("manifest.json") > max(job.rindex(f"mm_0{i}.wav") for i in (1, 2, 3))  # manifest LAST: a cut run is never loaded
    assert bw.restarts() == 0 and not (bw.home / ".zoe-voice" / pc.LOCK).exists()
    loaded = _rx().load_bank("af_sky", str(bw.home / ".zoe-voice" / "reflex"), _rx().Settings(enabled=True))
    assert loaded.bank is not None and loaded.bank.sha8 == b.name          # the panel's loader takes what was shipped
    assert "shipped and sha256-verified (4 written, 0 already there)" in capsys.readouterr().out


def test_a_second_run_writes_nothing_and_nothing_is_ever_deleted(bw, capsys):
    root = _bank(bw.tmp)
    assert bw.run("reflex-bank", str(root)) == 0
    keep = bw.home / ".zoe-voice" / "reflex" / "af_sky" / "0badbeef"      # something already on the panel, not in this tree
    keep.mkdir(parents=True)
    (keep / "manifest.json").write_text("{}")
    capsys.readouterr()
    assert bw.run("reflex-bank", str(root)) == 0
    assert "(0 written, 4 already there)" in capsys.readouterr().out
    assert (keep / "manifest.json").exists()
    assert all(pc.LOCK in ln for ln in bw.ssh_log().splitlines() if "rm -rf" in ln)   # the only recursive removal: the lock


def test_dry_run_names_the_banks_and_sends_nothing(bw, capsys):
    root = _bank(bw.tmp)
    assert bw.run("reflex-bank", "--dry-run", str(root)) == 0
    out = capsys.readouterr().out
    assert "1 bank(s), 4 file(s)" in out and "dry run: nothing was changed" in out
    assert _panel_bank(bw) == [] and "cat > " not in bw.ssh_log()


def test_a_directory_that_is_not_a_bank_is_refused_before_anything_is_sent(bw, capsys):
    (bw.tmp / "empty").mkdir()
    for root in (bw.tmp / "empty", bw.tmp / "missing"):
        assert bw.run("reflex-bank", str(root)) == 3
        assert "not a rendered, verified bank tree" in capsys.readouterr().out
    assert bw.ssh_log() == "" and _panel_bank(bw) == []


def test_a_tree_the_panel_loader_would_refuse_is_refused_before_anything_is_sent(bw, capsys):
    """Each defect alone (a manifest that does not parse or whose id is wrong, a missing / non-regular / tampered take, a bad
    directory name, a stray entry, a manifest with no takes) is refused with exit 3 and NOTHING reaches the panel."""
    bad = _bad_banks(bw.tmp / "bad")
    assert len(bad) == 12
    for name, root in bad.items():
        assert bw.run("reflex-bank", str(root)) == 3, name
        assert "not a rendered, verified bank tree" in capsys.readouterr().out, name
        assert bw.ssh_log() == "" and _panel_bank(bw) == [], name
    assert bw.run("reflex-bank", str(_bank(bw.tmp / "good"))) == 0     # positive control: the clean tree ships


def test_preflight_lists_exactly_the_manifest_with_the_manifest_last(tmp_path):
    root = _bank(tmp_path)
    b = _the_bank_dir(root)
    why, ship = pc.reflex_bank_preflight(root, _rx())
    assert why == "ok"
    assert ship == [f"af_sky/{b.name}/{n}" for n in ("mm_01.wav", "mm_02.wav", "mm_03.wav", "manifest.json")]


@pytest.mark.parametrize("fault", ["stray_file", "stray_symlink", "listed_symlink", "subdirectory", "missing", "hidden", "fifo"])
def test_a_bank_directory_that_differs_from_the_manifest_is_refused(tmp_path, fault):
    assert pc.reflex_bank_preflight(_bank(tmp_path / "ok"), _rx())[0] == "ok"    # positive control: the same builder passes
    root = _bank(tmp_path / fault)
    b = _the_bank_dir(root)
    if fault == "stray_file":
        (b / "notes.txt").write_text("x")
    elif fault == "stray_symlink":
        os.symlink(tmp_path, b / "link")
    elif fault == "listed_symlink":
        raw = (b / "mm_02.wav").read_bytes()
        (b / "mm_02.wav").unlink()
        (tmp_path / "elsewhere.wav").write_bytes(raw)
        os.symlink(tmp_path / "elsewhere.wav", b / "mm_02.wav")
    elif fault == "subdirectory":
        (b / "sub").mkdir()
    elif fault == "missing":
        (b / "mm_03.wav").unlink()
    elif fault == "hidden":
        (b / ".hidden").write_text("x")
    elif fault == "fifo":
        os.mkfifo(b / "pipe")
    why, ship = pc.reflex_bank_preflight(root, _rx())
    assert ship == [] and why != "ok" and (why.startswith("entry_set_mismatch") or why == "missing"), (fault, why)


def test_the_refusal_names_counts_and_kind_never_names_or_contents(tmp_path):
    root = _bank(tmp_path)
    (_the_bank_dir(root) / "secret-name.txt").write_text("PLANTED-CONTENT")
    why, _ = pc.reflex_bank_preflight(root, _rx())
    assert why == "entry_set_mismatch extra=1 missing=0 not_regular=0"


def test_a_take_that_arrives_altered_is_refused_and_nothing_reaches_the_bank(bw, monkeypatch, capsys):
    root = _bank(bw.tmp)
    real_run = pc.Panel.run

    sent = []

    def corrupting(self, cmd, stdin=None, timeout=None):            # the second staged file arrives altered in transit
        if stdin is not None:
            sent.append(cmd)
            if len(sent) == 2:
                stdin = stdin[:-1] + bytes([stdin[-1] ^ 1])
        return real_run(self, cmd, stdin=stdin, timeout=timeout)
    monkeypatch.setattr(pc.Panel, "run", corrupting)
    assert bw.run("reflex-bank", str(root)) == 4
    assert len(sent) == 2 and _panel_bank(bw) == [] and "Nothing was changed" in capsys.readouterr().out
    assert not (bw.home / ".zoe-voice" / pc.LOCK).exists()                     # the staging (inside the lock dir) is gone too
    monkeypatch.setattr(pc.Panel, "run", real_run)                  # control: the same tree, an honest transfer, lands
    assert bw.run("reflex-bank", str(root)) == 0 and any(p.endswith("manifest.json") for p in _panel_bank(bw))
