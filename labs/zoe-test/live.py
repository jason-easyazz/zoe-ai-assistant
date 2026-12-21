"""The live side of Zoe's test: a small HTTP client for made-up users, plus the box guards.

Talks only to the local zoe-data API, as harness-minted synthetic users (``demo_ztest_<8 hex>``: the shape the
forget-synthetic route accepts and the traffic class labels ``harness``). It never reads a database, never drives a device,
never sets a timer or alarm, never sends a message. The service token is read in-process by the QA harness's own helper
(``samantha_bar.env_file_value``) and is never printed or written.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

BASE = os.environ.get("ZOE_TEST_BASE", "http://127.0.0.1:8000")
LIVE_ROOT = Path(os.environ.get("ZOE_TEST_LIVE_ROOT", str(Path.home() / "assistant")))
USER_RE = re.compile(r"^demo_ztest_[0-9a-f]{8}$")
LANE_LOCK = "/tmp/zoe-test-lane.lock"
HARNESS_LOCK = "/tmp/zoe-voice-harness.lock"
NIGHT_BUSY = Path.home() / "assistant/scripts/landing/night_busy.sh"
LIST_TYPES = ("shopping", "personal", "work", "bucket", "tasks")


def new_user() -> str:
    return "demo_ztest_" + secrets.token_hex(4)


def assert_user(uid: str) -> str:
    if not USER_RE.match(uid or ""):
        raise ValueError("refusing an id this runner did not mint")
    return uid


def _token() -> str:
    sys.path.insert(0, str(LIVE_ROOT / "scripts/perf"))
    import samantha_bar as sb  # the harness's own token reader; value never leaves this process
    return sb.env_file_value(LIVE_ROOT / "services/zoe-data", "ZOE_INTERNAL_TOKEN")


# ── box guards ──────────────────────────────────────────────────────────────────────────────────────────────────────

def busy(kind: str) -> bool:
    """night_busy.sh <kind>: exit 0 means busy."""
    try:
        return subprocess.run(["bash", str(NIGHT_BUSY), kind], capture_output=True, timeout=30).returncode == 0
    except Exception:
        return True   # cannot tell = busy


def mem_available_mb() -> int:
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable"):
            return int(line.split()[1]) // 1024
    return 0


def dreaming_active() -> bool:
    r = subprocess.run(["systemctl", "--user", "is-active", "zoe-dreaming.service"], capture_output=True, text=True)
    return r.stdout.strip() in ("active", "activating", "reloading")


#: the QA harness's memory floor; a turn never starts below it
MIN_MEM_MB = int(os.environ.get("ZOE_TEST_MIN_MEM_MB", "1200"))
HARD_STOP = dt.time(4, 15)
PAUSE_FROM = dt.time(2, 25)
RESUME_EARLIEST = dt.time(2, 31)
OVERLAP = (dt.time(2, 25), dt.time(3, 15))   # backup 02:30, export 02:40, dreaming 02:30 on the live brain


def past_hard_stop(now: dt.datetime | None = None) -> bool:
    t = (now or dt.datetime.now()).time()
    return HARD_STOP <= t < dt.time(7, 0)


def overlap_possible(now: dt.datetime | None = None) -> bool:
    t = (now or dt.datetime.now()).time()
    return OVERLAP[0] <= t < OVERLAP[1]


def wait_for_quiet(log=print) -> bool:
    """Block until a case may start. False = the hard stop is reached (stop the run)."""
    while True:
        now = dt.datetime.now()
        if past_hard_stop(now):
            return False
        t = now.time()
        if PAUSE_FROM <= t < RESUME_EARLIEST:
            log("pause: overnight backup/dreaming window; waiting 60s")
            time.sleep(60)
            continue
        if RESUME_EARLIEST <= t < HARD_STOP and dreaming_active():
            log("pause: zoe-dreaming.service active; waiting 60s")
            time.sleep(60)
            while dreaming_active():
                time.sleep(60)
            time.sleep(60)
            continue
        if busy("voice") or busy("test"):
            log("box busy (night_busy voice/test); waiting 60s")
            time.sleep(60)
            continue
        if subprocess.run(["pgrep", "-f", r"[v]oice_regression_probe\.py|[m]easure_voice\.py|[m]easure_tts\.py"],
                          capture_output=True).returncode == 0:
            log("voice probe running; waiting 60s")
            time.sleep(60)
            continue
        if mem_available_mb() < MIN_MEM_MB:
            log(f"MemAvailable < {MIN_MEM_MB} MiB; waiting 30s")
            time.sleep(30)
            continue
        return True


@contextlib.contextmanager
def lane_lock() -> Iterator[None]:
    with open(LANE_LOCK, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


@contextlib.contextmanager
def turn_guard() -> Iterator[None]:
    """One chat turn, yielded to the voice probe exactly as the QA harness does (quiet_for_probe.chat_turn when present),
    under the shared harness lock."""
    try:
        sys.path.insert(0, str(LIVE_ROOT / "scripts/landing"))
        from quiet_for_probe import chat_turn  # type: ignore
    except Exception:
        chat_turn = None
    with contextlib.ExitStack() as st:
        if chat_turn is not None:
            st.enter_context(chat_turn(announce=lambda m: None))
        lf = st.enter_context(open(HARNESS_LOCK, "a"))
        fcntl.flock(lf, fcntl.LOCK_EX)
        yield


# ── the client ──────────────────────────────────────────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, token: str | None = None):
        self.token = token if token is not None else _token()
        self.nonce = secrets.token_hex(3)

    def _req(self, method: str, path: str, user: str | None, body: dict | None = None,
             timeout: float = 60) -> tuple[int, Any]:
        h = {"Content-Type": "application/json", "X-Internal-Token": self.token, "X-Zoe-Traffic-Class": "harness"}
        if user:
            h["X-Zoe-User-Id"] = assert_user(user)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            return e.code, None
        except Exception as e:  # noqa: BLE001
            return 0, {"_error": type(e).__name__}

    def chat(self, user: str, session_tag: str, message: str) -> dict[str, Any]:
        sid = f"demo-zt-{session_tag}-{self.nonce}"
        t0 = time.monotonic()
        with turn_guard():
            t_start = time.monotonic()
            code, body = self._req("POST", "/api/chat/?stream=false", user,
                                   {"message": message, "session_id": sid, "stream": False}, timeout=240)
        reply = (body or {}).get("response") or "" if isinstance(body, dict) else ""
        err = None if code == 200 and reply else (f"HTTP {code}" if code != 200 else "empty reply")
        return {"reply": reply, "error": err, "ms": int((time.monotonic() - t_start) * 1000),
                "wait_ms": int((t_start - t0) * 1000), "session": sid, "at": dt.datetime.now().isoformat(timespec="seconds"),
                "overlap_possible": overlap_possible()}

    # memory
    def capture_status(self, user: str) -> dict | None:
        q = urllib.parse.urlencode({"user_id": assert_user(user)})
        code, body = self._req("GET", f"/api/memories/capture-status?{q}", None)
        return body if code == 200 and isinstance(body, dict) and "completed" in body else None

    def wait_captured(self, user: str, before: dict | None, timeout_s: float = 240) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s:
            st = self.capture_status(user)
            if st and before is not None and st["completed"] > before["completed"] and not st.get("in_flight") \
                    and not st.get("queued"):
                return True
            if st and before is None and not st.get("in_flight") and not st.get("queued"):
                return True
            time.sleep(3)
        return False

    def drain(self, user: str, timeout_s: float = 240) -> bool:
        t0, last, stable = time.monotonic(), None, 0
        while time.monotonic() - t0 < timeout_s:
            c = self.capture_status(user) or {}
            key = (c.get("completed"), c.get("in_flight"), c.get("queued"))
            if c and not c.get("in_flight") and not c.get("queued") and key == last:
                stable += 1
                if stable >= 2:
                    return True
            else:
                stable = 0
            last = key
            time.sleep(4)
        return False

    def packet(self, user: str, message: str) -> str | None:
        q = urllib.parse.urlencode({"user_id": assert_user(user), "message": message[:900], "limit": 40})
        code, body = self._req("GET", f"/api/memories/for-prompt?{q}", None)
        return str((body or {}).get("packet") or "") if code == 200 else None

    def memory_texts(self, user: str, query: str, extra: str | None = None) -> str | None:
        """Everything the API exposes about this user's memory for one query. None when any read failed (a failed read
        is never 'nothing found')."""
        # The member-facing search and list endpoints answer 403 to a made-up user (no account; measured 2026-12-21), so
        # what the API exposes for one is the internal recall packet: read for the query, for the person's name, and
        # with an empty message (the general packet).
        parts = []
        for q in dict.fromkeys((query, extra or query, "")):
            pk = self.packet(user, q)
            if pk is None:
                return None
            parts.append(pk)
        return "\n".join(parts)

    def forget_synthetic(self, user: str) -> int | None:
        code, body = self._req("POST", f"/api/memories/users/{assert_user(user)}/forget-synthetic", None, {}, timeout=120)
        return int((body or {}).get("removed") or 0) if code == 200 else None

    # stores
    def list_items(self, user: str) -> list[dict] | None:
        out = []
        for lt in LIST_TYPES:
            code, body = self._req("GET", f"/api/lists/{lt}", user)
            if code != 200:
                return None
            rows = body.get("lists", []) if isinstance(body, dict) else (body or [])
            for lst in rows:
                if lst.get("user_id") != user:
                    continue
                c2, b2 = self._req("GET", f"/api/lists/{lt}/{lst['id']}/items", user)
                items = b2.get("items", []) if isinstance(b2, dict) else (b2 or [])
                out.append({"type": lt, "list_id": lst["id"], "name": lst.get("name"), "items": items})
        return out

    def reminders(self, user: str) -> list[dict] | None:
        code, body = self._req("GET", "/api/reminders/?limit=500", user)
        return (body or {}).get("reminders", []) if code == 200 else None

    def notes(self, user: str) -> list[dict] | None:
        code, body = self._req("GET", "/api/notes/?limit=500", user)
        return (body or {}).get("notes", []) if code == 200 else None

    def events(self, user: str, start: str = "2026-12-01", end: str = "2028-12-31") -> list[dict] | None:
        code, body = self._req("GET", f"/api/calendar/events?start_date={start}&end_date={end}", user)
        if code != 200:
            return None
        return [e for e in (body or {}).get("events", []) if e.get("user_id") == user or e.get("created_by") == user]

    def household_snapshot(self, user: str) -> set[str] | None:
        """Ids of every list item and calendar event this user can SEE (household-shared ones included). A made-up user
        can write to the family list and calendar but cannot delete there (measured 2026-12-21), so the runner diffs this
        before and after each case and halts on anything new. None when a read failed."""
        ids: set[str] = set()
        for lt in LIST_TYPES:
            code, body = self._req("GET", f"/api/lists/{lt}", user)
            if code != 200:
                return None
            for lst in (body.get("lists", []) if isinstance(body, dict) else (body or [])):
                c2, b2 = self._req("GET", f"/api/lists/{lt}/{lst['id']}/items", user)
                if c2 != 200:
                    return None
                ids |= {f"item:{it.get('id')}" for it in (b2.get("items", []) if isinstance(b2, dict) else (b2 or []))}
        code, body = self._req("GET", "/api/calendar/events?start_date=2026-01-01&end_date=2028-12-31", user)
        if code != 200:
            return None
        ids |= {f"event:{e.get('id')}" for e in (body or {}).get("events", [])}
        return ids

    def wipe_stores(self, user: str) -> dict[str, Any]:
        """Delete every list, item, reminder, note and event THIS user owns (read back by owner id). Returns what was
        deleted and what is left; anything left is reported, never hidden."""
        done = {"items": 0, "lists": 0, "reminders": 0, "notes": 0, "events": 0}
        for lst in self.list_items(user) or []:
            for it in lst["items"]:
                if self._req("DELETE", f"/api/lists/{lst['type']}/{lst['list_id']}/items/{it['id']}", user)[0] == 200:
                    done["items"] += 1
            if self._req("DELETE", f"/api/lists/{lst['type']}/{lst['list_id']}", user)[0] == 200:
                done["lists"] += 1
        for r in self.reminders(user) or []:
            if self._req("DELETE", f"/api/reminders/{r['id']}", user)[0] == 200:
                done["reminders"] += 1
        for n in self.notes(user) or []:
            if self._req("DELETE", f"/api/notes/{n['id']}", user)[0] == 200:
                done["notes"] += 1
        for e in self.events(user) or []:
            if self._req("DELETE", f"/api/calendar/events/{e['id']}", user)[0] == 200:
                done["events"] += 1
        return done

    def leftovers(self, user: str) -> dict[str, Any]:
        li = self.list_items(user)
        rem, no, ev = self.reminders(user), self.notes(user), self.events(user)
        return {"list_items": None if li is None else sum(len(x["items"]) for x in li),
                "lists": None if li is None else len(li),
                "reminders": None if rem is None else len(rem), "notes": None if no is None else len(no),
                "events": None if ev is None else len(ev), "memory_rows_removed_on_second_forget": self.forget_synthetic(user)}
