"""check_zoe - the "Check Zoe" page: what is wrong with Zoe, in words a non-engineer can act on (flag-dark ``ZOE_CHECK_PAGE``).

Modelled on a doctor command: an ordered list of checks in sections, each one answering ``ok`` or ``attention``, and every
``attention`` row says in ONE plain sentence what to do. A row is either something Zoe could fix herself (``fix: "button"``, none in
this version) or something that needs an adult (``fix: "adult"``). Owner principles: users never run code, the panel is voice first
and touch second, no keyboard.

What a row carries: ``{id, section, state, sentence, fix}`` and nothing else. Every sentence is a FIXED string from ``OUTCOMES``
below: never a name, a path, a URL, an exception message or a number read from the box, so nothing private or raw can leak through
the page (pinned by ``tests/test_check_zoe.py`` with a check that raises a secret-looking message).

What a check may do: read in-process state (the readiness report ``main`` already builds, the scheduler object, the two local TCP
probes ``self_model`` already caches), stat local files (the backup folder, the night reports) and read the disk usage. Nothing is
probed live against an outside service, nothing is written, nothing restarts. Each check has a hard ``CHECK_TIMEOUT_S`` deadline;
a check that times out or raises is reported as "I couldn't check this just now" and never fails the page.

Reused, not rebuilt: ``main._build_readiness_report`` (brain, speech recognition, speech output: the same report ``/readyz``
serves, cached 3 s), ``self_model.probe`` (Home Assistant bridge and music server: a 0.4 s TCP connect, cached 20 s),
``proactive.scheduler`` (the APScheduler that fires reminders). The backup folders are ``postgres-nightly-backup.sh``'s and
``mempalace-nightly-backup.sh``'s, and the night reports are ``scripts/night/night_window.py``'s ``write_report`` output.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

ENV = "ZOE_CHECK_PAGE"
CHECK_TIMEOUT_S = 2.5
BACKUP_MAX_AGE_S = 26 * 3600.0          # nightly, so a healthy copy is never older than ~24 h plus the run; 26 h warns by ~04:30 after one failed run
NIGHT_MAX_AGE_S = 48 * 3600.0           # the night window runs every night; two days without a report means it is not running
BACKUP_DATABASES = ("zoe", "multica")   # postgres-nightly-backup.sh's default ZOE_POSTGRES_DATABASES; one dump per database per night
DISK_MIN_FREE_FRACTION = 0.10
DISK_MIN_FREE_BYTES = 5 * 1024 ** 3

SECTIONS = ("Talking to Zoe", "Home and music", "Keeping things safe")

OK, ATTENTION = "ok", "attention"
NONE, BUTTON, ADULT = "none", "button", "adult"
UNCHECKED = "unchecked"                 # the outcome key every check falls back to on a timeout or an error


@dataclass(frozen=True)
class Outcome:
    state: str
    sentence: str
    fix: str


def _ok(sentence: str) -> Outcome:
    return Outcome(OK, sentence, NONE)


def _adult(sentence: str) -> Outcome:
    return Outcome(ATTENTION, sentence, ADULT)


_RETRY = "If it still says this in ten minutes, ask the adult who looks after Zoe to turn the Zoe box off and on again."

#: check id -> (section, {outcome key -> Outcome}). The ONLY strings the page ever shows. Every check has an ``unchecked`` outcome.
OUTCOMES: "dict[str, tuple[str, dict[str, Outcome]]]" = {
    "brain": (SECTIONS[0], {
        "ok": _ok("Zoe's thinking is working."),
        "down": _adult("Zoe's thinking isn't answering, so she can't reply. " + _RETRY),
        UNCHECKED: _adult("I couldn't check Zoe's thinking just now. " + _RETRY),
    }),
    "speech_recognition": (SECTIONS[0], {
        "ok": _ok("Zoe can understand what you say."),
        "down": _adult("Zoe can't understand speech right now. " + _RETRY),
        UNCHECKED: _adult("I couldn't check whether Zoe can understand speech. " + _RETRY),
    }),
    "speech_output": (SECTIONS[0], {
        "ok": _ok("Zoe can talk out loud."),
        "slow": _adult("Zoe can talk, but her voice may sound choppy. Ask the adult who looks after Zoe to turn the Zoe box off "
                       "and on again when nobody is using her."),
        "down": _adult("Zoe can't talk out loud right now. " + _RETRY),
        UNCHECKED: _adult("I couldn't check whether Zoe can talk out loud. " + _RETRY),
    }),
    "home_bridge": (SECTIONS[1], {
        "ok": _ok("Zoe can reach the lights and the home controls."),
        "down": _adult("Zoe can't reach the lights and the home controls. Ask an adult to check that Home Assistant is switched "
                       "on."),
        UNCHECKED: _adult("I couldn't check the home controls just now. Ask an adult to check that Home Assistant is switched on."),
    }),
    "music": (SECTIONS[1], {
        "ok": _ok("The music player is ready."),
        "asleep": _ok("The music player is resting. It wakes up when you ask for music."),
        "down": _adult("Zoe can't reach the music player. Ask an adult to check that the music player is switched on."),
        UNCHECKED: _adult("I couldn't check the music player just now. Ask an adult to check that it is switched on."),
    }),
    "reminders": (SECTIONS[1], {
        "ok": _ok("Reminders and timers will go off on time."),
        "down": _adult("Reminders might not go off right now. Ask the adult who looks after Zoe to turn the Zoe box off and on "
                       "again."),
        UNCHECKED: _adult("I couldn't check reminders just now. Ask the adult who looks after Zoe to have a look."),
    }),
    "disk": (SECTIONS[2], {
        "ok": _ok("Zoe has plenty of room to save things."),
        "low": _adult("Zoe is nearly out of room to save things. Ask the adult who looks after Zoe to free up some space."),
        UNCHECKED: _adult("I couldn't check how much room Zoe has left. Ask the adult who looks after Zoe to have a look."),
    }),
    "backup": (SECTIONS[2], {
        "ok": _ok("Zoe saved a backup in the last day."),
        "old": _adult("Zoe hasn't saved a full backup for more than a day. Ask the adult who looks after Zoe to check the backups."),
        "missing": _adult("Zoe can't find a full backup. Ask the adult who looks after Zoe to set up backups."),
        UNCHECKED: _adult("I couldn't check the backups just now. Ask the adult who looks after Zoe to check them."),
    }),
    "night_jobs": (SECTIONS[2], {
        "ok": _ok("Last night's tidy-up finished."),
        "failed": _adult("Last night's tidy-up didn't finish. If it happens again tomorrow, ask the adult who looks after Zoe to "
                         "have a look."),
        "missing": _adult("Zoe's night-time tidy-up hasn't run for a couple of nights. Ask the adult who looks after Zoe to have "
                          "a look."),
        UNCHECKED: _adult("I couldn't check last night's tidy-up. Ask the adult who looks after Zoe to have a look."),
    }),
}

#: the order the page shows the checks in (sections in ``SECTIONS`` order, checks in this order inside each)
ORDER = tuple(OUTCOMES)


def enabled() -> bool:
    from typed_env import flag

    return bool(flag("ZOE_CHECK_PAGE"))


# ── shared inputs (one read per page load) ────────────────────────────────────────────────────────────────────────────────────

class _Ctx:
    """Per-request memo: the readiness report is built once and shared by the three voice checks."""

    def __init__(self) -> None:
        self._readiness: "Optional[asyncio.Task]" = None

    def readiness(self) -> "Awaitable[dict]":
        if self._readiness is None:
            self._readiness = asyncio.ensure_future(_readiness())
        return asyncio.shield(self._readiness)

    def close(self) -> None:
        if self._readiness is not None and not self._readiness.done():
            self._readiness.cancel()


async def _readiness() -> dict:
    """``main``'s own readiness report (brain / stt / tts). Read from the loaded app module, never imported: a router importing
    ``main`` would be circular, and the app is always loaded before any request reaches this."""
    app_main = sys.modules.get("main")
    build = getattr(app_main, "_build_readiness_report", None)
    if build is None:
        raise RuntimeError("readiness report unavailable")
    report = await build()
    return report if isinstance(report, dict) else {}


def _dep(report: dict, name: str) -> dict:
    d = (report.get("dependencies") or {}).get(name)
    if not isinstance(d, dict):
        raise RuntimeError("dependency missing from the readiness report")
    return d


# ── the checks: each returns an outcome KEY of its OUTCOMES entry ─────────────────────────────────────────────────────────────

async def check_brain(ctx: _Ctx) -> str:
    return "ok" if _dep(await ctx.readiness(), "brain").get("ok") else "down"


async def check_speech_recognition(ctx: _Ctx) -> str:
    return "ok" if _dep(await ctx.readiness(), "stt").get("ok") else "down"


async def check_speech_output(ctx: _Ctx) -> str:
    d = _dep(await ctx.readiness(), "tts")
    if not d.get("ok"):
        return "down"
    return "slow" if d.get("degraded") else "ok"


async def _probe_off_loop(name: str) -> str:
    """``self_model.probe`` re-reads its neutral JSON file on every call (blocking disk I/O), so it runs on a worker thread
    under its own short-lived loop, never on the server's event loop. Its own cache and timeout apply unchanged."""
    import self_model

    return await asyncio.to_thread(lambda: asyncio.run(self_model.probe(name)))


async def check_home_bridge(ctx: _Ctx) -> str:
    return "ok" if await _probe_off_loop("home") == "ok" else "down"


async def check_music(ctx: _Ctx) -> str:
    state = await _probe_off_loop("music")
    return state if state in ("ok", "asleep") else "down"


async def check_reminders(ctx: _Ctx) -> str:
    sched_mod = sys.modules.get("proactive.scheduler")   # never imported here: not loaded = never started
    sched = getattr(sched_mod, "_scheduler", None)
    return "ok" if sched is not None and bool(getattr(sched, "running", False)) else "down"


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _disk_key() -> str:
    du = shutil.disk_usage(str(_home()))
    free_fraction = du.free / du.total if du.total else 0.0
    return "low" if (free_fraction < DISK_MIN_FREE_FRACTION or du.free < DISK_MIN_FREE_BYTES) else "ok"


async def check_disk(ctx: _Ctx) -> str:
    return await asyncio.to_thread(_disk_key)


def backup_root() -> Path:
    from typed_env import flag

    root = str(flag("ZOE_BACKUP_DIR") or "").strip()
    return Path(root) if root else _home() / ".zoe-backups"


def _newest(folder: Path, name: str) -> float:
    """mtime of the newest file in ``folder`` whose WHOLE name matches ``name``; 0.0 when there is none."""
    newest = 0.0
    for p in folder.iterdir() if folder.is_dir() else ():
        if re.fullmatch(name, p.name):                     # not a weekly copy, a .partial or another database's dump
            try:
                newest = max(newest, p.stat().st_mtime)
            except OSError:
                continue
    return newest


def _backup_key(now: float) -> str:
    # Dumps are per database (<db>-<YYYYMMDD>-<HHMMSS>.dump.gz), so EVERY database needs its own recent dump: a failed later
    # database must not read "saved" because an earlier one wrote a fresh file. The memory store is a separate archive written by
    # a separate step (mempalace-<YYYYMMDD>-<HHMMSS>.tar.gz), so it is held to the same rule.
    root, stamp = backup_root(), r"-\d{8}-\d{6}"
    saved = [_newest(root / "postgres", re.escape(db) + stamp + r"\.dump\.gz") for db in BACKUP_DATABASES]
    saved.append(_newest(root / "mempalace", "mempalace" + stamp + r"\.tar\.gz"))
    if not all(saved):
        return "missing"
    return "old" if now - min(saved) > BACKUP_MAX_AGE_S else "ok"


async def check_backup(ctx: _Ctx) -> str:
    return await asyncio.to_thread(_backup_key, time.time())


def night_report_dir() -> Path:
    raw = os.environ.get("NIGHT_REPORT_DIR", "").strip()   # the night window's own setting (scripts/night/night_window.py NightCfg)
    return Path(raw) if raw else _home() / ".zoe" / "night-reports"


def _night_key(now: float) -> str:
    d = night_report_dir()
    files: "list[tuple[float, Path]]" = []
    if d.is_dir():
        for p in d.glob("*.json"):
            try:
                files.append((p.stat().st_mtime, p))
            except OSError:
                continue
    files.sort(key=lambda t: t[0], reverse=True)
    # Filter to real nights FIRST, newest first: a trial, rehearsal or sweep run is not "last night", and a pile of newer
    # non-night reports must not push a real one out of view. Reading stops once a file is past NIGHT_MAX_AGE_S (anything
    # older cannot be fresh either), which keeps the scan bounded.
    for mtime, p in files:
        if now - mtime > NIGHT_MAX_AGE_S:
            return "missing"
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("mode") != "night":
            continue
        return "ok" if rec.get("exit") == 0 else "failed"
    return "missing"


async def check_night_jobs(ctx: _Ctx) -> str:
    return await asyncio.to_thread(_night_key, time.time())


CHECKS: "dict[str, Callable[[_Ctx], Awaitable[str]]]" = {
    "brain": check_brain,
    "speech_recognition": check_speech_recognition,
    "speech_output": check_speech_output,
    "home_bridge": check_home_bridge,
    "music": check_music,
    "reminders": check_reminders,
    "disk": check_disk,
    "backup": check_backup,
    "night_jobs": check_night_jobs,
}


def row(check_id: str, key: str) -> dict:
    """The page row for one outcome. An unknown key is ``unchecked``: a check can never put its own words on the page."""
    section, outcomes = OUTCOMES[check_id]
    o = outcomes.get(key) or outcomes[UNCHECKED]
    return {"id": check_id, "section": section, "state": o.state, "sentence": o.sentence, "fix": o.fix}


async def _run_one(check_id: str, fn: "Callable[[_Ctx], Awaitable[str]]", ctx: _Ctx, timeout_s: float) -> dict:
    try:
        key = await asyncio.wait_for(fn(ctx), timeout_s)
    except asyncio.TimeoutError:
        logger.info("CHECK_ZOE check=%s result=timeout", check_id)
        key = UNCHECKED
    except Exception as exc:  # noqa: BLE001 - a failing check never fails the page; its message is never shown or logged
        logger.info("CHECK_ZOE check=%s result=error kind=%s", check_id, type(exc).__name__)
        key = UNCHECKED
    return row(check_id, key if isinstance(key, str) else UNCHECKED)


async def run_checks(*, timeout_s: float = CHECK_TIMEOUT_S, checks: "Optional[dict]" = None) -> dict:
    """Every check, concurrently, each under its own deadline. Never raises; the page always gets one row per check."""
    table = CHECKS if checks is None else checks
    ctx = _Ctx()
    try:
        rows = await asyncio.gather(*(_run_one(cid, table[cid], ctx, timeout_s) for cid in ORDER if cid in table))
    finally:
        ctx.close()
    attention = sum(1 for r in rows if r["state"] == ATTENTION)
    return {"sections": list(SECTIONS), "checks": list(rows), "attention": attention}
