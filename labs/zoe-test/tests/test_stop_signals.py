"""Stops and broken streams, against a REAL runner process (tests/stoprun.py, fake transport, controllable gates):
the first stop always counts (130 SIGINT / 143 SIGTERM, ranked by EXIT_RANK), a signal during the end-of-run cleanup
never interrupts it, every minted id is cleaned up, exactly one total line is printed, and the recorded exit is the
process exit. A closed stdout / stderr never stops the finish: it is recorded as `output_failed`. In-process: an
unexpected exception is exit 1 and prints only its type. Offline; temp dirs only."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canaries  # noqa: E402
import endseq  # noqa: E402
import fakeconv  # noqa: E402
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

HELPER = Path(__file__).resolve().parent / "stoprun.py"
NOTHING = {"users_rows": [], "memory": {}, "conversations": [], "pending": []}
MODES = ["run", "preflight_only"]
SIGS = [(signal.SIGINT, 130), (signal.SIGTERM, 143)]


class Proc:
    """One runner process; `at(gate)` waits until it stands at that gate, `go(gate)` releases it."""

    def __init__(self, d, mode, *opts, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
        d.mkdir()
        self.d = d
        self.p = subprocess.Popen([sys.executable, str(HELPER), mode, str(d), *opts], stdout=stdout, stderr=stderr,
                                  text=True, cwd=str(d))

    def at(self, gate):
        deadline = time.monotonic() + 60
        while not (self.d / f"{gate}-ready").exists():
            assert self.p.poll() is None, self.p.communicate()
            assert time.monotonic() < deadline, f"the process never reached the {gate} gate"
            time.sleep(0.01)

    def go(self, gate):
        (self.d / f"{gate}-go").write_text("")

    def done(self):
        out, err = self.p.communicate(timeout=120)
        return self.p.returncode, out or "", err or "", json.loads((self.d / "fake.json").read_text())

    def record(self, mode):
        p = self.d / "out" / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
        return each([json.loads(x) for x in p.read_text().splitlines()], exactly=1, what="totals records")[0]


def _end_ok(fake):
    """Each minted id ENDS with the full sequence (tests/endseq.py): the settle read(s) (one for a user that never
    chatted, two for one that did), the list (+ delete, list if one was left), both forgets. An id the service never
    received a single request for is sent nothing at all, cleanup included (runner.sent_nothing): its log stays empty.
    Any id with even one request must still end with the full sequence."""
    logs = [[r for r, w in fake["log"] if w == u] for u in fake["minted"]]
    return [mine == [] or endseq.ends_with_full_cleanup(mine, chatted=u in fake["chatted"])
            for u, mine in zip(fake["minted"], logs)]


def _cleaned(fake):
    each(_end_ok(fake), bool, exactly=len(each(fake["minted"], what="minted ids")), what="end sequences")
    assert fake["left"] == NOTHING


def _total(out):
    return each([ln for ln in out.splitlines() if ln.startswith("requests sent this run: ")], exactly=1,
                what="total lines")[0]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sig,code", SIGS)
def test_a_signal_during_the_end_cleanup_of_a_normal_run_is_its_exit_and_the_cleanup_completes(tmp_path, mode, sig,
                                                                                               code):
    pr = Proc(tmp_path / "w", mode, "--end-gate")
    pr.at("end")                                  # the body finished normally; the end-of-run cleanup is under way
    pr.p.send_signal(sig)
    pr.go("end")
    rc, out, _err, fake = pr.done()
    assert rc == code == pr.record(mode)["exit"] and _total(out).endswith(f"; exit {code}")
    _cleaned(fake)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("first,second,code", [(signal.SIGINT, signal.SIGTERM, 130),
                                                (signal.SIGTERM, signal.SIGINT, 143)])
def test_a_signal_in_the_body_then_another_in_the_finish_keeps_the_first_and_cleans_up(tmp_path, mode, first, second,
                                                                                       code):
    pr = Proc(tmp_path / "w", mode, "--body-gate", "--end-gate")
    pr.at("body")
    pr.p.send_signal(first)                       # raised out of the body
    pr.at("end")                                  # the finish's cleanup is under way
    pr.p.send_signal(second)                      # only recorded if none was: never interrupts, never replaces
    pr.go("end")
    rc, out, err, fake = pr.done()
    assert rc == code == pr.record(mode)["exit"] and _total(out).endswith(f"; exit {code}")
    assert "Traceback" not in err
    _cleaned(fake)


@pytest.mark.parametrize("mode", MODES)
def test_control_unsignalled_the_same_process_exits_0_and_records_0(tmp_path, mode):
    pr = Proc(tmp_path / "w", mode, "--body-gate", "--end-gate")
    pr.at("body")
    pr.go("body")
    pr.at("end")
    pr.go("end")
    rc, out, _err, fake = pr.done()
    assert rc == 0 == pr.record(mode)["exit"] and _total(out).endswith("; exit 0")
    _cleaned(fake)


# ── the freeze: once the end cleanup is done and the code computed, a stop changes nothing ───────────────────────

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_after_the_freeze_before_the_total_line_keeps_the_frozen_code_and_is_noted(tmp_path, mode, sig):
    pr = Proc(tmp_path / "w", mode, "--report-gate")
    pr.at("report")                               # cleanup done, code computed; report, record and total line to come
    pr.p.send_signal(sig)
    pr.go("report")
    rc, out, err, fake = pr.done()
    rec = pr.record(mode)
    assert rc == 0 == rec["exit"] and out.rstrip().splitlines()[-1] == _total(out) and _total(out).endswith("; exit 0")
    assert rec["late_stop"] is True and "the exit is unchanged" in err
    _cleaned(fake)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_after_the_freeze_keeps_a_non_zero_frozen_code_too(tmp_path, sig):
    pr = Proc(tmp_path / "w", "run", "--report-gate", "--inject", "halt:HouseholdWriteSuspected:case")
    pr.at("report")
    pr.p.send_signal(sig)
    pr.go("report")
    rc, out, _err, _fake = pr.done()
    rec = pr.record("run")
    assert rc == 4 == rec["exit"] and _total(out).endswith("; exit 4") and rec["late_stop"] is True


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_during_the_record_write_keeps_the_frozen_code(tmp_path, mode, sig):
    """The record's text is composed before the write begins, so a stop that arrives DURING the write is not in it
    (late_stop false there); the exit, the record and the last total line all keep the frozen code, and stderr says
    a late stop arrived."""
    pr = Proc(tmp_path / "w", mode, "--record-gate")
    pr.at("record")
    pr.p.send_signal(sig)
    pr.go("record")
    rc, out, err, fake = pr.done()
    rec = pr.record(mode)
    assert rc == 0 == rec["exit"] and out.rstrip().splitlines()[-1].endswith("; exit 0")
    assert rec["late_stop"] is False and "the exit is unchanged" in err
    _cleaned(fake)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sig,code", SIGS)
def test_a_stop_immediately_before_the_freeze_is_counted_and_ranked(tmp_path, mode, sig, code):
    pr = Proc(tmp_path / "w", mode, "--freeze-before")
    pr.at("freeze")                               # cleanup done; the code not yet computed
    pr.p.send_signal(sig)
    pr.go("freeze")
    rc, out, _err, fake = pr.done()
    rec = pr.record(mode)
    assert rc == code == rec["exit"] and _total(out).endswith(f"; exit {code}") and rec["late_stop"] is False
    _cleaned(fake)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_immediately_after_the_freeze_keeps_the_frozen_code(tmp_path, mode, sig):
    pr = Proc(tmp_path / "w", mode, "--freeze-after")
    pr.at("freeze")                               # code and frozen set together; nothing else done yet
    pr.p.send_signal(sig)
    pr.go("freeze")
    rc, out, err, fake = pr.done()
    rec = pr.record(mode)
    assert rc == 0 == rec["exit"] and _total(out).endswith("; exit 0") and rec["late_stop"] is True
    assert "the exit is unchanged" in err
    _cleaned(fake)


def test_the_freeze_counts_a_stop_that_lands_between_the_read_and_the_assignment():
    """In-process, deterministic: the 'signal' fires inside the computation, after the stop was read and before the
    freeze is assigned. It came before the freeze, so the code counts it."""
    st = runner.RunState()

    def compute(stop):
        if st.freeze is None and st.stop is None:
            st.stop = 130                          # what the handler does while unfrozen
        return runner.worst(0, stop)
    assert runner._freeze(st, compute) == 130 and st.freeze == (130, 130)


@pytest.mark.parametrize("mode", MODES)
def test_control_no_stop_at_the_report_gate_records_no_late_stop(tmp_path, mode):
    pr = Proc(tmp_path / "w", mode, "--report-gate")
    pr.at("report")
    pr.go("report")
    rc, _out, err, _fake = pr.done()
    assert rc == 0 and pr.record(mode)["late_stop"] is False and "the exit is unchanged" not in err


# ── a stop never throws a safety halt away: it is DATA, ranked with the halt (4 beats 130 / 143) ─────────────────

def _results(d):
    p = d / "out" / "results.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.mark.parametrize("sig,code", SIGS)
def test_a_stop_during_a_halted_cases_cleanup_keeps_the_halt_and_its_record(tmp_path, sig, code):
    pr = Proc(tmp_path / "w", "run", "--cleanup-gate", "--inject", "halt:HouseholdWriteSuspected:case")
    pr.at("cleanup")                              # the case halted; its cleanup is under way
    pr.p.send_signal(sig)
    pr.go("cleanup")
    rc, out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == rec["exit"] == 4 and out.rstrip().splitlines()[-1].endswith("; exit 4")
    assert rec["stop"] == code                    # the stop is noted, and ranked below the halt
    case = each([r for r in _results(pr.d) if r.get("status") != "in_progress"], exactly=1, what="case results")[0]
    # after a case's halt the signals are MASKED until its record is written (tests/test_signal_mask.py): the stop
    # waits, the cleanup runs untouched (no stop inside it), and the run notes the stop when the mask lifts
    assert case["halt"] is True and case["reason"] == "tripwire_halt" and case["cleanup"]["stop"] is None
    _cleaned(fake)


@pytest.mark.parametrize("sig,code", SIGS)
def test_a_stop_during_the_preflights_cleanup_after_a_halt_there_keeps_the_halt(tmp_path, sig, code):
    pr = Proc(tmp_path / "w", "run", "--cleanup-gate", "--inject", "halt:HouseholdWriteSuspected:preflight_cleanup")
    pr.at("cleanup")
    pr.p.send_signal(sig)
    pr.go("cleanup")
    rc, out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == rec["exit"] == 4 and out.rstrip().splitlines()[-1].endswith("; exit 4") and rec["stop"] == code
    _cleaned(fake)


@pytest.mark.parametrize("where", ["preflight", "cleanup"])
@pytest.mark.parametrize("sig,code", SIGS)
def test_a_stop_during_the_end_cleanup_after_a_halt_keeps_the_halt(tmp_path, sig, code, where):
    pr = Proc(tmp_path / "w", "run", "--end-gate", "--inject", f"halt:HouseholdWriteSuspected:{where}")
    pr.at("end")
    pr.p.send_signal(sig)
    pr.go("end")
    rc, out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == rec["exit"] == 4 and out.rstrip().splitlines()[-1].endswith("; exit 4") and rec["stop"] == code
    each(fake["minted"], what="minted ids")


@pytest.mark.parametrize("sig,code", SIGS)
def test_control_a_stop_during_a_cases_cleanup_with_no_halt_is_the_stop(tmp_path, sig, code):
    pr = Proc(tmp_path / "w", "run", "--cleanup-gate")
    pr.at("cleanup")
    pr.p.send_signal(sig)
    pr.go("cleanup")
    rc, out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == rec["exit"] == code and out.rstrip().splitlines()[-1].endswith(f"; exit {code}")
    _cleaned(fake)


@pytest.mark.parametrize("sig,code", SIGS)
def test_negative_control_the_old_re_raise_loses_the_halt_and_its_record(tmp_path, sig, code):
    pr = Proc(tmp_path / "w", "run", "--cleanup-gate", "--old-reraise", "--no-mask", "--inject",
              "halt:HouseholdWriteSuspected:case")                      # unmasked, so the stop lands in the cleanup
    pr.at("cleanup")
    pr.p.send_signal(sig)
    pr.go("cleanup")
    rc, _out, _err, _fake = pr.done()
    assert rc == pr.record("run")["exit"] == code != 4                    # the safety halt is gone
    assert not [r for r in _results(pr.d) if r.get("status") not in ("in_progress",)]     # and its result


# ── a closed stream never stops the finish; it is recorded ────────────────────────────────────────────────────────

def _closed_pipe():
    r, w = os.pipe()
    os.close(r)                                   # every write to `w` fails (EPIPE), from the very first
    return w


@pytest.mark.parametrize("where", ["case", "preflight"])       # preflight: the halt reaches the top-level boundary
@pytest.mark.parametrize("which", ["stdout", "stderr", "both"])
def test_a_closed_stream_during_a_halt_still_cleans_up_records_and_exits_4(tmp_path, which, where):
    w = _closed_pipe()
    kw = {"stdout": w if which in ("stdout", "both") else subprocess.PIPE,
          "stderr": w if which in ("stderr", "both") else subprocess.PIPE}
    pr = Proc(tmp_path / "w", "run", "--inject", f"halt:HouseholdWriteSuspected:{where}", **kw)
    os.close(w)
    rc, _out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == 4 == rec["exit"]
    _cleaned(fake)
    if which != "stderr":                         # the halt and total lines go to stdout
        assert rec["output_failed"] == ["output_failed"] and "stdout" in rec["streams_failed"]


def test_a_closed_stderr_during_a_stop_is_recorded_and_the_exit_is_the_stop(tmp_path):
    w = _closed_pipe()
    pr = Proc(tmp_path / "w", "run", "--body-gate", stderr=w)
    os.close(w)
    pr.at("body")
    pr.p.send_signal(signal.SIGINT)               # the stop line goes to stderr, which is closed
    rc, out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == 130 == rec["exit"] and rec["streams_failed"] == ["stderr"] and _total(out).endswith("; exit 130")
    _cleaned(fake)


def test_a_failure_writing_only_the_final_total_line_is_said_on_stderr(tmp_path):
    pr = Proc(tmp_path / "w", "run", "--break-total-line")
    rc, out, err, fake = pr.done()
    rec = pr.record("run")
    assert rc == 0 == rec["exit"] and rec["output_failed"] == []          # the record stands: written before that line
    assert "requests sent this run: " not in out and "cases selected" in out   # only the total line was lost
    assert "OUTPUT FAILED [output_failed]: the final total line could not be written to stdout; exit 0" in err
    _cleaned(fake)


def test_both_streams_closed_the_exit_and_the_record_still_stand(tmp_path):
    w = _closed_pipe()
    pr = Proc(tmp_path / "w", "run", stdout=w, stderr=w)
    os.close(w)
    rc, _out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == 0 == rec["exit"] and sorted(rec["streams_failed"]) == ["stdout"]   # stderr was never needed
    _cleaned(fake)


def test_control_open_streams_record_no_output_failure(tmp_path):
    pr = Proc(tmp_path / "w", "run", "--inject", "halt:HouseholdWriteSuspected:case")
    rc, _out, _err, fake = pr.done()
    rec = pr.record("run")
    assert rc == 4 and rec["output_failed"] == [] and rec["streams_failed"] == []


# ── an unexpected exception: exit 1, the record says 1, only the exception's TYPE is printed ───────────────────────

def test_an_unexpected_exception_exits_1_records_1_and_prints_only_its_type(tmp_path, monkeypatch, capsys):
    secret = "zt-canary-" + os.urandom(6).hex()
    raised = []

    def boom(cli):
        cli.new_user()
        raised.append(RuntimeError(f"a reply that must never be printed: {secret}"))
        raise raised[-1]
    monkeypatch.setattr(runner, "guarded_preflight", boom)
    svc = fakeservice.Service()
    ns = runner.argparse.Namespace(preflight_only=True, sealed=str(tmp_path / "nosuch"), out=str(tmp_path / "out"))
    rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None,
                                                              preflight=True))
    io = capsys.readouterr()
    assert rc == runner.EXIT_UNEXPECTED == 1
    assert io.out.splitlines()[-1].endswith("; exit 1") and "RuntimeError" in io.err
    rec_text = (tmp_path / "out" / "preflight.jsonl").read_text()
    assert each([json.loads(x) for x in rec_text.splitlines()], exactly=1, what="records")[0]["exit"] == 1
    canaries.prove_absent_once(secret, delivered_in=[str(e) for e in raised],
                               outputs={"stdout": io.out, "stderr": io.err, "record": rec_text})
    assert svc.left(svc.users | {u for _r, u in svc.log if u}) == NOTHING     # the minted id was still erased
