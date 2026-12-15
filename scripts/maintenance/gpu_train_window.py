#!/usr/bin/env python3
"""The GPU training window: guards, then stop -> compact -> (train) -> restore, the restore ALWAYS.

One place for the sequence the router self-training loop needs to train on the Jetson's graphics processor.
Stdlib only, every external action injectable, so the tests drive it with fakes and nothing here touches a
service unless a caller builds a ``GpuWindow`` with the real seams and enters it.

WHY THE ORDER IS WHAT IT IS (measured 2026-12-01 on this box):
  * Training on the GPU works (~2.7 s per optimizer step against ~53 s on the CPU, batch 8, accumulate 2)
    only when the brain (llama-server) AND the speech service (kokoro-tts) are stopped and physical memory is
    compacted first. The old "GPU impossible (NvMap ENOMEM)" note was memory fragmentation, not the GPU.
  * Restoring needs: stop kokoro-tts, compact, start the brain and wait for its /health, THEN start
    kokoro-tts, then any timers that were held. Compaction alone with Kokoro still up failed three brain
    starts in a row; stopping Kokoro frees ~4 GB. A failed brain start gets up to 4 tries, re-compacting
    between them.
  * The compaction command is the bake-off's (``zmb.bakeoff.COMPACT_DROP``) - imported, not copied. The brain
    unit's own ExecStartPre (``brain_cold_start.sh``, via the llama-server drop-in) keeps dropping the page
    cache while the model loads; this module does not repeat that loop.

RESTORE IS A GUARANTEE, NOT A HOPE. ``GpuWindow.__exit__`` runs ``restore()`` on every exit path (success,
exception, SystemExit from the SIGTERM handler). A marker file records what was stopped so a SIGKILLed run is
healed by ``router_selftrain.py --recover`` (the service runs it as ExecStopPost). A restore that does not end
with a healthy brain raises ``RestoreFailed`` (a SystemExit: non-zero exit, ALARM line in the log).

GUARDS RUN BEFORE ANYTHING IS STOPPED and refuse with ``GuardRefusal`` (nothing touched): the night window
active or due, a landing / voice harness running, the brain not healthy to begin with, a household voice turn
in the last 10 minutes, a forbidden clock band, the lock files held. Policy source of truth for "may voice
work run now" is ``scripts/landing/night_busy.sh voice`` (reused, not re-derived).
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

REPO = Path(__file__).resolve().parents[2]

BRAIN_UNIT = "llama-server.service"      # no env override on purpose: a new ZOE_* read would break the flag ratchet, and the unit name is fixed on this box
KOKORO_UNIT = "kokoro-tts.service"
NIGHT_UNIT = "zoe-night-window.service"
#: other jobs that stop the brain; never run beside them
RIVAL_UNITS = ("zoe-router-retrain.service", "zoe-voice-regression.service", "zoe-backup.service")
BRAIN_HEALTH = "http://127.0.0.1:11434/health"
KOKORO_HEALTH = "http://127.0.0.1:10201/health"
ZOE_DATA_HEALTH = "http://127.0.0.1:8000/health"

BRAIN_WINDOW_LOCK = "/tmp/zoe-brain-window.lock"  # the model-loading coordination lock (scripts/AGENTS.md: benchmarks, harness_quiet.py labs, the night window)
HARNESS_LOCK = "/tmp/zoe-voice-harness.lock"      # the repo-wide convention (AGENTS.md); the replay gate's `flock` uses the same path
TEST_LANE_LOCK = os.environ.get("NIGHT_TEST_LANE_LOCK", "/tmp/zoe-test-lane.lock")     # the night window's own name for it
NIGHT_BUSY = REPO / "scripts" / "landing" / "night_busy.sh"
NIGHT_MARKER = Path(os.environ.get("NIGHT_DIR", str(Path.home() / ".zoe" / "night-window"))) / "WINDOW_OPEN"

QUIET_MINUTES = 10          # no household voice turn this recently (the night window's own bar)
BRAIN_TRIES = 4             # brain start attempts on restore, re-compacting between them
BRAIN_HEALTH_TIMEOUT_S = 180
KOKORO_HEALTH_TIMEOUT_S = 150
COMPACT_ALLOW_S = 60        # one compaction pass before a brain start
SERVICE_SLACK_S = 120       # systemctl calls, the held timers' starts, clock jitter
#: worst case of a restore, derived from the waits it is made of (every brain try times out but the last, then speech); the trainer
#: is stopped this long before the deadline. Was a flat 12 min, shorter than four 180 s brain waits plus speech (Codex, #2778).
RESTORE_BUDGET_S = BRAIN_TRIES * (COMPACT_ALLOW_S + BRAIN_HEALTH_TIMEOUT_S + 2 + 3) + KOKORO_HEALTH_TIMEOUT_S + 2 + SERVICE_SLACK_S
#: local clock bands no run may overlap: 01:50-05:00 holds the 01:55 landing pause, 02:00 training, the 02:30 night
#: window (retries to 03:15, over by 03:55), 04:00 self-improver, 04:30 voice regression, 04:50 Serena restart.
FORBIDDEN_BANDS = ((1, 50, 5, 0),)


class GuardRefusal(SystemExit):
    """A guard said no BEFORE anything was stopped. Message is the reason; exit code is non-zero."""


class WindowUnavailable(Exception):
    """The window could not be opened (no sudo, compaction failed). Everything stopped has been restored."""


class RestoreFailed(SystemExit):
    """The brain (or speech) did not come back. Loud on purpose: ALARM text, non-zero exit."""


# ---------------------------------------------------------------------------------------------------------
# pure clock logic
# ---------------------------------------------------------------------------------------------------------
def band_conflict(start: datetime, end: datetime, bands=FORBIDDEN_BANDS) -> Optional[str]:
    """None when [start, end] overlaps none of the local clock bands (checked over every day touched)."""
    day = datetime(start.year, start.month, start.day) - timedelta(days=1)
    last = datetime(end.year, end.month, end.day)
    while day <= last:
        for h1, m1, h2, m2 in bands:
            a = day + timedelta(hours=h1, minutes=m1)
            b = day + timedelta(hours=h2, minutes=m2)
            if start < b and end > a:
                return (f"the run ({start:%H:%M} to {end:%H:%M}) would overlap the {h1:02d}:{m1:02d}-{h2:02d}:{m2:02d} "
                        "night band (landing pause, night window, voice regression)")
        day += timedelta(days=1)
    return None


def next_occurrence(now: datetime, hhmm: str) -> datetime:
    """The next local HH:MM strictly after `now`."""
    h, m = (int(x) for x in hhmm.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


@dataclass(frozen=True)
class RunClock:
    """The run's wall-clock budget. `end_by`: nothing may still be running. `voice_back_by`: the brain and speech are back."""
    start: datetime
    end_by: datetime
    voice_back_by: datetime

    def train_budget_s(self, now: datetime) -> float:
        """Seconds the trainer may run: it must be stopped RESTORE_BUDGET_S before voice has to be back."""
        return (self.voice_back_by - now).total_seconds() - RESTORE_BUDGET_S

    def expired(self, now: datetime) -> bool:
        return now >= self.end_by


def plan_clock(now: datetime, *, end_by: Optional[str], planned_min: float, voice_margin_min: float = 20.0) -> RunClock:
    """`end_by` HH:MM (next occurrence) or, when None, now + planned_min. Voice must be back `voice_margin_min` before end_by."""
    end = next_occurrence(now, end_by) if end_by else now + timedelta(minutes=planned_min)
    if end - now > timedelta(hours=6):
        raise GuardRefusal(f"ABORT: end-by {end:%H:%M} is more than 6 h away - the clock/slot is wrong for a night run")
    return RunClock(start=now, end_by=end, voice_back_by=end - timedelta(minutes=voice_margin_min))


# ---------------------------------------------------------------------------------------------------------
# real seams (the tests replace every one of these)
# ---------------------------------------------------------------------------------------------------------
def _run(cmd: list, timeout: float = 120) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def _systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")   # timers have no login session (scripts/AGENTS.md)
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=check, env=env)


def _http_ok(url: str, timeout: int = 5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError):
        return False


def _http_json(url: str, timeout: int = 5) -> Optional[dict]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def _health_ok(url: str) -> bool:
    """The window's health check. Speech counts as back only on the GPU (``pipeline_loaded`` and ``device == "cuda"``, the night window's own
    ``_kokoro_ok``): a Kokoro that fell back to CPU still answers 200 but synthesises slower than real time and chops every reply."""
    if url == KOKORO_HEALTH:
        d = _http_json(url)
        return isinstance(d, dict) and d.get("pipeline_loaded") is True and d.get("device") == "cuda"
    return _http_ok(url)


def compact_script() -> str:
    """The bake-off's compaction command, imported so there is exactly one copy in the repo."""
    perf = str(REPO / "scripts" / "perf")
    if perf not in sys.path:
        sys.path.insert(0, perf)
    from zmb.bakeoff import COMPACT_DROP  # noqa: PLC0415 - stdlib-only module, imported lazily on purpose
    return COMPACT_DROP


def _priv():
    """scripts/lib/zoe_priv.py through the sibling-import convention (scripts/AGENTS.md ``lib/``): the ONE routing of privileged calls (P0-1)."""
    lib = str(REPO / "scripts" / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import zoe_priv  # noqa: PLC0415 - stdlib-only, imported lazily like compact_script's helper
    return zoe_priv


def can_compact(run: Callable = _run) -> bool:
    """May this user run the compaction? Asks sudo's policy about the FIXED helper ``zoe-mem-compact 3`` when the owner has installed it (so it stays true after the broad grant is
    removed), else the legacy ``sudo -n true``. Read-only: runs nothing."""
    return _priv().can_run(lambda argv: run(argv, 10)[0], "zoe-mem-compact", ("3",))


def compact_argv(override: Optional[str] = None) -> list:
    """The compaction command: ``sudo -n <zoe-mem-compact> 3`` (drop caches + compact) when the helper is installed, else the legacy shell line. ``override`` is a test stand-in."""
    if override:
        return ["sudo", "-n", "sh", "-c", override]
    return _priv().route("zoe-mem-compact", ("3",), ["sudo", "-n", "sh", "-c", compact_script()])[1]


@dataclass
class Probes:
    """Everything the guards read. Defaults are the real thing."""
    unit_active: Callable[[str], bool] = lambda u: _systemctl("is-active", "--quiet", u).returncode == 0
    voice_busy: Callable[[], Optional[bool]] = None  # type: ignore[assignment]   # night_busy.sh voice: True = must pause
    deploy_busy: Callable[[], Optional[bool]] = None  # type: ignore[assignment]  # night_busy.sh deploy
    pgrep: Callable[[str], bool] = lambda pat: _run(["pgrep", "-f", pat], 10)[0] == 0
    brain_healthy: Callable[[], bool] = lambda: _http_ok(BRAIN_HEALTH)
    zoe_data: Callable[[], Optional[dict]] = lambda: _http_json(ZOE_DATA_HEALTH)
    marker_exists: Callable[[], bool] = lambda: NIGHT_MARKER.exists()

    def __post_init__(self):
        def busy(kind: str) -> Callable[[], Optional[bool]]:
            def f() -> Optional[bool]:
                rc, _ = _run(["bash", str(NIGHT_BUSY), kind], 20)
                return {0: True, 1: False}.get(rc)          # anything else = the script itself failed = unknown
            return f
        if self.voice_busy is None:
            self.voice_busy = busy("voice")
        if self.deploy_busy is None:
            self.deploy_busy = busy("deploy")


def check_guards(clock: RunClock, probes: Optional[Probes] = None, *, now: Optional[datetime] = None, log: Callable = print) -> None:
    """Raise GuardRefusal (nothing has been stopped) unless it is safe to take the voice stack down. Unknown = refuse."""
    p = probes or Probes()
    now = now or datetime.now()
    reasons: list = []
    if p.unit_active(NIGHT_UNIT) or p.marker_exists():
        reasons.append("the night window is active or its WINDOW_OPEN marker is present")
    for u in RIVAL_UNITS:
        if p.unit_active(u):
            reasons.append(f"{u} is running (it also stops the brain / owns the voice harness)")
    v = p.voice_busy()
    if v is None:
        reasons.append("night_busy.sh voice gave no answer (unknown is not safe)")
    elif v:
        reasons.append("night_busy.sh voice says voice work must pause now (night window due/active, replay slot, or household-awake hours without voice-day-ok)")
    d = p.deploy_busy()
    if d is None:
        reasons.append("night_busy.sh deploy gave no answer (unknown is not safe)")
    elif d:
        reasons.append("night_busy.sh deploy says a deploy must pause now (night window due/active)")
    for pat in (r"land_voice_pr\.sh", r"voice_regression_probe\.py", r"measure_voice\.py", r"measure_tts\.py"):
        if p.pgrep(pat):
            reasons.append(f"a voice landing / harness process is running ({pat})")
    clash = band_conflict(now, clock.end_by)
    if clash:
        reasons.append(clash)
    if clock.train_budget_s(now) < 20 * 60:
        reasons.append(f"only {max(0, clock.train_budget_s(now)) / 60:.0f} min of training budget before voice must be back ({clock.voice_back_by:%H:%M})")
    if not p.brain_healthy():
        reasons.append("the brain is not healthy to begin with (this run never starts a brain it did not stop)")
    zd = p.zoe_data()
    if zd is None:
        reasons.append("zoe-data /health did not answer (cannot tell whether the household is talking)")
    else:
        age = zd.get("last_voice_turn_age_s")
        if age is not None and float(age) < QUIET_MINUTES * 60:
            reasons.append(f"a household voice turn {float(age) / 60:.1f} min ago (< {QUIET_MINUTES} min)")
    if reasons:
        log("GUARD REFUSED - nothing was stopped:\n  - " + "\n  - ".join(reasons))
        raise GuardRefusal("ABORT (guard): " + "; ".join(reasons))


@dataclass
class HeldLocks:
    """Non-blocking exclusive flocks for the length of the window (released on exit). A held lock = refuse, nothing stopped.

    The voice-replay gate runs `flock /tmp/zoe-voice-harness.lock probe` as a SUBPROCESS, so these are held ONLY around the
    GPU window and released before the replay - holding the harness lock across it would deadlock the replay on itself."""
    paths: tuple = field(default_factory=lambda: (BRAIN_WINDOW_LOCK, HARNESS_LOCK, TEST_LANE_LOCK))    # the brain-window lock FIRST, exclusive: a benchmark or lab holding it (even shared) refuses the run
    _fds: list = field(default_factory=list)

    def __enter__(self):
        for path in self.paths:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                self.__exit__(None, None, None)
                raise GuardRefusal(f"ABORT (guard): {path} is held (a brain benchmark / model-loading lab / voice harness / test run is in progress) - nothing was stopped")
            self._fds.append(fd)
        return self

    def __exit__(self, *exc):
        while self._fds:
            fd = self._fds.pop()
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        return False


# ---------------------------------------------------------------------------------------------------------
# the window
# ---------------------------------------------------------------------------------------------------------
class GpuWindow:
    """with GpuWindow(marker=...) as w: <train>   -> brain and speech are stopped and memory compacted inside; restored always."""

    def __init__(self, *, marker: Path, systemctl: Callable = _systemctl, run: Callable = _run,
                 healthy: Callable[[str], bool] = _health_ok, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, log: Callable = print,
                 hold_timers: tuple = (), compact_cmd: Optional[str] = None):
        self.marker = Path(marker)
        self.systemctl, self.run, self.healthy, self.sleep, self.clock, self.log = systemctl, run, healthy, sleep, clock, log
        self.hold_timers = tuple(hold_timers)
        self._compact_cmd = compact_cmd
        self.opened = False
        self.restored: Optional[bool] = None
        self.kokoro_was_active = False
        self.held: list = []

    # -- small steps -------------------------------------------------------------------------------------
    def _active(self, unit: str) -> bool:
        return self.systemctl("is-active", "--quiet", unit).returncode == 0

    def _wait(self, fn: Callable[[], bool], timeout: float, interval: float = 2.0) -> bool:
        end = self.clock() + timeout
        while True:
            if fn():
                return True
            if self.clock() >= end:
                return False
            self.sleep(interval)

    def compact(self, where: str) -> bool:
        rc, out = self.run(compact_argv(self._compact_cmd), 120)
        self.log(f"compact ({where}): {'ok' if rc == 0 else f'FAILED rc={rc}: ' + out.strip()[:200]}")
        return rc == 0

    # -- open ----------------------------------------------------------------------------------------------
    def __enter__(self) -> "GpuWindow":
        if not can_compact(self.run):
            raise WindowUnavailable("the memory-compaction privilege (zoe-mem-compact, or passwordless sudo before the helper is installed) is not available, so memory cannot be compacted")
        self.kokoro_was_active = self._active(KOKORO_UNIT)
        self.held = [t for t in self.hold_timers if self._active(t)]
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps({"at": time.time(), "brain": BRAIN_UNIT, "kokoro": KOKORO_UNIT,
                                           "kokoro_was_active": self.kokoro_was_active, "held_timers": self.held}))
        self.opened = True      # from here a restore is owed, whatever happens next
        try:
            for t in self.held:
                self.systemctl("stop", t)
            for unit in ((KOKORO_UNIT,) if self.kokoro_was_active else ()) + (BRAIN_UNIT,):
                self.log(f"stopping {unit}")
                rc = getattr(self.systemctl("stop", unit), "returncode", 1)
                if rc != 0 or self._active(unit):        # a refused stop must not train beside the live voice stack: restore what was stopped and refuse
                    raise WindowUnavailable(f"could not stop {unit} (stop rc {rc}, {'still active' if self._active(unit) else 'inactive'})")
            self.sleep(3)
            if not self.compact("before training"):
                raise WindowUnavailable("compaction failed")
        except BaseException:
            self._finish()          # the stop/compact step failed: put everything back before the exception goes on
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._finish()
        return False

    def _finish(self) -> None:
        if not self.opened:
            return
        ok = self.restore()
        self.opened = False
        if not ok:
            msg = (f"ALARM: {BRAIN_UNIT} did not come back healthy after {BRAIN_TRIES} tries (or speech did not). "
                   "OPERATOR ACTION REQUIRED: sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'; "
                   f"then systemctl --user start {BRAIN_UNIT} {KOKORO_UNIT}")
            self.log(msg)
            raise RestoreFailed(msg)

    # -- restore (idempotent, safe to run twice) ---------------------------------------------------------------
    def restore(self, *, kokoro_was_active: Optional[bool] = None, held: Optional[list] = None) -> bool:
        """stop kokoro -> compact -> start the brain (<=4 tries, re-compact between) -> start kokoro -> held timers. True = brain AND speech healthy."""
        kokoro = self.kokoro_was_active if kokoro_was_active is None else kokoro_was_active
        held = self.held if held is None else held
        self.log("=== RESTORE: brain first, then speech ===")
        brain_ok = self.healthy(BRAIN_HEALTH)
        if brain_ok:
            self.log("brain already healthy - nothing to start")
        else:
            self.systemctl("stop", KOKORO_UNIT)             # frees ~4 GB; compaction alone with Kokoro up failed 3 starts in a row
            for attempt in range(1, BRAIN_TRIES + 1):
                self.compact(f"before brain start {attempt}/{BRAIN_TRIES}")
                self.systemctl("start", BRAIN_UNIT)
                if self._wait(lambda: self.healthy(BRAIN_HEALTH), BRAIN_HEALTH_TIMEOUT_S):
                    brain_ok = True
                    self.log(f"brain healthy (try {attempt})")
                    break
                self.log(f"brain not healthy after try {attempt}: stopping it for a clean retry")
                self.systemctl("stop", BRAIN_UNIT)
                self.sleep(3)
        kokoro_ok = True
        if brain_ok and kokoro:
            self.systemctl("start", KOKORO_UNIT)
            kokoro_ok = self._wait(lambda: self.healthy(KOKORO_HEALTH), KOKORO_HEALTH_TIMEOUT_S)
            self.log("speech healthy" if kokoro_ok else f"WARNING: {KOKORO_UNIT} did not report healthy")
        for t in held:
            self.systemctl("start", t)
        ok = brain_ok and kokoro_ok
        if ok:
            self.marker.unlink(missing_ok=True)
        self.restored = ok
        return ok


def recover_from_marker(marker: Path, **kw) -> Optional[bool]:
    """After a kill: if a window was left open, run its restore from what the marker recorded. None = no marker, nothing owed."""
    marker = Path(marker)
    if not marker.exists():
        return None
    try:
        rec = json.loads(marker.read_text())
    except (OSError, ValueError):
        rec = {}
    w = GpuWindow(marker=marker, **kw)
    return w.restore(kokoro_was_active=bool(rec.get("kokoro_was_active", True)), held=list(rec.get("held_timers") or []))
