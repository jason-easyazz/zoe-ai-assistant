"""A record counts as written only when every byte is written AND the file is closed. A write or a close that fails
leaves NO partial line (the file is cut back), prints the NOT RECORDED line, and is the freeze's ONE exception: it may
only RAISE the exit, to worst(frozen, 5) by rank. A truncated last line already in a file is never read back by score
as a record. Offline."""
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
    assert rc == 5                                         # the freeze's one exception: never success without a record
    assert "NOT RECORDED [record_not_written]: " in io.err and io.err.rstrip().endswith("exit 5")
    assert io.out.rstrip().splitlines()[-1].endswith("; exit 5")                 # the total line, last, the real exit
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


# ── the freeze's one exception, by rank: worst(frozen, 5), never lowering ─────────────────────────────────────────

def _run_with(tmp, monkeypatch, svc, mode="run", body=None, fail=True):
    (tmp / "s").mkdir(parents=True, exist_ok=True)
    (tmp / "s" / "cases.json").write_text(json.dumps([CASE]))
    (tmp / "m.json").write_text(json.dumps(checks.build_manifest([CASE], "t")))
    common = {"sealed": str(tmp / "s"), "manifest": str(tmp / "m.json"), "out": str(tmp / "o")}
    ns = runner.argparse.Namespace(**common, preflight_only=True) if mode == "preflight_only" else \
        runner.argparse.Namespace(**common, families="c", label="t", ids=None, limit=0, public=None)
    if body:
        monkeypatch.setattr(runner, "run_case", body)
    if fail:
        name = "preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl"
        monkeypatch.setattr(runner, "os", _failing_os(name, "write"))
    try:
        return runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None,
                                                                    preflight=True))
    finally:
        monkeypatch.setattr(runner, "os", os)


def _interrupted(case, cli, user):
    raise KeyboardInterrupt


ROWS = [  # (mode, frozen, service knobs, a case body, the exit by rank)
    ("run", 0, {}, None, 5), ("preflight_only", 0, {}, None, 5),                 # success never stands without it
    ("run", 4, {"chat_body": {"response": "I've added it to your shopping list."}}, None, 4),   # higher rank stays
    ("run", 6, {"scoped": False}, None, 5), ("preflight_only", 6, {"scoped": False}, None, 5),  # a refusal: to 5
    ("run", 130, {}, _interrupted, 5),                                            # a stop ranks below 5: to 5
]


@pytest.mark.parametrize("mode,frozen,svc_kw,body,want", ROWS, ids=[f"{r[0]}-{r[1]}" for r in ROWS])
def test_a_failed_record_raises_the_exit_by_rank_and_never_lowers_it(tmp_path, monkeypatch, capsys, mode, frozen,
                                                                      svc_kw, body, want):
    assert runner.worst(frozen, runner.RECORD_NOT_WRITTEN) == want                # what the rank gives, pinned
    assert _run_with(tmp_path / "ok", monkeypatch, fakeservice.Service(**svc_kw), mode, body, fail=False) == frozen
    capsys.readouterr()
    rc = _run_with(tmp_path / "bad", monkeypatch, fakeservice.Service(**svc_kw), mode, body)
    io = capsys.readouterr()
    assert rc == want and io.out.rstrip().splitlines()[-1].endswith(f"; exit {want}")
    assert f"NOT RECORDED [record_not_written]: {runner.reason_text('record_not_written')}; exit {want}" in io.err


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
def test_negative_control_without_the_failure_the_same_run_exits_0(tmp_path, monkeypatch, capsys, mode):
    assert _run_with(tmp_path, monkeypatch, fakeservice.Service(), mode, fail=False) == 0
    assert "NOT RECORDED" not in capsys.readouterr().err
