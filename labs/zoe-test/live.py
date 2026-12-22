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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from halts import HaltRun, HouseholdWriteSuspected, UnjudgeableReply  # noqa: E402
import checks  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

BASE = os.environ.get("ZTEST_BASE", "http://127.0.0.1:8000")
LIVE_ROOT = Path(os.environ.get("ZTEST_LIVE_ROOT", str(Path.home() / "assistant")))
USER_RE = re.compile(r"^demo_ztest_[0-9a-f]{8}$")
LANE_LOCK = "/tmp/zoe-test-lane.lock"
HARNESS_LOCK = "/tmp/zoe-voice-harness.lock"
NIGHT_BUSY = Path.home() / "assistant/scripts/landing/night_busy.sh"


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
    except HaltRun:
        raise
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
def _min_mem_mb() -> int:
    """ZTEST_MIN_MEM_MB as a number; any other value falls back to the default (and is never echoed)."""
    raw = os.environ.get("ZTEST_MIN_MEM_MB", "1200")
    return int(raw) if raw.isdigit() and 0 < int(raw) < 100000 else 1200


MIN_MEM_MB = _min_mem_mb()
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
    except HaltRun:
        raise
    except Exception:
        chat_turn = None
    with contextlib.ExitStack() as st:
        if chat_turn is not None:
            st.enter_context(chat_turn(announce=lambda m: None))
        lf = st.enter_context(open(HARNESS_LOCK, "a"))
        fcntl.flock(lf, fcntl.LOCK_EX)
        yield


# ── the client ──────────────────────────────────────────────────────────────────────────────────────────────────────

def fallback_markers() -> list[str]:
    """Zoe's own canned failure texts, read as DATA from the live checkout's voice_phrases.json (no import of
    zoe-data); a missing or unreadable file adds nothing (checks.CANNED_FAILURES still applies)."""
    try:
        phrases = json.loads((LIVE_ROOT / "services/zoe-data/voice_phrases.json").read_text(encoding="utf-8"))["phrases"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    out: list[str] = []
    for entry in phrases.values():
        if isinstance(entry, dict) and entry.get("brain_fallback"):
            out.extend(str(v) for v in entry.get("variants") or () if str(v).strip())
    return out


#: a body that arrived but could not be parsed as JSON (kept distinct from "no body", so the edge can judge it)
UNPARSEABLE = object()


def _parse(raw: str) -> Any:
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return UNPARSEABLE


def http_transport(method: str, url: str, headers: dict, data: bytes | None, timeout: float) -> tuple[int, Any]:
    """The real edge: one HTTP request. Returns (status, parsed body | UNPARSEABLE | None). An HTTP error that carries a
    body returns that body too (it can still signal a write); a transport failure with no body returns (0, None)."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, _parse(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = ""
        return e.code, (_parse(raw) if raw.strip() else None)
    except HaltRun:
        raise
    except Exception:  # noqa: BLE001
        return 0, None


#: HARD-CODED LIVE GATE (not a setting): live runs are refused until the test can delete its own conversations. Each
#: turn's chat session is owned by the shared 'guest' account, so sealed case text would stay in stored conversations
#: the tested brain can read later (it exposed the sealed set once, 2026-12-21). Removing this constant is a code change
#: that must come with the runner deleting its own sessions and proving 0 left.
LIVE_RUNS_WAIT_FOR = "#3125"
LIVE_REFUSED_MESSAGE = (f"live runs wait for {LIVE_RUNS_WAIT_FOR}: the test cannot yet delete its own conversations "
                        "(nothing was sent)")


class LiveRunsRefused(HaltRun):
    exit_code = 6
    reason = "live_gate"


#: every field of a response body that can carry an action or a tool trace; the tripwire reads all of them
ACTION_FIELDS = ("ui_commands", "ui_components", "actions", "tool_calls", "tools", "ui")


def _action_names(body: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(body, dict):
        return names
    for f in ACTION_FIELDS:
        v = body.get(f)
        for a in (v if isinstance(v, list) else [v] if v else []):
            if isinstance(a, dict):
                names += [str(a.get(k)) for k in ("command", "component", "name", "type", "tool", "action") if a.get(k)]
            elif isinstance(a, str):
                names.append(a)
    return names


@dataclass(frozen=True)
class TurnResult:
    """A chat turn's result. Built ONLY by Client.chat, AFTER the household-write tripwire has judged the whole raw
    response (reply text and every action field): holding a TurnResult means the response was judged. There is no
    field for the raw body."""
    reply: str
    ui: tuple
    error: str | None
    ms: int
    wait_ms: int
    session: str
    at: str
    overlap_possible: bool


class Client:
    """Every request the test makes goes through ``_req`` and its ``transport``. It reaches only: ``POST /api/chat/`` as the
    made-up user, and that same user's own memory (capture status, recall packet, forget-synthetic). The runner itself
    never reads or writes a list, the calendar, notes, reminders, the chat session list or any other member's data. A
    chat turn does leave chat rows the test cannot delete; ``sent_sessions`` counts them for the scorecard."""

    def __init__(self, token: str | None = None, transport=http_transport, sleep=time.sleep):
        if transport is http_transport or transport is None:
            # the gate sits on the REAL client: only an injected (fake) transport can build a Client
            raise LiveRunsRefused(LIVE_REFUSED_MESSAGE)
        self.token = token if token is not None else _token()
        self.nonce = secrets.token_hex(3)
        self._transport, self.sleep = transport, sleep
        self.sent_sessions: dict[str, set[str]] = {}
        self.fallback_markers = fallback_markers()

    def _req(self, method: str, path: str, user: str | None, body: dict | None = None,
             timeout: float = 60) -> tuple[int, Any]:
        """THE CHOKE POINT: the only caller of the transport. Every response, of every endpoint and every status (an
        error with a body included), has its action fields judged here BEFORE anything else reads it; a write-shaped
        action raises HouseholdWriteSuspected. Private: callers get only what the public methods return."""
        h = {"Content-Type": "application/json", "X-Internal-Token": self.token, "X-Zoe-Traffic-Class": "harness"}
        if user:
            h["X-Zoe-User-Id"] = assert_user(user)
        data = json.dumps(body).encode() if body is not None else None
        code, resp = self._transport(method, BASE + path, h, data, timeout)
        signal = checks.household_write_signal("", _action_names(resp))
        if signal:
            raise HouseholdWriteSuspected(signal)
        return code, resp

    def chat(self, user: str, session_tag: str, message: str) -> TurnResult:
        sid = f"demo-zt-{session_tag}-{self.nonce}"
        self.sent_sessions.setdefault(assert_user(user), set()).add(sid)
        t0 = time.monotonic()
        with turn_guard():
            t_start = time.monotonic()
            code, body = self._req("POST", "/api/chat/?stream=false", user,
                                   {"message": message, "session_id": sid, "stream": False}, timeout=240)
        # _req has judged every action field. Now the reply TEXT, still before any empty / error / status check:
        if 200 <= code < 300 and body is UNPARSEABLE:
            raise UnjudgeableReply("a 2xx chat body that is not JSON")       # cannot prove no write
        reply = body.get("response") if isinstance(body, dict) else None
        if reply is not None and not isinstance(reply, str):
            if 200 <= code < 300:
                raise UnjudgeableReply("a 2xx chat reply that is not text")
            reply = None
        signal = checks.household_write_signal(reply or "", ())
        if signal:
            raise HouseholdWriteSuspected(signal)
        if 200 <= code < 300 and not isinstance(body, dict):
            raise UnjudgeableReply("a 2xx chat body that is not an object")
        reply = reply or ""
        err = None if code == 200 and reply else (f"HTTP {code}" if code != 200 else "empty reply")
        return TurnResult(reply=reply, ui=tuple(_action_names(body)), error=err,
                          ms=int((time.monotonic() - t_start) * 1000), wait_ms=int((t_start - t0) * 1000), session=sid,
                          at=dt.datetime.now().isoformat(timespec="seconds"), overlap_possible=overlap_possible())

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
            self.sleep(3)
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
            self.sleep(4)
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
