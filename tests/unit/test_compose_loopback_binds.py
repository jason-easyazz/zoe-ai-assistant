"""Every port Zoe publishes from Docker is loopback-only unless it is on the LAN ledger.

A bare ``"5432:5432"`` (or ``8007:8007``) publishes on ``0.0.0.0`` + ``[::]``. Until
2026-09-27 that exposed two services to every host on the LAN:

  - ``zoe-database`` (PostgreSQL, ``pg_hba`` = ``host all all all scram-sha-256``), so any
    LAN client could attempt a login against a server carrying login-gated CVSS 8.8 bugs;
  - ``homeassistant-mcp-bridge``, which has NO inbound auth at all, so any LAN client
    could drive Home Assistant through it.

Neither had a LAN consumer: host-native zoe-data uses ``localhost``/``127.0.0.1`` and
containers use the ``zoe-network`` service names. So the rule is inverted into a ledger:
a published port is loopback-bound, or it is listed in ``LAN_LEDGER`` with the reason it
must be reachable from the LAN. Adding a new LAN-facing port is then a reviewed decision
in this file instead of a YAML default nobody looked at.

The second guard is the coupling that made the fix non-trivial: a container that reaches
a host port through ``host.docker.internal`` (the docker0 gateway, NOT loopback) cannot
reach a ``127.0.0.1`` publish. ``multica-backend`` did exactly that for Postgres, so the
loopback bind would have silently cut Multica off. Any such pairing is red here.

Negative controls (run 2026-09-27, each turned this file red, then reverted):
  - ``"127.0.0.1:5432:5432"`` -> ``"5432:5432"`` and -> ``"0.0.0.0:5432:5432"``
  - ``"127.0.0.1:8007:8007"`` -> ``8007:8007``
  - multica ``DATABASE_URL`` host ``zoe-database`` -> ``host.docker.internal``
  - a ledger entry for a service/port that no longer exists (stale ledger)
  - pgvector image back to the floating ``pgvector/pgvector:pg17`` tag
  - ``--no-deps`` dropped from one deploy.yml ``compose up`` / from system_updates.py

``pytest.importorskip("yaml")``: PyYAML reaches the slim GitHub lane only transitively,
and per tests/AGENTS.md a tests/unit module must at least COLLECT there. The Jetson
catch-all lane runs this directory unconditionally.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.modules.yml",
    "modules/omnigent/docker-compose.module.yml",
)

# (compose file, service, container port[/proto]) -> why it must be reachable from the LAN.
# Keep reasons concrete. "not reviewed" entries are pre-existing exposures this guard
# grandfathers; narrowing them is a separate, deliberate change.
LAN_LEDGER: dict[tuple[str, str, str], str] = {
    ("docker-compose.yml", "zoe-ui", "80"): "front door: browsers + Pi kiosk (nginx)",
    ("docker-compose.yml", "zoe-ui", "443"): "front door: browsers + Pi kiosk (nginx, TLS)",
    ("docker-compose.yml", "zoe-auth", "8002"): (
        "OIDC issuer at zoe.local:8002 (Omnigent/browser OIDC path) — not reviewed; "
        "nginx also proxies it internally via zoe-auth:8002"
    ),
    ("docker-compose.yml", "livekit", "7880"): "LiveKit signalling for LAN browsers",
    ("docker-compose.yml", "livekit", "50000-50200/udp"): "LiveKit WebRTC media (UDP)",
    ("docker-compose.yml", "keeper", "8787"): (
        "keeper calendar sync (opt-in profile) — not reviewed"
    ),
}

# (compose file, service) -> why it runs on the HOST's network. A host-network service
# has no `ports:` list, so the ledger above cannot see it: every port it opens is on the
# home network unless the program itself binds to loopback. Each one is therefore a
# deliberate, reviewed exposure recorded here.
HOST_NETWORK_LEDGER: dict[tuple[str, str], str] = {
    ("docker-compose.yml", "homeassistant"): (
        "device discovery (mDNS/SSDP) and device callbacks; :8123 UI + companion apps, "
        "as the old 8123:8123 publish was"
    ),
    ("docker-compose.modules.yml", "music-assistant"): (
        "player discovery and streaming to AirPlay/Cast/Sonos/DLNA speakers; :8095 is on "
        "the home network (its own web UI is gated by nginx + ma_ui_gate)"
    ),
}


def _load(rel: str) -> dict:
    return yaml.safe_load((REPO / rel).read_text(encoding="utf-8")) or {}


def _parse_port(entry) -> tuple[str | None, str, str]:
    """Return (host_ip, published, target[/proto]) for a compose `ports:` entry."""
    if isinstance(entry, dict):  # long syntax
        proto = entry.get("protocol")
        target = str(entry.get("target"))
        if proto and proto != "tcp":
            target = f"{target}/{proto}"
        return entry.get("host_ip"), str(entry.get("published", "")), target
    if not isinstance(entry, str):
        # An unquoted `22:22` is a YAML 1.1 base-60 INT (1342) — refuse to guess.
        raise AssertionError(f"port entry {entry!r} is not a string; quote it")
    text, _, proto = entry.partition("/")
    suffix = f"/{proto}" if proto else ""
    m = re.fullmatch(r"\[([0-9a-fA-F:]+)\]:([^:]+):([^:]+)", text)  # [::1]:h:c
    if m:
        return m.group(1), m.group(2), m.group(3) + suffix
    parts = text.split(":")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2] + suffix
    if len(parts) == 2:
        return None, parts[0], parts[1] + suffix
    return None, "", parts[0] + suffix  # container port only: ephemeral host port


def _published_ports():
    for rel in COMPOSE_FILES:
        for name, svc in (_load(rel).get("services") or {}).items():
            for entry in (svc or {}).get("ports") or []:
                host_ip, published, target = _parse_port(entry)
                yield rel, name, entry, host_ip, published, target


def _is_loopback(host_ip: str | None) -> bool:
    if not host_ip:
        return False
    try:
        return ipaddress.ip_address(host_ip.strip("[]")).is_loopback
    except ValueError:
        return False


def test_parser_reads_the_bind_forms_compose_accepts():
    assert _parse_port("5432:5432") == (None, "5432", "5432")
    assert _parse_port("127.0.0.1:5432:5432") == ("127.0.0.1", "5432", "5432")
    assert _parse_port("0.0.0.0:5432:5432") == ("0.0.0.0", "5432", "5432")
    assert _parse_port("[::1]:5432:5432") == ("::1", "5432", "5432")
    assert _parse_port("50000-50200:50000-50200/udp") == (
        None, "50000-50200", "50000-50200/udp",
    )
    assert _parse_port({"target": 80, "published": 8080, "host_ip": "127.0.0.1"}) == (
        "127.0.0.1", "8080", "80",
    )
    assert not _is_loopback(None) and not _is_loopback("0.0.0.0")
    assert _is_loopback("127.0.0.1") and _is_loopback("::1")


def test_every_published_port_is_loopback_or_on_the_lan_ledger():
    offenders = []
    for rel, name, entry, host_ip, _published, target in _published_ports():
        if (rel, name, target) in LAN_LEDGER:
            continue
        if not _is_loopback(host_ip):
            offenders.append(f"{rel}: {name} publishes {entry!r}")
    assert not offenders, (
        "These ports are published beyond loopback (a bare 'H:C' binds 0.0.0.0 + [::]) "
        "and are not on LAN_LEDGER. Bind them as '127.0.0.1:H:C', or — if a LAN host "
        "genuinely needs them — add a ledger entry saying who:\n  " + "\n  ".join(offenders)
    )


def test_database_and_ha_bridge_are_loopback_only():
    """Named explicitly so a ledger edit cannot quietly re-expose them."""
    wanted = {("zoe-database", "5432"), ("homeassistant-mcp-bridge", "8007")}
    seen = set()
    for rel, name, entry, host_ip, _published, target in _published_ports():
        if (name, target) in wanted:
            seen.add((name, target))
            assert rel == "docker-compose.yml"
            assert (rel, name, target) not in LAN_LEDGER
            assert host_ip == "127.0.0.1", f"{name} must publish on 127.0.0.1, got {entry!r}"
    assert seen == wanted, f"expected published ports {sorted(wanted)}, found {sorted(seen)}"


def test_lan_ledger_has_no_stale_entries():
    live = {(rel, name, target) for rel, name, _e, _h, _p, target in _published_ports()}
    stale = sorted(set(LAN_LEDGER) - live)
    assert not stale, f"LAN_LEDGER entries with no matching published port: {stale}"


def _env_values(svc: dict) -> list[str]:
    env = svc.get("environment") or []
    if isinstance(env, dict):
        return [str(v) for v in env.values() if v is not None]
    return [str(e) for e in env]


def test_no_container_reaches_a_loopback_publish_through_the_docker_gateway():
    loopback_host_ports = {
        published
        for _rel, _name, _entry, host_ip, published, _target in _published_ports()
        if _is_loopback(host_ip) and published
    }
    assert {"5432", "8007"} <= loopback_host_ports
    offenders = []
    for rel in COMPOSE_FILES:
        for name, svc in (_load(rel).get("services") or {}).items():
            for value in _env_values(svc or {}):
                for port in re.findall(r"host\.docker\.internal:(\d+)", value):
                    if port in loopback_host_ports:
                        # Report the host:port only — env values can carry credentials.
                        offenders.append(f"{rel}: {name} -> host.docker.internal:{port}")
    assert not offenders, (
        "host.docker.internal is the docker0 gateway, not loopback, so it cannot reach a "
        "127.0.0.1 publish. Use the zoe-network service name instead "
        "(e.g. zoe-database:5432):\n  " + "\n  ".join(offenders)
    )


def test_multica_reaches_postgres_by_service_name():
    svc = _load("docker-compose.modules.yml")["services"]["multica-backend"]
    url = (svc.get("environment") or {}).get("DATABASE_URL", "")
    assert re.search(r"@zoe-database:5432/multica\b", url), (
        "multica-backend must reach Postgres over zoe-network as zoe-database:5432"
    )


def test_database_image_is_digest_pinned_on_pg17():
    image = _load("docker-compose.yml")["services"]["zoe-database"]["image"]
    assert image.startswith("pgvector/pgvector:"), image
    assert "-pg17@sha256:" in image, (
        "zoe-database must be pinned by digest to a pgvector *-pg17 tag (a floating tag "
        "is how the box sat on PostgreSQL 17.10; a new MAJOR needs dump/restore)"
    )


def test_automated_compose_ups_never_converge_the_database():
    """CD and the in-app updater must not recreate Postgres as a side effect.

    `docker compose up -d zoe-auth` also converges zoe-auth's depends_on target, so any
    edit to the zoe-database block (this PR's image bump + loopback bind) would have been
    applied by the NEXT deploy, without a pg_dumpall and without recreating
    multica-backend (a different compose file). Measured with `docker compose --dry-run`.
    """
    deploy = (REPO / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    ups = re.findall(r"^\s*docker compose up\b[^\n]*", deploy, flags=re.M)
    assert ups, "deploy.yml no longer runs `docker compose up` — update this guard"
    for cmd in ups:
        assert "--no-deps" in cmd, f"deploy.yml compose up without --no-deps: {cmd.strip()!r}"

    updater = (REPO / "services/zoe-data/system_updates.py").read_text(encoding="utf-8")
    m = re.search(r'"docker", "compose", "-f", COMPOSE_FILE,\s*"up",([^\n]*)', updater)
    assert m, "system_updates.py compose-up call not found — update this guard"
    assert '"--no-deps"' in m.group(1), "system_updates.py compose up must pass --no-deps"


def test_every_compose_service_has_bounded_json_file_logs():
    """No service may fall back to Docker's uncapped json-file default.

    2026-10-04 log review: container logs had no ``max-size`` anywhere --
    ``zoe-multica-backend`` alone held 621 MB after seven weeks and ``docker logs``
    needed a ``--since`` to be usable at all. The anchor in each compose file bounds
    every service it defines; a service added later without ``logging:`` (or one whose
    cap drifts to something unbounded) is red here. Takes effect when a container is
    (re)created -- see docs/knowledge/docker-log-and-memory-limits.md for the daemon half.
    """
    seen = 0
    for rel in COMPOSE_FILES:
        for name, svc in (_load(rel).get("services") or {}).items():
            logging = (svc or {}).get("logging") or {}
            where = f"{rel}:{name}"
            assert logging.get("driver") == "json-file", f"{where}: logging.driver must be json-file"
            opts = logging.get("options") or {}
            size = str(opts.get("max-size", ""))
            m = re.fullmatch(r"(\d+)([kmg])", size)
            assert m, f"{where}: logging.options.max-size missing/unparseable ({size!r})"
            mb = int(m.group(1)) * {"k": 1 / 1024, "m": 1, "g": 1024}[m.group(2)]
            assert 0 < mb <= 50, f"{where}: max-size {size} is not a real cap (<= 50m)"
            files = int(opts.get("max-file", 0))
            assert 2 <= files <= 10, f"{where}: max-file {files} (rotation needs >= 2 files)"
            seen += 1
    assert seen >= 13, f"only {seen} services checked -- a compose file stopped being read"


def test_multica_is_loopback_only_and_closed_to_signup():
    """The board's API (8080) and UI (3000) must not be published to the LAN.

    Anyone on the home network could reach both ports, sign up (ALLOW_SIGNUP) and use the
    development verification code. The LAN route is nginx, which uses the zoe-network
    service names; host processes use 127.0.0.1.
    """
    svcs = _load("docker-compose.modules.yml")["services"]
    for name, port in (("multica-backend", "8080"), ("multica-web", "3000")):
        entries = [_parse_port(e) for e in svcs[name].get("ports") or []]
        assert entries, f"{name} no longer publishes {port}: host consumers (zoe-data, executor) lose it"
        for host_ip, published, target in entries:
            assert target == port and published == port
            assert host_ip == "127.0.0.1", f"{name} must publish on 127.0.0.1 only, got {host_ip!r}"
        assert ("docker-compose.modules.yml", name, port) not in LAN_LEDGER
    env = svcs["multica-backend"]["environment"]
    # YAML quoting matters: an unquoted false would arrive as the bool False and be
    # stringified by compose as "false" too, but the string is what upstream parses.
    assert str(env.get("ALLOW_SIGNUP")).lower() == "false", "ALLOW_SIGNUP must be false"


def test_multica_dev_code_comes_from_the_environment_never_a_literal():
    """The dev verification code is the board's login while there is no email backend, so
    it must be set from the root .env (a long random owner-chosen value), not committed."""
    env = _load("docker-compose.modules.yml")["services"]["multica-backend"]["environment"]
    assert env.get("MULTICA_DEV_VERIFICATION_CODE") == "${MULTICA_DEV_CODE}"


def _host_network_services():
    for rel in COMPOSE_FILES:
        for name, svc in (_load(rel).get("services") or {}).items():
            if str((svc or {}).get("network_mode", "")) == "host":
                yield rel, name


def test_every_host_network_service_is_on_the_host_network_ledger():
    live = set(_host_network_services())
    unlisted = sorted(live - set(HOST_NETWORK_LEDGER))
    assert not unlisted, (
        f"services on the host network that are not on HOST_NETWORK_LEDGER: {unlisted}. "
        "Host networking puts every port the service opens on the home network; add the "
        "service with a concrete reason, or give it a bridge network and loopback ports."
    )
    stale = sorted(set(HOST_NETWORK_LEDGER) - live)
    assert not stale, f"HOST_NETWORK_LEDGER entries that are no longer host-network: {stale}"


def test_home_assistant_host_network_keeps_the_names_it_calls():
    """On the host network Docker's DNS is gone, so the names must be mapped by hand."""
    services = _load("docker-compose.yml")["services"]
    ha = services["homeassistant"]
    assert ha.get("network_mode") == "host"
    assert "ports" not in ha and "networks" not in ha  # both are invalid with host mode
    ha_hosts = {str(h).split(":")[0]: str(h).split(":", 1)[1] for h in ha.get("extra_hosts", [])}
    assert ha_hosts.get("homeassistant-mcp-bridge") == "127.0.0.1"
    assert ha_hosts.get("zoe.local") == "127.0.0.1"
    bridge_hosts = [str(h) for h in services["homeassistant-mcp-bridge"].get("extra_hosts", [])]
    assert "homeassistant:host-gateway" in bridge_hosts
