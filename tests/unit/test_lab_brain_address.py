"""A scratch Zoe can think with a LAB brain (``ZOE_HARNESS_BRAIN_URL``), and nothing of it is left on the live one.

One address (``harness_scratch.brain_addresses``) moves the sidecar and every zoe-data reader together; unset, the scratch stack and the
live service resolve exactly what they did before. Nothing here starts a brain, a sidecar or a service.

Negative controls (run on a copy when this was written; each turns the named test red):
  * drop ``LLAMA_SERVER_URL`` from ``brain_addresses``      -> test_every_brain_address_moves_together, test_the_real_readers_resolve_...
  * add ``os.environ.get("ZOE_NEW_URL", "http://127.0.0.1:11434")`` to a zoe-data module -> test_no_new_hard_coded_brain_address
  * ``_check_port(11434)`` back in ``main.py``              -> test_the_runtime_probe_looks_at_the_brain_this_copy_uses
  * ignore ``allow_live`` / ``live_ports`` in ``lab_brain_url`` -> test_the_live_brain_is_refused_unless_asked_for_by_name
  * ``urlsplit(...).port`` for ``_url_port``, or ``OLLAMA_HOST`` left out of ``live_brain_ports`` -> test_every_live_setting_protects_its_port
  * build the plan inside ``_serve`` again (drop it from ``up``) -> test_a_refused_stack_creates_nothing
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
ZOE_DATA = REPO / "services" / "zoe-data"
sys.path.insert(0, str(REPO / "scripts" / "perf"))
sys.path.insert(0, str(ZOE_DATA))

import gemma_endpoint  # noqa: E402
import harness_scratch as hs  # noqa: E402

LAB = "http://127.0.0.1:18080"
LIVE_ENV = {"GEMMA_SERVER_URL": "http://127.0.0.1:11434/v1", "LLAMA_SERVER_URL": "http://127.0.0.1:11434/v1",
            "ZOE_LLAMA_URL": "http://127.0.0.1:11434", "ZOE_ROUTER_SIDECAR_URL": "http://127.0.0.1:11436", "ZOE_RESTRAINT": "shadow"}
FLUE_LIVE = {"ZOE_BRAIN_BASE_URL": "http://127.0.0.1:11434/v1"}


@pytest.fixture(autouse=True)
def _unset(monkeypatch):
    for name in (hs.BRAIN_URL_VAR, hs.ALLOW_LIVE_BRAIN_VAR, hs.ARM_ENV_VAR):
        monkeypatch.delenv(name, raising=False)


def _pair(live=LIVE_ENV, flue=FLUE_LIVE, **kw):
    z = hs.harness_env(live, root=Path("/tmp/x"), dsn="postgresql://s", token="t", brain_token="b", flue_url="http://127.0.0.1:40003",
                       self_url="http://127.0.0.1:40002", **kw)
    f = hs.flue_env(flue, root=Path("/tmp/x"), port=40003, data_url="http://127.0.0.1:40002", token="t", brain_token="b", **kw)
    return z, f


@pytest.mark.parametrize("live,flue", [(LIVE_ENV, FLUE_LIVE), ({}, {})])      # the second: nothing set live, every code default applies
def test_every_brain_address_moves_together(live, flue):
    z, f = _pair(live, flue, brain_url=LAB)
    assert (z["GEMMA_SERVER_URL"], z["LLAMA_SERVER_URL"], z["ZOE_LLAMA_URL"]) == (LAB + "/v1", LAB + "/v1", LAB)
    assert f["ZOE_BRAIN_BASE_URL"] == LAB + "/v1"
    assert not [k for env in (z, f) for k, v in env.items() if "11434" in v]
    if live:
        assert z["ZOE_ROUTER_SIDECAR_URL"] == "http://127.0.0.1:11436"         # the router stays shared compute


def test_unset_leaves_the_scratch_pair_exactly_as_it_was():
    z, f = _pair()
    assert {k: z[k] for k in LIVE_ENV} == LIVE_ENV and f["ZOE_BRAIN_BASE_URL"] == FLUE_LIVE["ZOE_BRAIN_BASE_URL"]
    assert hs.BRAIN_URL_VAR not in z and "OLLAMA_HOST" not in z
    z, f = _pair({}, {})
    assert z["GEMMA_SERVER_URL"] == "http://127.0.0.1:11434/v1"
    assert not {"LLAMA_SERVER_URL", "ZOE_LLAMA_URL", "OLLAMA_HOST", hs.BRAIN_URL_VAR} & set(z) and "ZOE_BRAIN_BASE_URL" not in f


@pytest.mark.parametrize("raw", [LAB, LAB + "/", LAB + "/v1", LAB + "/v1/", "http://localhost:18080", f"  {LAB} "])
def test_a_lab_address_has_one_canonical_form(raw):
    assert hs.lab_brain_url(raw, live_ports={11434}) == LAB


@pytest.mark.parametrize("raw", ["", "18080", "127.0.0.1:18080", "http://127.0.0.1", "http://192.0.2.7:18080", "http://0.0.0.0:18080",
                                 "https://127.0.0.1:18080", "http://u:p@127.0.0.1:18080", "http://127.0.0.1:18080/other",
                                 "http://127.0.0.1:18080/?a=1", "http://127.0.0.1:notaport", "http://127.0.0.1:99999",
                                 "http://127.0.0.1:18080@example.com:80"])
def test_anything_but_a_loopback_port_is_refused(raw):
    with pytest.raises(hs.Refused, match="loopback only"):
        hs.lab_brain_url(raw, live_ports={11434}, allow_live=True)


def test_the_live_brain_is_refused_unless_asked_for_by_name():
    moved = hs.live_brain_ports({"GEMMA_SERVER_URL": "http://127.0.0.1:12000/v1"}, {"ZOE_BRAIN_BASE_URL": "http://127.0.0.1:12001/v1"})
    assert moved == {11434, 12000, 12001}
    for port in moved:
        for host in ("127.0.0.1", "localhost"):
            with pytest.raises(hs.Refused, match=hs.ALLOW_LIVE_BRAIN_VAR):
                hs.lab_brain_url(f"http://{host}:{port}/v1", live_ports=moved)
            assert hs.lab_brain_url(f"http://{host}:{port}", live_ports=moved, allow_live=True) == f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("value,port", [("http://127.0.0.1:12000/v1", 12000), ("http://localhost", 80), ("http://localhost/v1", 80),
                                        ("https://localhost/v1", 443), ("127.0.0.1:12000", 12000)])
@pytest.mark.parametrize("name", ["GEMMA_SERVER_URL", "LLAMA_SERVER_URL", "ZOE_LLAMA_URL", "OLLAMA_HOST", "ZOE_BRAIN_BASE_URL"])
def test_every_live_setting_protects_its_port(name, value, port):
    live, flue = ({}, {name: value}) if name == "ZOE_BRAIN_BASE_URL" else ({name: value}, {})
    ports = hs.live_brain_ports(live, flue)
    assert ports == {11434, port}
    with pytest.raises(hs.Refused, match=hs.ALLOW_LIVE_BRAIN_VAR):
        hs.lab_brain_url(f"http://127.0.0.1:{port}", live_ports=ports)


def test_a_leftover_address_with_an_implicit_port_is_seen():
    for value in ("http://localhost", "http://127.0.0.1/v1", "x,http://localhost/v1"):
        with pytest.raises(hs.Refused, match="ZOE_ODD"):
            hs.assert_off_live_brain({"ZOE_ODD": value}, LAB, {11434, 80})
    hs.assert_off_live_brain({"A": "http://localhost:81", "B": "https://localhost", "C": "http://example.com"}, LAB, {11434, 80})


def _up(monkeypatch, tmp_path, *, live=LIVE_ENV, build=True, calls=None, **kw):
    """``up`` with docker, the disk state and the spawns faked; returns (the spawned environments, the final state). ``calls``
    collects every step that creates something."""
    spawned: dict = {}
    calls = [] if calls is None else calls
    (tmp_path / "labs" / "flue-zoe-brain-2x" / "dist").mkdir(parents=True)
    (tmp_path / "labs" / "flue-zoe-brain-2x" / "dist" / ("server.mjs" if build else "other")).write_text("")
    svc = tmp_path / "services" / "zoe-data"
    svc.mkdir(parents=True)
    monkeypatch.setattr(hs, "REPO", tmp_path)
    monkeypatch.setattr(hs, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hs, "_typed_env", lambda te=hs._typed_env(): te)
    monkeypatch.setattr(hs.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setattr(hs, "service_env", lambda *_a, **_k: dict(live))
    monkeypatch.setattr(hs, "live_image", lambda: "sha256:x")
    monkeypatch.setattr(hs, "mem_available_mb", lambda: 99999)
    monkeypatch.setattr(hs, "_run", lambda cmd, **k: (calls.append(cmd[:3]), subprocess.CompletedProcess(cmd, 0, "", ""))[1])
    monkeypatch.setattr(hs, "apply_auth_ddl", lambda *_: None)
    monkeypatch.setattr(hs, "_wait", lambda *_: None)
    monkeypatch.setattr(hs, "measure", lambda *_: {})

    def spawn(cmd, *, env, cwd, log):
        calls.append(log.stem)
        spawned[log.stem] = env
        return {"pid": 0, "start": None, "cmd": []}
    monkeypatch.setattr(hs, "_spawn", spawn)
    return spawned, hs.up("t", service_dir=svc, python="python3", log=lambda *_: None, **kw)


def test_the_setting_reaches_both_processes_and_the_record(monkeypatch, tmp_path):
    monkeypatch.setenv(hs.BRAIN_URL_VAR, LAB + "/v1")
    spawned, state = _up(monkeypatch, tmp_path, serve=True)
    assert spawned["flue"]["ZOE_BRAIN_BASE_URL"] == spawned["zoe-data"]["GEMMA_SERVER_URL"] == LAB + "/v1"
    stack = hs.ScratchStack(Path("/x"), tag="t")
    stack.state = state
    assert stack.public()["brain_url"] == LAB


def test_unset_changes_neither_process_nor_the_record(monkeypatch, tmp_path):
    monkeypatch.setattr(hs, "brain_addresses", lambda *_: pytest.fail("called with the setting unset"))
    monkeypatch.setattr(hs, "lab_brain_url", lambda *_a, **_k: pytest.fail("called with the setting unset"))
    spawned, state = _up(monkeypatch, tmp_path, serve=True)
    assert spawned["zoe-data"]["GEMMA_SERVER_URL"] == LIVE_ENV["GEMMA_SERVER_URL"] and "brain_url" not in state


@pytest.mark.parametrize("kw,match", [
    (dict(serve=True, brain_url="http://127.0.0.1:11434"), "LIVE brain"),
    (dict(serve=True, brain_url="http://127.0.0.1:80", live={"OLLAMA_HOST": "http://localhost"}), "LIVE brain"),
    (dict(serve=False, brain_url=LAB), "--serve"),
    (dict(serve=True, brain_url=LAB, live={"ZOE_ODD": "127.0.0.1:11434"}), "ZOE_ODD"),      # only the child-environment check sees this
    (dict(serve=True, brain_url=LAB, build=False), "sidecar build"),
])
def test_a_refused_stack_creates_nothing(monkeypatch, tmp_path, kw, match):
    """No directory, state file, network, container, migration or process: every check runs before the first of them."""
    calls: list = []
    with pytest.raises(hs.Refused, match=match):
        _up(monkeypatch, tmp_path, calls=calls, **kw)
    assert calls == [] and not (tmp_path / "state").exists()


def test_the_creation_record_is_not_empty_for_a_good_stack(monkeypatch, tmp_path):
    """The control for the test above: the same fakes do record a stack that is allowed."""
    calls: list = []
    _up(monkeypatch, tmp_path, calls=calls, serve=True, brain_url=LAB)
    assert ["docker", "network", "create"] in calls and calls[-2:] == ["flue", "zoe-data"] and (tmp_path / "state").exists()


def test_the_live_port_is_used_when_asked_for_by_name(monkeypatch, tmp_path):
    monkeypatch.setenv(hs.ALLOW_LIVE_BRAIN_VAR, "1")
    spawned, _ = _up(monkeypatch, tmp_path, serve=True, brain_url="http://127.0.0.1:11434")
    assert spawned["zoe-data"]["ZOE_LLAMA_URL"] == "http://127.0.0.1:11434"


def test_a_leftover_live_address_refuses_the_stack():
    """A copied flag or an arm override can carry ``host:port`` without a scheme, which the location filters let through."""
    with pytest.raises(hs.Refused, match="ZOE_ODD") as exc:
        hs.assert_off_live_brain({"ZOE_ODD": "127.0.0.1:11434", "OK": LAB, "LONGER": "127.0.0.1:114345"}, LAB, {11434})
    assert "127.0.0.1" not in str(exc.value) and "OK" not in str(exc.value) and "LONGER" not in str(exc.value)
    hs.assert_off_live_brain({"ZOE_ODD": "127.0.0.1:11434"}, None, {11434})                              # unset: no opinion


_RESOLVE = """
import json, gemma_endpoint, intent_classifier_llm, memory_digest, system_stats, ui_compose, pi_intent_classifier, os
import night_mind, omi_day_review
seen = []
system_stats._http_status = lambda url, judge: seen.append(url)
for id_, _n, probe in system_stats._service_probes():
    if id_ == "brain": probe()
print(json.dumps([gemma_endpoint.gemma_base(), intent_classifier_llm._LLAMA_BASE, memory_digest._GEMMA_URL, ui_compose._GEMMA_URL,
                  seen[0], pi_intent_classifier._pi_subprocess_env(os.environ)["OLLAMA_HOST"],
                  night_mind.config_from_env().url, omi_day_review.config_from_env().url]))
"""


@pytest.mark.parametrize("brain,base", [(None, "http://127.0.0.1:11434"), (LAB, LAB)])
def test_the_real_readers_resolve_to_the_lab_or_exactly_the_live_address(brain, base, tmp_path):
    """The real modules, in the service's own interpreter (this one in CI), with the environment the scratch zoe-data gets."""
    env, _ = _pair({}, {}, **({"brain_url": brain} if brain else {}))
    env.update(HOME=str(tmp_path), MEMPALACE_DATA_DIR=str(tmp_path / "palace"), PYTHONDONTWRITEBYTECODE="1")
    res = subprocess.run([hs._service_python(None), "-c", _RESOLVE], cwd=ZOE_DATA, env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr[-2000:]
    assert json.loads(res.stdout.splitlines()[-1]) == [base, base + "/v1", base, base + "/v1", base + "/health", base, base, base]


def _exec(nodes, ns):
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<extract>", "exec"), ns)  # noqa: S102 - our own source
    return ns


@pytest.mark.parametrize("setting,port", [("", 11434), (LAB, 18080)])
def test_the_runtime_probe_looks_at_the_brain_this_copy_uses(monkeypatch, setting, port):
    fn = next(n for n in ast.walk(ast.parse((ZOE_DATA / "main.py").read_text()))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "_probe_runtimes")
    seen: list = []

    async def refuse(host, p):
        seen.append((host, p))
        raise OSError
    monkeypatch.setattr(asyncio, "open_connection", refuse)
    helper = gemma_endpoint.lab_brain_port if setting else lambda *_: pytest.fail("called with the setting unset")
    ns = _exec([fn], {"env_str": lambda name: {hs.BRAIN_URL_VAR: setting}[name], "lab_brain_port": helper, "_RUNTIME_HEALTH": {},
                      "logger": logging.getLogger("t")})
    asyncio.run(ns["_probe_runtimes"]())
    assert seen == [("127.0.0.1", port)]


@pytest.mark.parametrize("setting,port", [("", 11434), (LAB, 18080)])
def test_the_self_report_looks_at_the_brain_this_copy_uses(setting, port):
    def assigns(node, name):
        return isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name

    block = next(body for n in ast.walk(ast.parse((ZOE_DATA / "mcp_server.py").read_text()))
                 for body in (getattr(n, "body", None),) if isinstance(body, list) and any(assigns(s, "brain_port") for s in body))
    start = next(i for i, s in enumerate(block) if assigns(s, "brain_port"))
    assert assigns(block[start + 2], "services")
    ns = _exec(block[start:start + 3], {"env_str": lambda name: {hs.BRAIN_URL_VAR: setting}[name], "_port_open": lambda _h, p: p})
    assert [(s["port"], s["up"]) for s in ns["services"] if s["name"] == "llama-server"] == [(port, port)]


#: where zoe-data may name the live brain port with no environment name beside it, and how often
_KNOWN_LITERALS = {
    "gemma_endpoint.py": 1,      # THE default behind GEMMA_SERVER_URL
    "memory_digest.py": 1, "night_mind.py": 1, "omi_day_review.py": 1,      # the same default, for an empty GEMMA_SERVER_URL
    "main.py": 1, "mcp_server.py": 1,      # the port probes, when ZOE_HARNESS_BRAIN_URL is unset
    "routers/system.py": 1,      # a port LABEL in the admin runtime list; nothing connects to it
    "panel_compose.py": 1,       # a deny list: ports the card writer may never use
    "agent_sync.py": 4,          # prose
}


def _brain_literals(text: str):
    """(environment names read with the live brain as their default, other literals naming its port), docstrings left out."""
    tree, named, loose = ast.parse(text), set(), 0
    skip = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}

    def hit(n):
        return isinstance(n, ast.Constant) and id(n) not in skip and (
            n.value == 11434 or (isinstance(n.value, str) and re.search(r"(?<!\d)11434(?!\d)", n.value)))
    for node in ast.walk(tree):
        args = getattr(node, "args", None)
        if isinstance(node, ast.Call) and len(args) == 2 and hit(args[1]) and isinstance(args[0], ast.Constant) \
                and re.fullmatch(r"[A-Z][A-Z0-9_]+", str(args[0].value)):
            named.add(args[0].value)
            skip.add(id(args[1]))
    return named, sum(1 for n in ast.walk(tree) if hit(n))


def test_no_new_hard_coded_brain_address():
    """Every address of the brain is an environment name ``brain_addresses`` moves, or a known literal above. A new one would leave a
    lab copy talking to the live brain: read ``gemma_endpoint.gemma_base()`` instead, or add the name to ``brain_addresses``."""
    names, loose = set(), {}
    for path in sorted(ZOE_DATA.rglob("*.py")):
        rel = path.relative_to(ZOE_DATA)
        if "tests" in rel.parts or path.name == "flag_registry.py":            # the registry declares defaults, it calls nothing
            continue
        text = path.read_text(errors="replace")
        if "11434" not in text:
            continue
        found, n = _brain_literals(text)
        names |= found
        if n:
            loose[rel.as_posix()] = n
    assert "GEMMA_SERVER_URL" in names, "control: the scan finds the known reader"
    assert names - set(hs.brain_addresses(LAB)["zoe_data"]) == set()
    assert loose == _KNOWN_LITERALS


def test_the_sidecar_and_the_pi_provider_read_only_the_moved_names():
    moved = {k for env in hs.brain_addresses(LAB).values() for k in env} | {"ZOE_CORE_MODEL_URL"}      # never copied to a scratch Zoe
    hits = []
    for tree in (REPO / "labs/flue-zoe-brain-2x/src", REPO / "services/zoe-core/extensions"):
        for path in sorted(tree.rglob("*.ts")):
            code = re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", path.read_text(), flags=re.S)
            for m in re.finditer(r"((?:process\.env\.\w+\s*\?\?\s*)*)[\"'`][^\"'`\n]*\b11434\b", code):
                hits.append((path.name, set(re.findall(r"env\.(\w+)", m.group(1)))))
    assert [name for name, _ in hits] == ["capped-completions.ts", "provider-local-gemma.ts"]
    assert all(names and names <= moved for _, names in hits), hits


def test_the_live_port_is_the_units():
    unit = (REPO / "scripts/setup/systemd/llama-server.service").read_text()
    assert f"--port {hs.LIVE_BRAIN_PORT} " in unit
    assert hs.urlsplit(gemma_endpoint._DEFAULT_BASE).port == hs.LIVE_BRAIN_PORT
    for path in (REPO / "scripts/setup/systemd").rglob("*"):                   # no unit ever sets the lab setting
        if path.is_file():
            assert hs.BRAIN_URL_VAR not in path.read_text(errors="replace"), path.name
