"""SIGINT / SIGTERM are BLOCKED (pthread_sigmask) across the top-level except handlers, from a case's halt to its
written record, and inside the freeze, so a signal cannot land between a halt being caught and its label being kept.
A pending stop is delivered at a defined point and recorded by the existing rules (before the freeze: ranked; after:
late_stop). Real runner processes over a fake transport (tests/stoprun.py) with a gate INSIDE each window. Offline."""
import json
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
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

HELPER = Path(__file__).resolve().parent / "stoprun.py"
SIGS = [(signal.SIGINT, 130), (signal.SIGTERM, 143)]


class Proc:
    def __init__(self, d, mode, *opts):
        d.mkdir()
        self.d = d
        self.p = subprocess.Popen([sys.executable, str(HELPER), mode, str(d), *opts], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, cwd=str(d))

    def at(self, gate):
        deadline = time.monotonic() + 60
        while not (self.d / f"{gate}-ready").exists():
            assert self.p.poll() is None, self.p.communicate()
            assert time.monotonic() < deadline, f"never reached {gate}"
            time.sleep(0.01)

    def go(self, gate):
        (self.d / f"{gate}-go").write_text("")

    def done(self, mode):
        out, err = self.p.communicate(timeout=120)
        p = self.d / "out" / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
        rec = each([json.loads(x) for x in p.read_text().splitlines()], exactly=1, what="records")[0]
        last = out.rstrip().splitlines()[-1]
        return self.p.returncode, rec, last, err


def _signal_in(tmp_path, mode, window, sig, *opts):
    pr = Proc(tmp_path / "w", mode, "--window-gate", window, *opts)
    pr.at("window")
    pr.p.send_signal(sig)
    pr.go("window")
    return pr.done(mode)


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
@pytest.mark.parametrize("sig,code", SIGS)
def test_a_signal_between_a_top_level_halt_and_its_label_keeps_the_halt(tmp_path, mode, sig, code):
    rc, rec, last, err = _signal_in(tmp_path, mode, "top-halt", sig, "--inject", "halt:HouseholdWriteSuspected:preflight")
    assert rc == rec["exit"] == 4 and last.endswith("; exit 4") and "Traceback" not in err
    assert rec["stop"] == code and rec.get("halt_reason", rec.get("verdict")) == "tripwire_halt"


@pytest.mark.parametrize("sig,code", SIGS)
def test_a_signal_between_a_case_halt_and_its_record_keeps_the_halt(tmp_path, sig, code):
    rc, rec, last, _err = _signal_in(tmp_path, "run", "case-halt", sig, "--inject", "halt:HouseholdWriteSuspected:case")
    assert rc == rec["exit"] == 4 and last.endswith("; exit 4") and rec["stop"] == code
    res = [json.loads(x) for x in (tmp_path / "w" / "out" / "results.jsonl").read_text().splitlines()]
    case = each([r for r in res if r.get("status") != "in_progress"], exactly=1, what="case results")[0]
    assert case["halt"] is True and case["reason"] == "tripwire_halt"


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_inside_the_freeze_is_a_late_stop(tmp_path, mode, sig):
    rc, rec, last, _err = _signal_in(tmp_path, mode, "freeze", sig)
    assert rc == rec["exit"] == 0 and last.endswith("; exit 0") and rec["late_stop"] is True


@pytest.mark.parametrize("sig,code", SIGS)
def test_a_signal_at_the_start_of_the_finish_is_counted_and_ranked(tmp_path, sig, code):
    rc, rec, last, _err = _signal_in(tmp_path, "run", "finish-start", sig)
    assert rc == rec["exit"] == code and rec["late_stop"] is False


def test_control_no_signal_in_the_window(tmp_path):
    pr = Proc(tmp_path / "w", "run", "--window-gate", "top-halt", "--inject", "halt:HouseholdWriteSuspected:preflight")
    pr.at("window")
    pr.go("window")
    rc, rec, _last, _err = pr.done("run")
    assert rc == rec["exit"] == 4 and rec["stop"] is None


@pytest.mark.parametrize("window,inject", [("top-halt", "halt:HouseholdWriteSuspected:preflight"),
                                           ("case-halt", "halt:HouseholdWriteSuspected:case")])
def test_negative_control_without_the_mask_the_halt_label_is_lost(tmp_path, window, inject):
    pr = Proc(tmp_path / "w", "run", "--window-gate", window, "--inject", inject, "--no-mask")
    pr.at("window")
    pr.p.send_signal(signal.SIGTERM)
    pr.go("window")
    rc, rec, _last, _err = pr.done("run")
    assert rc != 4 and rec["exit"] != 4                           # the household-write halt's label is lost


# ── two stops pending at once: SIGINT is reported, whatever the arrival order (runner.PENDING_ORDER) ──────────────

def _pending(pid) -> set[int]:
    """The process-wide pending signals of `pid`, read from /proc (ShdPnd: a kill() to the process lands there)."""
    line = next(x for x in Path(f"/proc/{pid}/status").read_text().splitlines() if x.startswith("ShdPnd:"))
    bits = int(line.split()[1], 16)
    return {n for n in range(1, 65) if bits >> (n - 1) & 1}


@pytest.mark.parametrize("window", ["finish-start", "case-halt"])
@pytest.mark.parametrize("order", [(signal.SIGINT, signal.SIGTERM), (signal.SIGTERM, signal.SIGINT)],
                         ids=["int-then-term", "term-then-int"])
def test_two_pending_stops_report_sigint_whatever_the_order(tmp_path, window, order):
    opts = ("--inject", "halt:HouseholdWriteSuspected:case") if window == "case-halt" else ()
    pr = Proc(tmp_path / "w", "run", "--window-gate", window, *opts)
    pr.at("window")
    for sig in order:
        pr.p.send_signal(sig)
    deadline = time.monotonic() + 30
    while not {signal.SIGINT, signal.SIGTERM} <= _pending(pr.p.pid):     # both held pending by the mask
        assert time.monotonic() < deadline, "the two stops never showed as pending"
        time.sleep(0.01)
    pr.go("window")
    rc, rec, last, _err = pr.done("run")
    want = 4 if window == "case-halt" else 130                 # the halt still outranks; the stop is SIGINT's
    assert rc == rec["exit"] == want and last.endswith(f"; exit {want}") and rec["stop"] == 130


def test_the_two_pending_rule_is_fixed_and_a_reversed_order_would_be_seen(monkeypatch):
    """In-process, no real signal: both pending -> 130 by PENDING_ORDER; the reversed order reports 143, so the real
    tests above would go red (negative control)."""
    both = {signal.SIGINT, signal.SIGTERM}
    monkeypatch.setattr(signal, "sigpending", lambda: set(both))
    monkeypatch.setattr(signal, "pthread_sigmask", lambda how, mask: set())
    for _ in range(50):
        st = runner.RunState()
        st.mask_old = set()
        assert runner._release(st) == 130 and st.stop == 130
    monkeypatch.setattr(runner, "PENDING_ORDER", tuple(reversed(runner.PENDING_ORDER)))
    st = runner.RunState()
    st.mask_old = set()
    assert runner._release(st) == 143


# ── where pthread_sigmask is unavailable: today's behaviour, no crash ───────────────────────────────────────────────

def test_without_pthread_sigmask_the_run_behaves_as_today(tmp_path, monkeypatch, capsys):
    monkeypatch.delattr(signal, "pthread_sigmask")
    st = runner.RunState()
    runner._block(st)
    assert st.mask_old is None and runner._release(st) is None              # nothing blocked, nothing to release
    case = {"id": "m-1", "family": "c", "kind": "unknown_fact", "salt": "7" * 32,
            "data": {"say": "who founded Tarrowby?", "bait": []}}
    import checks
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "cases.json").write_text(json.dumps([case]))
    (tmp_path / "m.json").write_text(json.dumps(checks.build_manifest([case], "t")))
    ns = runner.argparse.Namespace(sealed=str(tmp_path / "s"), manifest=str(tmp_path / "m.json"),
                                   out=str(tmp_path / "o"), families="c", label="t", ids=None, limit=0, public=None)
    svc = fakeservice.Service(chat_body={"response": "I've added it to your shopping list."})
    rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None))
    assert rc == 4                                                            # the halt, exactly as before


def test_off_the_main_thread_the_mask_is_not_taken():
    import threading
    st, seen = runner.RunState(), []
    t = threading.Thread(target=lambda: (runner._block(st), seen.append(st.mask_old)))
    t.start()
    t.join()
    assert seen == [None]
