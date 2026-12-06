"""router_selftrain.deploy() refuses to swap the served stage-2 model unless ZOE-DATA's router policy is legacy and the
sidecar serves the r2-lineage file the loop swaps (docs/knowledge/router-promotion-2026-12.md).

The policy is read where zoe-data gets it — the running process's environment (/proc/<MainPID>/environ) and the unit's
Environment= + EnvironmentFile list — never from the self-train process's own environment. Unreadable everywhere, or
sources that disagree, refuse. The refusal happens before ANY file is touched. systemctl, /proc and the sidecar /props
are all stubbed here: no process is started, nothing real is read. Invented paths only.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "router_selftrain_swap_guard", REPO / "scripts" / "maintenance" / "router_selftrain.py")
rs = importlib.util.module_from_spec(_SPEC)
sys.modules["router_selftrain_swap_guard"] = rs   # @dataclass needs the module registered
_SPEC.loader.exec_module(rs)


@pytest.fixture
def box(monkeypatch, tmp_path):
    served = tmp_path / "functiongemma-router" / rs.SERVED_GGUF.name
    served.parent.mkdir()
    served.write_bytes(b"GGUF-incumbent")
    monkeypatch.setattr(rs, "SERVED_GGUF", served)
    monkeypatch.setattr(rs, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(rs, "DEPLOY_MARKER", tmp_path / "deploy.marker")
    monkeypatch.setattr(rs, "log", lambda msg: None)
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "legacy")        # the self-train process's OWN env: must not matter
    state = {"model_path": str(served)}

    def urlopen(url, timeout=None):
        assert url.endswith("/props")
        return io.BytesIO(json.dumps(state).encode())

    monkeypatch.setattr(rs.urllib.request, "urlopen", urlopen)
    return served, state, tmp_path


def _sources(monkeypatch, running, unit):
    monkeypatch.setattr(rs, "zoe_data_policy", lambda: {"running": running, "unit": unit})


def _deploy(tmp_path):
    cand = tmp_path / "candidate.gguf"
    cand.write_bytes(b"GGUF-candidate")
    journal: dict = {}
    with pytest.raises(SystemExit) as ei:
        rs.deploy(cand, "stamp", rs.EvalScore(overall_pct=90.0, chat_fp_pct=0.0, p50_ms=400.0, n=81), journal)
    return str(ei.value), journal


# ── swap_refusal over the policy sources ──────────────────────────────────────
def test_running_service_agree_refuses_whatever_own_env_says(box, monkeypatch):
    served, _, tmp = box
    _sources(monkeypatch, "not-legacy", "not-legacy")
    assert "not legacy" in rs.swap_refusal()
    msg, journal = _deploy(tmp)
    assert msg.startswith("ABORT: refusing to deploy") and journal["deploy"]["refused"]
    assert served.read_bytes() == b"GGUF-incumbent"
    assert not (tmp / "archive").exists() and not (tmp / "deploy.marker").exists()


def test_service_not_running_unit_env_agree_refuses(box, monkeypatch):
    _sources(monkeypatch, None, "not-legacy")
    assert "not legacy" in rs.swap_refusal()


def test_all_sources_unreadable_refuses(box, monkeypatch):
    _sources(monkeypatch, None, None)
    assert "cannot read" in rs.swap_refusal()


def test_sources_disagree_refuses(box, monkeypatch):
    _sources(monkeypatch, "legacy", "not-legacy")          # env changed, zoe-data not restarted yet
    assert "differs" in rs.swap_refusal()
    _sources(monkeypatch, "not-legacy", "legacy")
    assert "differs" in rs.swap_refusal()


def test_control_legacy_and_r2_lineage_is_allowed(box, monkeypatch):
    _sources(monkeypatch, "legacy", "legacy")
    assert rs.swap_refusal() is None
    _sources(monkeypatch, None, "legacy")                   # service down: the unit environment decides
    assert rs.swap_refusal() is None


def test_other_served_lineage_refuses(box, monkeypatch):
    served, state, tmp = box
    _sources(monkeypatch, "legacy", "legacy")
    state["model_path"] = str(served.parent / "functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf")
    assert "gen3r5" in rs.swap_refusal()
    msg, _ = _deploy(tmp)
    assert "not the r2-lineage file" in msg and served.read_bytes() == b"GGUF-incumbent"


def test_unreadable_props_refuses(box, monkeypatch):
    _sources(monkeypatch, "legacy", "legacy")

    def down(url, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(rs.urllib.request, "urlopen", down)
    assert "served lineage is unknown" in rs.swap_refusal()


def test_control_legacy_passes_the_guard_into_validation(box, monkeypatch):
    """Control: legacy everywhere on r2 lets deploy() through to its next check."""
    _, _, tmp = box
    _sources(monkeypatch, "legacy", "legacy")
    monkeypatch.setattr(rs, "validate_gguf", lambda p: (False, "validation reached"))
    msg, journal = _deploy(tmp)
    assert "validation reached" in msg and "deploy" not in journal


# ── zoe_data_policy: the readers (systemctl and /proc stubbed) ────────────────
def _unit(monkeypatch, tmp_path, *, pid="4242", environ=b"", env="", files=(), extra_lines=()):
    paths = []
    for i, body in enumerate(files):
        f = tmp_path / f"env{i}"
        f.write_text(body)
        paths.append(f"{f} (ignore_errors=no)")
    paths += list(extra_lines)
    props = {"MainPID": pid + "\n", "Environment": env + "\n", "EnvironmentFiles": "\n".join(paths) + "\n"}
    monkeypatch.setattr(rs, "_systemctl_show", lambda prop: props.get(prop))
    monkeypatch.setattr(rs, "_read_environ", lambda p: environ)


def test_reader_running_environ_and_unit_files_in_order(monkeypatch, tmp_path):
    _unit(monkeypatch, tmp_path, environ=b"A=1\0ZOE_ROUTER_POLICY=agree\0B=2",
          files=["ZOE_ROUTER_POLICY=legacy\n", "# comment\nZOE_ROUTER_POLICY=agree\n"],
          extra_lines=[f"{tmp_path / 'absent'} (ignore_errors=yes)"])
    assert rs.zoe_data_policy() == {"running": "not-legacy", "unit": "not-legacy"}


def test_reader_later_file_wins_and_absent_means_legacy(monkeypatch, tmp_path):
    _unit(monkeypatch, tmp_path, environ=b"A=1", files=["ZOE_ROUTER_POLICY=agree\n", "ZOE_ROUTER_POLICY=legacy\n"])
    assert rs.zoe_data_policy() == {"running": "legacy", "unit": "legacy"}


def test_reader_not_running_and_missing_required_file(monkeypatch, tmp_path):
    _unit(monkeypatch, tmp_path, pid="0", files=["X=1\n"],
          extra_lines=[f"{tmp_path / 'gone'} (ignore_errors=no)"])
    assert rs.zoe_data_policy() == {"running": None, "unit": None}


def test_reader_systemctl_unavailable(monkeypatch):
    monkeypatch.setattr(rs, "_systemctl_show", lambda prop: None)
    assert rs.zoe_data_policy() == {"running": None, "unit": None}


def test_reader_never_returns_the_value(monkeypatch, tmp_path):
    _unit(monkeypatch, tmp_path, environ=b"ZOE_ROUTER_POLICY=something-odd", files=["ZOE_ROUTER_POLICY=Agree\n"])
    assert set(rs.zoe_data_policy().values()) <= {"legacy", "not-legacy", None}


def test_the_unit_query_points_at_the_user_bus_when_there_is_no_login_session(monkeypatch):
    """A scheduled run has no XDG_RUNTIME_DIR. The guard's unit query goes through ``systemctl()``, which sets it; a bare
    ``subprocess.run`` would fail there and the guard would refuse every swap, legacy included."""
    seen = {}

    def _run(cmd, **kw):
        seen["cmd"], seen["env"], seen["timeout"] = cmd, kw.get("env"), kw.get("timeout")
        return rs.subprocess.CompletedProcess(cmd, 0, stdout="4242\n", stderr="")

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(rs.subprocess, "run", _run)
    assert rs._systemctl_show("MainPID") == "4242\n"
    assert seen["cmd"][:3] == ["systemctl", "--user", "show"]
    assert seen["env"] is not None and seen["env"].get("XDG_RUNTIME_DIR", "").startswith("/run/user/")
    assert seen["timeout"] == 10

