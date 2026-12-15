"""Pin the llama.cpp swa-full state patch pack: shape of the patch, the build recipe's guard, the lab script's helpers.

Break it: point ``apply_and_build.sh`` at the live tree and it must refuse; drop the ``keep_masked_swa`` flag from the patch and the
first test fails.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
PK = REPO / "scripts" / "setup" / "llama-patches"


def test_patch_is_small_and_gated_on_swa_full():
    p = (PK / "b13004-swa-full-state.patch").read_text()
    assert "keep_masked_swa" in p and "set_keep_masked_swa(swa_full)" in p
    assert "src/llama-kv-cache.cpp" in p and "src/llama-kv-cache-iswa.cpp" in p
    changed = [ln for ln in p.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    assert len(changed) < 30


def _run_recipe(home: Path, dest) -> "subprocess.CompletedProcess":
    """The recipe under a fake HOME. A recipe that fails to refuse would only ever touch ``home`` (a temp dir), never the real tree;
    a timeout (it passed the guard and sits in its wait/build steps) is reported as a failed refusal. The host-load gate
    (a running voice landing via ``pgrep``, MemAvailable via ``awk``) is stubbed CLEAR so the result never depends on the box."""
    fake = home / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "pgrep").write_text("#!/bin/sh\nexit 1\n")
    (fake / "awk").write_text("#!/bin/sh\necho 99999999\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    try:
        return subprocess.run(["bash", str(PK / "apply_and_build.sh"), "--dest", str(dest)],
                              env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([], 99, "", "did not refuse (still running past the guard)")


def _live(home: Path) -> Path:
    live = home / "llama.cpp-b13004"
    live.mkdir()
    return live


def test_build_recipe_refuses_the_live_tree(tmp_path):
    live = _live(tmp_path)
    r = _run_recipe(tmp_path, live)
    assert r.returncode == 2 and "refusing" in r.stderr


def test_build_recipe_refuses_a_destination_inside_the_live_tree(tmp_path):
    live = _live(tmp_path)
    for dest in (live / "sub", live / "a" / "b", str(live) + "/./x/../y", str(live) + "/"):
        r = _run_recipe(tmp_path, dest)
        assert r.returncode == 2 and "refusing" in r.stderr, dest
    assert list(live.iterdir()) == []   # nothing was created in the (fake) live tree


def test_build_recipe_refuses_a_symlink_into_the_live_tree_and_a_parent_of_it(tmp_path):
    live = _live(tmp_path)
    link = tmp_path / "innocent"
    link.symlink_to(live)
    r = _run_recipe(tmp_path, link / "build")
    assert r.returncode == 2 and "refusing" in r.stderr
    r = _run_recipe(tmp_path, tmp_path)   # contains the live tree
    assert r.returncode == 2 and "contains the live tree" in r.stderr
    assert list(live.iterdir()) == []


def test_control_a_sibling_destination_passes_the_guard(tmp_path):
    """A name that merely shares the live tree's prefix is not inside it: the recipe gets past the guard (and, with no source to copy
    here, fails or waits later, never with the guard's message)."""
    _live(tmp_path)
    dest = tmp_path / "llama.cpp-b13004-swafix"
    r = _run_recipe(tmp_path, dest)
    assert "refusing" not in r.stderr
    # ... and it really reached the NEXT step: the destination was created, and the (absent) source made the patch step fail there
    assert dest.is_dir() and r.returncode == 1 and "patch does not apply" in r.stderr


def test_lab_script_refuses_the_live_port_and_filler_is_stable():
    spec = importlib.util.spec_from_file_location("swa_lab", REPO / "scripts" / "perf" / "swa_full_state_lab.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.filler(50, 7) == mod.filler(50, 7) != mod.filler(50, 8)
    with pytest.raises(SystemExit, match="scratch port"):
        sys.argv = ["x", "--server", "/bin/true", "--model", "m", "--port", "11434"]
        mod.main()


def _lab():
    spec = importlib.util.spec_from_file_location("swa_lab_fresh", REPO / "scripts" / "perf" / "swa_full_state_lab.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_each_cold_control_gets_a_fresh_server_and_no_prompt_cache(monkeypatch, tmp_path):
    mod = _lab()
    started: list = []
    cold_calls: list = []

    class FakeServer:
        def __init__(self, a, cache_ram, log):
            started.append(log)
            open(log, "w").write("")
            self.port = 50000 + len(started)

        def stop(self):
            pass

    def fake_complete(port, prompt, n_predict=12, cache_prompt=True):
        if port != 50001:                       # any server after the first is a cold reference
            cold_calls.append((port, cache_prompt))
        return {"text": "t", "prompt_n": 1, "cache_n": 0, "prompt_ms": 0, "tokens_cached": 0}

    monkeypatch.setattr(mod, "Server", FakeServer)
    monkeypatch.setattr(mod, "complete", fake_complete)
    monkeypatch.setattr(mod, "tokens", lambda port, text: list(range(3000)))
    monkeypatch.setattr(mod, "detok", lambda port, toks: "x")
    monkeypatch.chdir(tmp_path)
    before = set(os.listdir(tmp_path))
    monkeypatch.setattr(sys, "argv", ["x", "--server", "/bin/true", "--model", "m", "--label", "unit-fresh",
                                      "--log-dir", str(tmp_path)])
    assert mod.main() == 0
    assert all(Path(p).parent == tmp_path for p in started), "every server log lives under the test's tmp dir"
    assert set(os.listdir(tmp_path)) - before == {Path(p).name for p in started}, "nothing else was written"
    assert len(started) == 3, "one lab server plus a FRESH cold server for each of the two controls"
    assert len(cold_calls) == 2 and len({p for p, _ in cold_calls}) == 2, "the two cold answers come from different servers"
    assert all(cp is False for _, cp in cold_calls), "the cold reference never uses the prompt cache"


def test_readme_lab_command_runs_under_the_night_guard_and_both_locks():
    text = (REPO / "scripts" / "setup" / "llama-patches" / "README.md").read_text()
    cmd = text[text.index("## Lab"):text.index("## Brain-window gate")]
    assert "flock -w 3600 /tmp/zoe-voice-harness.lock" in cmd and "/tmp/zoe-brain-window.lock" in cmd
    assert "scripts/landing/night_busy.sh test" in cmd
    assert cmd.index("night_busy.sh") < cmd.index("swa_full_state_lab.py --server")


def _fake_popen(monkeypatch, mod, alive=True):
    calls: list = []

    class P:
        def poll(self):
            return None if alive else 1

        def terminate(self):
            pass

        def wait(self, t=None):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **k: calls.append(cmd) or P())
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return calls


def _args(mod, tmp_path, port):
    import types

    return types.SimpleNamespace(port=port, server="/bin/true", model="m", ctx=8192, threads=1)


def test_server_refuses_a_port_that_is_already_in_use_before_spawning(monkeypatch, tmp_path):
    import socket

    mod = _lab()
    calls = _fake_popen(monkeypatch, mod)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        with pytest.raises(SystemExit, match="already in use"):
            mod.Server(_args(mod, tmp_path, busy.getsockname()[1]), 256, str(tmp_path / "l.log"))
    assert calls == [], "nothing was spawned"


def _decoy(body: str):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body.encode() if self.path != "/props" or body != "NONCE" else self.server.nonce.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    srv.nonce = ""
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_health_from_a_server_that_is_not_ours_is_not_accepted(monkeypatch, tmp_path):
    mod = _lab()
    monkeypatch.setattr(mod, "UP_WAIT_S", 3)
    calls = _fake_popen(monkeypatch, mod)
    other = _decoy("{}")                       # answers /health and /props, but never with this run's alias
    port = other.server_address[1]
    monkeypatch.setattr(mod, "port_free", lambda p: True)    # the decoy appears AFTER the pre-check, as a race would
    try:
        with pytest.raises(SystemExit, match="did not come up"):
            mod.Server(_args(mod, tmp_path, port), 256, str(tmp_path / "l.log"))
    finally:
        other.shutdown()
    assert len(calls) == 1 and "--alias" in calls[0]


def test_control_a_server_carrying_our_alias_is_accepted(monkeypatch, tmp_path):
    mod = _lab()
    calls = _fake_popen(monkeypatch, mod)
    other = _decoy("NONCE")
    monkeypatch.setattr(mod, "port_free", lambda p: True)
    real_popen = mod.subprocess.Popen

    def spawn(cmd, **k):                        # the "child" announces the alias it was given
        other.nonce = cmd[cmd.index("--alias") + 1]
        return real_popen(cmd, **k)

    monkeypatch.setattr(mod.subprocess, "Popen", spawn)
    try:
        srv = mod.Server(_args(mod, tmp_path, other.server_address[1]), 256, str(tmp_path / "l.log"))
    finally:
        other.shutdown()
    assert srv.port == other.server_address[1]


def test_a_dead_child_is_never_accepted_even_if_something_answers(monkeypatch, tmp_path):
    mod = _lab()
    _fake_popen(monkeypatch, mod, alive=False)
    other = _decoy("NONCE")
    monkeypatch.setattr(mod, "port_free", lambda p: True)
    try:
        with pytest.raises(SystemExit, match="server died"):
            mod.Server(_args(mod, tmp_path, other.server_address[1]), 256, str(tmp_path / "l.log"))
    finally:
        other.shutdown()


def test_control_without_a_log_dir_the_logs_go_to_the_default_tmp(monkeypatch, tmp_path):
    """Control for the test above: the default really is outside tmp_path, so the --log-dir assertions can fail."""
    mod = _lab()
    started: list = []

    class FakeServer:
        def __init__(self, a, cache_ram, log):
            started.append(log)
            raise SystemExit("stop")

    monkeypatch.setattr(mod, "Server", FakeServer)
    monkeypatch.setattr(sys, "argv", ["x", "--server", "/bin/true", "--model", "m", "--label", "unit-ctl"])
    with pytest.raises(SystemExit):
        mod.main()
    assert started and not str(started[0]).startswith(str(tmp_path)) and started[0].startswith("/tmp/swa_full_state_lab_")
