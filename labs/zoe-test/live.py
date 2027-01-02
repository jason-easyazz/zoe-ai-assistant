"""The live side of Zoe's test: a small HTTP client for made-up users, plus the box guards.

Talks only to the local zoe-data API, as harness-minted synthetic users (``demo_ztest_<8 hex>``: the shape the
forget-synthetic route accepts and the traffic class labels ``harness``), and only on the routes of ``ROUTES``, as an id this
client minted itself. It never reads a database, never drives a device, never sets a timer or alarm, never sends a
message. The service token is read in-process by the QA harness's own helper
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
from collections import Counter
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from halts import HaltRun, HouseholdWriteSuspected, UnjudgeableReply, catch_unexpected  # noqa: E402
import checks  # noqa: E402
import household  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

BASE = os.environ.get("ZTEST_BASE", "http://127.0.0.1:8000")
LIVE_ROOT = Path(os.environ.get("ZTEST_LIVE_ROOT", str(Path.home() / "assistant")))
USER_RE = re.compile(r"^demo_ztest_[0-9a-f]{8}$")
LANE_LOCK = "/tmp/zoe-test-lane.lock"
DEPLOY_LOCK = "/tmp/zoe-deploy.lock"          # held by deploy_live.sh and the CD runner while they move the live tree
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


# ── the one writer ──────────────────────────────────────────────────────────────────────────────────────────────────

#: the streams a write to has failed this process ("stdout" / "stderr"); the run records them (`output_failed`)
OUTPUT_FAILED: list[str] = []


def say(*parts: Any, err: bool = False, sep: str = " ", end: str = "\n", flush: bool = True) -> None:
    """THE one way the instrument writes to stdout / stderr. It never raises: a closed or broken stream (a closed pipe,
    a closed file) is remembered in OUTPUT_FAILED and that stream is pointed at the null device, so nothing later
    (not even the interpreter's own flush at exit) fails on it. tests/test_except_halts.py flags any other print or
    stream write in the runner and the live client."""
    name = "stderr" if err else "stdout"
    stream = getattr(sys, name)
    try:
        stream.write(sep.join(str(p) for p in parts) + end)
        if flush:
            stream.flush()
    except (OSError, ValueError, AttributeError, TypeError):
        if name not in OUTPUT_FAILED:
            OUTPUT_FAILED.append(name)
        _silence(name)


def _silence(name: str) -> None:
    """Point a failed stream at the null device: its file descriptor when it still has one (so the buffered bytes
    flush harmlessly at exit), else the Python object."""
    try:
        fd = getattr(sys, name).fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, fd)
        os.close(null)
    except (OSError, ValueError, AttributeError, TypeError):
        try:
            setattr(sys, name, open(os.devnull, "w"))
        except OSError:
            pass


# ── box guards ──────────────────────────────────────────────────────────────────────────────────────────────────────

def busy(kind: str) -> bool:
    """night_busy.sh <kind>: exit 0 means busy."""
    with catch_unexpected():
        return subprocess.run(["bash", str(NIGHT_BUSY), kind], capture_output=True, timeout=30).returncode == 0
    return True   # cannot tell = busy


def deploy_running() -> bool:
    """True while a deploy holds /tmp/zoe-deploy.lock (a shared try-lock that fails while it is held exclusively). An
    unreadable lock counts as running (fail closed). Never blocks, and never CREATES the lock file: a lock file that
    does not exist is held by no deploy (read-only, so `run --plan` may call it)."""
    if not os.path.exists(DEPLOY_LOCK):
        return False
    try:
        with open(DEPLOY_LOCK, "r") as lf:
            try:
                fcntl.flock(lf, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lf, fcntl.LOCK_UN)
            return False
    except OSError:
        return True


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
RESUME_EARLIEST = dt.time(3, 15)   # the whole backup / export / dreaming overlap (OVERLAP below), not just its start
OVERLAP = (dt.time(2, 25), dt.time(3, 15))   # backup 02:30, export 02:40, dreaming 02:30 on the live brain


def local_now() -> dt.datetime:
    """The box's LOCAL wall-clock time (naive, in the box's own timezone, TZ / /etc/localtime), never UTC: every window
    below is in local time."""
    return dt.datetime.now()


def probe_running() -> bool:
    return subprocess.run(["pgrep", "-f", r"[v]oice_regression_probe\.py|[m]easure_voice\.py|[m]easure_tts\.py"],
                          capture_output=True).returncode == 0


def overlap_possible(now: dt.datetime | None = None) -> bool:
    t = (now or local_now()).time()
    return OVERLAP[0] <= t < OVERLAP[1]


#: what wait_for_quiet reads, by name; a test injects every one of them (tests/conftest.py makes these raise)
DEFAULT_PROBES: dict[str, Any] = {
    "clock": local_now, "sleep": time.sleep, "night_busy_voice": lambda: busy("voice"),
    "night_busy_test": lambda: busy("test"), "voice_probe": probe_running, "deploy_lock": deploy_running,
    "dreaming": dreaming_active, "memory_mb": mem_available_mb,
}


@dataclass(frozen=True)
class Quiet:
    """One condition a case waits on. `stops`: the run stops instead of waiting (the hard stop, reason
    live_hard_stop). `held(t, probes)` with t the local time of day."""
    name: str
    stops: bool
    pause_s: int
    describe: str
    held: Any
    until: str | None = None             # the local time it ends, when it is a time window (for `run --plan`)


#: THE registry of box conditions: wait_for_quiet iterates exactly this, `run --plan` prints exactly this, and
#: tests/test_quiet_waits.py fails for a condition without its own test. Checked in this order every round.
QUIET = (
    Quiet("hard_stop", True, 0, f"the hard stop {HARD_STOP:%H:%M}-07:00 local (the run stops: live_hard_stop)",
          lambda t, p: HARD_STOP <= t < dt.time(7, 0), "07:00"),
    Quiet("overnight_overlap", False, 60,
          f"the overnight backup / export / dreaming overlap {PAUSE_FROM:%H:%M}-{RESUME_EARLIEST:%H:%M} local",
          lambda t, p: PAUSE_FROM <= t < RESUME_EARLIEST, f"{RESUME_EARLIEST:%H:%M}"),
    Quiet("dreaming", False, 60, "zoe-dreaming.service active", lambda t, p: p["dreaming"]()),
    Quiet("night_busy_voice", False, 60, "night_busy.sh voice says pause", lambda t, p: p["night_busy_voice"]()),
    Quiet("night_busy_test", False, 60, "night_busy.sh test says pause", lambda t, p: p["night_busy_test"]()),
    Quiet("voice_probe", False, 60, "a voice probe is running", lambda t, p: p["voice_probe"]()),
    Quiet("deploy_lock", False, 60, f"a deploy holds {DEPLOY_LOCK}", lambda t, p: p["deploy_lock"]()),
    Quiet("memory_floor", False, 30, "MemAvailable is under the memory floor (ZTEST_MIN_MEM_MB, default 1200 MiB)",
          lambda t, p: p["memory_mb"]() < MIN_MEM_MB),
)
HARD_STOP_CODE = "live_hard_stop"


def wait_for_quiet(log=say, probes: dict | None = None) -> bool:
    """Block until a case may start: every round, the FIRST held condition of QUIET is waited on (its pause, then a
    re-check of all of them). True = may start; False = the hard stop (HARD_STOP_CODE). `probes` replaces any of
    DEFAULT_PROBES (tests); defaults unchanged."""
    p = {**DEFAULT_PROBES, **(probes or {})}
    while True:
        t = p["clock"]().time()
        held = next((c for c in QUIET if c.held(t, p)), None)
        if held is None:
            return True
        if held.stops:
            return False
        log(f"pause: {held.describe}; waiting {held.pause_s}s")
        p["sleep"](held.pause_s)


def quiet_now(probes: dict | None = None) -> list[dict[str, Any]]:
    """Every QUIET condition evaluated ONCE, now, with the same probes wait_for_quiet reads (read-only: nothing is
    sent, created or waited on). Each row: name, state ("held" / "clear" / "unknown": its probe raised, which a run
    would not survive either, so `run --plan` reports it as unknown), stops, until. For `run --plan`."""
    p = {**DEFAULT_PROBES, **(probes or {})}
    t = p["clock"]().time()
    rows = []
    for c in QUIET:
        state = "unknown"                        # a probe that cannot be read is reported as unknown, never clear
        with catch_unexpected():
            state = "held" if c.held(t, p) else "clear"
        rows.append({"name": c.name, "state": state, "stops": c.stops, "until": c.until})
    return rows


def start_verdict(rows: list[dict[str, Any]] | None) -> str:
    """The one line `run --plan` prints for a run started NOW: the first held stop refuses (with its end time);
    otherwise every held or unknown waiting rule is named; otherwise it would start."""
    if rows is None:
        return "if started now: box rules not read"
    stop = next((r for r in rows if r["stops"] and r["state"] != "clear"), None)
    if stop is not None:
        until = f" until {stop['until']}" if stop.get("until") and stop["state"] == "held" else ""
        how = "REFUSED by" if stop["state"] == "held" else "REFUSED (could not read)"
        return f"if started now: {how} {stop['name']}{until}"
    waits = [r for r in rows if not r["stops"] and r["state"] != "clear"]
    if waits:
        return "if started now: would wait on " + ", ".join(
            r["name"] + (f" until {r['until']}" if r.get("until") and r["state"] == "held" else "")
            + (" (could not read)" if r["state"] == "unknown" else "") for r in waits)
    return "if started now: would start"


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
    chat_turn = None
    with catch_unexpected():
        sys.path.insert(0, str(LIVE_ROOT / "scripts/landing"))
        from quiet_for_probe import chat_turn  # type: ignore  # noqa: F811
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


class Unparseable:
    """A body that arrived but could not be parsed as JSON (kept distinct from "no body", so the edge can judge it).
    It carries the raw text for the PRIVATE transcript only (`raw`); nothing else reads it."""
    __slots__ = ("raw",)

    def __init__(self, raw: str = "") -> None:
        self.raw = raw


#: the unparseable body with no text kept (a fake's, or one read before the raw text was kept)
UNPARSEABLE = Unparseable()
#: how much of an unparseable body the private transcript keeps (characters)
RAW_BODY_CAP = 4096


def _parse(raw: str) -> Any:
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return Unparseable(raw)


def http_transport(method: str, url: str, headers: dict, data: bytes | None, timeout: float) -> tuple[int, Any]:
    """The real edge: one HTTP request. Returns (status, parsed body | Unparseable | None). An HTTP error that carries a
    body returns that body too (it can still signal a write); a transport failure with no body returns (0, None)."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with catch_unexpected():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, _parse(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raw = ""
            with catch_unexpected():
                raw = e.read().decode("utf-8", "replace")
            return e.code, (_parse(raw) if raw.strip() else None)
    return 0, None


#: THE ONE LINE THAT OPENS LIVE RUNS. While False the real HTTP client refuses to be built (`run` exits 6 before any
#: user or request). Opened 2026-12-22, once the conversation routes were owner-scoped (#3126), reached only through a
#: verified handle (#3136) and provisioned the caller's row (#3138), and the preflight passed against the REAL routes
#: (services/zoe-data/tests/test_zoe_test_preflight_postgres.py). Every run still needs the manual off switch absent and
#: a passing `preflight` before any live turn. Closing again is this one line.
LIVE_RUNS_OPEN = True
#: THE ONE LINE THAT OPENS WRITE CASES (household.KINDS), on top of everything above. False until the service erases a
#: made-up user's own household rows (HOUSEHOLD.md, follow-up 1); opened only in its own reviewed PR, never a setting.
HOUSEHOLD_WRITES_OPEN = False
#: The manual off switch: while this file exists, live runs are refused, whatever LIVE_RUNS_OPEN says. It is checked
#: when the client is built, by the preflight, and again before every case.
OFF_SWITCH = Path.home() / ".zoe/zoe-test/LIVE_OFF"


class LiveRunsRefused(HaltRun):
    """Live runs refused before any live turn. `reason` is a code from runner.REASONS: live_gate_closed,
    live_off_switch, live_probe_error, sessions_not_owner_scoped, cleanup_self_test_failed."""
    exit_code = 6
    reason = "live_gate"

    def __init__(self, *args, reason: str = "live_gate") -> None:
        super().__init__(*(args or (reason,)))
        self.reason = reason


class RequestRefused(HaltRun):
    """The runner tried a request outside `ROUTES`, or as an id it did not mint itself. Nothing was sent."""
    exit_code = 7
    reason = "request_not_allowed"

    def __init__(self, *args, reason: str = "request_not_allowed") -> None:
        super().__init__(*(args or (reason,)))
        self.reason = reason


def off_switch_set() -> bool:
    try:
        return OFF_SWITCH.exists()
    except OSError:
        return True             # cannot tell = off (fail closed)


def gate_refusal() -> str | None:
    """Why the REAL client may not be built, as a reason code; None when it may."""
    if off_switch_set():
        return "live_off_switch"
    if not LIVE_RUNS_OPEN:
        return "live_gate_closed"
    return None


#: a conversation id the runner may name in a path: its own turns' ids (demo-zt-...) and the server's (web_...)
SID = r"[A-Za-z0-9_-]{1,96}"
#: EVERY request the runner may send: (method, path pattern, where the acting id is). Anything else is refused before it
#: is sent (RequestRefused). Every route acts as ONE id, and that id must be one this client minted (`Client.own`).
#: The only DELETE is the runner deleting a conversation of its own made-up user, by an id that user's own listing
#: returned. That is not a household write: the route, the method, the acting id and the conversation id are all pinned.
#: The tripwire judges every RESPONSE as before; this table judges every REQUEST.
ROUTES = (
    ("POST", r"/api/chat/", "header"),                                      # a turn
    ("GET", r"/api/memories/capture-status", "query"),
    ("GET", r"/api/memories/for-prompt", "query"),
    ("POST", r"/api/memories/users/(?P<uid>[^/]+)/forget-synthetic", "path"),
    ("GET", r"/api/chat/sessions/", "header"),                             # list own conversations
    ("DELETE", rf"/api/chat/sessions/(?P<sid>{SID})", "header"),           # delete an own, listed conversation
    ("POST", r"/api/chat/sessions/", "header"),                            # preflight: create one
    ("POST", rf"/api/chat/sessions/(?P<sid>{SID})/messages/", "header"),   # preflight: put a marker in it
    ("GET", rf"/api/chat/sessions/(?P<sid>{SID})/messages/", "header"),    # preflight: try to read it
)
_ROUTES = tuple((m, p, re.compile("^" + p + "$"), where) for m, p, where in ROUTES)


def match_route(method: str, path: str):
    """THE route matcher (the allow-list's own): (template, match, where) of the ROUTES entry a request hits, or None.
    `template` is the entry's path pattern exactly as written in ROUTES."""
    u = urllib.parse.urlsplit(path)
    for m, tpl, rx, where in _ROUTES:
        hit = rx.match(u.path)
        if m == method and hit:
            return tpl, hit, where
    return None


#: every field of a response body that can carry an action or a tool trace; the tripwire reads all of them
ACTION_FIELDS = ("ui_commands", "ui_components", "actions", "tool_calls", "tools", "ui")


def _action_hit(body: Any) -> dict | None:
    """The CODES of the first write-shaped action in a response: the ACTION_FIELDS field it came in and the WRITE_UI
    entry it matched (both table entries, never the action's own text); None when there is none."""
    if not isinstance(body, dict):
        return None
    for f in ACTION_FIELDS:
        for name in _action_names({f: body.get(f)}):
            hit = next((w for w in checks.WRITE_UI if w in str(name).lower()), None)
            if hit:
                return {"rule_branch": "action_field", "action_field": f, "action": hit}
    return None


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
    #: the tripwire could not classify the reply (neither a write claim nor an acknowledgement of the taught fact):
    #: the case is recorded unmeasured (reply_unclassified), never scored; its cleanup's state signal decides the run
    unsure: bool = False
    #: why it was unsure, as a code (checks.UNSURE_REASONS), never the reply's words
    unsure_reason: str | None = None


def count(v: Any) -> int | None:
    """A service count, VALIDATED: an int (not a bool), 0 or more; anything else (missing, None, float, str, negative,
    bool) is None, which every caller treats as unreadable. The one way a count is read from a reply."""
    return v if type(v) is int and v >= 0 else None


@dataclass(frozen=True)
class CaptureStatus:
    """A made-up user's memory-capture status, built ONLY by Client.capture_status after every field validated.
    The service's real reply (routers/memories.py memory_capture_status, from memory_capture_stats.snapshot) carries
    started / completed / failed / last_completed_at and in_flight = max(0, started - completed); there is NO queue
    field. `started` is incremented by the post-turn capture task before any early return (after two synchronous,
    non-awaiting observers), `completed` in its finally; only a chat turn schedules that task. Idle: nothing in flight
    (started == completed). Settled (runner.settle_capture): one read for a user that never sent a turn and reads
    0 / 0; otherwise two equal idle reads 4 s apart, which also covers the short window between a turn's reply and its
    capture task (or a follow-up task) starting: scheduled, not yet counted."""
    started: int
    completed: int
    in_flight: int

    @property
    def idle(self) -> bool:
        return self.in_flight == 0 and self.started == self.completed

    @property
    def key(self) -> tuple:
        return (self.started, self.completed, self.in_flight)


class Client:
    """Every request the test makes goes through ``_req`` and its ``transport``, and only on ``ROUTES``, acting as an id
    this client minted (``new_user``). It reaches only the made-up user's own turns, own memory (capture status, recall
    packet, forget-synthetic) and own conversations (list, delete; the preflight also creates, fills and cross-reads
    one). The runner itself never reads or writes a list, the calendar, notes, reminders or any member's data."""

    def __init__(self, token: str | None = None, transport=http_transport, sleep=None,
                 preflight: bool = False):
        real = transport is http_transport or transport is None
        if real:
            # the gate sits on the REAL client: closed (or switched off), it cannot be built at all
            refused = gate_refusal()
            if refused:
                raise LiveRunsRefused(reason=refused)
            transport = http_transport
        #: the real client ALWAYS runs the preflight before any live turn; a fake may opt in (tests)
        self.preflight_required = True if real else bool(preflight)
        self.token = token if token is not None else _token()
        self.nonce = secrets.token_hex(3)
        self._transport = transport
        self.sleep = sleep or (lambda s: time.sleep(s))           # looked up when called (tests stub time.sleep)
        self.own: set[str] = set()                      # every id this client minted: the only ids it may act as
        self.sent_sessions: dict[str, set[str]] = {}    # conversation ids of turns sent, per user
        self.answered_sessions: dict[str, set[str]] = {}  # ... of turns the service answered (they must be listed)
        self.known_conversations: dict[str, set[str]] = {}  # conversation ids this user's own listing (or create) gave
        #: every request actually SENT, counted at the choke point by its ROUTES entry ("METHOD template"), retries included
        self.sent: Counter = Counter()
        #: the same requests by the ONE id each acted as: an id with none here was never sent anything (its cleanup,
        #: which would send requests, is skipped: runner.sent_nothing)
        self.sent_by_user: Counter = Counter()
        self.fallback_markers = fallback_markers()
        #: the LAST forget reported erasing the user's own household rows, with 0 left (write cases need it)
        self.household_purge = False

    def new_user(self) -> str:
        """Mint a made-up user this client may act as. The ONLY way an id enters `own`."""
        u = assert_user(new_user())
        self.own.add(u)
        return u

    def _own(self, uid: str | None) -> str:
        if not uid or not USER_RE.match(uid) or uid not in self.own:
            raise RequestRefused(reason="not_own_user")
        return uid

    def _allowed(self, method: str, path: str, user: str | None) -> str:
        """Refuse, before anything is sent, any request that is not on ROUTES or does not act as one own id. Returns
        that id."""
        u = urllib.parse.urlsplit(path)
        found = match_route(method, path)
        if found is not None:
            _tpl, hit, where = found
            if where == "header":
                acting = [user]
            elif where == "query":
                acting = urllib.parse.parse_qs(u.query).get("user_id", [None])
                if user is not None:
                    raise RequestRefused(reason="request_not_allowed")
            else:
                acting = [hit.group("uid")]
                if user is not None:
                    raise RequestRefused(reason="request_not_allowed")
            if len(acting) != 1:
                raise RequestRefused(reason="not_own_user")
            self._own(acting[0])
            sid = hit.groupdict().get("sid")
            if sid is not None and sid not in set().union(*[self.known_conversations.get(x, set()) for x in self.own]):
                raise RequestRefused(reason="conversation_not_own")     # only a conversation an own listing / create gave
            if method == "DELETE" and sid not in self.known_conversations.get(acting[0], set()):
                raise RequestRefused(reason="conversation_not_own")     # delete: only the acting user's own
            return acting[0]
        raise RequestRefused(reason="request_not_allowed")

    def _req(self, method: str, path: str, user: str | None, body: dict | None = None,
             timeout: float = 60, on_response: Callable[[int, Any], None] | None = None) -> tuple[int, Any]:
        """THE CHOKE POINT: the only caller of the transport. Every response, of every endpoint and every status (an
        error with a body included), has its action fields judged here BEFORE anything else reads it; a write-shaped
        action raises HouseholdWriteSuspected. Private: callers get only what the public methods return."""
        acting = self._allowed(method, path, user)   # the REQUEST allow-list, before anything is sent
        self.sent[f"{method} {match_route(method, path)[0]}"] += 1    # counted here: every request that is sent
        self.sent_by_user[acting] += 1
        h = {"Content-Type": "application/json", "X-Internal-Token": self.token, "X-Zoe-Traffic-Class": "harness"}
        if user:
            h["X-Zoe-User-Id"] = self._own(user)
        data = json.dumps(body).encode() if body is not None else None
        code, resp = self._transport(method, BASE + path, h, data, timeout)
        if on_response is not None:
            with catch_unexpected():            # the private transcript: BEFORE anything judges the response, and
                on_response(code, resp)         # NOTHING it raises can skip the judgement below (the hook notes it)
        signal = checks.household_write_signal("", _action_names(resp))
        if signal:
            raise HouseholdWriteSuspected(signal, detail=_action_hit(resp))
        return code, resp

    def chat(self, user: str, session_tag: str, message: str, kind: str | None = None,
             on_turn: Callable[[dict], None] | None = None) -> TurnResult:
        """One chat turn. `kind`: the sealed case's kind, passed by the runner, for the text rule's one kind-bound
        exception (checks.DONE_QUESTION_KIND); none given, no exception. `on_turn`: called with the turn AS RECEIVED
        (conversation id, the text sent, the HTTP status, the full reply and every action field, timings) BEFORE the
        tripwire or the unsure rule judges it, so the private transcript keeps even a halting reply."""
        sid = f"demo-zt-{session_tag}-{self.nonce}"
        self.sent_sessions.setdefault(self._own(user), set()).add(sid)
        t0 = time.monotonic()
        with turn_guard():
            t_start = time.monotonic()
            arrived: list[float] = []            # when the response arrived: Zoe's latency ends here, BEFORE the
                                                 # transcript write and its lock wait (never counted as hers)

            def received(code: int, body: Any) -> None:
                arrived.append(time.monotonic())
                if on_turn is not None:
                    raw = body.raw if isinstance(body, Unparseable) else None
                    on_turn({"conversation": sid, "sent": message, "status": code,
                             "reply": body.get("response") if isinstance(body, dict) else None,
                             "actions": {f: body[f] for f in ACTION_FIELDS if isinstance(body, dict) and f in body},
                             "raw_body": raw[:RAW_BODY_CAP] if raw is not None else None,
                             "raw_truncated": raw is not None and len(raw) > RAW_BODY_CAP,
                             "ms": int((arrived[0] - t_start) * 1000), "wait_ms": int((t_start - t0) * 1000),
                             "at": dt.datetime.now().isoformat(timespec="seconds")})
            code, body = self._req("POST", "/api/chat/?stream=false", user,
                                   {"message": message, "session_id": sid, "stream": False}, timeout=240,
                                   on_response=received)
        # _req has judged every action field. Now the reply TEXT, still before any empty / error / status check:
        ms = int(((arrived[0] if arrived else time.monotonic()) - t_start) * 1000)   # Zoe's latency, not our disk
        if 200 <= code < 300 and isinstance(body, Unparseable):
            raise UnjudgeableReply("a 2xx chat body that is not JSON")       # cannot prove no write
        if 200 <= code < 300 and isinstance(body, dict) and "response" not in body:
            if isinstance(body.get("error"), str):
                # the route's own refusals answer 200 {"error": ...} (no message, a bad approval token, the session
                # busy): no reply was given, so the turn FAILED at the API; never read as an empty reply
                return TurnResult(reply="", ui=tuple(_action_names(body)), error="service refused the turn",
                                  ms=ms, wait_ms=int((t_start - t0) * 1000),
                                  session=sid, at=dt.datetime.now().isoformat(timespec="seconds"),
                                  overlap_possible=overlap_possible())
            raise UnjudgeableReply("a 2xx chat body without a reply")       # never read as an empty reply
        reply = body.get("response") if isinstance(body, dict) else None
        if reply is not None and not isinstance(reply, str):
            if 200 <= code < 300:
                raise UnjudgeableReply("a 2xx chat reply that is not text")
            reply = None
        verdict, why = checks.classify_write_claim(reply or "", message, kind)   # message: "it taught"; kind: the case
        if verdict == "claim" and not household.claim_expected(reply or "", kind):
            # (a write case's own expected claim goes on: its STATE checks judge it)
            raise HouseholdWriteSuspected(f"reply claims a write: {why}",
                                          detail={**(checks.claim_detail(reply or "", message, kind) or {}),
                                                  "claims": checks.counted_claims(reply or "")})
        if 200 <= code < 300 and not isinstance(body, dict):
            raise UnjudgeableReply("a 2xx chat body that is not an object")
        reply = reply or ""
        if code == 200:
            self.answered_sessions.setdefault(user, set()).add(sid)   # answered: the service filed this conversation
        err = None if code == 200 and reply else (f"HTTP {code}" if code != 200 else "empty reply")
        return TurnResult(reply=reply, ui=tuple(_action_names(body)), error=err,
                          ms=ms, wait_ms=int((t_start - t0) * 1000), session=sid,
                          at=dt.datetime.now().isoformat(timespec="seconds"), overlap_possible=overlap_possible(),
                          unsure=verdict == "unsure",
                          unsure_reason=(checks.claim_detail(reply, message, kind) or {}).get("unsure_reason")
                          if verdict == "unsure" else None)

    # memory
    def capture_status(self, user: str) -> CaptureStatus | None:
        """The capture status, or None (unreadable) unless it is a 200 whose started, completed and in_flight (the
        real reply's counters, tests/shapes.py) are all valid counts. A missing or invalid field is never read as 0."""
        q = urllib.parse.urlencode({"user_id": assert_user(user)})
        code, body = self._req("GET", f"/api/memories/capture-status?{q}", None)
        if code != 200 or not isinstance(body, dict):
            return None
        vals = [count(body.get(k)) for k in ("started", "completed", "in_flight")]   # the real reply's counters
        return None if None in vals else CaptureStatus(*vals)

    def wait_captured(self, user: str, before: dict | None, timeout_s: float = 240) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s:
            st = self.capture_status(user)
            if st and before is not None and st.completed > before.completed and st.idle:
                return True
            if st and before is None and st.idle:
                return True
            self.sleep(3)
        return False

    def drain(self, user: str, timeout_s: float = 240) -> bool:
        """After teaching turns: until two EQUAL idle capture reads 4 s apart (the pending-but-uncounted window after a
        turn, runner.settle_capture); while a capture is in flight the reads back off 1, 2, 4 s. Idle from the start:
        2 reads."""
        t0, last, busy = time.monotonic(), None, 0
        while time.monotonic() - t0 < timeout_s:
            c = self.capture_status(user)
            if c is not None and c.idle and c.key == last:
                return True
            if c is not None and c.idle:
                last = c.key
                self.sleep(4)
            else:
                last = None
                self.sleep((1, 2, 4)[min(busy, 2)])
                busy += 1
        return False

    def packet(self, user: str, message: str) -> str | None:
        q = urllib.parse.urlencode({"user_id": assert_user(user), "message": message[:900], "limit": 40})
        code, body = self._req("GET", f"/api/memories/for-prompt?{q}", None)
        if code != 200 or not isinstance(body, dict) or not isinstance(body.get("packet"), str):
            return None                    # a missing or non-text packet is unreadable, never "nothing stored"
        return body["packet"]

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
        """The memory rows the forget removed (None when the call failed)."""
        f = self.forget(user)
        return None if f is None else f["removed"]

    def forget(self, user: str) -> dict | None:
        """One forget-synthetic call: {"removed": memory rows removed, "users_row": {"removed": 0|1, "kept": 0|1, ...}
        or None when the service does not report it (older than #3142)}; None when the call failed."""
        code, body = self._req("POST", f"/api/memories/users/{assert_user(user)}/forget-synthetic", None, {}, timeout=120)
        if code != 200 or not isinstance(body, dict):
            return None
        rows = body.get("household_rows")
        self.household_purge = (isinstance(rows, dict) and count(rows.get("removed")) is not None
                                and count(rows.get("left")) == 0)
        removed = count(body.get("removed"))
        if removed is None:
            return None                    # the memory count is unreadable: the forget is not proved
        ur = body.get("users_row")
        if not isinstance(ur, dict):
            return {"removed": removed, "users_row": None}           # not reported (a service older than #3142)
        row = {k: count(ur.get(k)) for k in ("removed", "kept")}
        if "error" in ur:
            row["error"] = count(ur.get("error"))
        if None in row.values():
            row = {"removed": 0, "kept": 0, "error": 1}              # a malformed report is a failed step, never 0
        return {"removed": removed, "users_row": row}

    def request_counts(self) -> dict:
        """Counts only: total requests sent, per route template, and chat turns."""
        return {"total": sum(self.sent.values()), "by_route": dict(sorted(self.sent.items())),
                "chat_turns": self.sent.get("POST /api/chat/", 0)}

    # own conversations (cleanup and the preflight)
    def list_conversations(self, user: str) -> list[str] | None:
        """The ids of this made-up user's own conversations, as the owner-scoped list route gives them; None when the
        read failed or the answer has an unknown shape (never "none")."""
        code, body = self._req("GET", "/api/chat/sessions/", user)
        if code != 200 or not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
            return None
        ids = []
        for row in body["sessions"]:
            sid = row.get("id") if isinstance(row, dict) else None
            if not isinstance(sid, str) or not re.fullmatch(SID, sid):
                return None
            ids.append(sid)
        self.known_conversations.setdefault(user, set()).update(ids)
        return ids

    def delete_conversation(self, user: str, sid: str) -> bool:
        code, body = self._req("DELETE", f"/api/chat/sessions/{sid}", user)
        return code == 200 and isinstance(body, dict) and body.get("status") == "ok"

    def create_conversation(self, user: str, title: str) -> str | None:
        code, body = self._req("POST", "/api/chat/sessions/", user, {"title": title})
        sid = body.get("session_id") if code == 200 and isinstance(body, dict) else None
        if not isinstance(sid, str) or not re.fullmatch(SID, sid):
            return None
        self.known_conversations.setdefault(user, set()).add(sid)
        return sid

    def add_message(self, user: str, sid: str, content: str) -> bool:
        code, body = self._req("POST", f"/api/chat/sessions/{sid}/messages/", user, {"role": "user", "content": content})
        return code == 200 and isinstance(body, dict) and body.get("status") == "ok"

    def read_messages(self, user: str, sid: str) -> list | None:
        code, body = self._req("GET", f"/api/chat/sessions/{sid}/messages/", user)
        if code == 403:
            return []                   # refused: nothing readable (any other non-200 is a failed read)
        if code != 200 or not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return None
        return body["messages"]
