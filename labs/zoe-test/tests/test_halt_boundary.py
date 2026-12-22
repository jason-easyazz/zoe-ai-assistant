"""A halt keeps its own exit code through the top-level boundary: each HaltRun subclass raised from the preflight,
from a case and from cleanup makes a REAL runner process (tests/stoprun.py, fake transport) exit with that halt's code,
print it on the total line and record it, after the end-of-run cleanup. SystemExit codes are recorded exactly as the
OS reports them. Offline; temp dirs only."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import halts  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from guards import each  # noqa: E402

HELPER = Path(__file__).resolve().parent / "stoprun.py"
NOTHING = {"users_rows": [], "memory": {}, "conversations": [], "pending": []}


def _walk(cls):
    out = []
    for sub in cls.__subclasses__():
        out += [sub] + _walk(sub)
    return out


HALTS = sorted(set(_walk(halts.HaltRun)), key=lambda c: c.__name__)
each(HALTS, lambda c: isinstance(c.exit_code, int) and c.exit_code > 0, exactly=8, what="HaltRun subclasses")
POINTS = [("run", "preflight"), ("preflight_only", "preflight"), ("run", "case"), ("run", "cleanup")]


def _proc(tmp_path, mode, inject, *extra):
    d = tmp_path / "w"
    d.mkdir()
    opts = (["--inject", inject] if inject else []) + list(extra)
    p = subprocess.run([sys.executable, str(HELPER), mode, str(d), *opts], capture_output=True, text=True,
                       cwd=str(d), timeout=120)
    fake = json.loads((d / "fake.json").read_text())
    rec_path = d / "out" / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
    rec = each([json.loads(x) for x in rec_path.read_text().splitlines()], exactly=1, what="totals records")[0]
    totals = each([ln for ln in p.stdout.splitlines() if ln.startswith("requests sent this run: ")], exactly=1,
                  what="total lines")
    return p, rec, int(totals[0].rsplit("exit ", 1)[1]), fake


@pytest.mark.parametrize("mode,where", POINTS, ids=lambda x: str(x))
@pytest.mark.parametrize("cls", HALTS, ids=lambda c: c.__name__)
def test_each_halt_keeps_its_code_in_the_process_exit_the_record_and_the_printed_line(tmp_path, cls, mode, where):
    p, rec, printed, fake = _proc(tmp_path, mode, f"halt:{cls.__name__}:{where}")
    assert p.returncode == rec["exit"] == printed == cls.exit_code, (p.returncode, rec["exit"], printed, p.stderr[-300:])
    assert "Traceback" not in p.stderr
    each(fake["minted"], what="minted ids")
    if where != "cleanup":                                    # a halting cleanup cannot prove itself, by design
        assert fake["left"] == NOTHING


def test_control_a_run_without_a_halt_exits_0(tmp_path):
    p, rec, printed, fake = _proc(tmp_path, "run", "")
    assert p.returncode == rec["exit"] == printed == 0 and fake["left"] == NOTHING


# ── SystemExit: the code recorded, printed and returned is the one the OS reports ─────────────────────────────────

OS_SEES = [(0, 0), (1, 1), (255, 255), (256, 0), (-1, 255), (None, 0), ("a fixed test string", 1)]


@pytest.mark.parametrize("value,want", OS_SEES, ids=lambda v: repr(v))
def test_a_system_exit_is_recorded_exactly_as_the_os_reports_it(tmp_path, value, want):
    p, rec, printed, _fake = _proc(tmp_path, "preflight_only", "sysexit:" + json.dumps(value))
    assert p.returncode == want == rec["exit"] == printed
    assert runner.os_exit_code(value) == want


@pytest.mark.parametrize("value", [256, -1], ids=repr)
def test_negative_control_without_the_normaliser_the_record_disagrees_with_the_os(tmp_path, value):
    """The same run with runner.os_exit_code patched to the identity: the recorded code is the raw one, the OS reports
    it mod 256, so the agreement asserted above would go red."""
    p, rec, printed, _fake = _proc(tmp_path, "preflight_only", "sysexit:" + json.dumps(value), "--no-normalise")
    assert rec["exit"] == printed == value and p.returncode == value % 256 != rec["exit"]
