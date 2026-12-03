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
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP_REL = "scripts/setup"
# What the panel runs from this repo: the daemon, every sibling module it imports (a partial
# deploy silently disables announce polling / enrolment), the flag-dark ResNet34 embedder and
# its public artifacts + fetch helper, the hand-run enrolment flow, and the pip manifest.
SHIPPED_FILES = ("zoe_voice_daemon.py", "zoe_voice_announce.py", "zoe_voice_enroll_mode.py",
                 "zoe_enroll_flow.py", "zoe_speaker_resnet34.py", "zoe_speaker_resnet34_artifacts.json",
                 "fetch_speaker_models.sh", "pi-requirements.txt")
DAEMON = "zoe_voice_daemon.py"
REQUIREMENTS = "pi-requirements.txt"
BUILD_FILE = "BUILD.json"
LOCK = ".panel-care.lock"
LISTENING = "Listening on panel="
TRACEBACK = "Traceback (most recent call last)"
BAK_RE = re.compile(r"^(?P<name>.+)\.bak-(?P<ts>\d{8}-\d{6})$")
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

    def run(self, cmd: str, stdin: bytes | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.host, cmd]
        try:
            r = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise Fail(2, f"ssh {self.host}: timed out after {timeout}s") from exc
        if r.returncode == 255:
            raise Fail(2, f"cannot reach the panel over ssh alias '{self.host}' (ssh exit 255)")
        return r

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

    def read_text(self, path: str) -> str | None:
        r = self.run(f"cat {q(path)}")
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None

    def build(self) -> dict:
        text = self.read_text(self.p(BUILD_FILE))
        try:
            return json.loads(text) if text else {}
        except ValueError:
            return {"sha": "unreadable"}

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
        return self.run(f"systemctl --user restart {q(self.unit)}", timeout=90).returncode == 0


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
    """The exception CLASS that ends the first traceback - never its message or the context (no household text)."""
    lines = text[text.index(TRACEBACK):].splitlines()
    for line in lines[1:]:
        if line and not line.startswith((" ", "\t")):
            return line.strip().split(":")[0][:80]
    return "traceback"


def verify(panel: Panel, log_offset: int, expect_md5: dict[str, str | None] | None = None,
           expect_build: str | None = None, expect_code_sha: str | None = None) -> str | None:
    """None when the panel runs the expected version cleanly, else the first failed check."""
    verify_t, ready_t, log_t = panel.timeouts
    if expect_md5:
        now = panel.md5s(list(expect_md5))
        bad = [n for n in expect_md5 if now[n] != expect_md5[n]]
        if bad:
            return f"md5 on the panel differs from the expected version for {', '.join(bad)}"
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
    if expect_code_sha and body.get("code_sha256") and body["code_sha256"] != expect_code_sha:
        return "/health code_sha256 differs from the shipped daemon - the process did not load the new file"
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
    if panel.active() != "active":
        return f"unit {panel.unit} stopped during verification"
    return None


# ── check ───────────────────────────────────────────────────────────────────────────────────────────────

def cmd_check(a: argparse.Namespace) -> int:
    panel = Panel(a)
    data, head, dirty = local_source(a.repo)
    local = {n: md5(b) for n, b in data.items()}
    versions = known_versions(a.repo, SHIPPED_FILES)
    remote = panel.md5s(list(SHIPPED_FILES))
    build = panel.build()
    say(f"source: {head[:12]}{' (uncommitted changes in the shipped files)' if dirty else ''}")
    say(f"panel BUILD.json: {build.get('sha', 'none')} deployed {build.get('deployed_at', '?')}")
    drift = False
    for n in SHIPPED_FILES:
        state = describe(remote[n], local[n], versions[n])
        drift |= remote[n] != local[n]
        say(f"  {n:40s} {state}")
    if remote[REQUIREMENTS] != local[REQUIREMENTS]:
        say(f"  requirements differ: {REQUIREMENTS} changed - see 'deploy' for the by-hand install")
    state, body = panel.active(), panel.health()
    say(f"unit {panel.unit}: {state}")
    if body is None:
        say("/health: no answer")
    else:
        say(f"/health: status={body.get('status')} uptime_s={body.get('uptime_s')} build={body.get('build')} "
            f"code_sha256={str(body.get('code_sha256', ''))[:12]} speaker_model={body.get('speaker_model', 'default')}")
    healthy = state == "active" and bool(body) and body.get("status") == "ok"
    say("no drift, healthy" if not drift and healthy else
        f"{'DRIFT' if drift else 'no drift'}, {'healthy' if healthy else 'NOT healthy'}")
    return 0 if not drift and healthy else 1


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────────────

def _requirements_diff(old: str | None, new: str) -> list[str]:
    pins = lambda t: {ln.strip() for ln in (t or "").splitlines() if ln.strip() and not ln.lstrip().startswith("#")}  # noqa: E731
    o, n = pins(old), pins(new)
    return [f"- {x}" for x in sorted(o - n)] + [f"+ {x}" for x in sorted(n - o)]


def _lock(panel: Panel) -> None:
    r = panel.run(f"mkdir {q(panel.p(LOCK))}")
    if r.returncode != 0:
        raise Fail(3, f"{panel.p(LOCK)} exists on the panel: another panel_care run is in progress, or one crashed. "
                      "Check, then remove it by hand (rmdir).")


def _unlock(panel: Panel) -> None:
    try:
        panel.run(f"rmdir {q(panel.p(LOCK))}")
    except Fail:
        say(f"WARNING: could not remove {panel.p(LOCK)} on the panel - remove it by hand")


def _parse_check(panel: Panel, name: str) -> str | None:
    staged = panel.p(name + ".new")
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


def prune_backups(panel: Panel, keep: int, names=SHIPPED_FILES + (BUILD_FILE,)) -> list[str]:
    listing = panel.out(f"ls -1A {q(panel.dir)}").splitlines()
    stamps = sorted({m["ts"] for f in listing if (m := BAK_RE.match(f)) and m["name"] in names}, reverse=True)
    old = set(stamps[keep:])
    doomed = [f for f in listing if (m := BAK_RE.match(f)) and m["name"] in names and m["ts"] in old]
    if doomed:
        panel.run("rm -f -- " + " ".join(q(panel.p(f)) for f in doomed))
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
    code_sha = hashlib.sha256(data[DAEMON]).hexdigest()
    versions = known_versions(a.repo, SHIPPED_FILES)

    remote = panel.md5s(list(SHIPPED_FILES))
    old_build = panel.build()
    say(f"==> panel {a.host}: BUILD.json {old_build.get('sha', 'none')}, unit {panel.active()}")
    for n in SHIPPED_FILES:
        say(f"    {n:40s} {describe(remote[n], local[n], versions[n])}")
    unknown = [n for n in SHIPPED_FILES if remote[n] and remote[n] != local[n] and remote[n] not in versions[n]]
    if unknown and not a.force_drift:
        raise Fail(3, f"REFUSED: the panel's {', '.join(unknown)} match no commit in this repo - deploying would "
                      "overwrite a local edit. Inspect it on the panel, then re-run with --force-drift.")
    changed = [n for n in SHIPPED_FILES if remote[n] != local[n]]
    if not changed:
        say(f"==> nothing to do: the panel already runs these exact files (BUILD.json {old_build.get('sha', 'none')})")
        return 0
    if REQUIREMENTS in changed and not a.requirements_installed:
        diff = _requirements_diff(panel.read_text(panel.p(REQUIREMENTS)), data[REQUIREMENTS].decode())
        say(f"==> {REQUIREMENTS} changed:")
        for line in diff or ["  (comments or order only)"]:
            say(f"    {line}")
        raise Fail(6, "STOPPED before touching anything: a pip install is not revertible by this tool. Follow "
                      "'Requirements changed' in docs/knowledge/panel-care.md (back up the venv, install by hand), "
                      "then re-run with --requirements-installed.")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    say(f"==> plan: stage {len(changed)} file(s) as .new, parse-check with {panel.python}, back up as .bak-{ts}, "
        f"swap, write {BUILD_FILE} ({build_sha[:19]}), restart {panel.unit} (user), verify; revert on any failure")
    say(f"    files: {' '.join(changed)}")
    if a.dry_run:
        say("==> dry run: nothing was changed")
        return 0

    _lock(panel)
    try:
        return _deploy_locked(panel, a, data, local, remote, old_build, changed, build_sha, code_sha, ts)
    finally:
        _unlock(panel)


def _deploy_locked(panel, a, data, local, remote, old_build, changed, build_sha, code_sha, ts) -> int:
    staged = [n + ".new" for n in changed]

    def unstage():
        panel.run("rm -f -- " + " ".join(q(panel.p(s)) for s in staged))

    for n in changed:                                                  # 1. stage
        if panel.run(f"cat > {q(panel.p(n + '.new'))}", stdin=data[n]).returncode != 0:
            unstage()
            raise Fail(4, f"could not stage {n} on the panel; nothing was swapped")
    got = panel.md5s(staged)
    bad = [n for n in changed if got[n + ".new"] != local[n]]
    if bad:
        unstage()
        raise Fail(4, f"md5 mismatch after copy for {', '.join(bad)}; nothing was swapped")
    for n in changed:                                                  # 2. parse-check, panel's interpreter
        err = _parse_check(panel, n)
        if err:
            unstage()
            raise Fail(4, f"{err}; nothing was swapped")
    say("==> staged and parse-checked")
    had_build = panel.run(f"[ -f {q(panel.p(BUILD_FILE))} ]").returncode == 0
    backed = [n for n in changed if remote[n]] + ([BUILD_FILE] if had_build else [])
    cmds = [f"cp -p {q(panel.p(n))} {q(panel.p(f'{n}.bak-{ts}'))}" for n in backed]   # 3. backup
    if cmds and panel.run(" && ".join(cmds)).returncode != 0:
        unstage()
        raise Fail(4, "could not write the backups; nothing was swapped")
    log_offset = panel.log_size()
    build_json = json.dumps({"sha": build_sha, "deployed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "by": "panel_care"}) + "\n"
    swap = [f"mv -f {q(panel.p(n + '.new'))} {q(panel.p(n))}" for n in changed]        # 4. swap
    swap.append(f"cat > {q(panel.p(BUILD_FILE + '.new'))} && mv -f {q(panel.p(BUILD_FILE + '.new'))} {q(panel.p(BUILD_FILE))}")
    swapped = panel.run(" && ".join(swap), stdin=build_json.encode()).returncode == 0
    reason = None if swapped else "the swap did not complete"
    if swapped:
        say(f"==> swapped; restarting {panel.unit}")
        if not panel.restart():                                       # 5. restart
            say("    restart command failed; verifying anyway")
        try:
            reason = verify(panel, log_offset, expect_md5={n: local[n] for n in SHIPPED_FILES},
                            expect_build=build_sha, expect_code_sha=code_sha)      # 6. verify
        except Fail as exc:                                           # e.g. ssh dropped mid-check: still revert
            reason = f"verification could not complete ({exc})"
    if reason is None:
        pruned = prune_backups(panel, a.keep)
        say(f"==> deployed and verified: {build_sha[:19]} is running, healthy, listening")
        say(f"    backups: {panel.dir}/*.bak-{ts} (kept the last {a.keep} sets; pruned {len(pruned)} file(s))")
        return 0

    say(f"==> VERIFICATION FAILED: {reason}")                           # 7. revert
    say(f"==> reverting to the previous version (.bak-{ts})")
    restore = [f"cp -p {q(panel.p(f'{n}.bak-{ts}'))} {q(panel.p(n))}" for n in backed]
    gone = [n for n in changed if not remote[n]] + ([] if had_build else [BUILD_FILE])
    restore += [f"rm -f {q(panel.p(n))}" for n in gone]
    restore.append("rm -f -- " + " ".join(q(panel.p(s)) for s in staged + [BUILD_FILE + ".new"]))
    try:
        log2 = panel.log_size()
        reverted = panel.run(" && ".join(restore)).returncode == 0
        if reverted:
            panel.restart()
            again = verify(panel, log2, expect_md5={n: remote[n] for n in SHIPPED_FILES},
                           expect_build=old_build.get("sha", "unknown"))
        else:
            again = "copying the backups back failed"
    except Fail as exc:
        again = f"the panel could not be reached during the revert ({exc})"
    if again is None:
        raise Fail(4, f"deploy FAILED ({reason}); the panel is back on the previous version "
                      f"(BUILD.json {old_build.get('sha', 'none')}) and verified healthy")
    _report_stuck(panel, local, remote, ts, backed, gone)
    raise Fail(5, f"deploy FAILED ({reason}) AND the revert failed ({again}). The panel needs a human now - "
                  "see the state above and 'Roll back by hand' in docs/knowledge/panel-care.md")


def _report_stuck(panel: Panel, new: dict, old: dict, ts: str, backed: list, gone: list) -> None:
    say("==> PANEL STATE AFTER THE FAILED REVERT")
    try:
        now = panel.md5s(list(SHIPPED_FILES))
        for n in SHIPPED_FILES:
            label = ("the NEW version" if now[n] == new[n] and new[n] != old[n] else
                     "the OLD version" if now[n] == old[n] else "missing" if now[n] is None else "UNKNOWN content")
            say(f"    {n:40s} {label}")
        body = panel.health()
        say(f"    unit {panel.unit}: {panel.active()}; /health: "
            f"{'no answer' if body is None else body.get('status')}")
    except Fail as exc:
        say(f"    could not read the panel: {exc}")
    say("    by hand, on the panel:")
    for n in backed:
        say(f"      cp -p {panel.p(f'{n}.bak-{ts}')} {panel.p(n)}")
    for n in gone:
        say(f"      rm -f {panel.p(n)}")
    say(f"      systemctl --user restart {panel.unit}; tail -n 40 {panel.log}")


# ── settings: backup, env-diff, restore ─────────────────────────────────────────────────────────────────

def _local_rel(remote_path: str) -> str:
    return "root" + remote_path if remote_path.startswith("/") else "home/" + remote_path


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO.resolve())
        return True
    except ValueError:
        return False


def _list_settings(panel: Panel, use_sudo: bool) -> list[tuple[str, str, str]]:
    """(state, path, mode) for every settings file present: state OK (readable), SUDO, NOREAD."""
    lines = []
    for pattern in SETTINGS:
        # SETTINGS are constants (no user input), left unquoted so their globs expand on the panel
        lines.append(f"for p in {pattern}; do [ -f \"$p\" ] || continue; m=$(stat -c %a \"$p\"); "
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
        raise Fail(2, f"refusing to write panel settings inside the repository ({root}); use a private directory")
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


def cmd_restore(a: argparse.Namespace) -> int:
    panel = Panel(a)
    src = a.backup_dir
    manifest = json.loads((src / "manifest.json").read_text())
    items = [f for f in manifest["files"] if not a.only or f["path"] in a.only]
    if a.only and len(items) != len(a.only):
        raise Fail(2, f"--only names a path that is not in this backup: {sorted(set(a.only) - {f['path'] for f in items})}")
    todo, manual = [], []
    for f in items:
        data = (src / _local_rel(f["path"])).read_bytes()
        if md5(data) != f["md5"]:
            raise Fail(2, f"the backup copy of {f['path']} does not match its manifest md5; refusing")
        live = panel.run(f"md5sum < {q(f['path'])} 2>/dev/null | cut -c1-32").stdout.decode().strip()
        if live == f["md5"]:
            continue
        w = panel.run(f"p={q(f['path'])}; if [ -e \"$p\" ]; then [ -w \"$p\" ]; else [ -w \"$(dirname \"$p\")\" ]; fi")
        (todo if w.returncode == 0 else manual).append((f, data))
    for f, _ in manual:
        say(f"    NOT writable as the panel user, restore by hand with sudo: {f['path']} "
            f"(copy {src / _local_rel(f['path'])} over, mode {f['mode']})")
    if not todo:
        say("==> nothing to restore: every writable file already matches the backup")
        return 0
    voice = any(f["path"].startswith(VOICE_SETTINGS) for f, _ in todo)
    say(f"==> restore {len(todo)} file(s) from {src}: {' '.join(f['path'] for f, _ in todo)}")
    say(f"    then {'restart ' + panel.unit + ' and verify; revert on failure' if voice else 'no restart (kiosk files apply at the next kiosk start)'}")
    if a.dry_run:
        say("==> dry run: nothing was changed")
        return 0
    before = take_backup(panel, a.backup_root, False, label="pre-restore")
    say(f"    the current settings were saved first: {before}")
    _lock(panel)
    try:
        offset = panel.log_size()
        _push(panel, todo)
        if not voice:
            say("==> restored")
            return 0
        panel.run("systemctl --user daemon-reload")
        panel.restart()
        try:
            reason = verify(panel, offset)
        except Fail as exc:
            reason = f"verification could not complete ({exc})"
        if reason is None:
            say("==> restored and verified: daemon active, healthy, listening")
            return 0
        say(f"==> VERIFICATION FAILED: {reason}; putting the previous settings back")
        old = json.loads((before / "manifest.json").read_text())
        back = [(f, (before / _local_rel(f["path"])).read_bytes()) for f in old["files"]
                if f["path"] in {t["path"] for t, _ in todo}]
        added = [t["path"] for t, _ in todo if t["path"] not in {f["path"] for f in old["files"]}]
        try:
            offset = panel.log_size()
            _push(panel, back)
            if added:                                                 # a file the restore created goes again
                panel.run("rm -f -- " + " ".join(q(x) for x in added))
            panel.run("systemctl --user daemon-reload")
            panel.restart()
            again = verify(panel, offset)
        except Fail as exc:
            again = str(exc)
        if again is None:
            raise Fail(4, f"restore FAILED ({reason}); the previous settings are back and verified healthy")
        raise Fail(5, f"restore FAILED ({reason}) AND putting the previous settings back failed ({again}); "
                      f"the pre-restore copy is {before}")
    finally:
        _unlock(panel)


def _push(panel: Panel, files) -> None:
    for f, data in files:
        path, tmp = f["path"], f["path"] + ".panel-care.new"
        r = panel.run(f"cat > {q(tmp)} && [ \"$(md5sum < {q(tmp)} | cut -c1-32)\" = {q(f['md5'])} ] "
                      f"&& chmod {q(f['mode'])} {q(tmp)} && mv -f {q(tmp)} {q(path)}", stdin=data)
        if r.returncode != 0:
            panel.run(f"rm -f {q(tmp)}")
            raise Fail(4, f"could not write {path} on the panel (copy or md5 check failed)")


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
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    if a.cmd != "env-diff" and not a.host:
        say("set PANEL_SSH_HOST (an ssh config alias for the panel) or pass --host")
        return 2
    handlers = {"check": cmd_check, "deploy": cmd_deploy, "backup": cmd_backup,
                "env-diff": cmd_env_diff, "restore": cmd_restore}
    try:
        return handlers[a.cmd](a)
    except Fail as exc:
        say(f"ERROR: {exc}" if exc.code not in (4, 5) else str(exc))
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
