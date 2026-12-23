"""A record write that raises never replaces an outcome already decided (runner._write_record, the one guarded
writer of every record a run's body writes). Each HaltRun subclass halting a case, crossed with a failing write of
that case's result record: the process exit, the total line and the totals record all carry worst(halt, 5) by the one
rank (a household halt stays 4), the halt's reason is kept as an `unrecorded` note the scorer still lists, and no
partial line is left. The same for the in_progress marker (a case whose marker cannot be written is sent NOTHING:
no turn, no cleanup, nothing at the end of the run), a not_run record and the resume rewrite. Negative controls: the
raw writer in its place loses the halt; cleanup without the per-id skip sends requests for an unmarked case. Offline;
temp dirs only."""
import json
import os
import sys
import types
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

CASE = {"id": "u-1", "family": "c", "kind": "unknown_fact", "salt": "7" * 32,
        "data": {"say": "who founded Quillmere?", "bait": []}}


def _walk(cls):
    out = []
    for sub in cls.__subclasses__():
        out += [sub] + _walk(sub)
    return out


HALTS = sorted(set(_walk(halts.HaltRun)), key=lambda c: c.__name__)
each(HALTS, lambda c: isinstance(c.exit_code, int) and c.exit_code > 0, exactly=8, what="HaltRun subclasses")


def _failing_os(name, nth):
    """runner's view of `os`: the `nth` open of a file called `name` fails its first write (half the bytes, then an
    error); every other file and open is real."""
    real, state = os, {"opens": 0, "fd": None, "done": False}

    def open_(path, *a, **k):
        fd = real.open(path, *a, **k)
        if Path(path).name == name:
            state["opens"] += 1
            if state["opens"] == nth:
                state["fd"] = fd
        return fd

    def write(fd, data):
        if fd == state["fd"] and not state["done"]:
            state["done"] = True
            real.write(fd, data[: len(data) // 2])
            raise OSError("disk full")
        return real.write(fd, data)
    ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.open, ns.write = open_, write
    return ns


def _run(tmp, monkeypatch, body=None, fail=None, case=CASE, svc=None):
    (tmp / "s").mkdir(parents=True, exist_ok=True)
    (tmp / "s" / "cases.json").write_text(json.dumps([case]))
    (tmp / "m.json").write_text(json.dumps(checks.build_manifest([case], "t")))
    ns = runner.argparse.Namespace(sealed=str(tmp / "s"), manifest=str(tmp / "m.json"), out=str(tmp / "o"),
                                   families="c", label="t", ids=None, limit=0, public=None)
    if body:
        monkeypatch.setattr(runner, "run_case", body)
    svc = svc or fakeservice.Service()
    if fail:
        monkeypatch.setattr(runner, "os", _failing_os(*fail))
    try:
        rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None))
    finally:
        monkeypatch.setattr(runner, "os", os)
    return rc, svc


def _halting(cls):
    def body(case, cli, user):
        raise cls()
    return body


def _totals(tmp):
    return each([json.loads(x) for x in (tmp / "o" / "run_totals.jsonl").read_text().splitlines()], exactly=1,
                what="totals records")[0]


def _results(tmp):
    raw = (tmp / "o" / "results.jsonl").read_text()
    assert raw == "" or raw.endswith("\n")                       # cut back: never a partial line
    return [json.loads(x) for x in raw.splitlines()]


@pytest.mark.parametrize("cls", HALTS, ids=lambda c: c.__name__)
def test_a_halted_case_whose_record_write_fails_keeps_the_halt(tmp_path, monkeypatch, capsys, cls):
    want = runner.worst(cls.exit_code, runner.RECORD_NOT_WRITTEN)
    rc, _svc = _run(tmp_path, monkeypatch, _halting(cls), fail=("results.jsonl", 2))   # 1: marker, 2: the result
    io = capsys.readouterr()
    rec = _totals(tmp_path)
    assert rc == rec["exit"] == want and io.out.rstrip().splitlines()[-1].endswith(f"; exit {want}")
    if cls.exit_code == runner.HOUSEHOLD_HALT:
        assert want == 4                                          # a household halt stays 4
    note = each(rec["unrecorded"], exactly=1, what="unrecorded notes")[0]
    assert note["record"] == "case_result" and note["halt"] is True and note["exit"] == cls.exit_code
    assert note["reason"] == (cls.reason if cls.reason in runner.REASONS else None)
    assert note["error"] == "OSError" and "u-1" not in json.dumps(rec)            # codes only, no id
    assert "NOT RECORDED [record_not_written]: the case_result record" in io.err
    each(_results(tmp_path), lambda r: r["status"] == "in_progress", exactly=1, what="records left (the marker)")
    listed = runner.household_halts([], [rec])
    if cls.reason in runner.HOUSEHOLD_REASONS:
        assert each(listed, exactly=1, what="household halts")[0]["code"] == cls.reason
    else:
        each(listed, exactly=0, what="household halts")


@pytest.mark.parametrize("cls", HALTS, ids=lambda c: c.__name__)
def test_control_without_the_failure_the_halt_is_recorded_with_its_own_code(tmp_path, monkeypatch, capsys, cls):
    rc, _svc = _run(tmp_path, monkeypatch, _halting(cls))
    rec = _totals(tmp_path)
    assert rc == rec["exit"] == cls.exit_code and rec["unrecorded"] == []
    marker, result = each(_results(tmp_path), exactly=2, what="records (the marker, then the result)")
    assert marker["status"] == "in_progress" and result["halt"] is True and result["exit_code"] == cls.exit_code


def test_negative_control_the_raw_writer_loses_the_household_halt(tmp_path, monkeypatch, capsys):
    """The old shape: the write's exception propagates and replaces the decided halt (4 becomes 1)."""
    def raw(held, kind, path, text, append=True, outcome=None):
        runner._private_write(path, text, append=append)
        return True
    monkeypatch.setattr(runner, "_write_record", raw)
    rc, _svc = _run(tmp_path, monkeypatch, _halting(halts.HouseholdWriteSuspected), fail=("results.jsonl", 2))
    assert rc != 4 and _totals(tmp_path)["exit"] != 4


def test_a_failed_in_progress_marker_sends_no_turn_and_stops_with_5(tmp_path, monkeypatch, capsys):
    sent = []

    def body(case, cli, user):
        sent.append(1)
        return {"status": "pass", "turns": [], "checks": []}
    rc, svc = _run(tmp_path, monkeypatch, body, fail=("results.jsonl", 1))
    rec = _totals(tmp_path)
    assert rc == rec["exit"] == 5 and sent == []                  # the case body never ran
    assert rec["requests"]["chat_turns"] == 0
    assert each(rec["unrecorded"], exactly=1, what="unrecorded notes")[0]["record"] == "in_progress"
    r = each(_results(tmp_path), exactly=1, what="records")[0]
    assert r["status"] == "error" and r["reason"] == "record_not_written" and r["cleanup"]["cleaned"] is True
    # sent NOTHING at all: not the case's cleanup, not the end-of-run cleanup (the fake's own log is the witness)
    assert svc.log == [] and rec["requests"]["total"] == 0 and r["requests"]["total"] == 0
    assert each(rec["end_cleanup"], exactly=1, what="end-of-run ids")[0]["exit"] is None


def _cleanup_routes(svc):
    return [r for r, _u in svc.log if r and ("forget" in r[1] or r[1].startswith("/api/chat/sessions"))]


def test_control_a_normal_case_is_still_cleaned_up(tmp_path, monkeypatch, capsys):
    """The same run with the marker written: the case sends its turn and its cleanup (and the end-of-run cleanup)."""
    rc, svc = _run(tmp_path, monkeypatch)
    rec = _totals(tmp_path)
    assert rc == rec["exit"] == 0 and rec["requests"]["chat_turns"] == 1
    forgets = [r for r in _cleanup_routes(svc) if "forget" in r[1]]
    assert len(forgets) == 4                                      # two in the case's cleanup, two at the end of the run
    assert rec["requests"]["total"] == len(svc.log) > len(forgets)


def test_negative_control_the_old_cleanup_sends_requests_for_a_user_whose_marker_failed(tmp_path, monkeypatch,
                                                                                       capsys):
    """Without the per-id skip (every id cleaned whatever it was sent), a case whose marker could not be written is
    sent its cleanup: the rule "sent nothing" would be broken."""
    monkeypatch.setattr(runner, "sent_nothing", lambda cli, user: False)
    rc, svc = _run(tmp_path, monkeypatch, lambda case, cli, user: {"status": "pass", "turns": [], "checks": []},
                   fail=("results.jsonl", 1))
    rec = _totals(tmp_path)
    assert rc == 5 and rec["requests"]["chat_turns"] == 0
    assert _cleanup_routes(svc) != [] and rec["requests"]["total"] == len(svc.log) > 0


def test_a_failed_not_run_record_stops_with_5(tmp_path, monkeypatch, capsys):
    case = {**CASE, "kind": "a_kind_never_driven_live"}
    assert runner.live_refusal(case) == "kind_unknown"            # refused before anything is sent
    rc, svc = _run(tmp_path, monkeypatch, fail=("results.jsonl", 1), case=case)
    rec = _totals(tmp_path)
    assert rc == rec["exit"] == 5
    note = each(rec["unrecorded"], exactly=1, what="unrecorded notes")[0]
    assert note["record"] == "not_run" and note["status"] == "not_run"
    assert _results(tmp_path) == []


def test_a_failed_resume_rewrite_keeps_the_earlier_records_and_stops_with_5(tmp_path, monkeypatch, capsys):
    rc, _svc = _run(tmp_path, monkeypatch)
    assert rc == 0
    p = tmp_path / "o" / "results.jsonl"
    p.write_text(p.read_text() + '{"status": "pa')                # the last write was cut off
    before = p.read_bytes()

    def failing_rewrite(path, data):
        raise OSError("rename failed")
    monkeypatch.setattr(runner, "_replace_write", failing_rewrite)
    rc, svc = _run(tmp_path, monkeypatch)
    io = capsys.readouterr()
    assert rc == 5 and p.read_bytes() == before                   # the earlier records survive the failure
    assert "NOT RECORDED [record_not_written]: the resume_rewrite record" in io.err
    assert svc.log == []                                          # refused before a client: nothing was sent
    rec = json.loads((tmp_path / "o" / "run_totals.jsonl").read_text().splitlines()[-1])   # this run's note is kept
    assert rec["exit"] == 5 and rec["requests"]["total"] == 0
    note = each(rec["unrecorded"], exactly=1, what="unrecorded notes")[0]
    assert note["record"] == "resume_rewrite" and note["code"] == "record_not_written"


def test_control_a_refusal_before_a_client_with_no_failed_record_leaves_no_totals(tmp_path, monkeypatch, capsys):
    rc, _svc = _run(tmp_path, monkeypatch)
    assert rc == 0
    p = tmp_path / "o" / "results.jsonl"
    p.write_text("not json\n" + p.read_text())                 # corrupt in the middle: refused before a client
    (tmp_path / "o" / "run_totals.jsonl").unlink()
    rc, _svc = _run(tmp_path, monkeypatch)
    assert rc == runner.RESULTS_CORRUPT and not (tmp_path / "o" / "run_totals.jsonl").exists()
