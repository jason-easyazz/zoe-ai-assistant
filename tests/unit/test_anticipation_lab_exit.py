"""``labs/anticipation/run_lab.py`` fails (exit 1) on a privacy violation in BOTH output modes. Synthetic data only; nothing live."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

LAB = Path(__file__).resolve().parents[2] / "labs" / "anticipation" / "run_lab.py"


def _lab():
    spec = importlib.util.spec_from_file_location("anticipation_run_lab", LAB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub(mod, monkeypatch, violations: int):
    stub = {"days": 1, "offers": 0, "labels": 0, "precision": 1.0, "recall": 1.0, "privacy_violations": violations,
            "offers_per_person_per_day": 0, "max_offers_one_person_one_day": 0, "false_offers_by_rule": {}, "missed_by_label": {}}
    learn = {"simulated_days": 0, "answers": 0, "yes": 0, "precision": 1.0, "recall": 1.0, "offers": 0, "quiet_rules": []}
    monkeypatch.setattr(mod, "score", lambda *a, **k: dict(stub))
    monkeypatch.setattr(mod, "learned", lambda *a, **k: dict(learn))


@pytest.mark.parametrize("argv", [["run_lab.py"], ["run_lab.py", "--json"]])
def test_a_planted_privacy_violation_is_a_nonzero_exit_in_both_modes(monkeypatch, capsys, argv):
    mod = _lab()
    _stub(mod, monkeypatch, 1)
    monkeypatch.setattr(mod.sys, "argv", argv)
    assert mod.main() == 1
    if "--json" in argv:
        assert json.loads(capsys.readouterr().out)["all"]["privacy_violations"] == 1


@pytest.mark.parametrize("argv", [["run_lab.py"], ["run_lab.py", "--json"]])
def test_a_clean_run_exits_zero_in_both_modes(monkeypatch, argv):
    mod = _lab()
    _stub(mod, monkeypatch, 0)
    monkeypatch.setattr(mod.sys, "argv", argv)
    assert mod.main() == 0
