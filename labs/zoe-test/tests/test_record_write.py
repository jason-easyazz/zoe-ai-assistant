"""A record counts as written only when every byte is written AND the file is closed. A write or a close that fails
leaves NO partial line (the file is cut back), prints the NOT RECORDED line with the code, and keeps the frozen exit
(the freeze rule); a truncated last line already in a file is never read back by score as a record. Offline."""
import json
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

CASE = {"id": "r-1", "family": "c", "kind": "unknown_fact", "salt": "6" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}


def _run(tmp_path, name="o"):
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s" / "cases.json").write_text(json.dumps([CASE]))
    (tmp_path / "m.json").write_text(json.dumps(checks.build_manifest([CASE], "t")))
    ns = runner.argparse.Namespace(sealed=str(tmp_path / "s"), manifest=str(tmp_path / "m.json"),
                                   out=str(tmp_path / name), families="c", label="t", ids=None, limit=0, public=None)
    svc = fakeservice.Service()
    return runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None))


def _failing_os(fail_on, how):
    """runner's view of `os`, failing ONE write or close of a file named `fail_on` (half the bytes, then an error)."""
    real, state = os, {"fd": None, "done": False}

    def open_(path, *a, **k):
        fd = real.open(path, *a, **k)
        if Path(path).name == fail_on and not state["done"]:
            state["fd"] = fd
        return fd

    def write(fd, data):
        if how == "write" and fd == state["fd"] and not state["done"]:
            state["done"] = True
            real.write(fd, data[: len(data) // 2])
            raise OSError("disk full")
        return real.write(fd, data)

    def close(fd):
        real.close(fd)
        if how == "close" and fd == state["fd"] and not state["done"]:
            state["done"] = True
            raise OSError("close failed")
    ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.open, ns.write, ns.close = open_, write, close
    return ns


@pytest.mark.parametrize("how", ["write", "close"])
def test_a_record_whose_write_or_close_fails_leaves_no_partial_line(tmp_path, monkeypatch, capsys, how):
    assert _run(tmp_path) == 0                                                    # a first, good record
    p = tmp_path / "run_totals.jsonl" if (tmp_path / "run_totals.jsonl").exists() else tmp_path / "o" / "run_totals.jsonl"
    before = p.read_bytes()
    monkeypatch.setattr(runner, "os", _failing_os("run_totals.jsonl", how))
    rc = _run(tmp_path, "o")
    io = capsys.readouterr()
    assert rc == 0                                                                # the frozen exit stands
    assert "NOT RECORDED [finish_record_failed]: " in io.err and io.err.rstrip().endswith("exit 0")
    assert p.read_bytes() == before                                              # cut back: no partial line
    monkeypatch.undo()
    assert _run(tmp_path, "o") == 0                                               # the next record appends cleanly
    each([json.loads(x) for x in p.read_text().splitlines()], exactly=2, what="valid records")


def test_control_a_normal_write_is_one_whole_line(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    each([json.loads(x) for x in p.read_text().splitlines()], exactly=1, what="records")


def test_a_truncated_last_line_is_never_read_back_by_score(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    good = json.loads(p.read_text().splitlines()[0])
    p.write_text(json.dumps(good) + "\n" + json.dumps(good)[:40])               # a cut-off second line
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    assert runner.main(["score", "--sealed", str(tmp_path / "s"), "--manifest", str(tmp_path / "m.json"),
                        "--runs", str(tmp_path / "o"), "--md", str(md), "--json", str(js),
                        "--live-root", str(tmp_path / "nolive")]) == 0
    card = json.loads(js.read_text())
    assert card["requests"]["runs"] == 1 and card["requests"]["total"] == good["requests"]["total"]


def test_negative_control_without_the_cut_back_a_partial_line_would_stay(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    before = p.read_bytes()
    monkeypatch.setattr(runner, "_truncate_back", lambda path, size, fd: None)
    monkeypatch.setattr(runner, "os", _failing_os("run_totals.jsonl", "write"))
    _run(tmp_path, "o")
    assert p.read_bytes() != before                                              # half a line was left behind
