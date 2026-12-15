#!/usr/bin/env python3
"""panel_care.py - look after the wall panel: a deploy that reverts itself, a drift check,
and the panel's settings backed up, compared and restored. Run from the box; the panel is
reached ONLY through an ssh config alias (``--host`` or ``PANEL_SSH_HOST``), never a baked-in
address. Stdlib only.

  check                 what the panel runs versus the repo (files, commit, BUILD.json, unit,
                        /health, requirements). Changes nothing.
  deploy [--dry-run]    ship the daemon set: stage -> parse-check with the PANEL's own
                        interpreter -> timestamped backup -> swap -> restart the user unit ->
                        verify (md5, unit active, /health ok and naming this build, a clean
                        "Listening on panel=" line, no traceback). ANY failed check puts the
                        backup back, restarts and proves the old version healthy again.
  backup                copy the panel's env files, unit, and kiosk config to an operator-
                        private directory OUTSIDE the repo (0700/0600). Prints no values.
  env-diff              the NAMES set on the panel against zoe-voice.env.example. No values.
  restore DIR           put a backup back, with the same verify-or-revert as deploy.
  reflex-bank DIR       ship a rendered reflex sound bank to <daemon-dir>/reflex/ after the panel's
                        own loader passes every bank in it; never deletes. Prints no file contents.

Exit codes: 0 ok / nothing to do | 1 check found drift or an unhealthy panel | 2 usage or the
panel cannot be reached | 3 refused (dirty source, unknown panel file, deploy lock) | 4 deploy or
restore FAILED and was reverted (old version verified healthy) | 5 the REVERT failed - the panel
state is printed and needs a human now | 6 pi-requirements.txt changed - install by hand first.
Runbook: docs/knowledge/panel-care.md.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP_REL = "scripts/setup"
# What the panel runs from this repo: the daemon, every sibling module it imports (a partial
# deploy silently disables announce polling / enrolment / the reflex shadow), the flag-dark ResNet34
# embedder and its public artifacts + fetch helper, the hand-run enrolment flow, and the pip manifest.
SHIPPED_FILES = ("zoe_voice_daemon.py", "zoe_voice_announce.py", "zoe_voice_reflex.py",
                 "zoe_voice_enroll_mode.py", "zoe_enroll_flow.py", "zoe_speaker_resnet34.py",
                 "zoe_speaker_resnet34_artifacts.json", "fetch_speaker_models.sh", "pi-requirements.txt")
DAEMON = "zoe_voice_daemon.py"
REQUIREMENTS = "pi-requirements.txt"
BUILD_FILE = "BUILD.json"
LOCK = ".panel-care.lock"
LISTENING = "Listening on panel="
TRACEBACK = "Traceback (most recent call last)"
BACKUPS = ".panel-care-backups"          # <daemon-dir>/.panel-care-backups/<ts>/ : the old files + ABSENT list
TS_RE = re.compile(r"^\d{8}-\d{6}$")
EXC_CLASS = re.compile(r"^((?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Z][A-Za-z0-9_]*)(?::.*)?$")
# A mutating remote step runs as a JOB: its own session (setsid) under a remote `timeout`, its session id recorded
# in the lock dir, so a recovery can kill it and CONFIRM it is gone even when the local ssh was cut. A job started
# carries the run's GENERATION and refuses to begin unless it is still the current one (``<lock>/gen``). A recovery
# writes a NEW generation before it kills anything, so a job whose ssh was cut before it even reached the panel, and
# that starts late, can never run after the recovery: no fence to remove, nothing to race.
# The check and the PID registration happen under ONE flock on <lock>/gen.lock, which a recovery also holds while it writes
# the new generation: a wrapper is either registered (visible, killable) before the change or sees the new one - no window.
JOB_WRAPPER = ('L=$1; id=$2; gen=$3; T=$4; script=$5; '
               'exec 9>"$L/gen.lock"; flock 9; '
               '[ "$(cat "$L/gen" 2>/dev/null)" = "$gen" ] || exit 98; '
               'echo $$ > "$L/job-$id.pid"; flock -u 9; exec 9>&-; '
               'exec timeout -s KILL "$T" bash -c "$script"')
# The panel's settings: relative paths are under the panel user's home (ssh starts there).
SETTINGS = (".zoe-voice/.env.voice", "/etc/zoe-voice.env",
            ".config/systemd/user/zoe-voice.service", ".config/systemd/user/zoe-voice.service.d/*.conf",
            "/opt/TouchKio/config.json", "/opt/TouchKio/start-kiosk.sh", "/etc/systemd/system/zoe-kiosk.service",
            ".config/openbox/autostart", ".config/autostart/*.desktop")
ENV_FILES = (".zoe-voice/.env.voice", "/etc/zoe-voice.env")   # systemd reads both; the user file wins
VOICE_SETTINGS = ENV_FILES + (".config/systemd/user/",)          # a change here needs a daemon restart
DEFAULT_BACKUP_ROOT = Path.home() / ".zoe" / "panel-backups"
q = shlex.quote


class Fail(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def say(msg: str = "") -> None:
    print(msg, flush=True)


# ── the panel, over ssh ─────────────────────────────────────────────────────────────────────────────────

class Panel:
    def __init__(self, a: argparse.Namespace):
        self.host = a.host
        self.dir = a.daemon_dir.rstrip("/")
        self.python = a.python or f"{self.dir}/venv/bin/python3"
        self.unit, self.port, self.poll = a.unit, a.health_port, a.poll
        self.log = a.log_file or f"{self.dir}/voice.log"
        self.timeouts = (a.verify_timeout, a.ready_timeout, a.log_timeout)
        self.settle = a.settle
        self.ssh_timeout, self.restart_timeout = a.ssh_timeout, a.restart_timeout
        self.identity: dict = {}  # the daemon this panel is expected to run after a settings restore
        self.keep_lock = False   # set when a remote job could not be confirmed stopped
        self.gen = ""            # this run's job generation (written into the lock dir by ``_lock``)

    def run(self, cmd: str, stdin: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
        """One remote command. A timeout or a dropped connection raises Fail(2); the whole local process group
        is killed first, so a hung remote command can never hold the tool (or its pipes) open."""
        timeout = self.ssh_timeout if timeout is None else timeout
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.host, cmd]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            out, err = proc.communicate(input=stdin, timeout=timeout)
        except BaseException as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise Fail(2, f"ssh {self.host}: timed out after {timeout}s") from exc
            raise
        if proc.returncode == 255:
            raise Fail(2, f"cannot reach the panel over ssh alias '{self.host}' (ssh exit 255)")
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    def out(self, cmd: str, **kw) -> str:
        return self.run(cmd, **kw).stdout.decode("utf-8", "replace")

    def p(self, name: str) -> str:
        return f"{self.dir}/{name}"

    def md5s(self, names) -> dict[str, str | None]:
        """name -> md5 of the file in the daemon dir, None when it is not there."""
        script = "; ".join(f"if [ -f {q(self.p(n))} ]; then echo \"$(md5sum < {q(self.p(n))} | cut -c1-32) {n}\"; "
                           f"else echo \"MISSING {n}\"; fi" for n in names)
        got: dict[str, str | None] = {}
        for line in self.out(script).splitlines():
            h, _, n = line.partition(" ")
            if n in names:
                got[n] = None if h == "MISSING" else h
        missing = set(names) - set(got)
        if missing:
            raise Fail(2, f"could not read the panel's files ({', '.join(sorted(missing))})")
        return got

    def modes(self, names) -> dict[str, str | None]:
        """name -> octal mode of the file in the daemon dir ("755"/"644"), None when it is not there."""
        script = "; ".join(f"if [ -f {q(self.p(n))} ]; then echo \"$(stat -c %a {q(self.p(n))}) {n}\"; "
                           f"else echo \"MISSING {n}\"; fi" for n in names)
        got = {}
        for line in self.out(script).splitlines():
            m, _, n = line.partition(" ")
            if n in names:
                got[n] = None if m == "MISSING" else m
        return got

    def job(self, script: str, fenced: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
        """Run a MUTATING step as a remote job (see JOB_WRAPPER) under the CURRENT generation. Waits for it; the remote
        `timeout` ends it first, the local ssh timeout is a few seconds longer. (``fenced`` is kept for the callers; every
        job is generation-checked.)"""
        lock = self.p(LOCK)
        jid = f"{int(time.time() * 1000)}-{os.getpid()}"
        t = int(self.ssh_timeout if timeout is None else timeout)
        cmd = (f"setsid -w bash -c {q(JOB_WRAPPER)} _ {q(lock)} {jid} {q(self.gen)} {t} "
               f"{q(script)} </dev/null >{q(lock)}/job-{jid}.log 2>&1 & p=$!; wait $p; rc=$?; "
               # the session LEADER ending (or being killed) says nothing about the rest of its session: the pid file goes only
               # when pgrep -s positively says the whole session is gone (exit 1); otherwise stop_jobs / the unlock own it
               f"f={q(lock)}/job-{jid}.pid; s=$(cat \"$f\" 2>/dev/null); "
               f"if [ -n \"$s\" ]; then pgrep -s \"$s\" >/dev/null; [ $? = 1 ] && rm -f \"$f\"; fi; "
               f"rm -f {q(lock)}/job-{jid}.log; exit $rc")
        return self.run(cmd, timeout=t + 3)

    def stop_jobs(self) -> bool:
        """Retire the current job generation FIRST (a late-starting job of it refuses to begin), kill every recorded job
        session, and CONFIRM none is left. On success the recovery's own jobs run under the new generation. False = not
        confirmed (the lock is then kept)."""
        lock = q(self.p(LOCK))
        old_gen = self.gen
        new_gen = f"r{int(time.time() * 1000)}-{os.getpid()}"
        # A probe that FAILS is "unknown", never "nothing running": a missing lock dir, an unreadable pid file, a pgrep error
        # (exit >1) or a failed `systemctl list-jobs` keep the loop waiting, and if no positive answer comes inside the
        # window the answer is STILL_RUNNING (cannot confirm -> exit 5, lock kept).
        script = (f"L={lock}; [ -d \"$L\" ] || {{ echo STILL_RUNNING; exit 0; }}; exec 9>\"$L/gen.lock\"; flock -w 10 9 || {{ echo STILL_RUNNING; exit 0; }}; "
                  # compare-and-set: a fence that arrives late (its ssh timed out, the lock was cleared and a LATER run took a new one)
                  # must not overwrite that run's generation or kill its jobs - it only writes if the lock is still the caller's
                  f"[ \"$(cat \"$L/gen\" 2>/dev/null)\" = {q(old_gen)} ] || {{ echo STILL_RUNNING; exit 0; }}; "
                  f"echo {q(new_gen)} > \"$L/gen\" || {{ echo STILL_RUNNING; exit 0; }}; flock -u 9; "
                  "for f in \"$L\"/job-*.pid; do [ -f \"$f\" ] && kill -KILL -- \"-$(cat \"$f\")\" 2>/dev/null; done; "
                  "for i in $(seq 1 20); do alive=0; "
                  "for f in \"$L\"/job-*.pid; do [ -f \"$f\" ] || continue; s=$(cat \"$f\" 2>/dev/null); "
                  "case \"$s\" in ''|*[!0-9]*) [ -e \"$f\" ] && alive=1; continue;; esac; "
                  "pgrep -s \"$s\" >/dev/null; r=$?; "
                  "if [ $r = 0 ]; then alive=1; kill -KILL -- \"-$s\" 2>/dev/null; elif [ $r != 1 ]; then alive=1; fi; done; "
                  # every job session gone; then the systemd manager itself must have no queued or running job for the unit
                  # (a killed `systemctl restart` client does not cancel the manager-side restart it submitted)
                  "if [ $alive = 0 ]; then rm -f \"$L\"/job-*.pid; "
                  f"for j in $(seq 1 60); do if lj=$(systemctl --user list-jobs --no-legend 2>/dev/null); then "
                  f"printf '%s\\n' \"$lj\" | grep -qw -- {q(self.unit)} || {{ echo STOPPED; exit 0; }}; fi; "
                  "sleep 0.25; done; echo STILL_RUNNING; exit 0; fi; "
                  "sleep 0.25; done; echo STILL_RUNNING")
        try:
            ok = self.out(script, timeout=30).strip().endswith("STOPPED")
        except BaseException:  # noqa: BLE001 - Ctrl-C or any error while confirming = NOT confirmed (exit 5, lock kept)
            return False
        if ok:
            self.gen = new_gen
        return ok

    def read_text(self, path: str) -> str | None:
        r = self.run(f"cat {q(path)}")
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None

    def build(self) -> dict:
        text = self.read_text(self.p(BUILD_FILE))
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            return {"sha": "unreadable"}
        # valid JSON that is not an object ("null", "[]", a number): unreadable build metadata, as the daemon's own
        # ``_read_build_info`` treats it - never a crash on ``.get()`` in check / deploy / settings restore
        return data if isinstance(data, dict) else {"sha": "unreadable"}

    def active(self) -> str:
        return self.out(f"systemctl --user is-active {q(self.unit)}").strip() or "unknown"

    def health(self) -> dict | None:
        url = f"http://127.0.0.1:{self.port}/health"
        py = f"import sys, urllib.request; sys.stdout.write(urllib.request.urlopen({url!r}, timeout=3).read().decode())"
        r = self.run(f"curl -fsS --max-time 3 {q(url)} 2>/dev/null || {q(self.python)} -c {q(py)} 2>/dev/null")
        if r.returncode != 0:
            return None
        try:
            body = json.loads(r.stdout.decode("utf-8", "replace"))
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def log_size(self) -> int:
        out = self.out(f"stat -c %s {q(self.log)} 2>/dev/null || echo 0").strip()
        return int(out) if out.isdigit() else 0

    def log_since(self, offset: int) -> str:
        lg = q(self.log)
        return self.out(f"[ -f {lg} ] || exit 0; s=$(stat -c %s {lg}); "
                        f"if [ \"$s\" -lt {offset} ]; then cat {lg}; else tail -c +{offset + 1} {lg}; fi")

    def restart(self) -> bool:
        """A tracked, generation-checked job (its own session under a remote `timeout`), like the swap: a restart that hangs
        past a cut ssh is killed and confirmed gone by ``stop_jobs`` before any recovery touches a file."""
        return self.job(f"systemctl --user restart {q(self.unit)}", timeout=self.restart_timeout).returncode == 0

    def sha256(self, path: str) -> str | None:
        out = self.out(f"[ -f {q(path)} ] && sha256sum < {q(path)} | cut -c1-64").strip()
        return out if re.fullmatch(r"[0-9a-f]{64}", out) else None


# ── the repo side ───────────────────────────────────────────────────────────────────────────────────────

def git(repo: Path, *args: str, binary: bool = False, stdin: bytes | None = None):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, input=stdin)
    if r.returncode != 0:
        raise Fail(2, f"git {' '.join(args[:2])} failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # noqa: S324 - an identity check against the panel's md5sum, not security


def known_versions(repo: Path, names, depth: int = 400) -> dict[str, dict[str, str]]:
    """name -> {md5 of a committed version: "<short sha> <subject>" of the NEWEST commit that wrote it}."""
    out: dict[str, dict[str, str]] = {n: {} for n in names}
    for n in names:
        path = f"{SETUP_REL}/{n}"
        log = git(repo, "log", f"-{depth}", "--format=C %h %s", "--raw", "--no-abbrev", "--", path)
        blobs: list[tuple[str, str]] = []
        commit = ""
        for line in log.splitlines():
            if line.startswith("C "):
                commit = line[2:].strip()
            elif line.startswith(":"):
                new_blob = line.split()[3]
                if set(new_blob) != {"0"}:
                    blobs.append((new_blob, commit))
        if not blobs:
            continue
        batch = git(repo, "cat-file", "--batch", binary=True, stdin="".join(b + "\n" for b, _ in blobs).encode())
        pos = 0
        for blob, commit in blobs:
            header_end = batch.index(b"\n", pos)
            size = int(batch[pos:header_end].split()[2])
            body = batch[header_end + 1: header_end + 1 + size]
            pos = header_end + 1 + size + 1
            out[n].setdefault(md5(body), commit)
    return out


def local_source(repo: Path) -> tuple[dict[str, bytes], str, bool]:
    setup = repo / SETUP_REL
    data = {}
    for n in SHIPPED_FILES:
        f = setup / n
        if not f.is_file():
            raise Fail(2, f"source file missing: {SETUP_REL}/{n}")
        data[n] = f.read_bytes()
    head = git(repo, "rev-parse", "HEAD").strip()
    dirty = bool(git(repo, "status", "--porcelain", "--", *[f"{SETUP_REL}/{n}" for n in SHIPPED_FILES]).strip())
    return data, head, dirty


def local_modes(repo: Path) -> dict[str, str]:
    """name -> "755" or "644" as git records it (100755 / 100644); the working file's x bit when git has no entry."""
    out = {}
    listing = git(repo, "ls-files", "-s", "--", *[f"{SETUP_REL}/{n}" for n in SHIPPED_FILES])
    by_path = {ln.split("\t", 1)[1]: ln.split()[0] for ln in listing.splitlines() if "\t" in ln}
    for n in SHIPPED_FILES:
        gm = by_path.get(f"{SETUP_REL}/{n}")
        x = gm == "100755" if gm else bool((repo / SETUP_REL / n).stat().st_mode & 0o111)
        out[n] = "755" if x else "644"
    return out


def describe(remote: str | None, local: str, versions: dict[str, str]) -> str:
    if remote is None:
        return "not on the panel"
    if remote == local:
        return "same as the source"
    return f"older: matches {versions[remote]}" if remote in versions else "matches NO known commit (local edit?)"


# ── verification ────────────────────────────────────────────────────────────────────────────────────────

def _wait(panel: Panel, seconds: float, probe):
    deadline = time.monotonic() + seconds
    while True:
        got = probe()
        if got or time.monotonic() >= deadline:
            return got
        time.sleep(panel.poll)


def _traceback_line(text: str) -> str:
    """The exception CLASS that ends the first traceback - never its message, the context, or an interleaved log line
    (which may carry household text). Only a strict dotted class name is printed; anything else is 'unreadable'."""
    lines = text[text.index(TRACEBACK):].splitlines()
    for line in lines[1:]:
        if line and not line.startswith((" ", "\t")):
            m = EXC_CLASS.match(line.strip())
            return m.group(1)[:80] if m else "traceback (class unreadable)"
    return "traceback (class unreadable)"


def verify(panel: Panel, log_offset: int, expect_md5: dict[str, str | None] | None = None,
           expect_build: str | None = None, expect_code_sha: str | None = None,
           expect_mode: dict[str, str | None] | None = None) -> str | None:
    """None when the panel runs the expected version cleanly, else the first failed check."""
    verify_t, ready_t, log_t = panel.timeouts
    if expect_md5:
        now = panel.md5s(list(expect_md5))
        bad = [n for n in expect_md5 if now[n] != expect_md5[n]]
        if bad:
            return f"md5 on the panel differs from the expected version for {', '.join(bad)}"
    if expect_mode:
        now = panel.modes(list(expect_mode))
        bad = [n for n in expect_mode if now[n] != expect_mode[n]]
        if bad:
            return f"file mode on the panel differs from the expected version for {', '.join(bad)}"
    if _wait(panel, verify_t, lambda: panel.active() == "active") is not True:
        return f"unit {panel.unit} is not active within {verify_t}s (state: {panel.active()})"
    body = _wait(panel, verify_t, panel.health)
    if body is None:
        return f"/health on port {panel.port} did not answer within {verify_t}s"
    if body.get("status") != "ok":
        def ready():
            b = panel.health()
            return b if b and b.get("status") == "ok" else None
        body = _wait(panel, ready_t, ready)
        if body is None:
            return f"/health status did not reach 'ok' within {ready_t}s (resnet34 not ready, or degraded)"
    if expect_build is not None and body.get("build") != expect_build:
        return f"/health reports build {body.get('build')!r}, not {expect_build!r} - the daemon answering is not this one"
    if expect_code_sha:
        got = body.get("code_sha256")
        if not got:
            return "/health does not report code_sha256 - cannot prove which daemon file the process loaded"
        if got != expect_code_sha:
            return "/health code_sha256 differs from the expected daemon - the process did not load that file"
    seen: dict[str, str] = {}

    def listening() -> bool:
        seen["log"] = panel.log_since(log_offset)
        return TRACEBACK in seen["log"] or LISTENING in seen["log"]

    _wait(panel, log_t, listening)
    text = seen.get("log", "")
    if TRACEBACK in text:
        return f"the log shows a traceback after the restart ({_traceback_line(text)})"
    if LISTENING not in text:
        return f"no '{LISTENING}' line in the log within {log_t}s of the restart"
    if panel.settle > 0:                       # keep watching briefly: a crash just after start-up is a failure too
        time.sleep(panel.settle)
    if panel.active() != "active":
        return f"unit {panel.unit} stopped during verification"
    if panel.settle > 0:
        text = panel.log_since(log_offset)
        if TRACEBACK in text:
            return f"the log shows a traceback within {panel.settle}s of listening ({_traceback_line(text)})"
    return None


# ── check ───────────────────────────────────────────────────────────────────────────────────────────────

def cmd_check(a: argparse.Namespace) -> int:
    panel = Panel(a)
    data, head, dirty = local_source(a.repo)
    local = {n: md5(b) for n, b in data.items()}
    versions = known_versions(a.repo, SHIPPED_FILES)
    remote = panel.md5s(list(SHIPPED_FILES))
    modes, want = panel.modes(list(SHIPPED_FILES)), local_modes(a.repo)
    build = panel.build()
    say(f"source: {head[:12]}{' (uncommitted changes in the shipped files)' if dirty else ''}")
    say(f"panel BUILD.json: {build.get('sha', 'none')} deployed {build.get('deployed_at', '?')}")
    drift = False
    for n in SHIPPED_FILES:
        state = describe(remote[n], local[n], versions[n])
        drift |= remote[n] != local[n]
        if remote[n] and modes[n] != want[n]:
            drift = True
            state += f"; mode {modes[n]}, repo {want[n]}"
        say(f"  {n:40s} {state}")
    if remote[REQUIREMENTS] != local[REQUIREMENTS]:
        say(f"  requirements differ: {REQUIREMENTS} changed - see 'deploy' for the by-hand install")
    state, body = panel.active(), panel.health()
    unproven = False
    say(f"unit {panel.unit}: {state}")
    if body is None:
        say("/health: no answer")
    else:
        say(f"/health: status={body.get('status')} uptime_s={body.get('uptime_s')} build={body.get('build')} "
            f"code_sha256={str(body.get('code_sha256', ''))[:12]} speaker_model={body.get('speaker_model', 'default')}")
        running, want_code = body.get("code_sha256"), hashlib.sha256(data[DAEMON]).hexdigest()
        if running and running != want_code:     # files on disk can be new while the PROCESS still runs an old daemon
            drift = True
            say("  the RUNNING daemon is not the source daemon (code_sha256 differs): a restart is pending, or a deploy "
                "was interrupted")
        elif not running:
            unproven = True
            say("  /health reports no code_sha256: which daemon file the process loaded cannot be checked")
    healthy = state == "active" and bool(body) and body.get("status") == "ok"
    say(("no drift, healthy" + (" (the running daemon's file is unproven: /health has no code_sha256)" if unproven else ""))
        if not drift and healthy else
        f"{'DRIFT' if drift else 'no drift'}, {'healthy' if healthy else 'NOT healthy'}")
    return 0 if not drift and healthy else 1


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────────────

_REQ_PLAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,\s-]*\])?\s*(?:(?:===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
                           r"(?:\s*,\s*(?:===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+)*)?$")
_REQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def _requirement_shown(line: str) -> str:
    """What a requirements line may show in a report. A plain pin ("name==1.2", "name[extra]>=1,<2") is shown whole. Anything
    else is NOT: an option line ("--index-url https://user:token@host/simple") or a direct reference ("name @ https://...") can
    carry a credential, so only the option's name or the package's name is shown, with the rest redacted."""
    text = line.split(" #", 1)[0].strip()
    if _REQ_PLAIN_RE.match(text):
        return text
    if text.startswith("-"):
        return re.split(r"[\s=]", text, 1)[0] + " <redacted>"
    name = _REQ_NAME_RE.match(text)
    return (name.group(0) if name else "(a line)") + " <redacted>"


def _requirements_diff(old: str | None, new: str) -> list[str]:
    """The changed requirement lines, shown safely (:func:`_requirement_shown`): never a URL, a token or a path."""
    pins = lambda t: {ln.strip() for ln in (t or "").splitlines() if ln.strip() and not ln.lstrip().startswith("#")}  # noqa: E731
    o, n = pins(old), pins(new)
    return ([f"- {x}" for x in sorted({_requirement_shown(x) for x in o - n})]
            + [f"+ {x}" for x in sorted({_requirement_shown(x) for x in n - o})])


def _lock(panel: Panel) -> None:
    gen = f"g{int(time.time() * 1000)}-{os.getpid()}"
    r = panel.run(f"mkdir {q(panel.p(LOCK))} && echo {q(gen)} > {q(panel.p(LOCK) + '/gen')}")
    if r.returncode != 0:
        raise Fail(3, f"{panel.p(LOCK)} exists on the panel: another panel_care run is in progress, or one crashed. "
                      "Check no job in it is alive (job-*.pid hold session ids), then remove it by hand (rm -r).")
    panel.gen = gen


def _unlock(panel: Panel) -> None:
    if panel.keep_lock:
        say(f"    the lock {panel.p(LOCK)} is KEPT: a remote job could not be confirmed stopped, or the panel was not "
            "verified recovered")
        return
    # Every tracked job, from the moment it is launched, is stopped and CONFIRMED gone before the lock goes - also when the
    # run ends early (a backup job whose ssh dropped, a pre-live job, Ctrl-C). stop_jobs retires the generation first, so
    # a job that never reached the panel cannot start later either. Not confirmed = the lock is kept.
    if not panel.stop_jobs():
        panel.keep_lock = True
        say(f"    the lock {panel.p(LOCK)} is KEPT: a remote job of this run could not be confirmed stopped - check the "
            "sessions in its job-*.pid files (pgrep -s <id>) are gone, then remove it by hand")
        return
    lk = q(panel.p(LOCK))
    try:
        # generation-checked: an unlock that arrives late (after a cut ssh) finds another run's generation and does nothing
        ok = panel.run(f"[ \"$(cat {lk}/gen 2>/dev/null)\" = {q(panel.gen)} ] && rm -rf -- {lk}").returncode == 0
    except Exception:  # noqa: BLE001 - never let the unlock mask the real outcome
        ok = False
    if not ok:
        say(f"WARNING: could not remove {panel.p(LOCK)} on the panel - remove it by hand")


def _parse_check(panel: Panel, name: str, staged: str) -> str | None:
    if name.endswith(".py"):
        code = "import sys; p = sys.argv[1]; compile(open(p, 'rb').read(), p, 'exec', dont_inherit=True)"
        r = panel.run(f"{q(panel.python)} -c {q(code)} {q(staged)}")
    elif name.endswith(".json"):
        r = panel.run(f"{q(panel.python)} -c {q('import json, sys; json.load(open(sys.argv[1]))')} {q(staged)}")
    elif name.endswith(".sh"):
        r = panel.run(f"bash -n {q(staged)}")
    else:
        return None
    if r.returncode == 0:
        return None
    last = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["(no output)"])[-1]
    return f"{name} does not parse with the panel's interpreter: {last[:160]}"


def prune_backups(panel: Panel, keep: int) -> list[str]:
    root = panel.p(BACKUPS)
    stamps = sorted((d for d in panel.out(f"ls -1A {q(root)} 2>/dev/null").split() if TS_RE.match(d)), reverse=True)
    doomed = stamps[keep:]
    if doomed and panel.job("rm -rf -- " + " ".join(q(f"{root}/{d}") for d in doomed)).returncode != 0:
        raise Fail(2, "pruning old backups failed")
    return doomed


def cmd_deploy(a: argparse.Namespace) -> int:
    panel = Panel(a)
    data, head, dirty = local_source(a.repo)
    if dirty and not a.allow_dirty:
        raise Fail(3, "the shipped files have uncommitted changes; commit them, or pass --allow-dirty "
                      "(the panel's BUILD.json will then say <sha>-dirty)")
    build_sha = head + ("-dirty" if dirty else "")
    subject = git(a.repo, "log", "-1", "--format=%s", "HEAD").strip()
    say(f"==> source commit {build_sha[:19]} ({subject[:70]})")
    local = {n: md5(b) for n, b in data.items()}
    want_mode = local_modes(a.repo)
    code_sha = hashlib.sha256(data[DAEMON]).hexdigest()
    versions = known_versions(a.repo, SHIPPED_FILES)

    remote = panel.md5s(list(SHIPPED_FILES))
    remote_mode = panel.modes(list(SHIPPED_FILES))
    old_build = panel.build()
    say(f"==> panel {a.host}: BUILD.json {old_build.get('sha', 'none')}, unit {panel.active()}")
    for n in SHIPPED_FILES:
        mode_note = f"; mode {remote_mode[n]}, repo {want_mode[n]}" if remote[n] and remote_mode[n] != want_mode[n] else ""
        say(f"    {n:40s} {describe(remote[n], local[n], versions[n])}{mode_note}")
    unknown = [n for n in SHIPPED_FILES if remote[n] and remote[n] != local[n] and remote[n] not in versions[n]]
    if unknown and not a.force_drift:
        raise Fail(3, f"REFUSED: the panel's {', '.join(unknown)} match no commit in this repo - deploying would "
                      "overwrite a local edit. Inspect it on the panel, then re-run with --force-drift.")
    changed = [n for n in SHIPPED_FILES if remote[n] != local[n] or remote_mode[n] != want_mode[n]]
    if not changed:
        state, body = panel.active(), panel.health()
        running = (body or {}).get("code_sha256")
        if state == "active" and body and body.get("status") == "ok" and (not running or running == code_sha):
            say(f"==> nothing to do: the panel already runs these exact files (BUILD.json {old_build.get('sha', 'none')})")
            return 0
        # Refused rather than restarted: the files already match, so there is no older version to revert to if a restart
        # fails - an unattended restart here would have no verify-or-revert. A human restarts and looks.
        why = ("the RUNNING daemon is not the source daemon (code_sha256 differs: a restart is pending)"
               if running and running != code_sha else f"the panel is not healthy (unit {state}, /health "
               f"{'no answer' if body is None else body.get('status')})")
        raise Fail(1, f"the files already match the source, but {why}. Nothing was changed. Restart it by hand "
                      f"(systemctl --user restart {panel.unit}) and run 'check'.")
    if REQUIREMENTS in changed and remote[REQUIREMENTS] != local[REQUIREMENTS] and not a.requirements_installed:
        diff = _requirements_diff(panel.read_text(panel.p(REQUIREMENTS)), data[REQUIREMENTS].decode())
        say(f"==> {REQUIREMENTS} changed:")
        for line in diff or ["  (comments or order only)"]:
            say(f"    {line}")
        raise Fail(6, "STOPPED before touching anything: a pip install is not revertible by this tool. Follow "
                      "'Requirements changed' in docs/knowledge/panel-care.md (back up the venv, install by hand), "
                      "then re-run with --requirements-installed.")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    say(f"==> plan: stage {len(changed)} file(s) + {BUILD_FILE} in {LOCK}/new.<run>, parse-check with {panel.python}, "
        f"back up to {BACKUPS}/{ts}, swap ({len(changed) + 1} renames), restart {panel.unit} (user), verify; "
        "revert on any failure")
    say(f"    files: {' '.join(changed)}")
    if a.dry_run:
        say("==> dry run: nothing was changed")
        return 0

    _lock(panel)
    try:
        # the plan above was read BEFORE the lock: another run may have changed the panel since. Re-read it under the lock;
        # the backup, the rollback's deletion list and the revert's expected state must come from what the lock protects.
        if (panel.md5s(list(SHIPPED_FILES)), panel.modes(list(SHIPPED_FILES)), panel.build()) != (remote, remote_mode,
                                                                                                    old_build):
            raise Fail(3, "REFUSED: the panel's files changed between reading them and taking the lock (another "
                          "panel_care run?). Nothing was changed; re-run to plan against what is there now.")
        return _deploy_locked(panel, a, data, local, remote, remote_mode, want_mode, old_build, changed,
                              build_sha, code_sha, ts)
    finally:
        _unlock(panel)


def _interrupted(exc: BaseException) -> str:
    if isinstance(exc, _Abort):
        return str(exc)
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted"
    return f"{type(exc).__name__}: {exc}"


class _Abort(Exception):
    """A failed check after the live files may have changed: goes to the single recovery path."""


def _deploy_locked(panel, a, data, local, remote, remote_mode, want_mode, old_build, changed, build_sha, code_sha,
                   ts) -> int:
    # The staging dir is per RUN (its generation): a staging writer whose ssh was cut can outlive this run, and a later run
    # that reused one fixed path would rename that writer's inode live. A late writer here can only ever reach this run's own
    # directory, which is gone (`cat >` creates no directory), and the dir is created without -p so a late mkdir cannot
    # recreate a released lock.
    stage_rel = f"{LOCK}/new.{panel.gen}"
    new_dir, bak = panel.p(stage_rel), panel.p(f"{BACKUPS}/{ts}")

    def unstage():
        panel.run(f"rm -rf -- {q(new_dir)}")      # the staging dir is not live: a plain command is enough

    # 1. stage the COMPLETE new set (changed files + BUILD.json) in the lock dir: nothing live is touched yet
    if panel.run(f"mkdir {q(new_dir)}").returncode != 0:
        raise Fail(4, "could not create the staging directory; nothing was swapped")
    for n in changed:
        staged = f"{new_dir}/{n}"
        if panel.run(f"cat > {q(staged)} && chmod {want_mode[n]} {q(staged)}", stdin=data[n]).returncode != 0:
            unstage()
            raise Fail(4, f"could not stage {n} on the panel; nothing was swapped")
    got = panel.md5s([f"{stage_rel}/{n}" for n in changed])
    bad = [n for n in changed if got[f"{stage_rel}/{n}"] != local[n]]
    if bad:
        unstage()
        raise Fail(4, f"md5 mismatch after copy for {', '.join(bad)}; nothing was swapped")
    for n in changed:                                                  # 2. parse-check, panel's interpreter
        err = _parse_check(panel, n, f"{new_dir}/{n}")
        if err:
            unstage()
            raise Fail(4, f"{err}; nothing was swapped")
    build_json = json.dumps({"sha": build_sha, "deployed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "by": "panel_care"}) + "\n"
    if panel.run(f"cat > {q(new_dir + '/' + BUILD_FILE)}", stdin=build_json.encode()).returncode != 0:
        unstage()
        raise Fail(4, "could not stage BUILD.json; nothing was swapped")
    say("==> staged and parse-checked")
    # 3. the COMPLETE backup in its own directory: copies of every file the swap replaces, and the names it adds
    had_build = panel.run(f"[ -f {q(panel.p(BUILD_FILE))} ]").returncode == 0
    backed = [n for n in changed if remote[n]] + ([BUILD_FILE] if had_build else [])
    gone = [n for n in changed if not remote[n]] + ([] if had_build else [BUILD_FILE])
    cmd = [f"mkdir -p {q(bak)}"] + [f"cp -p {q(panel.p(n))} {q(bak + '/' + n)}" for n in backed]
    cmd.append(f"printf '%s\\n' {' '.join(q(n) for n in gone) or q('')} > {q(bak + '/ABSENT')}")
    if panel.job(" && ".join(cmd)).returncode != 0:
        unstage()
        raise Fail(4, "could not write the backup; nothing was swapped")
    # The OLD daemon's sha256, read from its backup copy (or the live file when the daemon is not changing), so the
    # revert proves the restored file is the one the process loaded. Only demanded when the running daemon reported
    # code_sha256 before the deploy: an older daemon that predates the field would fail its own revert.
    old_reports_sha = bool((panel.health() or {}).get("code_sha256"))
    old_code_sha = (panel.sha256(bak + "/" + DAEMON if DAEMON in changed else panel.p(DAEMON))
                    if old_reports_sha else None)
    log_offset = panel.log_size()
    # 4. the live change: one rename per file, all in ONE remote job (each rename is atomic; the set is not - the
    # daemon dir also holds the venv, env and log, so no single directory rename can swap it). From here on EVERY
    # way out goes through the one recovery, which first stops that job and confirms it is gone.
    swap = " && ".join(f"mv -f {q(new_dir + '/' + n)} {q(panel.p(n))}" for n in [*changed, BUILD_FILE])
    # From the swap on the lock is KEPT unless an outcome is verified (deployed, or reverted and verified): whatever
    # exception escapes from here, the unlock in cmd_deploy's finally leaves the lock for a human.
    panel.keep_lock = True
    try:
        if panel.job(swap).returncode != 0:
            raise _Abort("the swap did not complete")
        say(f"==> swapped; restarting {panel.unit}")
        if not panel.restart():                                                          # 5. restart
            raise _Abort(f"systemctl restart {panel.unit} failed")
        reason = verify(panel, log_offset, expect_md5={n: local[n] for n in SHIPPED_FILES},
                        expect_build=build_sha, expect_code_sha=code_sha,
                        expect_mode={n: want_mode[n] for n in SHIPPED_FILES})            # 6. verify
        if reason:
            raise _Abort(reason)
    except BaseException as exc:  # noqa: BLE001 - deliberately everything, KeyboardInterrupt included
        try:
            _recover_deploy(panel, _interrupted(exc), local, remote, remote_mode, old_build, old_code_sha, bak, backed,
                            gone, new_dir)
        except Fail:
            raise
        except BaseException as exc2:  # noqa: BLE001 - the recovery itself was interrupted: exit 5, never a silent exit
            panel.keep_lock = True
            _report_stuck(panel, local, remote, bak, backed, gone)
            raise Fail(5, f"deploy FAILED ({_interrupted(exc)}) and the recovery was interrupted ({_interrupted(exc2)}); "
                          "the lock is KEPT. The panel needs a human now - see above.") from None
    panel.keep_lock = False                    # deployed and verified
    try:
        pruned = len(prune_backups(panel, a.keep))
    except BaseException as exc:  # noqa: BLE001 - a pruning job left running keeps the lock
        if not isinstance(exc, Fail) and not panel.stop_jobs():
            panel.keep_lock = True
        pruned = f"none (pruning failed: {_interrupted(exc)})"
    say(f"==> deployed and verified: {build_sha[:19]} is running, healthy, listening")
    say(f"    backup: {bak} (kept the last {a.keep} sets; pruned {pruned})")
    return 0


def _recover_deploy(panel, reason, local, remote, remote_mode, old_build, old_code_sha, bak, backed, gone,
                    new_dir) -> None:
    """The single way back. FIRST stop the swap job and confirm it is gone (a cut ssh does not stop the remote side);
    then copy the backup back (each file via a temp name + rename), restart, verify the OLD version. Always raises:
    Fail(4) when the old version is verified healthy, Fail(5) with the stuck-state report otherwise."""
    say(f"==> DEPLOY FAILED: {reason}")
    if not panel.stop_jobs():
        panel.keep_lock = True
        _report_stuck(panel, local, remote, bak, backed, gone)
        raise Fail(5, f"deploy FAILED ({reason}) and the remote swap job could NOT be confirmed stopped, so nothing "
                      "was restored (it could still be changing files). The panel needs a human now - see above.")
    say(f"==> remote job stopped; reverting to the previous version ({bak})")
    back = [f"cp -p {q(bak + '/' + n)} {q(panel.p(n) + '.panel-care-tmp')} && "
            f"mv -f {q(panel.p(n) + '.panel-care-tmp')} {q(panel.p(n))}" for n in backed]
    back += [f"rm -f {q(panel.p(n))}" for n in gone] + [f"rm -rf -- {q(new_dir)}"]
    try:
        log2 = panel.log_size()
        if panel.job(" && ".join(back), fenced=False).returncode != 0:
            again = "copying the backup back failed"
        else:
            if not panel.restart():
                again = f"systemctl restart {panel.unit} failed during the revert"
            else:
                again = verify(panel, log2, expect_md5={n: remote[n] for n in SHIPPED_FILES},
                               expect_build=old_build.get("sha", "unknown"), expect_code_sha=old_code_sha,
                               expect_mode={n: remote_mode[n] for n in SHIPPED_FILES})
    except BaseException as exc:  # noqa: BLE001 - a hung or dropped revert is a failed revert, never a silent exit
        again = f"the revert could not complete ({_interrupted(exc)})"
    if again is None:
        panel.keep_lock = False                # reverted and verified
        raise Fail(4, f"deploy FAILED ({reason}); the panel is back on the previous version "
                      f"(BUILD.json {old_build.get('sha', 'none')}) and verified healthy")
    panel.keep_lock = True                 # an unrecovered panel keeps the lock: a human looks before anything runs again
    panel.stop_jobs()
    _report_stuck(panel, local, remote, bak, backed, gone)
    raise Fail(5, f"deploy FAILED ({reason}) AND the revert failed ({again}). The panel needs a human now - "
                  "see the state above and 'Roll back by hand' in docs/knowledge/panel-care.md")


def _report_stuck(panel: Panel, new: dict, old: dict, bak: str, backed: list, gone: list) -> None:
    say("==> PANEL STATE (not recovered)")
    try:
        now = panel.md5s(list(SHIPPED_FILES))
        for n in SHIPPED_FILES:
            label = ("the NEW version" if now[n] == new[n] and new[n] != old[n] else
                     "the OLD version" if now[n] == old[n] else "missing" if now[n] is None else "UNKNOWN content")
            say(f"    {n:40s} {label}")
        body = panel.health()
        say(f"    unit {panel.unit}: {panel.active()}; /health: "
            f"{'no answer' if body is None else body.get('status')}")
    except BaseException as exc:  # noqa: BLE001 - the report must always reach the by-hand commands (Ctrl-C included)
        say(f"    could not read the panel: {_interrupted(exc)}")
    say("    by hand, on the panel (first make sure no job in the lock dir is alive: pgrep -s <id from job-*.pid>):")
    for n in backed:
        say(f"      cp -p {bak}/{n} {panel.p(n)}")
    for n in gone:
        say(f"      rm -f {panel.p(n)}")
    say(f"      systemctl --user restart {panel.unit}; tail -n 40 {panel.log}; rm -r {panel.p(LOCK)}")


# ── settings: backup, env-diff, restore ─────────────────────────────────────────────────────────────────

def _local_rel(remote_path: str) -> str:
    return "root" + remote_path if remote_path.startswith("/") else "home/" + remote_path


def _inside_repo(path: Path) -> bool:
    """True inside ANY git work tree (main checkout, any linked worktree, any other repo): the path or one of its
    parents holds a `.git` FILE starting "gitdir:" (a linked worktree) or a `.git` DIRECTORY with a HEAD (a
    repository). An empty stray `.git` folder is not a work tree; git itself ignores it too."""
    p = path.expanduser().resolve()
    for d in (p, *p.parents):
        g = d / ".git"
        try:
            if g.is_dir() and (g / "HEAD").exists():
                return True
            if g.is_file() and g.read_text(errors="replace").startswith("gitdir:"):
                return True
        except OSError:
            return True            # cannot tell: refuse
    return False


def _list_settings(panel: Panel, use_sudo: bool) -> list[tuple[str, str, str]]:
    """(state, path, mode) for every settings file present: state OK (readable), SUDO, NOREAD."""
    lines = []
    for pattern in SETTINGS:
        # SETTINGS are constants (no user input), left unquoted so their globs expand on the panel
        lines.append(f"for p in {pattern}; do [ -f \"$p\" ] || continue; m=$(stat -L -c %a \"$p\"); "
                     f"if [ -r \"$p\" ]; then echo \"OK $m $p\"; "
                     + ("elif sudo -n true 2>/dev/null; then echo \"SUDO $m $p\"; " if use_sudo else "")
                     + "else echo \"NOREAD $m $p\"; fi; done")
    found = []
    for line in panel.out("; ".join(lines)).splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3:
            found.append((parts[0], parts[2], parts[1]))
    return found


def take_backup(panel: Panel, root: Path, use_sudo: bool, label: str = "") -> Path:
    if _inside_repo(root):
        raise Fail(2, f"refusing to write panel settings inside a git work tree ({root}); use a private directory")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + (f"-{label}" if label else "")
    dest = root / stamp
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    dest.mkdir(mode=0o700)
    manifest = {"host_alias": panel.host, "taken_at": stamp, "files": [], "unreadable": []}
    for state, path, mode in _list_settings(panel, use_sudo):
        if state == "NOREAD":
            manifest["unreadable"].append(path)
            continue
        r = panel.run(("sudo -n cat -- " if state == "SUDO" else "cat -- ") + q(path))
        if r.returncode != 0:
            manifest["unreadable"].append(path)
            continue
        local = dest / _local_rel(path)
        local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(r.stdout)
        manifest["files"].append({"path": path, "mode": mode, "md5": md5(r.stdout), "size": len(r.stdout)})
    for d in dest.rglob("*"):
        os.chmod(d, 0o700 if d.is_dir() else 0o600)
    fd = os.open(dest / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(manifest, fh, indent=2)
    return dest


def cmd_backup(a: argparse.Namespace) -> int:
    dest = take_backup(Panel(a), a.backup_root, a.sudo)
    manifest = json.loads((dest / "manifest.json").read_text())
    say(f"==> backed up {len(manifest['files'])} file(s) to {dest} (0700/0600; values not shown)")
    for f in manifest["files"]:
        say(f"    {f['path']}  ({f['size']} bytes, mode {f['mode']})")
    for p in manifest["unreadable"]:
        say(f"    NOT READABLE as the panel user: {p} (re-run with --sudo, or copy it by hand)")
    return 0


def _drift_module():
    spec = importlib.util.spec_from_file_location("panel_env_drift", REPO / "scripts/maintenance/panel_env_drift.py")
    if "panel_env_drift" in sys.modules:
        return sys.modules["panel_env_drift"]
    mod = importlib.util.module_from_spec(spec)
    sys.modules["panel_env_drift"] = mod      # its dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


def env_names(text: str) -> set[str]:
    names = set()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, eq, _ = line.partition("=")
        if eq and not line.startswith("#") and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
            names.add(key.strip())
    return names


def latest_backup(root: Path) -> Path:
    dirs = sorted(d for d in root.glob("*") if (d / "manifest.json").is_file()) if root.is_dir() else []
    if not dirs:
        raise Fail(2, f"no backup under {root}; run 'backup' first")
    return dirs[-1]


def cmd_env_diff(a: argparse.Namespace) -> int:
    src = a.backup or latest_backup(a.backup_root)
    drift = _drift_module()
    template = drift.parse_template((REPO / SETUP_REL / "zoe-voice.env.example").read_text(encoding="utf-8"))
    primary, legacy = drift.source_keys()
    code = primary | legacy
    per_file: dict[str, set[str]] = {}
    for env in ENV_FILES:
        f = src / _local_rel(env)
        if f.is_file():
            per_file[env] = env_names(f.read_text(encoding="utf-8", errors="replace"))
    say(f"==> env names on the panel, from {src} (names only)")
    if not per_file:
        say("    no env file in this backup")
        return 1
    live = set().union(*per_file.values())
    both = set.intersection(*per_file.values()) if len(per_file) == 2 else set()
    groups = {
        "set on the panel, read by the code, NOT in zoe-voice.env.example (document it)":
            sorted(k for k in live if k not in template and k in code),
        "set on the panel, read by NO panel code (dead; delete on the panel)": sorted(k for k in live if k not in code),
        "active in the example, NOT set on the panel (the code default applies)":
            sorted(k for k, e in template.items() if e.active and k not in live),
        "set in BOTH env files (the user file wins)": sorted(both),
    }
    for env, names in per_file.items():
        say(f"    {env}: {len(names)} name(s)")
    total = 0
    for label, keys in groups.items():
        if keys:
            total += len(keys)
            say(f"  {label}:")
            say("    " + " ".join(keys))
    say("no drift" if total == 0 else f"{total} name(s) to look at")
    return 1 if total else 0


def _daemon_identity(panel: Panel) -> dict:
    """What verify() must see after a settings restore: the daemon files, build and (when /health reports it) the daemon's code
    sha are NOT changed by a restore, so the daemon that answers /health afterwards has to be the one on disk now."""
    ident = {"expect_md5": panel.md5s(list(SHIPPED_FILES)), "expect_mode": panel.modes(list(SHIPPED_FILES)),
             "expect_build": panel.build().get("sha", "unknown")}
    if (panel.health() or {}).get("code_sha256"):
        ident["expect_code_sha"] = panel.sha256(panel.p(DAEMON))
    return ident


def cmd_restore(a: argparse.Namespace) -> int:
    panel = Panel(a)
    src = a.backup_dir
    manifest = json.loads((src / "manifest.json").read_text())
    items = [f for f in manifest["files"] if not a.only or f["path"] in a.only]
    if a.only and len(items) != len(a.only):
        raise Fail(2, f"--only names a path that is not in this backup: {sorted(set(a.only) - {f['path'] for f in items})}")
    todo, manual, existed, planned, mode_only, selected = [], [], set(), {}, {}, {}
    for f in items:
        data = (src / _local_rel(f["path"])).read_bytes()
        if md5(data) != f["md5"]:
            raise Fail(2, f"the backup copy of {f['path']} does not match its manifest md5; refusing")
        live, w, mode = _probe_setting(panel, f["path"])
        want = _private_mode(f["path"], f["mode"])      # env files: owner-only, whatever the backup recorded
        selected[f["path"]] = (live, w, mode)           # EVERY selected target, matching ones too: rechecked under the lock
        if live == f["md5"] and mode == want:
            continue
        if live == f["md5"]:
            mode_only[f["path"]] = f"{mode} -> {want}"
        planned[f["path"]] = (live, w, mode)
        if w.startswith("E"):
            existed.add(f["path"])
        (todo if w.endswith("W") else manual).append((f, data))
    for f, _ in manual:
        say(f"    NOT writable as the panel user, restore by hand with sudo: {f['path']} "
            f"(copy {src / _local_rel(f['path'])} over, mode {f['mode']})")
    if not todo:
        say("==> nothing to restore: every writable file already matches the backup (content and mode)")
        return 0
    voice = any(f["path"].startswith(VOICE_SETTINGS) for f, _ in todo)
    say(f"==> restore {len(todo)} file(s) from {src}: "
        + " ".join(f["path"] + (f" (mode only: {mode_only[f['path']]})" if f["path"] in mode_only else "") for f, _ in todo))
    say(f"    then {'restart ' + panel.unit + ' and verify; revert on failure' if voice else 'no restart (kiosk files apply at the next kiosk start)'}")
    if a.dry_run:
        say("==> dry run: nothing was changed")
        return 0
    _lock(panel)
    try:
        # the plan was read BEFORE the lock; the pre-restore snapshot (what a recovery puts back, and what it deletes) must be
        # what the lock protects, so the plan is re-read and the snapshot taken under it
        moved = sorted(p for p, was in selected.items() if _probe_setting(panel, p) != was)
        if moved:
            raise Fail(3, f"REFUSED: {', '.join(moved)} changed on the panel between reading it and taking the lock "
                          "(another panel_care run?). Nothing was changed; re-run.")
        before = take_backup(panel, a.backup_root, False, label="pre-restore")
        saved = {f["path"]: f for f in json.loads((before / "manifest.json").read_text())["files"]}
        unsaved = sorted(t["path"] for t, _ in todo if t["path"] in existed and t["path"] not in saved)
        if unsaved:
            raise Fail(3, f"REFUSED: could not save the current {', '.join(unsaved)} first (unreadable), so a failed "
                          "restore could not be undone. Nothing was changed.")
        say(f"    the current settings were saved first: {before}")
        offset = panel.log_size()
        panel.identity = _daemon_identity(panel)
        # Stage every file next to its target (same filesystem, not live), then ONE remote job renames them all in.
        # From the first staged write on, EVERY way out goes through _recover_restore.
        panel.keep_lock = True                 # from the first staged write on: kept unless an outcome is verified
        try:
            sfx = f"{TMP}.{panel.gen}"
            _stage_settings(panel, todo, sfx)
            if panel.job(" && ".join(f"mv -f {q(f['path'] + sfx)} {q(f['path'])}" for f, _ in todo)).returncode != 0:
                raise _Abort("renaming the restored files into place did not complete")
            bad = _check_settings(panel, [(f, md5(d)) for f, d in todo])
            if bad:
                raise _Abort(f"the restored files are not what the backup holds: {bad}")
            if not voice:
                panel.keep_lock = False
                say("==> restored and checked (content and mode)")
                return 0
            if panel.job("systemctl --user daemon-reload").returncode != 0:
                raise _Abort("systemctl --user daemon-reload failed")
            if not panel.restart():
                raise _Abort(f"systemctl restart {panel.unit} failed")
            reason = verify(panel, offset, **panel.identity)
            if reason:
                raise _Abort(reason)
        except BaseException as exc:  # noqa: BLE001 - deliberately everything, KeyboardInterrupt included
            try:
                _recover_restore(panel, _interrupted(exc), todo, saved, before, voice)
            except Fail:
                raise
            except BaseException as exc2:  # noqa: BLE001 - the recovery itself was interrupted: exit 5, lock kept
                panel.keep_lock = True
                raise Fail(5, f"restore FAILED ({_interrupted(exc)}) and the recovery was interrupted "
                              f"({_interrupted(exc2)}); the lock is KEPT. By hand: check the lock dir's job-*.pid sessions "
                              f"are gone, then copy the files of the pre-restore copy back: {before}") from None
        panel.keep_lock = False
        say("==> restored and verified: daemon active, healthy, listening")
        return 0
    finally:
        _unlock(panel)


TMP = ".panel-care.new"


def _probe_setting(panel: Panel, path: str) -> tuple[str, str, str]:
    """(md5 of the live file or "", E|N exists + W|R writable, octal mode through any link or "") - read-only."""
    live = panel.run(f"md5sum < {q(path)} 2>/dev/null | cut -c1-32").stdout.decode().strip()
    w = panel.out(f"p={q(path)}; if [ -e \"$p\" ]; then e=E; [ -w \"$p\" ] && w=W || w=R; "
                  f"else e=N; [ -w \"$(dirname \"$p\")\" ] && w=W || w=R; fi; echo $e$w").strip()
    mode = panel.out(f"stat -L -c %a {q(path)} 2>/dev/null").strip()
    return live, w, mode


def _recover_restore(panel: Panel, reason: str, todo, saved: dict, before: Path, voice: bool) -> None:
    """FIRST stop the rename job and confirm it is gone; then put the pre-restore snapshot back the same way (stage,
    one rename job), remove files the restore created, reload, restart, verify. Always raises: Fail(4) when the old
    settings are back (and verified, for the daemon), Fail(5) naming the snapshot otherwise."""
    say(f"==> RESTORE FAILED: {reason}")
    if not panel.stop_jobs():
        panel.keep_lock = True
        raise Fail(5, f"restore FAILED ({reason}) and the remote rename job could NOT be confirmed stopped, so nothing "
                      f"was put back. By hand: check the lock dir's job-*.pid sessions are gone, then copy the files "
                      f"of the pre-restore copy back. The pre-restore copy is {before}")
    say(f"==> remote job stopped; putting the previous settings back from {before}")
    added = [t["path"] for t, _ in todo if t["path"] not in saved]
    try:
        # reading the pre-restore copies is INSIDE the recovery: a copy that cannot be read is a failed recovery (exit 5, lock
        # kept), never an exception that releases the lock after live files changed
        back = [(saved[t["path"]], (before / _local_rel(t["path"])).read_bytes()) for t, _ in todo if t["path"] in saved]
        offset = panel.log_size()
        sfx = f"{TMP}.{panel.gen}"
        _stage_settings(panel, back, sfx)
        script = [f"mv -f {q(f['path'] + sfx)} {q(f['path'])}" for f, _ in back]
        script += [f"rm -f -- {q(x)}" for x in added]
        script += [f"rm -f -- {q(t['path'] + TMP)}.*" for t, _ in todo]      # every older generation's staged copy (private)
        if panel.job(" && ".join(script), fenced=False).returncode != 0:
            again = "renaming the previous settings back did not complete"
        else:
            again = _check_settings(panel, [(f, f["md5"]) for f, _ in back], absent=added)
            if again:
                again = f"the previous settings were put back but do not check out: {again}"
            elif voice:
                if panel.job("systemctl --user daemon-reload").returncode != 0:
                    again = "systemctl --user daemon-reload failed"
                elif not panel.restart():
                    again = f"systemctl restart {panel.unit} failed during the recovery"
                else:
                    again = verify(panel, offset, **panel.identity)
    except BaseException as exc:  # noqa: BLE001 - a hung or dropped recovery is a failed recovery
        again = f"the recovery could not complete ({_interrupted(exc)})"
    if again is None:
        panel.keep_lock = False
        raise Fail(4, f"restore FAILED ({reason}); the previous settings are back"
                      + (" and verified healthy" if voice else " and checked (content and mode)"))
    panel.keep_lock = True                 # an unrecovered panel keeps the lock: a human looks before anything runs again
    panel.stop_jobs()
    say("==> by hand: copy each file under the pre-restore copy back to its panel path, then "
        f"systemctl --user daemon-reload && systemctl --user restart {panel.unit}")
    raise Fail(5, f"restore FAILED ({reason}) AND putting the previous settings back failed ({again}); "
                  f"the pre-restore copy is {before}")


def _check_settings(panel: Panel, files, absent=()) -> str | None:
    """Read the live settings back: each file's md5 and mode (through any link) must be what staging promised (the mode
    _private_mode gives it), and every path in ``absent`` must be gone. Returns the first mismatch, or None."""
    for f, want_md5 in files:
        out = panel.out(f"p={q(f['path'])}; if [ -f \"$p\" ]; then echo \"$(md5sum < \"$p\" | cut -c1-32) $(stat -L -c %a \"$p\")\"; "
                        "else echo MISSING; fi").strip()
        want_mode = _private_mode(f["path"], f["mode"])
        if out == "MISSING" or len(out.split()) != 2:
            return f"{f['path']} is not readable back ({out or 'no answer'})"
        got_md5, got_mode = out.split()
        if got_md5 != want_md5:
            return f"{f['path']} has the wrong content"
        if got_mode != want_mode:
            return f"{f['path']} has mode {got_mode}, expected {want_mode}"
    for p in absent:
        if panel.out(f"[ -e {q(p)} ] && echo THERE || echo GONE").strip() != "GONE":
            return f"{p} should be gone but is still there"
    return None


def _private_mode(path: str, mode: str) -> str:
    """The mode a staged settings file gets: its saved mode with group and other bits removed. EVERY settings file is private the same way (a kiosk config or unit file
    can hold a credential too): owner bits only, so a recorded 0644/0777 never comes back world-readable."""
    try:
        m = int(str(mode), 8)
    except ValueError:
        return "600"
    m &= 0o700
    return format(m, "o")


def _stage_settings(panel: Panel, files, suffix: str = TMP) -> None:
    """Write each file to <path><suffix> beside its target, md5-checked and with its mode. Not live. The recovery stages
    under its OWN suffix (``TMP`` + the new generation), so a writer of the failed restore that is still running on the
    panel after a cut ssh can only ever write the old temp name, never what the recovery is about to rename live."""
    for f, data in files:
        tmp = f["path"] + suffix
        # created PRIVATE (umask 077) before a byte of a secret is written; the saved mode is applied only after the md5 check
        r = panel.run(f"(umask 077 && rm -f {q(tmp)} && cat > {q(tmp)}) && [ \"$(md5sum < {q(tmp)} | cut -c1-32)\" = {q(f['md5'])} ] "
                      f"&& chmod {q(_private_mode(f['path'], f['mode']))} {q(tmp)}", stdin=data)
        if r.returncode != 0:
            raise Fail(4, f"could not stage {f['path']} on the panel (copy or md5 check failed)")


# ── the reflex sound bank ───────────────────────────────────────────────────────────────────────────────
# The panel reflex (docs/knowledge/voice-reflex.md) loads ``<daemon-dir>/reflex/<voice>/<sha8>/{manifest.json,mm_NN.wav}`` at
# the daemon's start. The bank is household-voice audio rendered on the box by the owner and NEVER committed, so it is not a
# SHIPPED_FILE: ``reflex-bank DIR`` ships a rendered tree on its own. Before anything is sent, the PANEL'S OWN loader
# (``zoe_voice_reflex.load_bank_dir`` from this repo, the module the panel runs) checks every ``<voice>/<sha8>/``, and each bank
# directory's entry set (read without following symlinks) must be EXACTLY the manifest plus the takes it lists. Only that
# verified list is written, each file sha256-checked on the panel before its rename; the manifest goes LAST, so a cut transfer
# leaves a bank without a manifest, which the loader never uses (silence). Nothing is ever deleted on the panel.
REFLEX_BANK_REL = "reflex"


def _reflex_module(repo: Path):
    spec = importlib.util.spec_from_file_location("zoe_voice_reflex_panel_care", repo / SETUP_REL / "zoe_voice_reflex.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def reflex_bank_preflight(root: Path, rx) -> tuple[str, list[str]]:
    """("ok", the relative paths to ship, takes before each manifest) for a tree that is EXACTLY rendered banks, else (an enum
    or count reason, []). The reason names kinds and counts only, never a file name or its contents."""
    try:
        if root.is_symlink() or not root.is_dir():
            return "missing", []
        s, ship, banks = rx.Settings(enabled=True), [], 0
        for v in sorted(root.iterdir()):
            if v.is_symlink() or not v.is_dir() or not rx.VOICE_RE.fullmatch(v.name):
                return "bad_voice_dir", []
            for b in sorted(v.iterdir()):
                if b.is_symlink() or not b.is_dir() or not rx.BANK_SHA_RE.fullmatch(b.name):
                    return "bad_bank_dir", []
                res = rx.load_bank_dir(b, v.name, s)
                if res.bank is None:
                    return str(res.reason), []
                takes = sorted(f"{t}.wav" for t in res.bank.takes)
                want = {"manifest.json", *takes}
                have, not_regular = set(), 0
                with os.scandir(b) as it:
                    for e in it:
                        have.add(e.name)
                        if not e.is_file(follow_symlinks=False):
                            not_regular += 1
                if have != want or not_regular:
                    return (f"entry_set_mismatch extra={len(have - want)} missing={len(want - have)} "
                            f"not_regular={not_regular}"), []
                ship += [f"{v.name}/{b.name}/{n}" for n in takes + ["manifest.json"]]
                banks += 1
        return ("ok", ship) if banks else ("missing", [])
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})", []


def cmd_reflex_bank(a: argparse.Namespace) -> int:
    panel = Panel(a)
    why, ship = reflex_bank_preflight(a.bank_dir, _reflex_module(a.repo))
    if why != "ok":
        raise Fail(3, f"REFUSED: {a.bank_dir} is not a rendered, verified bank tree <voice>/<sha8>/{{manifest.json,takes}} "
                      f"({why}); render it with render_reflex_bank.py. Nothing was sent.")
    data = {rel: (a.bank_dir / rel).read_bytes() for rel in ship}
    banks = sorted({rel.rsplit("/", 1)[0] for rel in ship})
    say(f"==> reflex bank: {len(banks)} bank(s), {len(ship)} file(s) -> {panel.p(REFLEX_BANK_REL)}/ (never deletes; the "
        "daemon loads it at its next start)")
    for b in banks:
        say(f"    {b}")
    if a.dry_run:
        say("==> dry run: nothing was changed")
        return 0
    _lock(panel)
    try:
        # re-verify what is about to be sent against what was checked: a file changed since the preflight is refused
        if {rel: (a.bank_dir / rel).read_bytes() for rel in ship} != data:
            raise Fail(3, "REFUSED: the bank changed while it was being checked. Nothing was sent; re-run.")
        todo = [rel for rel in ship if panel.sha256(panel.p(f"{REFLEX_BANK_REL}/{rel}")) != hashlib.sha256(data[rel]).hexdigest()]
        if todo:
            # stage every file inside this run's lock dir (plain stdin writes, sha256-checked, like the deploy's staging), then
            # ONE job renames them in, takes before each manifest; the lock dir (and anything left staged) goes at the unlock
            stage = panel.p(f"{LOCK}/bank.{panel.gen}")
            if panel.run(f"mkdir {q(stage)}").returncode != 0:
                raise Fail(4, "could not make the staging directory on the panel. Nothing was changed.")
            moves = []
            for n, rel in enumerate(todo):
                tmp, dst = f"{stage}/{n}", panel.p(f"{REFLEX_BANK_REL}/{rel}")
                sha = hashlib.sha256(data[rel]).hexdigest()
                r = panel.run(f"cat > {q(tmp)} && [ \"$(sha256sum < {q(tmp)} | cut -c1-64)\" = {q(sha)} ] && chmod 644 {q(tmp)}",
                              stdin=data[rel])
                if r.returncode != 0:
                    raise Fail(4, "could not stage the bank on the panel (copy or sha256 check failed). Nothing was changed.")
                moves.append(f"mkdir -p {q(dst.rsplit('/', 1)[0])} && mv -f {q(tmp)} {q(dst)}")
            if panel.job(" && ".join(moves)).returncode != 0:
                raise Fail(4, "the bank's renames did not all land. A bank whose manifest did not land is never loaded; re-run "
                              "to finish it.")
        say(f"==> reflex bank shipped and sha256-verified ({len(todo)} written, {len(ship) - len(todo)} already there). It is "
            f"used from the daemon's next start (REFLEX_MODE shadow; see docs/knowledge/voice-reflex.md).")
        return 0
    finally:
        _unlock(panel)


# ── cli ─────────────────────────────────────────────────────────────────────────────────────────────────

def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("PANEL_SSH_HOST", ""),
                    help="ssh config alias of the panel (default $PANEL_SSH_HOST; required)")
    ap.add_argument("--daemon-dir", default=".zoe-voice", help="daemon directory, relative to the panel user's home")
    ap.add_argument("--python", default="", help="the panel's interpreter (default <daemon-dir>/venv/bin/python3)")
    ap.add_argument("--unit", default="zoe-voice", help="the USER systemd unit (default zoe-voice)")
    ap.add_argument("--log-file", default="", help="daemon log file (default <daemon-dir>/voice.log)")
    ap.add_argument("--health-port", type=int, default=7777)
    ap.add_argument("--verify-timeout", type=float, default=30, help="seconds for the unit to go active and /health to answer")
    ap.add_argument("--ready-timeout", type=float, default=120, help="seconds for /health status to reach ok")
    ap.add_argument("--log-timeout", type=float, default=90, help="seconds for the listening line to appear")
    ap.add_argument("--settle", type=float, default=5.0,
                    help="seconds to keep watching after the listening line (a late traceback fails it)")
    ap.add_argument("--ssh-timeout", type=float, default=60, help="seconds before one remote command counts as hung")
    ap.add_argument("--restart-timeout", type=float, default=90, help="seconds before a unit restart counts as hung")
    ap.add_argument("--poll", type=float, default=1.0, help=argparse.SUPPRESS)
    ap.add_argument("--repo", type=Path, default=REPO, help=argparse.SUPPRESS)
    ap.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="what the panel runs versus the repo; changes nothing")
    d = sub.add_parser("deploy", help="ship the daemon set with verify-or-revert")
    d.add_argument("--dry-run", action="store_true", help="print the plan; only read-only checks run")
    d.add_argument("--allow-dirty", action="store_true", help="deploy shipped files with uncommitted changes")
    d.add_argument("--force-drift", action="store_true", help="overwrite panel files that match no known commit")
    d.add_argument("--requirements-installed", action="store_true",
                   help="pi-requirements.txt changed and you installed it by hand; ship it")
    d.add_argument("--keep", type=int, default=5, help="backup sets to keep on the panel (default 5)")
    b = sub.add_parser("backup", help="copy the panel's settings to a private directory")
    b.add_argument("--sudo", action="store_true", help="read root-only files with 'sudo -n' (non-interactive)")
    e = sub.add_parser("env-diff", help="env NAMES on the panel vs zoe-voice.env.example")
    e.add_argument("--backup", type=Path, help="a backup directory (default: the newest)")
    r = sub.add_parser("restore", help="put a settings backup back, with verify-or-revert")
    r.add_argument("backup_dir", type=Path)
    r.add_argument("--only", action="append", help="restore only this panel path (repeatable)")
    r.add_argument("--dry-run", action="store_true")
    k = sub.add_parser("reflex-bank", help="ship a rendered reflex sound bank (verified first; never deletes)")
    k.add_argument("bank_dir", type=Path, help="the rendered tree: <voice>/<sha8>/{manifest.json,mm_NN.wav}")
    k.add_argument("--dry-run", action="store_true", help="verify the tree and print the plan; send nothing")
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    if a.cmd != "env-diff" and not a.host:
        say("set PANEL_SSH_HOST (an ssh config alias for the panel) or pass --host")
        return 2
    handlers = {"check": cmd_check, "deploy": cmd_deploy, "backup": cmd_backup,
                "env-diff": cmd_env_diff, "restore": cmd_restore, "reflex-bank": cmd_reflex_bank}
    try:
        return handlers[a.cmd](a)
    except Fail as exc:
        say(f"ERROR: {exc}" if exc.code not in (4, 5) else str(exc))
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
