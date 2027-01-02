#!/usr/bin/env python3
"""harness_scratch.py - a THROWAWAY Zoe for the harnesses, so the bar, the day-sim and the person bench never write the live DB (P-2).

What ``up`` builds (``down`` removes every piece; ``status`` measures RAM):

  * a scratch PostgreSQL: the SAME image as ``zoe-database`` (its image id, so the same digest), on its OWN docker bridge network
    (``zoe-harness-scratch-<tag>``, not ``zoe-network``), published on 127.0.0.1 only, capped (``--memory``, no swap, cpus, pids),
    fsync off (nothing in it is worth keeping), migrated to head by THIS checkout alembic chain - the schema is cloned from the
    migrations, never from the live database, so nothing is read from or written to the live one.
  * with ``--serve``: a second zoe-data (harness mode, its own port) and a second Flue brain sidecar (its own port and session DB)
    wired to each other. The pair gets fresh tokens (the live service refuses them), a scratch HOME / palace / logs, the live
    service FLAGS (the ``ZOE_*`` names from the service env files, minus anything that looks like a secret), and every
    house-control endpoint (Home Assistant, Music Assistant, the panel, LiveKit, ...) pointed at a black hole. The brain itself
    (llama-server) and the router sidecar are shared compute, as for any harness turn - the harness quiet hours still apply.
    ``ZOE_HARNESS_BRAIN_URL`` (or ``--brain-url``) points the WHOLE pair at a lab llama-server instead (``brain_addresses``).

Guards: ``assert_not_live`` refuses a DSN on the live server (same host class and port as the live ``POSTGRES_URL``, or the default
port 5432 on this box) - every harness calls it before its first DB write. ``up`` refuses below a ``MemAvailable`` floor.
Secrets: the scratch password and tokens live only in the 0600 state file (``~/.cache/zoe/harness-scratch/<tag>.json``) and the
child environments; nothing prints them. Env NAMES only in any output.

CLI::

    harness_scratch.py up [--tag T] [--serve] [--service-dir D]     # prints the state file path and the RAM figures
                          [--brain-url http://127.0.0.1:PORT] [--allow-live-brain]
    harness_scratch.py status [--tag T]
    harness_scratch.py down [--tag T]
    harness_scratch.py check-dsn --dsn-env NAME [--service-dir D]   # exit 2 when the DSN in env NAME is the live database

Pinned by ``tests/unit/test_harness_scratch.py`` (pure parts, CI) and ``ZOE_SCRATCH_PG_TEST=1`` (the real stack, opt-in).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
PREFIX = "zoe-harness-scratch"
LIVE_CONTAINER = "zoe-database"
LIVE_DEFAULT_PORT = 5432
STATE_DIR = Path.home() / ".cache" / "zoe" / "harness-scratch"
PG_MEMORY = "384m"
PG_CPUS = "1.5"
PG_USER = "zoe_scratch"
PG_DB = "zoe_scratch"
PG_ARGS = ("-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off", "-c", "shared_buffers=32MB",
           "-c", "max_connections=40", "-c", "work_mem=4MB")
#: MemAvailable floors (MB) before ``up``: Postgres alone, and the whole served stack (measured; see docs/knowledge/harness-scratch-db.md)
MIN_MEM_PG_MB = 600
MIN_MEM_SERVE_MB = 1900
BLACK_HOLE = "http://127.0.0.1:9"
#: house-control and agent endpoints the scratch zoe-data must never reach (defaults in code point at the real ones)
HOUSE_URLS = ("ZOE_HA_BRIDGE_URL", "ZOE_HA_URL", "HA_BASE_URL", "HA_URL", "HOMEASSISTANT_URL", "MUSIC_ASSISTANT_URL",
              "ZOE_YTMUSIC_POTOKEN_URL", "LIVEKIT_URL", "LIVEKIT_TURN_URL", "ZOE_AUTH_URL", "ZOE_KOKORO_SIDECAR_URL",
              "HERMES_API_URL", "OPENCLAW_GATEWAY_URL", "OPENCLAW_GATEWAY_HEALTH_URL", "ZOE_OMNIGENT_URL", "MULTICA_BASE_URL",
              "ZOE_CHEAP_PR_AGENT_URL", "ZOE_PUBLIC_URL", "MULTICA_WEBHOOK_TARGET_URL", "ZOE_OPENCLAW_GW",
              "GREPTILE_MCP_URL", "OTEL_EXPORTER_OTLP_ENDPOINT", "ZOE_RIG_LOGIN_URL")
#: names the scratch zoe-data uses to call ITSELF (their code defaults are the live :8000)
SELF_URLS = ("ZOE_SELF_URL", "ZOE_DATA_URL", "ZOE_CHAT_URL", "ZOE_BASE_URL", "ZOE_CORE_DATA_URL", "ZOE_REPLAY_BASE_URL")
#: shared compute the harness turn needs (kept from the live env when present)
COMPUTE_URLS = ("GEMMA_SERVER_URL", "LLAMA_SERVER_URL", "ZOE_LLAMA_URL", "ZOE_ROUTER_SIDECAR_URL")
SECRET_RE = re.compile(r"(TOKEN|SECRET|PASSW|_KEY$|_KEYS$|^KEY_|_KEY_|CREDENTIAL|COOKIE|PRIVATE|SALT|SIGNING|_DSN$)", re.I)
#: a flag that names a live LOCATION (a URL, a directory, a file, a database) is never copied: the scratch instance gets its own
LOCATION_RE = re.compile(r"(_URL|_URLS|_HOST|_HOSTS|_PORT|_DIR|_DIRS|_PATH|_FILE|_DB|_ROOT|_HOME|_SOCKET|_ADDR)$")
#: model caches under ~/.cache the scratch HOME links to (read-only use: the models are already there)
SHARED_MODEL_CACHES = ("chroma", "huggingface")
_LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "::1", "0.0.0.0", "zoe-database", "host.docker.internal", ""))


#: per-arm flag overrides (bar_reliability.py ``--arm-env``): a JSON object {ZOE_NAME: "value"} the parent puts in THIS variable
#: and ``_serve`` layers ON TOP of the copied live flags, in this stack's zoe-data env only
ARM_ENV_VAR = "ZOE_HARNESS_ARM_ENV"
ARM_ENV_NAME_RE = re.compile(r"^ZOE_[A-Z0-9_]+$")
ARM_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_.,:+@%-]{0,64}$")      # plain: no path separator, space or shell character
#: stricter than ``SECRET_RE`` / ``LOCATION_RE`` (which only filter the COPIED flags): an override is the one ingress for a
#: name those already dropped, so it also refuses the spellings with no underscore (APIKEY, FILENAME, DATABASE ...)
ARM_ENV_SECRETISH_RE = re.compile(r"(TOKEN|SECRET|PASSW|PWD|CREDENTIAL|COOKIE|PRIVATE|SALT|SIGNING|BEARER|CERT|AUTH|DSN|APIKEY"
                                  r"|(^|_)KEYS?(_|$))")
ARM_ENV_LOCATIONISH_RE = re.compile(r"(^|_)(URL|URI|HOST|PORT|DIR|PATH|FILE|DB|DATABASE|ROOT|HOME|SOCKET|ADDR|ENDPOINT|FOLDER)S?(_|$)"
                                    r"|(DIRECTORY|FILENAME|DATABASE|ENDPOINT)")


#: the llama-server a LAB copy thinks with (loopback, registered, default unset = the live brain as shared compute, exactly as before)
BRAIN_URL_VAR = "ZOE_HARNESS_BRAIN_URL"
#: the explicit yes that lets ``BRAIN_URL_VAR`` name the live brain port (default: refused)
ALLOW_LIVE_BRAIN_VAR = "ZOE_HARNESS_ALLOW_LIVE_BRAIN"
LIVE_BRAIN_PORT = 11434


class Refused(RuntimeError):
    """The scratch stack refuses (a live DSN, too little memory, docker missing)."""


def brain_addresses(base: str) -> dict:
    """THE one place a lab brain address becomes environment: every name the scratch pair reads a brain address from, in the form
    that reader expects (with or without ``/v1``), from one ``http://127.0.0.1:PORT``. ``tests/unit/test_lab_brain_address.py``
    fails when zoe-data or the sidecar gains a brain address that is not in here."""
    return {
        "zoe_data": {"GEMMA_SERVER_URL": base + "/v1", "LLAMA_SERVER_URL": base + "/v1", "ZOE_LLAMA_URL": base,
                     "OLLAMA_HOST": base,              # pi_intent_classifier's subprocess default is the live brain too
                     BRAIN_URL_VAR: base},             # the runtime port probe and the self-report (main.py, mcp_server.py)
        "flue": {"ZOE_BRAIN_BASE_URL": base + "/v1"},
    }


def _url_port(value: str) -> Optional[int]:
    """The port an address reaches: the explicit one, else the scheme's own (http 80, https 443); a bare ``host[:port]`` is http."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        parts = urlsplit(value if "://" in value else "http://" + value)
        return parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None


def live_brain_ports(live_env: dict, flue_live_env: dict) -> set:
    """The ports the live brain answers on: the known one, plus whatever any live setting that ``brain_addresses`` moves names (a
    moved brain is still refused, an implicit 80 or 443 included)."""
    moved = brain_addresses("")
    ports = {_url_port(env.get(name)) for env, names in ((live_env, moved["zoe_data"]), (flue_live_env, moved["flue"])) for name in names}
    return (ports | {LIVE_BRAIN_PORT}) - {None}


def lab_brain_url(raw: str, *, live_ports: set, allow_live: bool = False) -> str:
    """``raw`` as a canonical ``http://127.0.0.1:PORT``, or ``Refused``: loopback only, an explicit port, nothing but an optional
    ``/v1`` after it, and never a live brain port unless ``allow_live``."""
    try:
        parts = urlsplit((raw or "").strip())
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or not port or "@" in parts.netloc
            or parts.path.rstrip("/") not in ("", "/v1") or parts.query or parts.fragment):
        raise Refused(f"{BRAIN_URL_VAR}: a lab brain address is http://127.0.0.1:PORT (loopback only, an explicit port)")
    if port in live_ports and not allow_live:
        raise Refused(f"{BRAIN_URL_VAR}: port {port} is the LIVE brain; set {ALLOW_LIVE_BRAIN_VAR}=1 (or --allow-live-brain) to mean it")
    return f"http://127.0.0.1:{port}"


def assert_off_live_brain(env: dict, brain_url: Optional[str], live_ports: set) -> None:
    """With a lab brain set, no value in a child's environment may still name a live brain port (names only in the message)."""
    if not brain_url or urlsplit(brain_url).port in live_ports:          # unset, or the live brain was asked for by name
        return
    pat = re.compile(r":0*(?:" + "|".join(str(p) for p in sorted(live_ports)) + r")(?!\d)")
    # a loopback URL with no port names one too (http://localhost is port 80)
    bare = re.compile(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?=[/?#\s,]|$)", re.I)
    left = sorted(name for name, value in env.items()
                  if pat.search(str(value)) or any(_url_port(m) in live_ports for m in bare.findall(str(value))))
    if left:
        raise Refused(f"a lab brain is set but these still point at the live one: {', '.join(left)}")


def parse_env_file(path: Path) -> dict:
    """KEY=VALUE lines (the systemd EnvironmentFile subset). Never logs a value."""
    out: dict = dict()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = line.split("=", 1)
        key = key.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            out[key] = value.strip().strip('"').strip("'")
    return out


#: set to ``0`` to read only the two checkout files (``.env`` at the repo root, then the service ``.env``) instead of what the live
#: unit loads. Default on: a harness that measures a different configuration from the house measures nothing about the house.
UNIT_ENV_VAR = "ZOE_HARNESS_UNIT_ENV"
UNIT_NAME = "zoe-data.service"
_ENV_FILES_LINE = re.compile(r"^EnvironmentFiles=(?P<path>.*?)(?:\s+\(ignore_errors=(?:yes|no)\))?\s*$")


def _typed_env():
    """The registry's typed reader (every flag here is registered, and read through it)."""
    zd = str(REPO / "services" / "zoe-data")
    if zd not in sys.path:
        sys.path.insert(0, zd)
    import typed_env

    return typed_env


def _unit_env_on() -> bool:
    """``ZOE_HARNESS_UNIT_ENV`` (registered, default on)."""
    return bool(_typed_env().flag(UNIT_ENV_VAR))


def _systemctl_show(prop: str, unit: str = UNIT_NAME) -> Optional[str]:
    """``systemctl --user show <unit> -p <prop>`` output, or None when systemctl is missing, fails or times out (CI, a laptop)."""
    try:
        res = subprocess.run(["systemctl", "--user", "show", unit, "-p", prop], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout if res.returncode == 0 else None


def parse_unit_environment_files(text: Optional[str]) -> list:
    """The EnvironmentFile paths, in load order, from ``systemctl show -p EnvironmentFiles`` output (the ``(ignore_errors=...)``
    suffix is dropped: a file that is missing simply contributes nothing, as ``parse_env_file`` returns {} for it)."""
    paths: list = []
    for raw in (text or "").splitlines():
        m = _ENV_FILES_LINE.match(raw.strip())
        if m and m.group("path").strip():
            paths.append(Path(m.group("path").strip()))
    return paths


def parse_unit_environment(text: Optional[str]) -> dict:
    """The ``Environment=`` assignments from ``systemctl show -p Environment`` output (names to values; shell-style quoting)."""
    out: dict = {}
    for raw in (text or "").splitlines():
        if not raw.startswith("Environment="):
            continue
        try:
            words = shlex.split(raw[len("Environment="):])
        except ValueError:
            continue
        for word in words:
            key, sep, value = word.partition("=")
            if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                out[key] = value
    return out


def service_env(service_dir: Path, *, log=None) -> dict:
    """What systemd hands the live zoe-data. With the unit visible to ``systemctl --user`` (and loading this ``service_dir``'s
    ``.env``): its ``Environment=`` first, then every EnvironmentFile in the unit's own order, a later file winning (the unit's
    drop-in ``switch-on.env`` loads last, so the house's switch-on flags win) - systemd's rule is that an EnvironmentFile overrides
    ``Environment=``. Otherwise (no systemctl, another checkout, ``ZOE_HARNESS_UNIT_ENV=0``): the repo-root ``.env`` then the
    service ``.env`` (which wins), as before. ``log`` (default: stderr) is told WHICH source was used, as file names only: never
    a value. Before this read the unit's files (2026-12-06) every replay stack ran with the switch-on flags OFF."""
    say = log or (lambda m: print(m, file=sys.stderr))
    service_dir = Path(service_dir)
    root = service_dir.resolve().parents[1]
    if _unit_env_on():
        files = parse_unit_environment_files(_systemctl_show("EnvironmentFiles"))
        mine = (service_dir / ".env").resolve()
        if files and any(f.resolve() == mine for f in files):
            env = parse_unit_environment(_systemctl_show("Environment"))
            for f in files:
                env.update(parse_env_file(f))
            say(f"harness env: the unit's own ({UNIT_NAME}): Environment= then {len(files)} EnvironmentFile(s) in order: "
                + ", ".join(f.name for f in files))
            return env
        say("harness env: systemctl does not describe this service (or is unavailable): the checkout .env files only")
    else:
        say(f"harness env: {UNIT_ENV_VAR}=0: the checkout .env files only")
    env = parse_env_file(root / ".env")
    env.update(parse_env_file(service_dir / ".env"))
    return env


def dsn_identity(dsn: str) -> tuple:
    """(host class, port, database) of a postgres URL; ``local`` for any loopback / the compose service name."""
    parts = urlsplit(dsn or "")
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or LIVE_DEFAULT_PORT
    except ValueError:
        port = -1
    db = (parts.path or "/").lstrip("/") or ""
    return ("local" if host in _LOCAL_HOSTS else host, port, db)


def is_live_dsn(dsn: str, live_dsn: Optional[str]) -> bool:
    """True when ``dsn`` reaches the live database server: the live DSN host and port (any database on that server), or the
    default 5432 on this box. An unparsable DSN counts as live (refuse what cannot be proven scratch)."""
    host, port, _db = dsn_identity(dsn)
    if port <= 0 or not dsn:
        return True
    if host == "local" and port == LIVE_DEFAULT_PORT:
        return True
    if live_dsn:
        lhost, lport, _ldb = dsn_identity(live_dsn)
        if (host, port) == (lhost, lport):
            return True
    return False


def assert_not_live(dsn: str, live_dsn: Optional[str]) -> None:
    if is_live_dsn(dsn, live_dsn):
        raise Refused("refusing: that DSN reaches the live database server (harnesses write only to a scratch database)")


def flag_env(live_env: dict) -> dict:
    """The live service FLAGS a faithful harness instance needs: ``ZOE_*`` names that do not look like secrets and are not
    endpoints this module sets itself."""
    skip = set(HOUSE_URLS) | set(SELF_URLS) | set(COMPUTE_URLS) | {"ZOE_INTERNAL_TOKEN", "ZOE_BRAIN_TOKEN", "ZOE_FLUE_BRAIN_URL"}
    return dict((k, v) for k, v in live_env.items()
                if k.startswith("ZOE_") and k not in skip and not SECRET_RE.search(k) and not LOCATION_RE.search(k)
                and "://" not in v)


def validate_arm_env(overrides: dict) -> dict:
    """The per-arm flag overrides a harness stack may take, or ``Refused`` (names only in the message, never a value).
    Only ``ZOE_*`` flag names; never a ``ZOE_HARNESS*`` name (the quiet-hours bypasses and this module's own isolation pins), a
    secret-looking name, a location (URL/dir/file/db) name, or an endpoint the stack sets itself; values are short plain
    strings with no URL. Returns a clean ``{name: value}`` copy (stable order)."""
    if not isinstance(overrides, dict):
        raise Refused("arm env override must be a {NAME: value} mapping")
    pinned = set(HOUSE_URLS) | set(SELF_URLS) | set(COMPUTE_URLS) | {
        "ZOE_INTERNAL_TOKEN", "ZOE_BRAIN_TOKEN", "ZOE_FLUE_BRAIN_URL", "ZOE_MULTICA", "ZOE_VOICE_SAVE_AUDIO", "ZOE_PI_HOST",
        "ZOE_TTS_MODE", "ZOE_STT_DISABLED"}
    out: dict = {}
    for name in sorted(overrides, key=str):
        value = overrides[name]
        if not isinstance(name, str) or not ARM_ENV_NAME_RE.match(name):
            raise Refused(f"arm env override {str(name)[:40]!r}: only ZOE_* names are allowed")
        if name.startswith("ZOE_HARNESS"):
            raise Refused(f"arm env override {name}: ZOE_HARNESS* names are never overridable (quiet-hours bypasses / isolation pins)")
        if (name in pinned or SECRET_RE.search(name) or LOCATION_RE.search(name)
                or ARM_ENV_SECRETISH_RE.search(name) or ARM_ENV_LOCATIONISH_RE.search(name)):
            raise Refused(f"arm env override {name}: a secret, location, endpoint or isolation pin is never overridable")
        if not isinstance(value, str) or not ARM_ENV_VALUE_RE.match(value) or "://" in value:
            raise Refused(f"arm env override {name}: the value must be a short plain flag value (no URL, no control characters)")
        out[name] = value
    return out


def arm_env_from_environ(environ=None) -> dict:
    """The validated per-arm overrides in ``ARM_ENV_VAR`` ({} when unset); ``Refused`` on anything malformed."""
    raw = (os.environ if environ is None else environ).get(ARM_ENV_VAR)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise Refused(f"{ARM_ENV_VAR} is not valid JSON") from None
    return validate_arm_env(data)


def scratch_path() -> str:
    """The scratch zoe-data PATH: the fixed system dirs plus the directories holding ``pi`` and ``node`` as THIS user resolves them
    (``pi`` is an NVM-installed node script, so a core-backed instance cannot start it from the bare system PATH)."""
    dirs: list = []
    for tool in ("pi", "node"):
        found = shutil.which(tool)
        if found:
            d = str(Path(found).parent)
            if d not in dirs:
                dirs.append(d)
    return ":".join(dirs + ["/usr/local/bin", "/usr/bin", "/bin"])


def harness_env(live_env: dict, *, root: Path, dsn: str, token: str, brain_token: str, flue_url: str, self_url: str,
                arm_env: Optional[dict] = None, brain_url: Optional[str] = None) -> dict:
    """The scratch zoe-data environment: the live FLAGS (then this arm's validated overrides on top), scratch everything else.
    Pure (tests pin it)."""
    env = dict(PATH=scratch_path(), LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ=os.environ.get("TZ") or "Australia/Perth")
    env.update(flag_env(live_env))
    env.update(validate_arm_env(arm_env or {}))
    for name in COMPUTE_URLS:
        if live_env.get(name):
            env[name] = live_env[name]
    env.setdefault("GEMMA_SERVER_URL", "http://127.0.0.1:11434/v1")
    if brain_url:
        env.update(brain_addresses(brain_url)["zoe_data"])
    env.update(
        HOME=str(root / "home"), POSTGRES_URL=dsn, ZOE_INTERNAL_TOKEN=token, ZOE_BRAIN_TOKEN=brain_token, ZOE_FLUE_BRAIN_URL=flue_url,
        MEMPALACE_DATA_DIR=str(root / "palace"), ZOE_DATA_DB=str(root / "zoe.db"), ZOE_LOG_DIR=str(root / "logs"),
        ZOE_ROUTER_RETRAIN_DIR=str(root / "router_retrain"), ZOE_VOICE_SAMPLE_DIR=str(root / "voice-samples"),
        ZOE_VOICE_SAVE_AUDIO="0", ZOE_MULTICA="false", ZOE_HARNESS="1", ZOE_HARNESS_INSTANCE="1", ZOE_PI_HOST="invalid.",
        JETSON_AGENT_MODE="true", MALLOC_ARENA_MAX="2",
        # the text harnesses never speak, and the live Kokoro sidecar is a house endpoint (black-holed): "offline" makes /readyz's
        # TTS check pass without contacting anything, so readiness reflects what the harness uses (the brain, the DB, the memory store)
        ZOE_TTS_MODE="offline",
        # no egress: every outbound HTTP(S) client that honours the proxy variables is sent to the black hole; loopback stays
        # direct (the brain, the router, the scratch Flue and Postgres). A model the instance would DOWNLOAD (the STT model, for
        # one: MOONSHINE_VOICE_CACHE is empty, so STT stays cold and costs no RAM) fails instead.
        HTTP_PROXY=BLACK_HOLE, HTTPS_PROXY=BLACK_HOLE, http_proxy=BLACK_HOLE, https_proxy=BLACK_HOLE,
        NO_PROXY="127.0.0.1,localhost,::1", no_proxy="127.0.0.1,localhost,::1",
        MOONSHINE_VOICE_CACHE=str(root / "no-stt-models"),
        # ... and the text harnesses never transcribe either: no Moonshine warm-up, and /readyz does not wait on it
        ZOE_STT_DISABLED="1",
        LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH") or "/usr/local/cuda-12.6/lib64:/usr/lib/aarch64-linux-gnu",
    )
    for name in HOUSE_URLS:
        env[name] = BLACK_HOLE
    for name in SELF_URLS:
        env[name] = self_url
    return env


def flue_env(flue_live_env: dict, *, root: Path, port: int, data_url: str, token: str, brain_token: str,
             brain_url: Optional[str] = None) -> dict:
    """The scratch Flue sidecar environment: its live flags, a scratch session DB, and its tool calls aimed at the SCRATCH zoe-data."""
    env = dict(PATH=str(Path.home() / ".nvm" / "current" / "bin") + ":/usr/local/bin:/usr/bin:/bin", LANG="C.UTF-8",
               TZ=os.environ.get("TZ") or "Australia/Perth", HOME=str(root / "home"))
    env.update((k, v) for k, v in flue_live_env.items()
               if k.startswith("ZOE_") and not SECRET_RE.search(k) and not LOCATION_RE.search(k) and "://" not in v)
    if flue_live_env.get("ZOE_BRAIN_BASE_URL"):
        env["ZOE_BRAIN_BASE_URL"] = flue_live_env["ZOE_BRAIN_BASE_URL"]       # the llama-server: shared compute
    if brain_url:
        env.update(brain_addresses(brain_url)["flue"])
    env.update(PORT=str(port), ZOE_DATA_URL=data_url, ZOE_INTERNAL_TOKEN=token, ZOE_BRAIN_TOKEN=brain_token,
               ZOE_BRAIN_DB=str(root / "flue" / "zoe-brain.db"),
               # loopback only (Flue's generated entry binds every interface) and NEVER open: a copied ZOE_BRAIN_OPEN=1 would
               # drop the bearer gate, so a LAN caller could drive the scratch brain
               ZOE_LISTEN_HOST="127.0.0.1", ZOE_BRAIN_OPEN="0",
               NODE_OPTIONS="--import=" + str(REPO / "scripts" / "lib" / "node_listen_host.mjs"))
    return env


# -- side effects -----------------------------------------------------------------

def _run(cmd: list, *, timeout: float = 120.0, env: Optional[dict] = None, cwd: Optional[Path] = None, check: bool = True,
         stdin: Optional[str] = None):
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd, input=stdin)
    if check and res.returncode != 0:
        raise Refused(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed (rc {res.returncode}): {_redact(res.stderr)[-400:]}")
    return res


def _redact(text: str) -> str:
    return re.sub(r"(postgres(?:ql)?://[^:/@\s]+:)[^@\s]+@", r"\1***@", text or "")


def mem_available_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def rss_mb(pid: Optional[int]) -> Optional[float]:
    """Resident memory of a process AND its children (uvicorn has none; node may), MB."""
    if not pid:
        return None
    total = 0
    pids = [int(pid)]
    try:
        kids = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        pids += [int(k) for k in kids]
    except OSError:
        pass
    for p in pids:
        try:
            for line in Path(f"/proc/{p}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1])
        except OSError:
            continue
    return round(total / 1024.0, 1) if total else None


def _start_time(pid: int) -> Optional[str]:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def live_image() -> str:
    """The image id of the live database container: the scratch one runs the SAME image (same digest)."""
    res = _run(["docker", "inspect", "-f", "{{.Image}}", LIVE_CONTAINER], timeout=20)
    image = res.stdout.strip()
    if not image.startswith("sha256:"):
        raise Refused(f"cannot read the image of {LIVE_CONTAINER}")
    return image


def pg_mem_mb(container: str) -> Optional[float]:
    res = _run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container], timeout=30, check=False)
    m = re.match(r"\s*([\d.]+)\s*([KMG]i?B)", res.stdout or "")
    if not m:
        return None
    scale = {"KiB": 1 / 1024, "KB": 1 / 1000, "MiB": 1.0, "MB": 1.0, "GiB": 1024.0, "GB": 1000.0}
    return round(float(m.group(1)) * scale.get(m.group(2), 1.0), 1)


def state_path(tag: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", tag or ""):
        raise Refused("a tag is 1-31 lower-case letters, digits and dashes")
    return STATE_DIR / f"{tag}.json"


def _write_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    path = state_path(state["tag"])
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def load_state(tag: str) -> Optional[dict]:
    try:
        return json.loads(state_path(tag).read_text())
    except (OSError, ValueError):
        return None


def _wait(pred, timeout_s: float, what: str) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            if pred():
                return
        except Exception:  # noqa: BLE001 - not ready yet
            pass
        time.sleep(1.0)
    raise Refused(f"{what} not ready after {int(timeout_s)} s")


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        return False


def _service_python(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    sys.path.insert(0, str(REPO / "scripts" / "lib"))
    try:
        from service_python import resolve_service_python  # type: ignore[import]

        return resolve_service_python(None)[0] or sys.executable
    except Exception:  # noqa: BLE001
        return sys.executable


def _spawn(cmd: list, *, env: dict, cwd: Path, log: Path) -> dict:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    time.sleep(0.2)
    return {"pid": proc.pid, "start": _start_time(proc.pid), "cmd": cmd[:3]}


def sweep_stale(log=print) -> list:
    """Stacks whose harness process is gone (a SIGKILLed run leaves its container, network and the zoe-data + Flue pair behind):
    tear them down. A harness tag ends with its owner pid (``scratch_stack_for``); a tag without one (``manual``) is left alone."""
    gone = []
    for path in (sorted(STATE_DIR.glob("*.json")) if STATE_DIR.is_dir() else []):
        m = re.search(r"-(\d+)$", path.stem)
        if not m or Path(f"/proc/{m.group(1)}").exists():
            continue
        if down(path.stem, log=log):
            gone.append(path.stem)
    return gone


AUTH_DDL = REPO / "scripts" / "setup" / "migrate_auth_to_postgres.sql"


def apply_auth_ddl(container: str) -> None:
    """Create zoe-auth's tables (``auth_users`` ...) in the scratch DB from the REAL DDL file.

    The zoe-data Alembic chain never creates them (zoe-auth owns them), but
    ``/api/memories/forget-synthetic`` - the mandatory ``Live.forget_ok()`` preflight of
    every Samantha harness - reads ``auth_users``; without the table it returns 409 and the
    harness refuses. Applying the shipped file (not a hand-copied table) cannot drift.
    The file is idempotent and seeds no rows, so the table is empty: no id is "registered".
    """
    _run(["docker", "exec", "-i", container, "psql", "-U", PG_USER, "-d", PG_DB, "-h", "127.0.0.1",
          "-v", "ON_ERROR_STOP=1", "-q", "-f", "-"], timeout=120, stdin=AUTH_DDL.read_text())


def up(tag: str, *, service_dir: Path, serve: bool = False, python: Optional[str] = None, min_mem_mb: Optional[int] = None,
       log=print, brain_url: Optional[str] = None, allow_live_brain: bool = False) -> dict:
    """Start the scratch stack and write its state. Anything half-built is torn down on failure. ``brain_url`` /
    ``allow_live_brain`` default to ``ZOE_HARNESS_BRAIN_URL`` / ``ZOE_HARNESS_ALLOW_LIVE_BRAIN``."""
    arm_env_from_environ()                     # a malformed / forbidden override refuses BEFORE anything starts
    if not shutil.which("docker"):
        raise Refused("docker is not available")
    sweep_stale(log)
    floor = min_mem_mb if min_mem_mb is not None else (MIN_MEM_SERVE_MB if serve else MIN_MEM_PG_MB)
    avail = mem_available_mb()
    if avail < floor:
        raise Refused(f"MemAvailable {avail} MB is below the {floor} MB floor for this stack")
    if load_state(tag):
        raise Refused(f"scratch stack {tag} is already up (run down first)")
    service_dir = Path(service_dir).resolve()
    live_env = service_env(service_dir)                      # LIVE settings come from service_dir (may be the main checkout)
    brain_url = brain_url or _typed_env().flag(BRAIN_URL_VAR)
    if brain_url:                                            # refuses BEFORE anything starts
        if not serve:
            raise Refused(f"{BRAIN_URL_VAR} needs --serve (a database-only stack has no brain to point)")
        brain_url = lab_brain_url(brain_url, live_ports=live_brain_ports(live_env, _flue_settings(service_dir)),
                                  allow_live=allow_live_brain or bool(_typed_env().flag(ALLOW_LIVE_BRAIN_VAR)))
    code_dir = REPO / "services" / "zoe-data"                # the CODE under test is always THIS checkout, never the settings dir
    root = STATE_DIR / tag
    port = free_port()
    password = secrets.token_hex(16)
    dsn = f"postgresql://{PG_USER}:{password}@127.0.0.1:{port}/{PG_DB}"
    assert_not_live(dsn, live_env.get("POSTGRES_URL"))
    # every check on what the children will be handed comes here, before a directory, a network, a container or a process exists
    plan = _plan_serve(root=root, dsn=dsn, service_dir=service_dir, live_env=live_env, code_dir=code_dir, brain_url=brain_url) if serve else None
    image = live_image()
    name = f"{PREFIX}-{tag}"
    for sub in ("home/.cache", "palace", "logs", "flue", "router_retrain", "voice-samples", "no-stt-models"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    # live_store_guard honours this marker (only under STATE_DIR) so the scratch palace is not classed as the household's
    (root / "palace" / ".zoe-harness-scratch").write_text("scratch palace: throwaway\n")
    for cache in SHARED_MODEL_CACHES:          # the memory embedder loads from the real model cache (read), never downloads
        real, link = Path.home() / ".cache" / cache, root / "home" / ".cache" / cache
        if real.is_dir() and not link.exists():
            link.symlink_to(real, target_is_directory=True)
    state = {"tag": tag, "root": str(root), "container": name, "network": name, "image": image, "pg_port": port, "dsn": dsn,
             "created_at": time.time(), "procs": {}, "serve": serve, "mem_available_before_mb": avail}
    if brain_url:
        state["brain_url"] = brain_url                       # recorded in the run's JSON (public())
        log(f"lab brain on this stack: {brain_url}")
    _write_state(state)
    try:
        _run(["docker", "network", "create", "--driver", "bridge", "--label", f"zoe.harness.scratch={tag}", name], timeout=30)
        env_file = root / "pg.env"
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"POSTGRES_USER={PG_USER}\nPOSTGRES_PASSWORD={password}\nPOSTGRES_DB={PG_DB}\n")
        _run(["docker", "run", "-d", "--rm", "--name", name, "--network", name, "--label", f"zoe.harness.scratch={tag}",
              "--memory", PG_MEMORY, "--memory-swap", PG_MEMORY, "--cpus", PG_CPUS, "--pids-limit", "256", "--shm-size", "64m",
              "--env-file", str(env_file), "-p", f"127.0.0.1:{port}:5432", image, "postgres", *PG_ARGS], timeout=60)
        env_file.unlink(missing_ok=True)
        _wait(lambda: _run(["docker", "exec", name, "pg_isready", "-U", PG_USER, "-d", PG_DB, "-h", "127.0.0.1"],
                           timeout=10, check=False).returncode == 0, 90, "scratch postgres")
        py = _service_python(python)
        t0 = time.monotonic()
        _run([py, "-m", "alembic", "upgrade", "head"], timeout=900, cwd=code_dir,
             env=dict(PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(Path.home()), LANG="C.UTF-8", POSTGRES_URL=dsn))
        apply_auth_ddl(name)
        state["migrate_s"] = round(time.monotonic() - t0, 1)
        log(f"scratch postgres {name} on 127.0.0.1:{port} migrated to head (+ auth DDL) in {state['migrate_s']} s")
        if serve:
            _serve(state, service_dir=service_dir, live_env=live_env, python=py, log=log, code_dir=code_dir, plan=plan)
        state["ram"] = measure(state)
        _write_state(state)
        return state
    except BaseException:
        down(tag, log=log)
        raise


def _flue_settings(service_dir: Path) -> dict:
    """The live Flue sidecar's settings, from the checkout ``service_dir`` belongs to."""
    return parse_env_file(Path(service_dir).resolve().parents[1] / "labs" / "flue-zoe-brain-2x" / ".env")


def _plan_serve(*, root: Path, dsn: str, service_dir: Path, live_env: dict, code_dir: Path, brain_url: Optional[str] = None) -> dict:
    """Everything ``_serve`` will start - ports, tokens and both child environments - built and CHECKED, with nothing started."""
    token, brain_token = secrets.token_hex(24), secrets.token_hex(24)
    zport, fport = free_port(), free_port()
    self_url, flue_url = f"http://127.0.0.1:{zport}", f"http://127.0.0.1:{fport}"
    flue_dir = code_dir.resolve().parents[1] / "labs" / "flue-zoe-brain-2x"
    node = shutil.which("node", path=str(Path.home() / ".nvm" / "current" / "bin")) or shutil.which("node")
    if not node or not (flue_dir / "dist" / "server.mjs").is_file():
        raise Refused(f"the Flue sidecar build ({flue_dir}/dist) or node is missing - build it in THIS checkout "
                      "(the scratch stack runs this checkout's code, never the main checkout's)")
    flue_live_env, arm_env = _flue_settings(service_dir), arm_env_from_environ()
    fenv = flue_env(flue_live_env, root=root, port=fport, data_url=self_url, token=token, brain_token=brain_token, brain_url=brain_url)
    zenv = harness_env(live_env, root=root, dsn=dsn, token=token, brain_token=brain_token, flue_url=flue_url,
                       self_url=self_url, arm_env=arm_env, brain_url=brain_url)
    if brain_url:
        live_ports = live_brain_ports(live_env, flue_live_env)
        assert_off_live_brain(fenv, brain_url, live_ports)
        assert_off_live_brain(zenv, brain_url, live_ports)
    assert_not_live(zenv["POSTGRES_URL"], live_env.get("POSTGRES_URL"))
    return dict(token=token, brain_token=brain_token, zport=zport, fport=fport, self_url=self_url, flue_url=flue_url, node=node,
                flue_dir=flue_dir, fenv=fenv, zenv=zenv, arm_env=arm_env)


def _serve(state: dict, *, service_dir: Path, live_env: dict, python: str, log=print, code_dir: Optional[Path] = None,
           plan: Optional[dict] = None) -> None:
    """``service_dir`` is where the LIVE settings are read; ``code_dir`` (default: the same) is the checkout whose code runs.
    ``plan`` is what ``up`` already built and checked (``_plan_serve``)."""
    code_dir = Path(code_dir if code_dir is not None else service_dir)
    root = Path(state["root"])
    plan = plan or _plan_serve(root=root, dsn=state["dsn"], service_dir=service_dir, live_env=live_env, code_dir=code_dir,
                               brain_url=state.get("brain_url"))
    token, brain_token, zport, fport = plan["token"], plan["brain_token"], plan["zport"], plan["fport"]
    self_url, flue_url, arm_env = plan["self_url"], plan["flue_url"], plan["arm_env"]
    state["procs"]["flue"] = _spawn([plan["node"], "dist/server.mjs"], env=plan["fenv"], cwd=plan["flue_dir"], log=root / "logs" / "flue.log")
    _write_state(state)                        # persist per spawn: if the next spawn fails, down() must still find (and stop) this one
    state["arm_env"] = arm_env                 # recorded in the run's JSON (public()); names only in the log
    if arm_env:
        log(f"arm env override on this stack: {', '.join(sorted(arm_env))}")
    state["procs"]["zoe_data"] = _spawn([python, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(zport)],
                                        env=plan["zenv"], cwd=code_dir, log=root / "logs" / "zoe-data.log")
    _write_state(state)
    state.update(base_url=self_url, flue_url=flue_url, token=token, brain_token=brain_token, zoe_data_port=zport, flue_port=fport)
    _write_state(state)
    # Both must answer: zoe-data's /health says nothing about the brain, and a Flue that died at start (bad build, missing dep,
    # port collision) would leave the harness measuring fallback replies from a dead brain.
    _wait(lambda: _http_ok(flue_url + "/health"), 120, "scratch Flue sidecar")
    _wait(lambda: _http_ok(self_url + "/health"), 240, "scratch zoe-data")
    log(f"scratch zoe-data on {self_url}, scratch Flue on {flue_url}")


def measure(state: dict) -> dict:
    procs = state.get("procs") or {}
    out = {"pg_mb": pg_mem_mb(state["container"]), "mem_available_mb": mem_available_mb()}
    for name, p in procs.items():
        out[name + "_mb"] = rss_mb(p.get("pid")) if _start_time(p.get("pid") or 0) == p.get("start") else None
    out["total_mb"] = round(sum(v for k, v in out.items() if k.endswith("_mb") and k != "mem_available_mb" and v), 1)
    return out


def _stop(p: dict) -> None:
    pid = int(p.get("pid") or 0)
    if not pid or _start_time(pid) != p.get("start"):          # gone, or the pid now belongs to someone else: never signal it
        return
    for sig, wait_s in ((signal.SIGTERM, 20.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        t0 = time.monotonic()
        while time.monotonic() - t0 < wait_s:
            if _start_time(pid) != p.get("start"):
                return
            time.sleep(0.25)


def down(tag: str, *, log=print, keep_root: bool = False) -> bool:
    """Tear the stack down: processes (only the ones this stack started), the container, the network, the scratch files."""
    state = load_state(tag) or {"tag": tag, "container": f"{PREFIX}-{tag}", "network": f"{PREFIX}-{tag}", "root": str(STATE_DIR / tag)}
    for p in (state.get("procs") or {}).values():
        _stop(p)
    _run(["docker", "rm", "-f", state["container"]], timeout=60, check=False)
    _run(["docker", "network", "rm", state["network"]], timeout=30, check=False)
    listed = _run(["docker", "ps", "-aq", "--filter", f"label=zoe.harness.scratch={tag}"], timeout=20, check=False)
    left = listed.stdout.strip()
    # removal is CONFIRMED only when docker answered the listing and nothing is left; otherwise the state stays so sweep_stale can retry
    # (a non-zero ``rm`` for a container that is already gone is fine: the listing is the authority)
    confirmed = listed.returncode == 0 and not left
    if not confirmed:
        left = left or "unconfirmed"
    if confirmed:
        if not keep_root:
            root = Path(state.get("root") or "")
            if root.is_dir() and STATE_DIR in root.parents:
                shutil.rmtree(root, ignore_errors=True)
        state_path(tag).unlink(missing_ok=True)
    log(f"scratch stack {tag} down" + (" (a container is still listed)" if left else ""))
    return not left


class ScratchStack:
    """``with ScratchStack(service_dir, serve=True) as st:`` - the harness entry point. ``st.dsn`` / ``st.base_url`` / ``st.token``
    are the scratch ones; the stack is torn down on exit, whatever happened inside."""

    def __init__(self, service_dir: Path, *, serve: bool = True, tag: Optional[str] = None, log=print):
        self.service_dir, self.serve, self.log = Path(service_dir), serve, log
        self.tag = tag or f"h{os.getpid()}"
        self.state: dict = {}

    def __enter__(self) -> "ScratchStack":
        self.state = up(self.tag, service_dir=self.service_dir, serve=self.serve, log=self.log)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.state["ram_at_end"] = measure(self.state) if self.state else None
        except Exception as e:  # measurement is evidence, never a reason to leak the stack
            self.state["ram_at_end"] = {"error": f"{type(e).__name__}: {e}"}
            self.log(f"end-of-run measure failed (teardown continues): {type(e).__name__}: {e}")
        finally:
            down(self.tag, log=self.log)

    @property
    def dsn(self) -> str:
        return self.state["dsn"]

    @property
    def base_url(self) -> str:
        return self.state.get("base_url") or ""

    @property
    def token(self) -> str:
        return self.state.get("token") or ""

    def public(self) -> dict:
        """What a harness may write into its results: no DSN, no token."""
        keep = ("tag", "image", "pg_port", "zoe_data_port", "flue_port", "migrate_s", "ram", "ram_at_end", "mem_available_before_mb", "arm_env",
                "brain_url")
        return dict((k, self.state.get(k)) for k in keep if k in self.state)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("up", "status", "down"):
        sp = sub.add_parser(name)
        sp.add_argument("--tag", default="manual")
        if name == "up":
            sp.add_argument("--serve", action="store_true", help="also start a scratch zoe-data + Flue pair")
            sp.add_argument("--service-dir", default=str(REPO / "services" / "zoe-data"))
            sp.add_argument("--python", default=None)
            sp.add_argument("--min-mem-mb", type=int, default=None)
            sp.add_argument("--brain-url", default=None, help=f"the lab llama-server this copy thinks with (default: {BRAIN_URL_VAR})")
            sp.add_argument("--allow-live-brain", action="store_true", help="let --brain-url name the live brain port (refused otherwise)")
    cd = sub.add_parser("check-dsn")
    cd.add_argument("--dsn-env", required=True, help="the NAME of an env var holding the DSN (the value is never printed)")
    cd.add_argument("--service-dir", default=str(REPO / "services" / "zoe-data"))
    args = ap.parse_args(argv)
    try:
        if args.cmd == "up":
            st = up(args.tag, service_dir=Path(args.service_dir), serve=args.serve, python=args.python, min_mem_mb=args.min_mem_mb,
                    brain_url=args.brain_url, allow_live_brain=args.allow_live_brain)
            print(json.dumps({"state_file": str(state_path(args.tag)), "ram": st.get("ram"), "migrate_s": st.get("migrate_s"),
                              "base_url": st.get("base_url")}, indent=1))
        elif args.cmd == "status":
            st = load_state(args.tag)
            if not st:
                print(f"scratch stack {args.tag} is not up")
                return 1
            print(json.dumps({"ram": measure(st), "pg_port": st.get("pg_port"), "base_url": st.get("base_url")}, indent=1))
        elif args.cmd == "down":
            return 0 if down(args.tag) else 1
        elif args.cmd == "check-dsn":
            live = service_env(Path(args.service_dir)).get("POSTGRES_URL")
            if is_live_dsn(os.environ.get(args.dsn_env, ""), live):
                print(f"{args.dsn_env}: LIVE (refused)")
                return 2
            print(f"{args.dsn_env}: scratch")
    except Refused as exc:
        print(f"harness_scratch: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
