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
    """The step itself raises (its function is replaced at the one step runner, so every step is reached the same way)."""
    real = runner._finish_step

    def step_runner(name, fn, problems, st, default=None):
        if name == step:
            def boom():
                raise KINDS[kind]()
            fn = boom
        return real(name, fn, problems, st, default)
    monkeypatch.setattr(runner, "_finish_step", step_runner)


STEPS = ["cleanup", "count", "report", "record"]
MODES = ["run", "preflight_only"]


def _want(step, kind):
    """By the one rank rule BEFORE the freeze (cleanup, count): the step's own code, and a KeyboardInterrupt is also a
    stop (130). AFTER the freeze: a report failure keeps the frozen code (0 here); a RECORD failure is the freeze's one
    exception and raises it to worst(frozen, 5)."""
    if step == "report":
        return 0
    if step == "record":
        return runner.worst(0, runner.RECORD_NOT_WRITTEN)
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
    totals = each([ln for ln in io.out.splitlines() if ln.startswith("requests sent this run: ")], exactly=1,
                  what="total lines")
    assert io.out.rstrip().splitlines()[-1] == totals[0] and totals[0].endswith(f"; exit {rc}")   # last, the real exit
    if step == "record":                                              # it cannot record itself: a fixed-code line
        assert recs == [] and f"NOT RECORDED [record_not_written]: {runner.reason_text('record_not_written')}; " \
            f"exit {rc}" in io.err and rc == 5
    else:
        rec = each(recs, exactly=1, what="records")[0]
        assert rec["exit"] == rc and rec["finish_problems"] == [runner.FINISH_STEPS[step][0]]
        assert rec["late_stop"] is (kind == "keyboard_interrupt" and step == "report")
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
        if name == "cleanup":
            raise SystemExit(3)
        return fn()
    monkeypatch.setattr(runner, "_finish_step", unguarded)
    with pytest.raises(SystemExit):
        go("run")
    assert "requests sent this run: " not in capsys.readouterr().out
