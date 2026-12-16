#!/usr/bin/env python3
"""ONE health check on the canonical spine (architecture deep dive B9), run by zoe-health.timer every 5 minutes.

It replaces the two untracked watchdogs: ``~/bin/zoe-health-check.sh`` (zoe-health.service: still probed Hermes
``:8642``, never the live brain ``:3579`` or Kokoro ``:10201``, carried a literal database password, and its only
output was a log nobody read) and ``~/bin/zoe-watchdog.sh`` (a crontab line: zoe-data + llama only, pushed through
zoe-data's own API, so it could not report zoe-data being down).

Probes, all bounded (2 s HTTP, 5 s docker/systemctl):
  * the spine's real ``/health`` (never ``is-active``, which lies while a model loads): zoe-data :8000,
    the 4B llama-server :11434, the Flue 2.x brain :3579, Kokoro :10201, the FunctionGemma router :11436;
  * Postgres (``pg_isready`` in zoe-database), containers in ``(unhealthy)`` / ``Restarting``;
  * failed user units (a failed backup or verify job shows up here), disk on /, MemAvailable;
  * the restore drill has passed in the last 10 days (``zoe_restore_drill.py --check-stale``): a failed unit clears
    when the next run is merely refused or never fires, so staleness is its own check. ONE voice: while the drill is
    running it is the voice for its own bad spells (``--check-stale`` exit 6: stale, but it recorded a run in the last 2
    days), so this check stays ok (report-only); it alerts only when the drill has stopped running (a dead timer), exit 4.
  * the forget ledger: zoe-data's ``/health`` field ``forget_ledger`` (an enum; the secret itself is never read here).
    ``unconfigured`` is red (a forget is not permanent); unreadable is ``unknown``, never red on its own.
While the night window is open (``~/.zoe/night-window/WINDOW_OPEN``) the spine is stopped ON PURPOSE: its probes
are skipped, not failed. A valid PLANNED-window marker (``maintenance_window.sh``; ``read_planned_window``) skips the
probes in ``WINDOW_TAKES`` the same way. docs/knowledge/health-alerts.md has the marker and wording contracts.

Alerting is on TRANSITIONS only: two consecutive failures alert, one recovery message follows (only for something
alerted), a run's news goes out as ONE message or, when it would not fit the delivery limit, a few (at most 4; a message the outbox only queues holds the run until it lands). A check is marked told only once the text carrying it was delivered whole (``send_run``). Plain sentences (``CHECK_WORDS`` + ``zoe_crash_loop_watch.PLAIN_WORDS``); a check that
keeps dropping out is said once (``FLAP_*``). State: ``~/.local/state/zoe-health/state.json``. The alert goes over Telegram through the shared owner-alert helper
(``zoe_crash_loop_watch.deliver``: retries + a durable outbox) - a process separate from zoe-data, so it can report
zoe-data's death. The "owner alerts" check is red while that helper records alerting as broken (Telegram refused the
credential, or no recipient), so the health log says so even though its own Telegram line cannot get through.

    python3 scripts/maintenance/zoe_health.py            # one run (the unit)
    python3 scripts/maintenance/zoe_health.py --dry-run  # probe + print, no state, no alert

Exit 0 healthy, 1 a check is failing (whether or not it alerted this run).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

HOME = Path(os.environ.get("HOME", str(Path.home())))
REPO_ROOT = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("ZOE_HEALTH_STATE", str(HOME / ".local" / "state" / "zoe-health" / "state.json")))
NIGHT_MARKER = Path(os.environ.get("NIGHT_DIR", str(HOME / ".zoe" / "night-window"))) / "WINDOW_OPEN"
# The planned-window marker (scripts/AGENTS.md; written by maintenance_window.sh): JSON {"until": <epoch>, "kind": <kind>}
# and nothing else. Overridable for tests the same way NIGHT_DIR is.
MAINT_MARKER = Path(os.environ.get("MAINTENANCE_WINDOW_DIR", str(HOME / ".zoe" / "maintenance-window"))) / "OPEN"
WINDOW_KINDS = {"test": "test", "replay": "voice replay", "deploy": "update", "other": "maintenance"}
WINDOW_MAX_S = 2 * 3600       # a marker further ahead than this is ignored: a stale marker can never silence an outage
OVERRUN_RECALL_S = 2 * 3600   # an ended window still explains (in words) a service that stayed off, for this long
# The services a planned window stops ON PURPOSE. Today only the speech service: the landing probe window stops and
# restarts kokoro-tts and nothing else (scripts/landing/landing_lib.sh landing_probe_window). The brain, zoe-data, the
# database, disk and memory are NOT expected to drop and keep alerting through any window.
WINDOW_TAKES = ("kokoro-tts",)

# The canonical spine (docs/CANONICAL.md): name -> port. Retired lanes (Hermes :8642, OpenClaw :18789, Flue 1.x
# :3578) are deliberately absent; tests/unit/test_zoe_health.py fails if one comes back.
SPINE: dict[str, int] = {
    "zoe-data": 8000,
    "llama-server": 11434,
    "flue-zoe-brain-2x": 3579,
    "kokoro-tts": 10201,
    "functiongemma-router": 11436,
}
DISK_WARN_PCT = 90
MEM_WARN_MB = 700          # the remote voice-gate floor; below it the box is in trouble
FAILS_TO_ALERT = 2
FLAP_COUNT = 3                # the 3rd alerted drop of one check within FLAP_WINDOW_S is said once, as "keeps dropping out"
FLAP_WINDOW_S = 6 * 3600      # ...and the dropouts are over (one closing line) after this long with no new drop
FLAP_LONG_S = 3600            # while dropping out, a single drop longer than this is told like an ordinary outage


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    unknown: bool = False      # no verdict this run: printed, but neither alerts nor recovers (``transitions`` skips it)
    code: str = ""             # the short technical code that ends an owner message, e.g. "no-answer" (never a path)
    skipped: bool = False      # taken down ON PURPOSE by a planned window: no verdict, and a not-yet-alerted count restarts
    overrun: Optional[dict] = None   # {"kind", "until"} of a planned window that ended while this check is still failing


def _http_code(ok: bool, why: str) -> str:
    if ok:
        return "ok"
    if why.startswith("HTTP "):
        return "error-reply"
    return "timed-out" if "timeout" in why.lower() else "no-answer"


def read_planned_window(now: float, path: Optional[Path] = None) -> tuple[Optional[dict], Optional[dict], str]:
    """(open, overrun, note). ``open`` is {kind, until} of a VALID unexpired marker; ``overrun`` is a valid-shaped marker
    whose ``until`` passed less than OVERRUN_RECALL_S ago (the tooling never closed it, or the window ran long). A marker
    that is unreadable, has any key but ``until`` + ``kind``, an unknown kind, a non-number ``until`` or an ``until``
    more than WINDOW_MAX_S ahead is IGNORED (note says why, for the log): it silences nothing."""
    try:
        return _read_planned_window(now, path or MAINT_MARKER)
    except Exception:  # noqa: BLE001 - whatever the file holds, the health check must still run: a marker never crashes it
        return None, None, "planned-window marker ignored: malformed"


MARKER_MAX_BYTES = 4096   # the writer's marker is ~40 bytes; anything bigger is not ours and is not parsed


def _read_planned_window(now: float, p: Path) -> tuple[Optional[dict], Optional[dict], str]:
    try:
        with p.open("rb") as fh:
            data = fh.read(MARKER_MAX_BYTES + 1)
    except FileNotFoundError:
        return None, None, ""
    except OSError:               # a directory, no permission, ...
        return None, None, "planned-window marker ignored: unreadable"
    if len(data) > MARKER_MAX_BYTES:
        return None, None, "planned-window marker ignored: malformed"
    try:
        raw = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):   # not UTF-8, not JSON, or nested too deep
        return None, None, "planned-window marker ignored: unreadable"
    if not isinstance(raw, dict) or set(raw) != {"until", "kind"}:
        return None, None, "planned-window marker ignored: malformed"
    kind = raw["kind"]
    if not isinstance(kind, str) or kind not in WINDOW_KINDS:
        return None, None, "planned-window marker ignored: malformed"
    until = raw["until"]
    if isinstance(until, bool) or not isinstance(until, (int, float)) or until != until:
        return None, None, "planned-window marker ignored: malformed"
    if until > now + WINDOW_MAX_S:
        return None, None, "planned-window marker ignored: too far ahead"
    w = {"kind": kind, "until": float(until)}
    if until > now:
        return w, None, f"planned {kind} window open: {', '.join(WINDOW_TAKES)} probe skipped"
    if now - until <= OVERRUN_RECALL_S:
        return None, w, f"planned {kind} window ended {int(now - until)} s ago (marker not closed)"
    return None, None, "planned-window marker ignored: expired"


def http_ok(port: int, path: str = "/health", timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
            return r.status == 200, f"HTTP {r.status}"
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def _run(argv: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, type(exc).__name__


NIGHT_TIMER = "zoe-night-window.timer"
DRILL = REPO_ROOT / "scripts" / "maintenance" / "zoe_restore_drill.py"


def restore_drill_check(run: Callable = _run) -> Check:
    """A drill refused week after week, or a verify timer that stopped firing, never shows as a failed unit."""
    rc, txt = run([sys.executable, str(DRILL), "--check-stale"], timeout=20.0)
    line = (txt or "").strip().splitlines()[-1:] or [f"rc={rc}"]
    # rc 6 = stale, but the drill is still running (a run recorded in the last 2 days): its own owner_alert cadence
    # (transition, weekly reminder, "passed again") is the ONE voice, so this check stays ok (report-only; the line still
    # says STALE in health.log). When the drill stops running (dead timer), rc becomes 4 and this check alerts instead.
    return Check("restore drill", rc in (0, 6), line[0], code="stale" if rc not in (0, 6) else "ok")


def night_timer_check(run: Callable = _run) -> Check:
    """The night window only happens if its timer is armed. A stopped/disabled timer used to be silent (one night the 12B simply
    never ran and nothing said so); ``failed units`` cannot see it because an inactive timer is not failed. Not skipped while the
    window is open: the timer stays active while its service runs."""
    _, active = run(["systemctl", "--user", "is-active", NIGHT_TIMER])
    _, enabled = run(["systemctl", "--user", "is-enabled", NIGHT_TIMER])
    active, enabled = (active or "").strip(), (enabled or "").strip()
    ok = active == "active" and enabled in ("enabled", "enabled-runtime")
    return Check("night-window timer", ok, f"{NIGHT_TIMER} is {active or '?'} / {enabled or '?'}" if not ok else "armed",
                 code=f"{active or '?'}/{enabled or '?'}")


# Desktop-session units (xdg portals, pipewire, gnome-*) fail on a headless login and are not Zoe's: alerting on them
# would page the owner every boot for nothing. Everything else stays watched, including units this list does not know.
FOREIGN_UNIT_PREFIXES = ("xdg-", "gnome-", "org.gnome.", "at-spi", "dbus-", "pipewire", "wireplumber", "pulseaudio", "tracker-", "evolution-")


def _foreign_unit(unit: str) -> bool:
    return unit.startswith(FOREIGN_UNIT_PREFIXES)


def fetch_forget_ledger(timeout: float = 2.0) -> Optional[str]:
    """zoe-data's published forget-ledger state (``configured`` / ``unconfigured``), or None when it cannot be read."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{SPINE['zoe-data']}/health", timeout=timeout) as r:
            state = json.loads(r.read().decode("utf-8", "replace")).get("forget_ledger")
    except Exception:  # noqa: BLE001 - down / 503 / not JSON: the zoe-data check already covers down
        return None
    return state if state in ("configured", "unconfigured") else None


def forget_ledger_check(state: Optional[str]) -> Check:
    """Red while forgets cannot be permanent ("forgotten means forever" needs the ledger secret). Names no value."""
    if state == "configured":
        return Check("forget ledger", True, "configured")
    if state == "unconfigured":
        return Check("forget ledger", False, "unconfigured: a forget is not permanent until ZOE_FORGET_LEDGER_SALT is set "
                                            "in zoe-data's env", code="unconfigured")
    return Check("forget ledger", True, "unknown (zoe-data status unreadable)", unknown=True)


def probe(http: Callable[[int], tuple[bool, str]] = http_ok, run: Callable = _run,
          night_open: Optional[bool] = None,
          forget_ledger: Optional[Callable[[], Optional[str]]] = None,
          planned: Optional[tuple] = None) -> list[Check]:
    """``planned`` is ``read_planned_window``'s (open, overrun, ...) result; None reads the marker now."""
    out: list[Check] = []
    night = NIGHT_MARKER.exists() if night_open is None else night_open
    w_open, w_over = (planned or read_planned_window(time.time()))[:2]
    for name, port in SPINE.items():
        if night:
            continue
        if w_open and name in WINDOW_TAKES:
            out.append(Check(f"{name} :{port}", True, f"skipped: planned {w_open['kind']} window", skipped=True))
            continue
        ok, why = http(port)
        out.append(Check(f"{name} :{port}", ok, why, code=_http_code(ok, why),
                         overrun=w_over if name in WINDOW_TAKES and not ok else None))
    rc, _ = run(["docker", "exec", "zoe-database", "pg_isready", "-U", "zoe", "-q"])
    out.append(Check("postgres", rc == 0, f"pg_isready rc={rc}", code="not-ready"))
    rc, txt = run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"])
    bad = [ln.split("\t")[0] for ln in txt.splitlines() if "(unhealthy)" in ln or "\tRestarting" in ln] if rc == 0 else []
    out.append(Check("containers", rc == 0 and not bad, ", ".join(bad) if bad else f"docker rc={rc}" if rc else "ok",
                     code=", ".join(bad) if bad else "docker-unreadable"))
    rc, txt = run(["systemctl", "--user", "--failed", "--plain", "--no-legend", "--type=service,timer"])
    failed = sorted(u for u in (ln.split()[0] for ln in txt.splitlines() if ln.strip()) if not _foreign_unit(u)) if rc == 0 else []
    out.append(Check("failed units", not failed, ", ".join(failed) if failed else "none", code=", ".join(failed)))
    out.append(night_timer_check(run))
    out.append(restore_drill_check(run))
    du = shutil.disk_usage("/")
    pct = round(100 * du.used / du.total)
    out.append(Check("disk /", pct < DISK_WARN_PCT, f"{pct}% used", code=f"{pct}% full"))
    avail = 0
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                avail = int(line.split()[1]) // 1024
    except OSError:
        pass
    out.append(Check("memory", avail >= MEM_WARN_MB, f"MemAvailable {avail} MB", code=f"{avail} MB free"))
    if forget_ledger is not None:
        out.append(forget_ledger_check(forget_ledger()))
    return out


# ── what each check means to the owner (2026-11-16: "a bit more human, not like reading a log") ─────────────────────
# The spine services' words live in zoe_crash_loop_watch.PLAIN_WORDS (shared with the crash-loop watch). ``tech`` names
# the thing in the bracket at the END of a message; ``outage`` picks "It was out for" over "That lasted".
TODO_WAIT = "Nothing for you to do yet; I'll tell you when it's back."
TODO_SELF = "Nothing for you to do yet; it normally restarts by itself, and I'll tell you when it's back."
# after a planned window the service was STOPPED by hand, so a restart-on-failure policy will not bring it back
TODO_OVERRUN = "It may have been left switched off; if it isn't back soon, someone technical needs to start it again."
TODO_TECH = "It won't sort itself out, so it needs someone technical to look at it; nothing else breaks meanwhile."
CHECK_WORDS: dict[str, dict] = {
    "postgres": {"noun": "my memory", "tech": "database", "outage": True, "todo": TODO_WAIT,
                 "headline": "I can't reach my memory.",
                 "means": "I can't remember or look anything up: lists, reminders and what I know are out of reach.",
                 "back": "I can reach my memory again."},
    "containers": {"noun": "my background helpers", "tech": "containers", "outage": True, "todo": TODO_WAIT,
                   "headline": "One of my background helpers is unwell.",
                   "means": "Most things still work, but whatever that helper does for me may be slow or missing.",
                   "back": "My background helpers are all healthy again."},
    "failed units": {"noun": "my scheduled jobs", "tech": "jobs", "outage": False,
                     "todo": "Nothing for you to do yet; I'll tell you once it's sorted.",
                     "headline": "One of my scheduled jobs did not finish.",
                     "means": "Everything still works for now, but that job needs to run properly next time.",
                     "back": "My scheduled jobs are all finishing again."},
    "night-window timer": {"noun": "my overnight routine", "tech": "zoe-night-window.timer", "outage": False,
                           "todo": TODO_TECH, "headline": "My overnight routine is switched off.",
                           "means": "Tonight I won't do my overnight thinking and tidying up.",
                           "back": "My overnight routine is switched back on."},
    "restore drill": {"noun": "my practice restore", "tech": "restore-drill", "outage": False,
                      "todo": "It needs someone technical to look at it this week; nothing breaks meanwhile.",
                      "headline": "My practice restore from backup has stopped running.",
                      "means": "The backups may well be fine, but I can't promise they would restore until one passes.",
                      "back": "My practice restore is running again."},
    "disk /": {"noun": "my storage", "tech": "disk", "outage": False,
               "todo": "It won't clear by itself; some old files need tidying up, so ask someone technical soon.",
               "headline": "I'm running out of storage.",
               "means": "If it fills up I won't be able to save anything new.",
               "back": "I have enough storage again."},
    "memory": {"noun": "my working memory", "tech": "memory", "outage": False, "todo": TODO_WAIT,
               "headline": "I'm running short of working memory.",
               "means": "I may be slow to answer, or miss a request now and then.",
               "back": "My working memory is back to normal."},
    "forget ledger": {"noun": "permanent forgetting", "tech": "forget-ledger", "outage": False,
                      "todo": "It needs a setting that someone technical can add; nothing else is affected.",
                      "headline": "Forgetting isn't permanent right now.",
                      "means": "If you ask me to forget something I'll hide it, but I can't promise it's gone for good.",
                      "back": "Forgetting is permanent again."},
    "owner alerts": {"noun": "my messages to you", "tech": "telegram", "outage": True,
                     "todo": "I'm keeping them and will send them as soon as it works; the Telegram setup may need a look.",
                     "headline": "My messages to you aren't getting through.",
                     "means": "Telegram is refusing them, so you may miss news from me.",
                     "back": "My messages are getting through to you again."},
}
BACKUP_WORDS = {"headline": "My latest backup did not finish.",
                "means": "Nothing is lost, but the newest copy of your data is older than it should be."}
_FALLBACK = {"noun": "one of my checks", "tech": "check", "outage": False, "todo": TODO_WAIT,
             "headline": "Something in my background checks is failing.", "means": "It may affect how well I work.",
             "back": "That background check is fine again."}
_SHARED: Optional[dict] = None


def _shared_words() -> dict:
    """The spine services' words, read once from the crash-loop watch (it is loaded anyway, for deliver()). A load
    failure falls back to generic words: wording must never stop an alert."""
    global _SHARED
    if _SHARED is None:
        try:
            _SHARED = dict(_ops().PLAIN_WORDS)
        except Exception:  # noqa: BLE001
            _SHARED = {}
    return _SHARED


def words(c: Check) -> dict:
    base = c.name.split(" :")[0]
    if base in SPINE:
        w = _shared_words().get(base) or {**_FALLBACK, "noun": "one of my services",
                                          "headline": "One of my services isn't answering."}
        w = {"outage": True, "todo": TODO_SELF, **w, "tech": base}
    else:
        w = dict(CHECK_WORDS.get(c.name, _FALLBACK))
        if c.name == "failed units" and "backup" in c.code:
            w.update(BACKUP_WORDS)
    code = _short_list(c.code) if c.name in LIST_CHECKS else c.code
    w["code"] = f"{w['tech']}: {code or 'failing'}"
    return w


# The checks whose code is a list of names (", "-joined). A long list is shortened to the first LIST_NAMES_SHOWN names and
# a count, so one alert always fits in ONE message (8 names of up to ~45 characters is ~400 characters, under half of
# MSG_LIMIT beside the sentences). A list that never fits would otherwise be re-sent, piece by piece, every run.
LIST_CHECKS = ("containers", "failed units")
LIST_NAMES_SHOWN = 8


def _short_list(code: str) -> str:
    names = [n for n in (code or "").split(", ") if n]
    if len(names) <= LIST_NAMES_SHOWN:
        return code
    return f"{', '.join(names[:LIST_NAMES_SHOWN])} and {len(names) - LIST_NAMES_SHOWN} more ({len(names)} in all)"


def say_duration(seconds: float) -> str:
    """Plain English, deterministic: "a minute", "14 minutes", "3 hours", "2 days"."""
    m = int(max(0.0, seconds) / 60 + 0.5)
    if m <= 1:
        return "a minute"
    if m < 120:
        return f"{m} minutes"
    h = int(m / 60 + 0.5)
    return f"{h} hours" if h < 48 else f"{int(h / 24 + 0.5)} days"


def _cap(noun: str) -> str:
    return noun[:1].upper() + noun[1:]


def _overrun_said(c: Check, w: dict, now: float) -> str:
    """The planned window that overran, in words (empty when there was none). Every line that can carry a failing check
    (single, several-at-once, keeps-dropping-out, long drop) uses it with TODO_OVERRUN: a service stopped BY HAND for a
    window is not brought back by a restart-on-failure policy, so "it normally restarts by itself" would be wrong."""
    if not c.overrun:
        return ""
    kind = WINDOW_KINDS.get(c.overrun["kind"], "maintenance")
    return (f"The planned {kind} window ended {say_duration(now - c.overrun['until'])} ago, "
            f"but {w['noun']} has not come back.")


def _code_said(c: Check, w: dict) -> str:
    return w["code"] + (", window overran" if c.overrun else "")


def _down_line(c: Check, w: dict, since: float, now: float) -> str:
    if c.overrun:
        when = _overrun_said(c, w, now)
    elif w["outage"]:
        when = f"It stopped about {say_duration(now - since)} ago and has not come back by itself."
    else:
        when = f"I noticed it about {say_duration(now - since)} ago."
    todo = TODO_OVERRUN if c.overrun else w["todo"]
    return f"{w['headline']} {w['means']} {when} {todo} ({_code_said(c, w)})"


def _flap_line(c: Check, w: dict, incidents: list, now: float, back: bool = False) -> str:
    """``back``: the summary was owed (never delivered) and the check has recovered since, so it is said with "back now"."""
    done = [i[1] - i[0] for i in incidents if i[1]]
    each = f", for about {say_duration(sum(done) / len(done))} each time" if done else ""
    over = f" {_overrun_said(c, w, now)} {TODO_OVERRUN}" if c.overrun and not back else ""
    state = "It is back now." if back else "It is out again now."
    return (f"{_cap(w['noun'])} keeps dropping out: {len(incidents)} times in the last "
            f"{say_duration(now - incidents[0][0])}{each}. {state}{over} When it is out: {w['means']} "
            f"Rather than message you every time, I'll only tell you if a drop lasts more than "
            f"{say_duration(FLAP_LONG_S)}, and once it has stayed steady for {say_duration(FLAP_WINDOW_S)}. "
            f"({w['tech']}: keeps dropping out{', window overran' if c.overrun else ''})")


def _long_line(c: Check, w: dict, since: float, now: float) -> str:
    over = f" {_overrun_said(c, w, now)}" if c.overrun else ""
    return (f"{w['headline']} This drop has lasted {say_duration(now - since)}, longer than the earlier ones.{over} "
            f"{w['means']} {TODO_OVERRUN if c.overrun else w['todo']} ({_code_said(c, w)})")


def _several_extra(c: Check, w: dict, now: float) -> str:
    """What one bullet of the several-at-once message adds to the headline: a planned window that overran says so and
    that someone technical may need to start it again; otherwise any guidance that is not the generic "nothing to do"."""
    if c.overrun:
        return f" {_overrun_said(c, w, now)} {TODO_OVERRUN}"
    return "" if w["todo"] in (TODO_WAIT, TODO_SELF) else f" {w['todo']}"


MSG_LIMIT = 1000        # the delivery helper truncates anything longer (zoe_crash_loop_watch.MAX_TEXT; a test pins them equal)
MAX_MESSAGES = 4        # per run; anything past this is summarised in the last one and stays NOT alerted until the next run


SHORTENED = " (shortened)"


def _fit(text: str) -> str:
    """The last guard: an item always fits ONE message, so it can always be delivered whole and told (never left pending
    forever, never cut by the delivery helper). Long lists are already shortened (``_short_list``); anything still too
    long is cut here, visibly."""
    return text if len(text) <= MSG_LIMIT else text[:MSG_LIMIT - len(SHORTENED)].rstrip() + SHORTENED


def _item(text: str, kind: str, names: list, nouns: list) -> dict:
    return {"text": _fit(text), "kind": kind, "names": list(names), "nouns": list(nouns)}


def _chunks(entries: list, render: Callable[[list], str], limit: int) -> list[list]:
    """Greedy split of ``entries`` (kept in order) so each chunk's rendering fits ``limit``; one entry always stands alone."""
    out: list[list] = []
    cur: list = []
    for e in entries:
        if cur and len(render(cur + [e])) > limit:
            out.append(cur)
            cur = []
        cur.append(e)
    return out + ([cur] if cur else [])


def _down_para(chunk: list, now: float) -> str:
    if len(chunk) == 1:
        return _down_line(*chunk[0], now)
    first = min(since for _c, _w, since in chunk)
    plain = (TODO_WAIT, TODO_SELF)
    rows = [f"- {w['headline']} {w['means']}" + _several_extra(c, w, now) for c, w, _s in chunk]
    rest = " about the rest" if any(c.overrun or w["todo"] not in plain for c, w, _s in chunk) else ""
    return "\n".join(["A few things went wrong at once:"] + rows + [
        f"It started about {say_duration(now - first)} ago. Nothing for you to do yet{rest}; "
        f"I'll tell you as each one comes back. "
        f"({'; '.join(_code_said(c, w) for c, w, _s in chunk)})"])


def _up_line(w: dict, since: Optional[float], now: float, single: bool) -> str:
    if single:
        tail = "" if since is None else (f" It was out for {say_duration(now - since)}." if w["outage"]
                                         else f" That lasted {say_duration(now - since)}.")
        return w["back"] + tail
    return w["back"] if since is None else f"{w['back'][:-1]} after {say_duration(now - since)}."


def _up_para(chunk: list, now: float) -> str:
    if len(chunk) == 1:
        return _up_line(chunk[0][0], chunk[0][1], now, True)
    return "\n".join(_up_line(w, since, now, False) for w, since, _n in chunk)


def _compose(downs: list, ups: list, others: list, now: float) -> list[dict]:
    """This run's message ITEMS, in order: the new problems (several at once become one paragraph per fitting group), what
    came back, then the dropping-out summaries. Each item says which checks' state it carries, so a send failure can
    be undone for exactly those. ``downs`` are (check, words, since); ``ups`` (words, since, name); ``others``
    (text, kind, name, noun)."""
    out: list[dict] = []
    for ch in _chunks(downs, lambda c: _down_para(c, now), MSG_LIMIT):
        out.append(_item(_down_para(ch, now), "down", [c.name for c, _w, _s in ch], [w["noun"] for _c, w, _s in ch]))
    for ch in _chunks(ups, lambda c: _up_para(c, now), MSG_LIMIT):
        out.append(_item(_up_para(ch, now), "up", [n for _w, _s, n in ch], [w["noun"] for w, _s, _n in ch]))
    for text, kind, name, noun in others:
        out.append(_item(text, kind, [name], [noun]))
    return out


def transitions(checks: list[Check], state: dict, now: Optional[float] = None) -> tuple[list[str], dict]:
    """New state + this run's message paragraphs (text only; ``plan`` keeps the items ``send_run`` needs)."""
    items, new = plan(checks, state, now)
    return [i["text"] for i in items], new


def _incident_told(i: list) -> bool:
    """An incident is [begin, end, told]. ``told`` = the owner heard of it (its outage or dropping-out message was
    delivered, or it was a drop suppressed BY DESIGN while already dropping out). Older two-field records count as told."""
    return len(i) < 3 or bool(i[2])


# A NEW outage's record while the old recovery is held (``s["later"]``): since/fails = the outage still going (since None = none);
# dur = the total length of the ones that began AND ended; back = when the last of those ended.
_LATER0 = {"since": None, "fails": 0, "dur": 0.0, "back": None}


def _fold_later(s: dict) -> None:
    """The parked recovery never landed (it left the outbox undelivered): the outages seen since are the same story as the old
    one, which was never closed, so they merge back into it (``s`` is edited in place)."""
    L = s.pop("later", None)
    if not L:
        return
    if L.get("since") is not None:
        s.pop("back_at", None)                     # still out: one longer outage
        s["fails"] = s.get("fails", 0) + int(L.get("fails") or 0)
    elif L.get("back") is not None:
        s["back_at"] = L["back"]                   # it came back again, at this time


def _mark_told(incidents: list, since: Optional[float], told: bool = True) -> None:
    for i in incidents:
        if i[0] == since:
            i[2:] = [told]


def plan(checks: list[Check], state: dict, now: Optional[float] = None) -> tuple[list[dict], dict]:
    """New state + this run's message ITEMS (see ``_compose``). A check alerts on its
    FAILS_TO_ALERT-th consecutive failure and once on recovery after having alerted (never a recovery for something
    not alerted). Checks absent this run (night window) keep their state; ``unknown`` ones are not looked at; ``skipped``
    ones (a planned window) keep an alerted or owed state, and a drop not yet told starts afresh (count and start time cleared)."""
    now = time.time() if now is None else now
    new = dict(state)
    downs: list = []
    ups: list = []
    others: list = []
    for c in checks:
        if c.unknown:
            continue
        s = dict(new.get(c.name, {}))
        s.setdefault("fails", 0)
        s.setdefault("alerted", False)
        incidents = [list(i) for i in s.get("incidents", []) if i[1] is None or now - i[1] <= FLAP_WINDOW_S]   # kept until 6 h after the RECOVERY
        parked_up = (((state.get(QUEUED_KEY) or {}).get("after") or {}).get(c.name) or {}).get("kind") == "up"
        if s.get("later") and not parked_up:
            _fold_later(s)             # the parked recovery left the outbox without landing: it all counts as one longer outage
        if parked_up and not c.skipped and s.get("back_at") is not None:
            # this check's RECOVERY is already composed and parked in the outbox, so the old outage is spoken for. What happens
            # now is a NEW outage's own record (``later``), kept apart so the landing recovery closes only the old one
            L = dict(s.get("later") or _LATER0)
            if c.ok:
                if L["since"] is not None:
                    if L["fails"] >= FAILS_TO_ALERT:     # a real outage that began and ended while the recovery was held
                        L["dur"] += now - L["since"]
                        L["back"] = now
                    L["since"], L["fails"] = None, 0     # (one failed probe is a blip, not an outage)
            else:
                if L["since"] is None:
                    L["since"], L["fails"] = now, 0
                L["fails"] += 1
            s["later"] = L
            s["incidents"] = incidents
            new[c.name] = s
            continue
        if c.skipped:
            # planned downtime is not an outage: a drop never told starts afresh after the window. NOT an owed one: a real
            # outage whose alert failed to send keeps its start and incident, so its recovery still says how long it was out
            if not s["alerted"] and not s.get("owed"):
                if s.get("since") is not None:
                    gone = [i for i in incidents if i[0] == s["since"] and i[1] is None]
                    incidents = [i for i in incidents if i not in gone]
                    if gone and s.get("flap"):
                        s["flap_n"] = max(0, s.get("flap_n", 0) - 1)
                s.update(fails=0, since=None)
        elif c.ok:
            for i in incidents:
                i[1] = now if i[1] is None else i[1]
            owed_flap = [i for i in incidents if _incident_told(i) or i[0] == s.get("since")] if s.get("flap_owed") else []
            if len(owed_flap) >= FLAP_COUNT:
                # a "keeps dropping out" summary that never got through is still owed after the check came back: it is said
                # now (as "back now"), in place of the plain recovery line, and kept owed until a delivery confirms it
                w = words(c)
                others.append((_flap_line(c, w, owed_flap, now, back=True), "flap", c.name, w["noun"]))
                _mark_told(incidents, s.get("since"))
                s.update(flap=True, flap_n=len(owed_flap), flap_owed=False)
            elif s["alerted"] or s.get("owed"):     # owed: an outage whose alert never got through is still reported, once
                since = s.get("since")
                if since is not None and s.get("back_at"):   # said late: the length runs to when it came BACK, not to now
                    since += now - s["back_at"]
                ups.append((words(c), since, c.name))
            if s.get("flap") and all(i[1] is not None and now - i[1] >= FLAP_WINDOW_S for i in incidents):   # steady = 6 h since the last recovery
                w = words(c)
                others.append((f"{_cap(w['noun'])} has stayed steady for {say_duration(FLAP_WINDOW_S)} now, so I "
                               f"think the dropouts are over. It dropped out {s.get('flap_n', 0)} times in all.",
                               "steady", c.name, w["noun"]))
                s.update(flap=False, flap_n=0)
                incidents = []
            s.update(fails=0, alerted=False, since=None, owed=False)
            s.pop("back_at", None)
            s.pop("flap_owed", None)
        else:
            s.pop("back_at", None)                 # out again before its recovery was told: one longer outage
            if not s["fails"] or s.get("since") is None:
                s["since"] = now
            s["fails"] += 1
            if s["fails"] >= FAILS_TO_ALERT:
                if not any(i[0] == s["since"] for i in incidents):
                    incidents.append([s["since"], None, bool(s.get("flap"))])   # told only once its alert is delivered
                    if s.get("flap"):
                        s["flap_n"] = s.get("flap_n", 0) + 1
                if s.get("flap"):
                    if not s["alerted"] and now - s["since"] >= FLAP_LONG_S:
                        w = words(c)
                        others.append((_long_line(c, w, s["since"], now), "long", c.name, w["noun"]))
                        s.update(alerted=True, owed=False)
                elif not s["alerted"]:
                    # drops BEGUN in the window that the owner actually HEARD about, plus this one: suppression never
                    # starts on drops whose alerts failed or were lost
                    recent = [i for i in incidents if now - i[0] <= FLAP_WINDOW_S
                              and (_incident_told(i) or i[0] == s["since"])]
                    if len(recent) >= FLAP_COUNT:
                        others.append((_flap_line(c, words(c), recent, now), "flap", c.name, words(c)["noun"]))
                        s.update(flap=True, flap_n=len(recent), owed=False, flap_owed=False)
                    else:
                        downs.append((c, words(c), s["since"]))
                        s.update(alerted=True, owed=False)
                    _mark_told(incidents, s["since"])
        s["incidents"] = incidents
        new[c.name] = s
    return _compose(downs, ups, others, now), new


def _ops():
    spec = importlib.util.spec_from_file_location("_clw", REPO_ROOT / "scripts" / "maintenance" / "zoe_crash_loop_watch.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def alerting_check(broken: "Callable[[], Optional[dict]] | None" = None) -> Check:
    """Red while owner alerts fail on a credential or a missing setting (the outbox's broken record)."""
    try:
        b = (broken or _ops().alerting_broken)()
    except Exception as exc:  # noqa: BLE001
        return Check("owner alerts", True, f"unreadable ({type(exc).__name__})", unknown=True)
    if not b:
        return Check("owner alerts", True, "ok")
    since = datetime.fromtimestamp(float(b.get("since") or 0)).isoformat(timespec="minutes")
    return Check("owner alerts", False, f"BROKEN since {since}: Telegram {b.get('reason', '?')} failure, alerts held in the outbox",
                 code=f"{b.get('reason', '?')} failure")


def _deliver_one(text: str, ops=None) -> str:
    """The delivery outcome (delivered | uncertain | queued | gave_up | failed) for ONE message; never raises."""
    if os.environ.get("ZOE_HEALTH_NO_ALERT"):
        return "delivered"
    try:
        return (ops or _ops()).deliver("health", text)[0]
    except Exception as exc:  # noqa: BLE001
        print(f"alert not delivered: {type(exc).__name__}", file=sys.stderr)
        return "failed"


def send(lines: list[str]) -> bool:
    """True when the lines were delivered as ONE message (or there was nothing to send)."""
    if not lines:
        return True
    return _deliver_one("\n\n".join(lines)) in ("delivered", "uncertain")


def pack(items: list[dict], limit: int = MSG_LIMIT, cap: int = MAX_MESSAGES) -> tuple[list[tuple[str, list]], list]:
    """(messages, overflow). Messages are paragraph-joined items each within ``limit`` (every item fits one message:
    ``_fit``); at most ``cap`` of them. Items past the cap are the overflow: the last message ends with one line naming
    them in plain words, and they go first next run (what was delivered is told and not planned again)."""
    msgs: list[list] = []
    for it in items:
        if msgs and len("\n\n".join(i["text"] for i in msgs[-1] + [it])) <= limit:
            msgs[-1].append(it)
        else:
            msgs.append([it])
    out = [("\n\n".join(i["text"] for i in m), m) for m in msgs]
    if len(msgs) <= cap:
        return out, []

    def summary(extra: list) -> str:
        nouns = list(dict.fromkeys(n for it in extra for n in it["nouns"]))
        return f"And {len(nouns)} more to tell you next time: {', '.join(nouns)}."
    rest = [it for m in msgs[cap - 1:] for it in m]          # the last allowed message: as many as fit beside the summary
    for k in range(len(rest), -1, -1):
        body = [i["text"] for i in rest[:k]] + [summary(rest[k:])] if k < len(rest) else [i["text"] for i in rest]
        if len("\n\n".join(body)) <= limit or k == 0:
            out = out[:cap - 1] + [("\n\n".join(body), rest[:k])]
            overflow = rest[k:]
            break
    return out, overflow


def _revert(before: dict, after: dict, it: dict, now: Optional[float] = None) -> dict:
    """``after`` with the checks of an item that did NOT reach the owner put back so the next run says it again. An
    untold recovery keeps WHEN it came back (``back_at``), so the line said later gives the real length of the outage."""
    out = dict(after)
    for name in it["names"]:
        if it["kind"] in ("up", "steady"):
            if name in before:
                out[name] = before[name]       # still recovered next run, so the recovery / steady line comes again
                if it["kind"] == "up" and now is not None:
                    out[name] = {**out[name], "back_at": out[name].get("back_at") or now}
        else:                                  # down, flap, long: the pending flags (the count and start time stay)
            out[name] = undelivered({name: before.get(name, {})}, {name: after[name]})[name]
    return out


QUEUED_KEY = "__queued"   # state key: the message the outbox is holding (undelivered), and the state its checks reach once it lands
ALERT_CODE = "health"


def text_digest(text: str) -> str:
    """The digest the outbox records for a delivered text (``zoe_crash_loop_watch.text_digest``; a test pins them equal).
    The outbox stores at most MSG_LIMIT characters, so the digest is of exactly that."""
    return hashlib.sha256(text[:MSG_LIMIT].encode("utf-8")).hexdigest()


def _outbox_status() -> Optional[dict]:
    """The shared outbox's read-only status (pending codes + the last delivered digest per code), or None if unreadable."""
    try:
        return _ops().outbox_status()
    except Exception:  # noqa: BLE001
        return None


def _still_held(status: Optional[dict]) -> bool:
    """True while the outbox still holds an undelivered "health" entry; an unreadable outbox counts as still holding it
    (sending now could overwrite it)."""
    return status is None or ALERT_CODE in (status.get("pending_codes") or [])


def _apply_told(s: dict, told: dict, parked_ts: float) -> dict:
    """What a confirmed-delivered parked item tells, applied to the check's CURRENT state (counting went on while the
    message was held, so the state is never overwritten with the park-time snapshot)."""
    s = {**s, "incidents": [list(i) for i in s.get("incidents", [])]}
    kind = told.get("kind")
    if kind in ("down", "long"):
        s.update(alerted=True, owed=False)
    elif kind == "flap":
        s.update(flap=True, flap_n=told.get("flap_n") or 0, owed=False, flap_owed=False)
    elif kind == "up":
        # the recovery was said, so that outage is CLOSED: its incident ends when the check came back, and its failure
        # streak and start no longer count. Without this a single later failure would be reported at once as the old outage
        # ("it stopped N minutes ago") and later drops would be counted against the old incident.
        back = s.get("back_at")
        ended = back if back is not None else parked_ts
        for i in s["incidents"]:
            if i[1] is None and i[0] == s.get("since"):
                i[1] = ended
        # still up since (back_at kept): a clean slate. Out again while the message was held (back_at dropped by the count):
        # that is a NEWER observation, kept as one failure of a fresh streak whose start the next failing check sets.
        s.update(alerted=False, owed=False, since=None, fails=0 if back is not None else min(1, s.get("fails", 0)))
        s.pop("back_at", None)
        _promote_later(s)
    elif kind == "steady":
        s.update(flap=False, flap_n=0)
        s["incidents"] = [i for i in s["incidents"] if i[0] > parked_ts]
    if kind in ("down", "flap"):
        _mark_told(s["incidents"], told.get("since"))
    return s


def _promote_later(s: dict) -> None:
    """The old outage is closed; what ``later`` recorded while its recovery was held is its OWN story and is kept: an outage
    still going carries on from its own start (told once it is two failures old); one that began AND ended is owed ONE
    recovery line whose length is the total time it was out (said late, so it runs to when it came back)."""
    L = s.pop("later", None)
    if not L:
        return
    if L.get("since") is not None:
        fails = int(L.get("fails") or 0)
        # already a real outage (FAILS_TO_ALERT failures) whose alert could not be sent while the message was held: it is
        # OWED, so a recovery on the very next run still says it ("back, out for ...") instead of clearing it unsaid
        # (while dropping out, a short drop is suppressed by design, exactly as ``plan`` does: counted, not owed)
        real = fails >= FAILS_TO_ALERT
        s.update(since=L["since"], fails=fails, alerted=False, owed=real and not s.get("flap"))
        if real and not any(i[0] == L["since"] for i in s["incidents"]):
            s["incidents"] = s["incidents"] + [[L["since"], None, bool(s.get("flap"))]]
            if s.get("flap"):
                s["flap_n"] = s.get("flap_n", 0) + 1
    elif L.get("back") is not None:
        began = L["back"] - float(L.get("dur") or 0.0)
        s.update(since=began, fails=0, alerted=False, owed=True, back_at=L["back"])
        s["incidents"] = s["incidents"] + [[began, L["back"], False]]


def resolve_queued(state: dict, outbox: Optional[Callable[[], Optional[dict]]] = None) -> tuple[dict, bool]:
    """(state, held). While a message from an earlier run is still in the outbox, the run is HELD: it sends nothing (a
    later deliver() would REPLACE that entry's text, since the outbox keeps one entry per code) but still counts every
    check (``run_cycle``). Once the entry has left the outbox, what it told is applied ONLY if the outbox recorded
    that exact text as delivered after it was parked (``delivered[health]`` digest and time). An entry that left any
    other way (given up after 7 days, pushed out of a full outbox, a corrupt outbox) proves nothing: the park is
    dropped, the checks are still pending (``send_run`` left them so), and the next plan says them again."""
    q = state.get(QUEUED_KEY)
    if not q:
        return state, False
    status = (outbox or _outbox_status)()
    if _still_held(status):
        return state, True
    out = {k: v for k, v in state.items() if k != QUEUED_KEY}
    got = ((status or {}).get("delivered") or {}).get(ALERT_CODE) or {}
    if q.get("digest") and got.get("digest") == q["digest"] and float(got.get("ts") or 0) >= float(q.get("ts") or 0):
        for name, told in (q.get("after") or {}).items():
            out[name] = _apply_told(out.get(name, {}), told, float(q.get("ts") or 0))
    return out, False


SEND_BUDGET_S = 40.0   # seconds from the start of the run; zoe-health.service is killed at TimeoutStartSec=60


def _settle(before: dict, after: dict, left: list, held_its: list, digest: str, now: Optional[float]) -> dict:
    """The state to keep: every item in ``left`` put back for the next run; a held message parked under QUEUED_KEY."""
    # a check whose news ALSO has a part that was never sent (a later message, or the overflow) is not completed by the
    # held message landing: it is not parked, so it stays pending and is said again in full
    unfinished = {n for it in left if not any(it is h for h in held_its) for n in it["names"]}
    parked = {n: {"kind": it["kind"], "since": after[n].get("since"), "flap_n": after[n].get("flap_n")}
              for it in held_its for n in it["names"] if n in after and n not in unfinished}
    state = after
    for it in left:
        state = _revert(before, state, it, now)
    if held_its:      # even with nothing to park, the run after this one must wait: the outbox still holds this text
        state = {**state, QUEUED_KEY: {"after": parked, "digest": digest, "ts": time.time() if now is None else now}}
    return state


def send_run(items: list[dict], before: dict, after: dict, deliver: Optional[Callable[[str], str]] = None,
             now: Optional[float] = None, outbox: Optional[Callable[[], Optional[dict]]] = None,
             deadline: Optional[float] = None, clock: Callable[[], float] = time.monotonic,
             checkpoint: Optional[Callable[[dict], None]] = None) -> tuple[dict, list[str], bool]:
    """Deliver this run's items as one or more messages, in order. Returns (state to keep, texts delivered, all delivered).

    THE INVARIANT: no check is marked told unless every piece of text carrying its news was handed to Telegram whole -
    a message of at most MSG_LIMIT characters that deliver() reported delivered/uncertain, or that the outbox later
    recorded as delivered (``resolve_queued``). So: a message the outbox merely queued is NOT delivered - its checks stay
    pending, their would-be state is parked under ``QUEUED_KEY`` with the text's digest, and sending stops (another
    message under the same code would overwrite it). Any other failure stops sending too, and is parked the same way
    if the outbox still holds the entry. Every item not delivered (or past the per-run cap) is put back for the next run.

    THE TIME BUDGET: once ``clock()`` passes ``deadline`` no further message is STARTED (the first always is, so slow
    probes can never starve alerting); the rest wait for the next run like the overflow. And after every delivered
    message ``checkpoint`` gets the state as it stands, so a run killed by systemd mid-send never re-sends what went out. It also
    gets the state BEFORE each message is handed over, with that message parked (``QUEUED_KEY``), so a kill inside deliver() can
    never leave a message in the outbox that no saved state knows about."""
    deliver = deliver or _deliver_one
    msgs, overflow = pack(items)
    sent: list[str] = []
    held_its: list = []
    unsent: list = []
    digest = ""
    halted = False
    for k, (text, its) in enumerate(msgs):
        if halted or (k and deadline is not None and clock() >= deadline):
            halted = True
            unsent += its
            continue
        if checkpoint is not None:
            # PARK BEFORE SENDING: a run killed inside deliver() may already have stored this text in the outbox. Saved first, the
            # next run finds the park (digest + the state its checks reach) and holds / confirms it exactly like a queued
            # message; a park whose text never reached the outbox is dropped there and its checks are said again.
            ahead = [it for _t, m in msgs[k + 1:] for it in m]
            checkpoint(_settle(before, after, overflow + its + ahead, its, text_digest(text), now))
        outcome = deliver(text)
        if outcome in ("delivered", "uncertain"):
            sent.append(text)
            if checkpoint is not None:
                later = [it for _t, m in msgs[k + 1:] for it in m]
                checkpoint(_settle(before, after, overflow + later, [], "", now))
            continue
        halted = True
        unsent += its
        if outcome == "queued" or _still_held((outbox or _outbox_status)()):
            held_its, digest = its, text_digest(text)
    left = overflow + unsent
    return _settle(before, after, left, held_its, digest, now), sent, not left


def run_cycle(checks: list[Check], state: dict, now: float, deliver: Optional[Callable[[str], str]] = None,
              outbox: Optional[Callable[[], Optional[dict]]] = None, deadline: Optional[float] = None,
              clock: Callable[[], float] = time.monotonic,
              checkpoint: Optional[Callable[[dict], None]] = None) -> tuple[dict, list[str], bool, bool]:
    """One alerting pass: (state to persist, texts delivered, all delivered, held)."""
    state, held = resolve_queued(state, outbox)
    items, new = plan(checks, state, now)
    if held:          # hold SENDS only: every transition is still counted, and stays pending until sending resumes
        for it in items:
            new = _revert(state, new, it, now)
        return new, [], not items, True
    new, sent, ok = send_run(items, state, new, deliver, now, outbox, deadline, clock, checkpoint)
    return new, sent, ok, False


def undelivered(state_before: dict, state_after: dict) -> dict:
    """The state to persist when this run's alerts were NOT delivered: a DOWN that did not reach anyone stays
    pending (alerted=False) so the next run retries it, instead of being recorded as sent and never repeated. The same
    holds for a "keeps dropping out" summary (flap): undelivered, it is said again next run, and still said if the check
    has recovered by then (``flap_owed``; ``plan`` says it as "back now")."""
    out = dict(state_after)
    for name, s in state_after.items():
        if not isinstance(s, dict) or name == QUEUED_KEY:
            continue
        before = state_before.get(name, {})
        reverted = False
        if s.get("alerted") and not before.get("alerted"):
            out[name] = {**out[name], "alerted": False}
            reverted = True
        if s.get("flap") and not before.get("flap"):
            out[name] = {**out[name], "flap": False, "flap_owed": True}     # the summary itself stays owed, even once back
            reverted = True
        if reverted:      # not heard: it does not count toward dropping out, and its recovery is still owed
            incidents = [list(i) for i in out[name].get("incidents", [])]
            _mark_told(incidents, out[name].get("since"), False)
            out[name] = {**out[name], "owed": True, "incidents": incidents}
    return out


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ns = ap.parse_args(argv)
    started = time.monotonic()
    now = time.time()
    planned = read_planned_window(now)
    checks = probe(forget_ledger=fetch_forget_ledger, planned=planned) + [alerting_check()]
    stamp = datetime.now().isoformat(timespec="seconds")
    if NIGHT_MARKER.exists():
        print(f"[{stamp}] night window open: spine probes skipped")
    if planned[2]:
        print(f"[{stamp}] {planned[2]}")
    for c in checks:
        print(f"[{stamp}] {'?   ' if c.unknown else 'ok  ' if c.ok else 'FAIL'} {c.name}: {c.detail}")
    if ns.dry_run:
        return 0 if all(c.ok for c in checks) else 1
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    # deliver FIRST; persist "alerted" only for what was delivered (saved after each delivered message, and at the end)
    new, sent, all_sent, held = run_cycle(checks, state, now, deadline=started + SEND_BUDGET_S, checkpoint=_save_state)
    for alert_line in sent:     # ops-only text: fixed words + service / unit names, never household words (outbox contract)
        print(f"[{stamp}] ALERT {alert_line}")
    if held:
        print(f"[{stamp}] an earlier alert is still queued in the outbox: nothing new is sent until it is delivered")
    elif not all_sent:
        print(f"[{stamp}] some alerts NOT delivered - will retry next run", file=sys.stderr)
    _save_state(new)
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
