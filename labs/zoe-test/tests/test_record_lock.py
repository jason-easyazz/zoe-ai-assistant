"""Every record write holds ONE per-file lock (runner._file_lock: flock on a sibling `.<name>.lock`) from before its
size snapshot until after its close or cut-back, and around a temp-file-and-rename rewrite. Real two-process
interleavings with file gates (tests/lockwriter.py): writer A snapshots and pauses, writer B tries to append a
complete record; A's write then fails and cuts back: B's record is intact, parses, and the file holds exactly what was
there before plus B's record. Two appenders that both succeed: both records, no interleaved bytes. A crashed holder
releases the lock. A writer that cannot get the lock in time fails with its own code (record_lock_timeout) through
the guarded writer, writes nothing, never blocks forever. Negative control: without the lock, A's rollback cuts B's
record away. Offline; temp dirs only."""
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from guards import each  # noqa: E402

HELPER = Path(__file__).resolve().parent / "lockwriter.py"
RUNNER = Path(__file__).resolve().parent / "stoprun.py"
BEFORE = json.dumps({"status": "pass", "case_id": "x-0", "pad": "e" * 64}) + "\n"


def _rec(tag: str, size: int = 200_000) -> str:
    return json.dumps({"status": "pass", "case_id": tag, "pad": tag[-1] * size}) + "\n"


class Writer:
    def __init__(self, d: Path, name: str, target: Path, text: str, *opts: str):
        self.d = d / name
        self.d.mkdir()
        (self.d / "text").write_text(text)
        self.p = subprocess.Popen([sys.executable, str(HELPER), str(self.d), str(target), str(self.d / "text"), *opts],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def at(self, gate: str) -> None:
        deadline = time.monotonic() + 60
        while not (self.d / f"{gate}-ready").exists():
            assert self.p.poll() is None, self.p.communicate()
            assert time.monotonic() < deadline, f"never reached {gate}"
            time.sleep(0.005)

    def go(self, gate: str) -> None:
        (self.d / f"{gate}-go").write_text("")

    def result(self) -> str:
        out, err = self.p.communicate(timeout=60)
        assert "Traceback" not in err, err[-400:]
        return out.strip()


def _target(tmp_path: Path) -> Path:
    t = tmp_path / "out" / "results.jsonl"
    runner._private_write(t, BEFORE, append=True)
    return t


def _blocked(w: Writer, seconds: float = 0.5) -> bool:
    """B is still running (waiting for the lock) after `seconds`."""
    time.sleep(seconds)
    return w.p.poll() is None


def test_a_failed_append_rolls_back_without_touching_a_concurrent_complete_record(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, _rec("a-1"), "--append", "--gate", "record-snapshot", "--fail-write")
    a.at("record-snapshot")                                       # A holds the lock and has its size snapshot
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append")
    assert _blocked(b)                                            # B waits: it cannot append under A's snapshot
    a.go("record-snapshot")
    assert a.result() == "OSError" and b.result() == "ok"
    raw = t.read_text()
    assert raw == BEFORE + _rec("b-1")                            # exactly what was there, plus B's whole record
    each([json.loads(x) for x in raw.splitlines()], exactly=2, what="records that parse")


def test_negative_control_without_the_lock_the_rollback_cuts_the_other_record_away(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, _rec("a-1"), "--append", "--gate", "record-snapshot", "--fail-write", "--no-lock")
    a.at("record-snapshot")
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append", "--no-lock")
    assert b.result() == "ok"                                     # B appends a complete record and exits first
    assert t.read_text() == BEFORE + _rec("b-1")
    a.go("record-snapshot")
    assert a.result() == "OSError"
    assert t.read_text() == BEFORE                                # B's complete record is gone


def test_two_appenders_both_land_whole_with_no_interleaved_bytes(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, _rec("a-1"), "--append", "--gate", "record-snapshot")
    a.at("record-snapshot")
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append")
    assert _blocked(b)
    a.go("record-snapshot")
    assert a.result() == "ok" and b.result() == "ok"
    raw = t.read_text()
    assert raw == BEFORE + _rec("a-1") + _rec("b-1")              # A first (it held the lock), each line whole
    each([json.loads(x) for x in raw.splitlines()], exactly=3, what="records that parse")


def test_a_rewrite_holds_the_lock_across_temp_write_and_rename(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, "the rewritten content\n", "--gate", "record-locked")
    a.at("record-locked")
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append")
    assert _blocked(b)                                            # B cannot append to the inode about to be replaced
    a.go("record-locked")
    assert a.result() == "ok" and b.result() == "ok"
    assert t.read_text() == "the rewritten content\n" + _rec("b-1")   # B's record lands in the NEW file


def test_a_killed_holder_releases_the_lock(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, _rec("a-1"), "--append", "--gate", "record-snapshot")
    a.at("record-snapshot")
    a.p.send_signal(signal.SIGKILL)
    a.p.communicate(timeout=60)
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append", "--timeout", "2")
    assert b.result() == "ok"                                     # the kernel dropped A's flock with its descriptor
    assert t.read_text() == BEFORE + _rec("b-1")


def test_a_writer_that_cannot_get_the_lock_fails_in_bounded_time_and_writes_nothing(tmp_path):
    t = _target(tmp_path)
    a = Writer(tmp_path, "a", t, _rec("a-1"), "--append", "--gate", "record-snapshot")
    a.at("record-snapshot")
    start = time.monotonic()
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append", "--timeout", "0.5")
    assert b.result() == "RecordLockTimeout" and time.monotonic() - start < 30
    assert t.read_text() == BEFORE                                # never an unlocked write
    a.go("record-snapshot")
    assert a.result() == "ok"


# ── through the guarded writer and a whole run: its own reason code, exit raised to 5 ────────────────────────────

@contextlib.contextmanager
def _held_elsewhere(path: Path):
    """The record's lock held through a descriptor of the test's own, as another writer would hold it (the runner's
    re-entrance does not know it)."""
    fd = os.open(path.with_name(f".{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def test_the_guarded_writer_reports_a_lock_timeout_by_its_own_code(tmp_path, monkeypatch, capsys):
    t = _target(tmp_path)
    monkeypatch.setattr(runner, "LOCK_TIMEOUT_S", 0.2)
    held: dict = {}
    with _held_elsewhere(t):                                      # another descriptor: flock excludes it
        assert runner._write_record(held, "case_result", t, _rec("c-1")) is False
    note = each(held["unrecorded"], exactly=1, what="unrecorded notes")[0]
    assert note["code"] == "record_lock_timeout" and note["error"] == "RecordLockTimeout"
    assert "NOT RECORDED [record_lock_timeout]: the case_result record" in capsys.readouterr().err
    assert t.read_text() == BEFORE
    assert "record_lock_timeout" in runner.REASONS


def test_control_the_guarded_writer_writes_when_the_lock_is_free(tmp_path):
    t = _target(tmp_path)
    held: dict = {}
    assert runner._write_record(held, "case_result", t, _rec("c-1")) is True and "unrecorded" not in held
    assert t.read_text() == BEFORE + _rec("c-1")


def test_the_lock_file_is_a_private_sibling_that_never_moves(tmp_path):
    t = _target(tmp_path)
    lock = t.with_name(f".{t.name}.lock")
    ino = os.stat(lock).st_ino
    runner._private_write(t, "rewritten\n")
    assert os.stat(lock).st_ino == ino and os.stat(lock).st_mode & 0o777 == 0o600


def test_a_run_whose_totals_lock_is_held_exits_5_with_the_lock_code(tmp_path, monkeypatch, capsys):
    from test_record_write import _run as whole_run
    (tmp_path / "ok").mkdir()
    (tmp_path / "bad").mkdir()
    assert whole_run(tmp_path / "ok") == 0                        # control: the same run, lock free
    capsys.readouterr()
    t = tmp_path / "bad" / "o" / "run_totals.jsonl"
    runner.private_dir(t.parent)
    monkeypatch.setattr(runner, "LOCK_TIMEOUT_S", 0.2)
    with _held_elsewhere(t):
        rc = whole_run(tmp_path / "bad")
    io = capsys.readouterr()
    assert rc == 5 and io.out.rstrip().splitlines()[-1].endswith("; exit 5")
    assert f"NOT RECORDED [record_lock_timeout]: {runner.reason_text('record_lock_timeout')}; exit 5" in io.err
    assert not t.exists() or t.read_text() == ""


# ── the resume: its read and its rewrite are ONE read-modify-write under the lock ──────────────────────────────────

def _resume_run(tmp_path, *opts):
    """A REAL run (tests/stoprun.py) resuming a results file whose last line is cut off, gated after its read."""
    d = tmp_path / "w"
    (d / "out").mkdir(parents=True, mode=0o700)
    t = d / "out" / "results.jsonl"
    t.write_text('{"status": "pa')
    os.chmod(t, 0o600)
    p = subprocess.Popen([sys.executable, str(RUNNER), "run", str(d), "--window-gate", "resume-read", *opts],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(d))
    deadline = time.monotonic() + 60
    while not (d / "window-ready").exists():
        assert p.poll() is None, p.communicate()
        assert time.monotonic() < deadline, "the resume never reached its read"
        time.sleep(0.005)
    return d, t, p


def _finish(d, p):
    out, err = p.communicate(timeout=120)
    assert "Traceback" not in err, err[-400:]
    return p.returncode


def test_an_append_during_a_resume_is_kept(tmp_path):
    d, t, p = _resume_run(tmp_path)
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append")
    assert _blocked(b)                                            # B waits: the resume holds the read-modify-write
    (d / "window-go").write_text("")
    assert _finish(d, p) == 0 and b.result() == "ok"
    rows = each([json.loads(x) for x in t.read_text().splitlines()], at_least=3, what="records that parse")
    assert rows[0]["status"] == "interrupted_write"               # the rewrite first; B's record after it, whole
    each([r for r in rows if r.get("case_id") == "b-1"], exactly=1, what="B's records")


def test_negative_control_without_the_lock_the_resume_rewrite_loses_the_append(tmp_path):
    d, t, p = _resume_run(tmp_path, "--no-lock")
    b = Writer(tmp_path, "b", t, _rec("b-1"), "--append", "--no-lock")
    assert b.result() == "ok" and "b-1" in t.read_text()          # B appended after the resume's read
    (d / "window-go").write_text("")
    _finish(d, p)
    assert "b-1" not in t.read_text()                             # the rewrite from the stale read dropped it


def test_the_lock_is_re_entrant_within_one_process(tmp_path):
    t = _target(tmp_path)
    with runner._file_lock(t):
        runner._private_write(t, _rec("r-1"), append=True)        # a nested take does not wait on itself
    assert t.read_text() == BEFORE + _rec("r-1") and runner._HELD_LOCKS == {}


def test_a_second_thread_waits_for_the_lock_and_never_skips_it(tmp_path, monkeypatch):
    """Re-entrance is per THREAD: while this thread holds the lock, another thread's write times out (it waited on a
    real flock) and writes nothing; once released, the same write lands."""
    import threading
    t = _target(tmp_path)
    monkeypatch.setattr(runner, "LOCK_TIMEOUT_S", 0.3)
    got = []

    def other():
        try:
            runner._private_write(t, _rec("t-1"), append=True)
            got.append("ok")
        except runner.RecordLockTimeout:
            got.append("timeout")
    with runner._file_lock(t):
        th = threading.Thread(target=other)
        th.start()
        th.join(30)
    assert got == ["timeout"] and t.read_text() == BEFORE
    th = threading.Thread(target=other)
    th.start()
    th.join(30)
    assert got == ["timeout", "ok"] and t.read_text() == BEFORE + _rec("t-1")


def test_negative_control_a_per_process_key_lets_the_second_thread_skip_the_lock(tmp_path, monkeypatch):
    import threading
    t = _target(tmp_path)
    monkeypatch.setattr(runner, "LOCK_TIMEOUT_S", 0.3)
    monkeypatch.setattr(runner, "_lock_owner", lambda: 1)        # every thread looks like one: the old keying
    got = []
    with runner._file_lock(t):
        th = threading.Thread(target=lambda: (runner._private_write(t, _rec("t-2"), append=True), got.append("ok")))
        th.start()
        th.join(30)
    assert got == ["ok"]                                          # it wrote while another thread held the lock
