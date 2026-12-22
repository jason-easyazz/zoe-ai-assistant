"""Each step of the one exit point (end cleanup, count, print, record) runs whatever an earlier one did: an exception
injected into each step in turn, for a run and for --preflight-only, is recorded with the step's own reason code and
makes the exit non-zero by the rank rule, and the total line and the record are still produced. A halt inside a step
keeps its own code. A failed record write prints a fixed-code line with the final exit. Offline; temp dirs only."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

CASE = {"id": "f-1", "family": "c", "kind": "unknown_fact", "salt": "3" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}
NOTHING = {"users_rows": [], "memory": {}, "conversations": [], "pending": []}


@pytest.fixture
def go(tmp_path):
    def run(mode):
        sealed = tmp_path / "sealed"
        sealed.mkdir()
        (sealed / "cases.json").write_text(json.dumps([CASE]))
        man = tmp_path / "m.json"
        man.write_text(json.dumps(checks.build_manifest([CASE], "t")))
        out = tmp_path / "out"
        common = {"sealed": str(sealed), "manifest": str(man), "out": str(out)}
        ns = runner.argparse.Namespace(**common, preflight_only=True) if mode == "preflight_only" else \
            runner.argparse.Namespace(**common, families="c", label="t", ids=None, limit=0, public=None)
        svc, built = fakeservice.Service(), []

        def make():
            built.append(live.Client(token="t", transport=svc, sleep=lambda s: None, preflight=True))
            return built[-1]
        rc = runner.cmd_run(ns, client_factory=make)
        p = out / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
        recs = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        return rc, recs, svc, built[0]
    return run


KINDS = {"exception": lambda: RuntimeError("injected into a finish step"), "system_exit": lambda: SystemExit(3),
         "keyboard_interrupt": lambda: KeyboardInterrupt()}


def _inject(monkeypatch, step, kind):
    def boom(*_a, **_k):
        raise KINDS[kind]()
    if step == "cleanup":
        monkeypatch.setattr(runner, "_end_of_run_cleanup", boom)
    elif step == "count":                         # only once the finish has begun: the run itself counts too
        real_end = runner._end_of_run_cleanup

        def then_break_the_counter(cli):
            out = real_end(cli)
            monkeypatch.setattr(live.Client, "request_counts", boom)
            return out
        monkeypatch.setattr(runner, "_end_of_run_cleanup", then_break_the_counter)
    elif step == "report":
        real_say = runner.say

        def say(*a, **k):
            if a and str(a[0]).startswith("requests sent this run: "):
                boom()
            return real_say(*a, **k)
        monkeypatch.setattr(runner, "say", say)
    else:
        real = runner._private_write

        def write(path, text, append=False):
            if Path(path).name in ("run_totals.jsonl", "preflight.jsonl"):
                boom()
            return real(path, text, append)
        monkeypatch.setattr(runner, "_private_write", write)


STEPS = ["cleanup", "count", "report", "record"]
MODES = ["run", "preflight_only"]


def _want(step, kind):
    """By the one rank rule: the step's own code, and a KeyboardInterrupt is also a stop (130)."""
    return runner.worst(runner.FINISH_STEPS[step][1], 130 if kind == "keyboard_interrupt" else None)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize("step", STEPS)
def test_anything_raised_in_each_finish_step_is_recorded_and_every_later_step_still_runs(go, monkeypatch, capsys,
                                                                                         step, kind, mode):
    _inject(monkeypatch, step, kind)
    rc, recs, svc, cli = go(mode)
    io = capsys.readouterr()
    assert rc == _want(step, kind)
    assert {"cleanup": 5, "count": 1, "report": 1, "record": 1}[step] == runner.FINISH_STEPS[step][1]
    totals = [ln for ln in io.out.splitlines() if ln.startswith("requests sent this run: ")]
    if step == "report":
        assert totals == []                                           # that step is the one that could not run
    elif step == "record":
        assert each(totals, exactly=1, what="total lines")[0].endswith("; exit 0")   # printed before the record broke
    else:
        assert each(totals, exactly=1, what="total lines")[0].endswith(f"; exit {rc}")
    if step == "record":                                              # it cannot record itself: a fixed-code line
        assert recs == [] and "NOT RECORDED [finish_record_failed]: " in io.err
        assert io.err.rstrip().endswith(f"exit {rc}")
    else:
        rec = each(recs, exactly=1, what="records")[0]
        assert rec["exit"] == rc and rec["finish_problems"] == [runner.FINISH_STEPS[step][0]]
    if step != "cleanup":                                             # the cleanup ran before the failed step
        assert svc.left(cli.own) == NOTHING
    if step == "count":
        assert totals[0].startswith("requests sent this run: 0 (0 chat turns)")


@pytest.mark.parametrize("mode", MODES)
def test_control_no_injection_records_no_finish_problem(go, capsys, mode):
    rc, recs, svc, cli = go(mode)
    assert rc == 0 and each(recs, exactly=1, what="records")[0]["finish_problems"] == []
    assert svc.left(cli.own) == NOTHING


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cls", [halts.HouseholdWriteSuspected, live.RequestRefused], ids=lambda c: c.__name__)
def test_a_halt_inside_a_finish_step_keeps_its_code(go, monkeypatch, capsys, mode, cls):
    def halt(*_a, **_k):
        raise cls()
    monkeypatch.setattr(runner, "_end_of_run_cleanup", halt)
    rc, recs, _svc, _cli = go(mode)
    rec = each(recs, exactly=1, what="records")[0]
    assert rc == rec["exit"] == cls.exit_code and rec["finish_problems"] == [cls.reason]
    assert capsys.readouterr().out.splitlines()[-1].endswith(f"; exit {rc}")


def test_negative_control_an_unguarded_step_loses_every_later_step(go, monkeypatch, capsys):
    def unguarded(name, fn, problems, st, default=None):
        return fn()
    monkeypatch.setattr(runner, "_finish_step", unguarded)
    _inject(monkeypatch, "cleanup", "system_exit")
    with pytest.raises(SystemExit):
        go("run")
    assert "requests sent this run: " not in capsys.readouterr().out
