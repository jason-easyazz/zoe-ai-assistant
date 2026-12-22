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


# ── a REWRITE never truncates what it replaces: temp file (0600, exclusive, same dir) + fsync + rename ─────────────

def _rewrite_os(how):
    """runner's view of `os`: a rewrite whose temp-file write (half the bytes, then an error) or whose rename fails."""
    real = os

    def write(fd, data):
        if how == "write" and Path(os.readlink(f"/proc/self/fd/{fd}")).name.endswith(".tmp"):
            real.write(fd, data[: len(data) // 2])
            raise OSError("disk full")
        return real.write(fd, data)

    def replace(src, dst):
        if how == "rename":
            raise OSError("rename failed")
        return real.replace(src, dst)
    ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.write, ns.replace = write, replace
    return ns


@pytest.mark.parametrize("how", ["write", "rename"])
def test_a_failed_rewrite_keeps_the_earlier_bytes_and_leaves_no_temp_file(tmp_path, monkeypatch, how):
    f = tmp_path / "d" / "card.md"
    runner._private_write(f, "the earlier scorecard\n")
    before = f.read_bytes()
    monkeypatch.setattr(runner, "os", _rewrite_os(how))
    with pytest.raises(OSError):
        runner._private_write(f, "a new scorecard that is much longer than the earlier one\n")
    monkeypatch.undo()
    assert f.read_bytes() == before
    each([p for p in f.parent.iterdir() if p.name != ".card.md.lock"], lambda p: p.name == "card.md", exactly=1,
         what="files left (no temp file; the lock file aside)")


def test_control_a_rewrite_replaces_the_content_whole_and_private(tmp_path):
    f = tmp_path / "d" / "card.md"
    runner._private_write(f, "the earlier scorecard, longer than the next\n")
    runner._private_write(f, "new\n")
    assert f.read_text() == "new\n" and os.stat(f).st_mode & 0o777 == 0o600
    each([p for p in f.parent.iterdir() if p.name != ".card.md.lock"], exactly=1, what="files left")


def test_negative_control_an_in_place_truncating_rewrite_loses_the_earlier_bytes(tmp_path, monkeypatch):
    """The old shape (open O_TRUNC, write in place): the same failing write leaves the earlier bytes gone."""
    def in_place(path, data):
        fd = runner.os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            runner._write_all(fd, data)
        finally:
            os.close(fd)
    f = tmp_path / "d" / "card.md"
    runner._private_write(f, "the earlier scorecard\n")
    before = f.read_bytes()
    monkeypatch.setattr(runner, "_replace_write", in_place)
    os_ = _rewrite_os("write")
    os_.write = lambda fd, data: (os.write(fd, data[: len(data) // 2]), (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(runner, "os", os_)
    with pytest.raises(OSError):
        runner._private_write(f, "a new scorecard\n")
    monkeypatch.undo()
    assert f.read_bytes() != before


# ── a record is a COMPLETE line ending in a newline that parses; anything else is ignored, counted ────────────────

def _score(tmp_path):
    md, js = tmp_path / "c.md", tmp_path / "c.json"
    assert runner.main(["score", "--sealed", str(tmp_path / "s"), "--manifest", str(tmp_path / "m.json"),
                        "--runs", str(tmp_path / "o"), "--md", str(md), "--json", str(js),
                        "--live-root", str(tmp_path / "nolive")]) == 0
    return json.loads(js.read_text()), md.read_text()


def test_a_final_totals_line_without_a_newline_is_not_a_record_and_is_counted(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    good = p.read_text()
    p.write_text(good + "not json\n" + good.rstrip("\n"))         # one unparseable line, one complete but unended
    card, md = _score(tmp_path)
    assert card["requests"]["runs"] == 1 and card["requests"]["totals_lines_ignored"] == 2
    assert "2 run-totals line(s) ignored" in md


def test_control_complete_totals_lines_are_all_records(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    p.write_text(p.read_text() * 2)
    card, md = _score(tmp_path)
    assert card["requests"]["runs"] == 2 and card["requests"]["totals_lines_ignored"] == 0
    assert "ignored" not in md.split("Requests the runner sent", 1)[1].split("\n", 1)[0]


def test_a_final_results_line_without_a_newline_is_a_cut_write_never_scored(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "results.jsonl"
    lines = p.read_text().splitlines()
    p.write_text("\n".join(lines))                                # the last record parses but has no newline
    recs, partial = runner.read_results(p)
    assert partial == 1 and len(recs) == len(lines) - 1
    card, _md = _score(tmp_path)
    each([x for x in card["not_cleaned_up"] if "1 x " in x["why"]], exactly=1, what="cut-write notes")


def test_negative_control_splitlines_would_count_the_unended_line(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    p.write_text(p.read_text() + p.read_text().rstrip("\n"))
    each([json.loads(x) for x in p.read_text().splitlines()], exactly=2, what="lines the old reader took as records")
    assert len(runner.complete_lines(p)[0]) == 1 and runner.complete_lines(p)[1] == 1



# ── blank lines: an EMPTY line is dropped silently; a whitespace-only line is a non-record, counted ─────────────────

def test_an_empty_line_is_silent_and_a_whitespace_only_line_is_counted(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "run_totals.jsonl"
    good = p.read_text()
    p.write_text(good + "\n" + "   \n" + "\t\n")                  # one empty line, two whitespace-only lines
    card, md = _score(tmp_path)
    assert card["requests"]["runs"] == 1 and card["requests"]["totals_lines_ignored"] == 2


def test_a_whitespace_only_line_inside_results_refuses(tmp_path, capsys):
    assert _run(tmp_path) == 0
    p = tmp_path / "o" / "results.jsonl"
    lines = p.read_text().splitlines()
    p.write_text(lines[0] + "\n \n" + "\n".join(lines[1:]) + "\n")
    with pytest.raises(runner.ResultsCorrupt):
        runner.read_results(p)
    p.write_text(lines[0] + "\n\n" + "\n".join(lines[1:]) + "\n")   # control: an empty line is silent
    assert runner.read_results(p) == ([json.loads(x) for x in lines], 0)


# ── a directory fsync that fails: the rewrite STANDS, and the failure is a recorded problem code ─────────────────

def _dir_fsync_fails():
    real = os

    def fsync(fd):
        if __import__("stat").S_ISDIR(real.fstat(fd).st_mode):
            raise OSError("directory fsync failed")
        return real.fsync(fd)
    ns = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.fsync = fsync
    return ns


def test_a_failed_directory_fsync_keeps_the_write_and_records_the_problem(tmp_path, monkeypatch, capsys):
    f = tmp_path / "d" / "card.md"
    runner._private_write(f, "earlier\n")
    monkeypatch.setattr(runner, "os", _dir_fsync_fails())
    assert runner._private_write(f, "new\n") == ["dir_fsync_failed"]
    held: dict = {}
    assert runner._write_record(held, "resume_rewrite", f, "newer\n", append=False) is True
    monkeypatch.undo()
    assert f.read_text() == "newer\n"                             # the write stands
    assert held["write_problems"] == [{"record": "resume_rewrite", "code": "dir_fsync_failed"}]
    assert "NOTE [dir_fsync_failed]: the resume_rewrite record" in capsys.readouterr().err


def test_control_a_working_directory_fsync_records_nothing(tmp_path):
    f = tmp_path / "d" / "card.md"
    assert runner._private_write(f, "new\n") == [] and runner._private_write(f, "x\n", append=True) == []


def test_the_scorecard_says_a_failed_directory_fsync(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path) == 0
    capsys.readouterr()
    monkeypatch.setattr(runner, "os", _dir_fsync_fails())
    card, _md = _score(tmp_path)
    monkeypatch.undo()
    err = capsys.readouterr().err
    assert err.count("NOTE [dir_fsync_failed]: the scorecard") == 2 and card["requests"]["runs"] == 1
