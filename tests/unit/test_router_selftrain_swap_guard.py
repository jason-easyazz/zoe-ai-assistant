"""router_selftrain.deploy() refuses to swap the served stage-2 model under ZOE_ROUTER_POLICY=agree, or when the
sidecar does not serve the r2-lineage file the loop swaps (docs/knowledge/router-promotion-2026-12.md).

The refusal happens before ANY file is touched: no archive copy, no deploy marker, no swap. Sidecar /props is faked;
no unit, no network.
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
    monkeypatch.delenv("ZOE_ROUTER_POLICY", raising=False)
    state = {"model_path": str(served)}

    def urlopen(url, timeout=None):
        assert url.endswith("/props")
        return io.BytesIO(json.dumps(state).encode())

    monkeypatch.setattr(rs.urllib.request, "urlopen", urlopen)
    return served, state, tmp_path


def _deploy(tmp_path):
    cand = tmp_path / "candidate.gguf"
    cand.write_bytes(b"GGUF-candidate")
    journal: dict = {}
    with pytest.raises(SystemExit) as ei:
        rs.deploy(cand, "stamp", rs.EvalScore(overall_pct=90.0, chat_fp_pct=0.0, p50_ms=400.0, n=81), journal)
    return str(ei.value), journal


def test_control_legacy_on_r2_is_allowed(box):
    assert rs.swap_refusal() is None


def test_agree_policy_refuses_before_touching_anything(box, monkeypatch):
    served, _, tmp = box
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    assert "not legacy" in rs.swap_refusal()
    msg, journal = _deploy(tmp)
    assert msg.startswith("ABORT: refusing to deploy") and "not legacy" in msg
    assert journal["deploy"]["refused"] and journal["deploy"]["promoted"] is False
    assert served.read_bytes() == b"GGUF-incumbent"
    assert not (tmp / "archive").exists() and not (tmp / "deploy.marker").exists()


def test_other_served_lineage_refuses(box):
    served, state, tmp = box
    state["model_path"] = str(served.parent / "functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf")
    assert "gen3r5" in rs.swap_refusal()
    msg, _ = _deploy(tmp)
    assert "not the r2-lineage file" in msg and served.read_bytes() == b"GGUF-incumbent"


def test_unreadable_props_refuses(box, monkeypatch):
    def down(url, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(rs.urllib.request, "urlopen", down)
    assert "served lineage is unknown" in rs.swap_refusal()


def test_control_legacy_passes_the_guard_into_validation(box, monkeypatch):
    """Control: under legacy on r2 the guard lets deploy() through to its next check."""
    _, _, tmp = box
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "legacy")
    monkeypatch.setattr(rs, "validate_gguf", lambda p: (False, "validation reached"))
    msg, journal = _deploy(tmp)
    assert "validation reached" in msg and "deploy" not in journal
