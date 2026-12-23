"""`run --plan` (with or without --ids) says plainly what a run started NOW would do under every box rule: each
registered condition (live.QUIET) is evaluated ONCE with the real probe functions' injected stand-ins, read-only, and
the plan prints "if started now: REFUSED by hard_stop until 07:00" / "would wait on <rule>" / "would start". It still
sends nothing and creates nothing. One test per registered condition (a condition added without one fails), a probe
that cannot be read (unknown, never clear), and a control with every rule clear. Offline; temp dirs only."""
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import REAL_QUIET_NOW  # noqa: E402
from guards import each  # noqa: E402

NOON = dt.datetime(2026, 12, 22, 12, 0, 0)
PROBE = {"dreaming": "dreaming", "night_busy_voice": "night_busy_voice", "night_busy_test": "night_busy_test",
         "voice_probe": "voice_probe", "deploy_lock": "deploy_lock", "memory_floor": "memory_mb"}
#: each registered condition: (the clock, the probe held, the verdict line it must print)
WANT = {"hard_stop": (dt.datetime(2026, 12, 22, 5, 0), None, "if started now: REFUSED by hard_stop until 07:00"),
        "overnight_overlap": (dt.datetime(2026, 12, 22, 2, 40), None,
                              "if started now: would wait on overnight_overlap until 03:15"),
        **{name: (NOON, name, f"if started now: would wait on {name}") for name in PROBE}}


def _probes(clock, held=None, broken=None):
    p = {"clock": lambda: clock, "sleep": lambda s: (_ for _ in ()).throw(AssertionError("the plan never sleeps"))}
    for name, probe in PROBE.items():
        if name == broken:
            p[probe] = lambda: (_ for _ in ()).throw(OSError("cannot read"))
        elif name == "memory_floor":
            p[probe] = (lambda h=(held == name): live.MIN_MEM_MB - 1 if h else live.MIN_MEM_MB + 500)
        else:
            p[probe] = (lambda h=(held == name): h)
    return p


@pytest.fixture
def box(tmp_path, monkeypatch):
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    cases = [{"id": "u-1", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
              "salt": "8" * 32}]
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(cases, "t")))
    monkeypatch.setattr(live, "quiet_now", REAL_QUIET_NOW)            # the real evaluation, injected probes only
    return tmp_path, sealed, man


def _plan(box, monkeypatch, capsys, probes, ids=False):
    tmp, sealed, man = box
    monkeypatch.setattr(live, "DEFAULT_PROBES", probes)
    before = sorted(p.relative_to(tmp) for p in tmp.rglob("*"))
    argv = ["run", "--plan", "--sealed", str(sealed), "--manifest", str(man), "--out", str(tmp / "out")]
    rc = runner.main(argv + (["--ids", "u-1"] if ids else []))
    out = capsys.readouterr().out
    assert rc == 0 and sorted(p.relative_to(tmp) for p in tmp.rglob("*")) == before   # nothing created
    return each([x for x in out.splitlines() if x.startswith("if started now: ")], exactly=1,
                what="verdict lines")[0], out


def test_every_registered_condition_has_a_plan_test():
    assert sorted(WANT) == sorted(q.name for q in live.QUIET)
    each(list(live.QUIET), exactly=len(WANT), what="registered conditions")


@pytest.mark.parametrize("ids", [False, True], ids=["plan", "plan-ids"])
@pytest.mark.parametrize("name", sorted(WANT))
def test_each_condition_is_reported_for_a_run_started_now(box, monkeypatch, capsys, name, ids):
    clock, held, want = WANT[name]
    line, out = _plan(box, monkeypatch, capsys, _probes(clock, held), ids)
    assert line == want
    assert f"  {name}: " in out and f"[now: held]" in [x for x in out.splitlines() if x.startswith(f"  {name}: ")][0]


@pytest.mark.parametrize("ids", [False, True], ids=["plan", "plan-ids"])
def test_control_every_rule_clear_would_start(box, monkeypatch, capsys, ids):
    line, out = _plan(box, monkeypatch, capsys, _probes(NOON), ids)
    assert line == "if started now: would start"
    each([x for x in out.splitlines() if x.startswith("  ") and "[now: " in x], lambda x: x.endswith("[now: clear]"),
         exactly=len(WANT), what="rules read now")


def test_two_waiting_rules_are_both_named(box, monkeypatch, capsys):
    p = _probes(NOON, "deploy_lock")
    p["memory_mb"] = lambda: live.MIN_MEM_MB - 1
    line, _out = _plan(box, monkeypatch, capsys, p)
    assert line == "if started now: would wait on deploy_lock, memory_floor"


def test_the_hard_stop_outranks_a_waiting_rule(box, monkeypatch, capsys):
    line, _out = _plan(box, monkeypatch, capsys, _probes(dt.datetime(2026, 12, 22, 6, 30), "memory_floor"))
    assert line == "if started now: REFUSED by hard_stop until 07:00"


def test_a_probe_that_cannot_be_read_is_unknown_never_clear(box, monkeypatch, capsys):
    line, out = _plan(box, monkeypatch, capsys, _probes(NOON, broken="deploy_lock"))
    assert line == "if started now: would wait on deploy_lock (could not read)"
    assert "[now: unknown]" in out


def test_negative_control_a_plan_that_skipped_the_rules_would_say_start_at_the_hard_stop(box, monkeypatch, capsys):
    """With the evaluation replaced by 'every rule clear', 05:00 would read as 'would start': the tests above see it."""
    monkeypatch.setattr(live, "quiet_now", lambda probes=None: [
        {"name": q.name, "state": "clear", "stops": q.stops, "until": q.until} for q in live.QUIET])
    tmp, sealed, man = box
    monkeypatch.setattr(live, "DEFAULT_PROBES", _probes(dt.datetime(2026, 12, 22, 5, 0)))
    runner.main(["run", "--plan", "--sealed", str(sealed), "--manifest", str(man), "--out", str(tmp / "out")])
    assert "if started now: would start" in capsys.readouterr().out


def test_the_deploy_probe_never_creates_the_lock_file(tmp_path, monkeypatch):
    lock = tmp_path / "zoe-deploy.lock"
    monkeypatch.setattr(live, "DEPLOY_LOCK", str(lock))
    assert live.deploy_running() is False and not lock.exists()
    lock.write_text("")
    assert live.deploy_running() is False                          # present and free: not running
