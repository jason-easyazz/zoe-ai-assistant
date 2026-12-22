"""Every way out of a run leaves a record that agrees with the REAL process exit. The runner runs as a real
subprocess over a fake transport (tests/stoprun.py) and is sent SIGINT or SIGTERM mid-run: it cleans up every minted
id, prints one total line, records exactly the code it exits with (130 / 143). In-process: an unexpected exception is
exit 1, printing only its type. Offline; temp dirs only."""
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
import fakeconv  # noqa: E402
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

HELPER = Path(__file__).resolve().parent / "stoprun.py"
NOTHING = {"users_rows": [], "memory": {}, "conversations": [], "pending": []}


def _launch(mode, d, sig):
    d.mkdir()
    block_s = "30" if sig is not None else "0.2"          # unsignalled, the fake's pause ends by itself
    p = subprocess.Popen([sys.executable, str(HELPER), mode, str(d), block_s], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, cwd=str(d))
    deadline = time.monotonic() + 30
    while not (d / "ready").exists():
        assert p.poll() is None, p.communicate()
        assert time.monotonic() < deadline, "the fake never reached its mid-run point"
        time.sleep(0.05)
    if sig is not None:
        p.send_signal(sig)
    out, err = p.communicate(timeout=60)
    return p.returncode, out, err, json.loads((d / "fake.json").read_text())


def _recorded_exit(mode, d):
    p = d / "out" / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
    rows = each([json.loads(x) for x in p.read_text().splitlines()], exactly=1, what="totals records")
    return rows[0]["exit"], rows[0]["requests"]["total"]


def _end_ok(fake):
    """Each minted id ENDS with the full sequence: 3 settle reads, list (+ delete, list if one was left), 2 forgets."""
    cap, lst, dele, fgt = (list(r) for r in (("GET", "/api/memories/capture-status"), fakeconv.LIST,
                                               fakeconv.DELETE, fakeconv.FORGET))
    ok = []
    for u in fake["minted"]:
        mine = [r for r, w in fake["log"] if w == u]
        k = max((i for i, r in enumerate(mine) if r == cap), default=-1)
        seq = mine[k - 2:] if k >= 2 else []
        ok.append(seq[:3] == [cap] * 3 and seq[3:-2] in ([lst], [lst, dele, lst]) and seq[-2:] == [fgt, fgt])
    return ok


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
@pytest.mark.parametrize("sig,code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_mid_run_cleans_up_prints_one_total_and_records_the_real_exit(tmp_path, mode, sig, code):
    rc, out, err, fake = _launch(mode, tmp_path / "w", sig)
    assert rc == code                                                     # the REAL process exit
    each(_end_ok(fake), bool, exactly=len(each(fake["minted"], what="minted ids")), what="end sequences")
    assert fake["left"] == NOTHING
    totals = each([ln for ln in out.splitlines() if ln.startswith("requests sent this run: ")], exactly=1,
                  what="total lines")
    # the request the signal struck while in flight is counted (the client counts what it SENDS), never answered
    sent = len(fake["log"]) + 1
    turns = sum(1 for r, _w in fake["log"] if r == list(fakeconv.CHAT)) + (mode == "run")
    assert totals[0] == f"requests sent this run: {sent} ({turns} chat turns); exit {rc}"
    assert _recorded_exit(mode, tmp_path / "w") == (rc, sent)             # recorded exit == process exit
    assert "Traceback" not in err


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
def test_control_unsignalled_the_same_process_exits_0_and_records_0(tmp_path, mode):
    rc, out, _err, fake = _launch(mode, tmp_path / "w", None)            # the fake's block times out by itself
    assert rc == 0 and fake["left"] == NOTHING
    assert _recorded_exit(mode, tmp_path / "w") == (0, len(fake["log"]))


def test_negative_control_the_old_rule_exits_130_but_records_1(tmp_path):
    """Without the top-level catch (record 1, re-raise), Python's real exit for an interrupt disagrees with the record."""
    d = tmp_path / "w"
    d.mkdir()
    shim = d / "old.py"
    shim.write_text(
        "import sys, runner\n"
        "def old(a, client_factory=None, _real=runner.cmd_run):\n"
        "    held = {'cli': None, 'out': None, 'record': None, 'record_path': None}\n"
        "    mode = 'preflight_only'\n"
        "    try:\n"
        "        rc = runner._preflight_only(a, client_factory, held)\n"
        "    except BaseException:\n"
        "        runner._finish(held, None, mode, crash=1)\n"
        "        raise\n"
        "    return runner._finish(held, rc, mode)\n"
        "runner.cmd_run = old\n"
        f"sys.argv = ['stoprun.py', 'preflight_only', {str(d)!r}]\n"
        f"exec(compile(open({str(HELPER)!r}).read(), 'stoprun.py', 'exec'), {{'__name__': '__main__', '__file__': {str(HELPER)!r}}})\n")
    env = {**os.environ, "PYTHONPATH": f"{HELPER.parent.parent}{os.pathsep}{HELPER.parent}"}
    p = subprocess.Popen([sys.executable, str(shim)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         cwd=str(d), env=env)
    deadline = time.monotonic() + 30
    while not (d / "ready").exists():
        assert p.poll() is None, p.communicate()
        assert time.monotonic() < deadline
        time.sleep(0.05)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=60)
    rec_exit, _n = _recorded_exit("preflight_only", d)
    assert rec_exit == 1 and p.returncode != rec_exit                     # the disagreement this PR removes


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
