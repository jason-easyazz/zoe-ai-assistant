"""The home-write guard (tools/ci/home_write_guard.py): a test that writes under the real home directory or into the
checkout fails. These tests drive the guard against a temporary directory registered as a guarded root, so nothing here
touches the real home.

Negative controls: a write outside every guarded root, a read, and an allowlisted cache path are NOT recorded; with the
guard's recording switched off the same write is not seen (so the positive tests are the guard's own work).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
guard = sys.modules["zoe_home_write_guard"]          # loaded and installed by tests/conftest.py


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A directory the guard treats as a home directory for this test only."""
    state = guard._state()
    home = tmp_path / "home"
    home.mkdir()
    guard.take()                                      # start from a clean slate
    monkeypatch.setattr(state, "homes", state.homes + (str(home),))
    yield home
    guard.take()                                      # what this test wrote on purpose is not the lane fixture's business


def _paths(violations):
    return {(event, os.path.relpath(path, start=os.path.dirname(path))) for event, path, _thread in violations}


def test_this_lane_installed_the_guard_and_guards_the_checkout():
    state = guard._state()
    assert state is not None and state.enabled
    assert os.path.realpath(REPO) in state.checkouts
    assert any(os.path.realpath(os.path.expanduser("~")) == h for h in state.homes) or os.environ.get("HOME") is None


def test_every_kind_of_write_under_a_guarded_home_is_recorded(fake_home):
    (fake_home / ".zoe-state").mkdir()
    (fake_home / ".zoe-state" / "state.json").write_text("{}")
    with open(fake_home / ".zoe-state" / "state.json", "a") as fh:
        fh.write("x")
    os.rename(fake_home / ".zoe-state" / "state.json", fake_home / ".zoe-state" / "moved.json")
    os.symlink("moved.json", fake_home / ".zoe-state" / "link")
    sqlite3.connect(fake_home / ".zoe-state" / "db.sqlite").close()
    os.remove(fake_home / ".zoe-state" / "link")
    shutil.rmtree(fake_home / ".zoe-state")                 # removes relative to a directory fd: still resolved to the real path
    got = guard.take()
    events = {e for e, _p, _t in got}
    assert {"os.mkdir", "open for writing", "os.rename", "os.symlink", "sqlite3.connect", "os.remove", "os.rmdir"} <= events
    assert all(p.startswith(str(fake_home) + os.sep) for _e, p, _t in got)
    assert ("os.remove", "moved.json") in _paths(got)                  # the rmtree leg, by its full path
    assert "moved.json" not in {p for e, p, _t in got if e == "os.symlink"}   # a symlink's TARGET is only named, not written


def test_a_write_from_another_thread_is_recorded_with_the_thread_name(fake_home):
    import threading
    t = threading.Thread(target=lambda: (fake_home / "late.txt").write_text("x"), name="late-saver")
    t.start()
    t.join(10)
    assert [(e, os.path.basename(p), th) for e, p, th in guard.take()] == [("open for writing", "late.txt", "late-saver")]


def test_reads_caches_and_writes_elsewhere_are_not_recorded(fake_home, tmp_path):
    (tmp_path / "elsewhere.txt").write_text("fine")                    # outside every guarded root
    (fake_home / ".cache").mkdir()
    (fake_home / ".cache" / "tool.bin").write_text("cache")            # an allowlisted cache
    (fake_home / "pkg" / "__pycache__").mkdir(parents=True)
    (fake_home / "pkg" / "__pycache__" / "m.cpython-310.pyc").write_bytes(b"")
    got = guard.take()
    assert [os.path.basename(p) for _e, p, _t in got] == ["pkg"]       # only the real directory under the home
    (fake_home / ".cache" / "zoe").mkdir()
    (fake_home / ".cache" / "zoe" / "voice_probe_selftest_trend.jsonl").write_text("{}")    # Zoe's own record: not a cache
    assert [os.path.basename(p) for _e, p, _t in guard.take()] == ["zoe", "voice_probe_selftest_trend.jsonl"]
    (fake_home / "seen.txt").write_text("x")
    guard.take()
    assert (fake_home / "seen.txt").read_text() == "x"                 # a read
    assert os.path.exists(fake_home / "seen.txt") and guard.take() == []


def test_a_test_that_points_home_at_a_temporary_directory_is_not_affected(tmp_path, monkeypatch):
    """The real home is fixed when the guard is installed: the hermetic shape (HOME on tmp_path) stays free to write."""
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    guard.take()
    target = Path(os.path.expanduser("~")) / ".zoe" / "x.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}")
    assert guard.take() == []


def test_a_write_into_the_checkout_is_refused_wherever_the_checkout_sits(tmp_path, monkeypatch):
    state = guard._state()
    checkout = tmp_path / "checkout"
    (checkout / "services" / "zoe-data" / "data").mkdir(parents=True)
    guard.take()
    monkeypatch.setattr(state, "checkouts", [*state.checkouts, str(checkout)])
    (checkout / "services" / "zoe-data" / "data" / "music_prefs.json").write_text("{}")
    (checkout / ".pytest_cache").mkdir()                               # pytest's own cache is not a leak
    (checkout / ".git").mkdir()                                        # nor is git's own directory: the affected-tests selector
    (checkout / ".git" / "zoe-affected-tests-cache.json").write_text("{}")   # keeps its parse cache there (first CI run, 2026-11-14)
    got = guard.take()
    assert [os.path.basename(p) for _e, p, _t in got] == ["music_prefs.json"]


def test_negative_control_with_recording_off_the_same_write_is_not_seen(fake_home, monkeypatch):
    monkeypatch.setattr(guard._state(), "enabled", False)
    (fake_home / "unseen.txt").write_text("x")
    assert guard.take() == []
    monkeypatch.setattr(guard._state(), "enabled", True)
    (fake_home / "seen.txt").write_text("x")
    assert len(guard.take()) == 1


def test_the_lane_fixture_fails_the_test_that_wrote_and_names_the_path(pytester_like, fake_home):
    """End to end in a child pytest: the clean test is untouched, the leaking one is an ERROR that names the path, and the
    run exits non-zero."""
    rc, result = pytester_like(fake_home)
    assert rc == 1 and "1 error" in result and "ERROR at teardown of test_leaks" in result, result
    assert "test_clean" not in result.split("short test summary")[-1]
    assert "leaked.json" in result and "wrote under the real home directory or the checkout during this test" in result


@pytest.fixture
def pytester_like(tmp_path):
    def run(home):
        suite = tmp_path / "suite"
        suite.mkdir()
        (suite / "conftest.py").write_text(
            "import importlib.util, os, sys, pytest\n"
            f"spec = importlib.util.spec_from_file_location('g', {str(REPO / 'tools' / 'ci' / 'home_write_guard.py')!r})\n"
            "g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g); g.install()\n"
            "@pytest.fixture(autouse=True)\n"
            "def _guard():\n    yield from g.fixture_body()\n")
        (suite / "test_x.py").write_text(
            "import os, pathlib\n"
            "def test_clean(tmp_path):\n    (tmp_path / 'ok.txt').write_text('x')\n"
            "def test_leaks():\n    pathlib.Path(os.path.expanduser('~'), 'leaked.json').write_text('{}')\n")
        import subprocess
        env = {**os.environ, "HOME": str(home), "TMPDIR": str(tmp_path / "t"), "PYTHONDONTWRITEBYTECODE": "1"}
        (tmp_path / "t").mkdir()
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(suite), str(suite)],
                              capture_output=True, text=True, env=env, cwd=suite, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr
    return run


def test_a_temp_dir_inside_the_home_is_exempt_but_a_home_inside_the_temp_dir_is_still_guarded(fake_home, monkeypatch):
    """A CI runner's temp sits under its home (writes there are fine); a scratch home or checkout under /tmp is still guarded.
    The second half is the bug this guard shipped with for an hour: every path under the system temp dir was exempt, so a
    checkout in /tmp was not guarded at all."""
    state = guard._state()
    runner_temp = fake_home / "work" / "_temp"
    runner_temp.mkdir(parents=True)
    guard.take()
    monkeypatch.setattr(state, "temp_roots", (*state.temp_roots, str(runner_temp)))
    (runner_temp / "ledger.json").write_text("{}")
    assert guard.take() == []
    assert any(str(fake_home).startswith(t + os.sep) for t in state.temp_roots)        # the fake home IS under the temp dir ...
    (fake_home / "state.json").write_text("{}")
    assert [os.path.basename(p) for _e, p, _t in guard.take()] == ["state.json"]       # ... and is guarded all the same


# ── relative paths: a ``dir_fd`` write is not a write into the current directory ────────────────────────────────────────
def _dirfd_bare_write(directory: Path, name: str) -> None:
    """What the Telegram capture and the lab lock do: a bare name opened relative to a pinned directory descriptor."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with open(name, "xb", opener=lambda n, flags: os.open(n, flags, 0o600, dir_fd=fd)) as fh:
            fh.write(b"x")
        os.close(os.open(name + ".lock", os.O_RDWR | os.O_CREAT, 0o600, dir_fd=fd))
    finally:
        os.close(fd)


def test_a_dir_fd_bare_name_write_elsewhere_is_not_a_write_into_the_cwd(fake_home, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(fake_home)                         # the cwd is a guarded root; the write lands in ``elsewhere``
    _dirfd_bare_write(elsewhere, "tg-1.wav")
    assert (elsewhere / "tg-1.wav").exists() and not (fake_home / "tg-1.wav").exists()
    assert guard.take() == []


def test_control_the_same_bare_name_without_a_dir_fd_is_reported_and_named(fake_home, monkeypatch):
    monkeypatch.chdir(fake_home)
    with open("tg-1.wav", "wb") as fh:
        fh.write(b"x")
    got = guard.take()
    assert got == [("open for writing", str(fake_home / "tg-1.wav"), got[0][2])], got


def test_a_plain_relative_write_into_the_guarded_root_is_reported_and_named(fake_home, monkeypatch):
    monkeypatch.chdir(fake_home)
    Path("leak.json").write_text("{}")
    assert [(e, p) for e, p, _t in guard.take()] == [("open for writing", str(fake_home / "leak.json"))]


def test_control_a_relative_write_outside_every_guarded_root_is_not_reported(fake_home, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    Path("fine.json").write_text("{}")
    assert guard.take() == []


def test_an_absolute_write_is_reported_whatever_the_cwd(fake_home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (fake_home / "abs.json").write_text("{}")
    assert [(e, p) for e, p, _t in guard.take()] == [("open for writing", str(fake_home / "abs.json"))]


def test_control_an_absolute_write_through_a_dir_fd_target_is_still_reported_when_absolute(fake_home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.close(os.open(str(fake_home / "abs2"), os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=fd))   # absolute: dir_fd is ignored
    finally:
        os.close(fd)
    assert [p for _e, p, _t in guard.take()] == [str(fake_home / "abs2")]


def test_an_existing_file_modified_through_a_relative_path_is_reported(fake_home, monkeypatch):
    (fake_home / "state.json").write_text("{}")
    guard.take()
    monkeypatch.chdir(fake_home)
    with open("state.json", "a") as fh:
        fh.write("more")
    assert [(e, p) for e, p, _t in guard.take()] == [("open for writing", str(fake_home / "state.json"))]


def test_control_an_existing_file_opened_for_write_but_left_unchanged_is_not_reported(fake_home, monkeypatch):
    (fake_home / "state.json").write_text("{}")
    guard.take()
    monkeypatch.chdir(fake_home)
    with open("state.json", "a"):
        pass                                             # same mtime and size: nothing was written
    assert guard.take() == []


def test_a_dir_fd_write_cannot_hide_behind_a_file_that_already_exists_in_the_cwd(fake_home, tmp_path, monkeypatch):
    (fake_home / "tg-1.wav").write_text("old")
    guard.take()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(fake_home)
    _dirfd_bare_write(elsewhere, "tg-1.wav")             # same bare name, other directory: the cwd's file is untouched
    assert guard.take() == []


def test_known_limit_a_relative_file_created_and_deleted_in_one_test_is_not_reported(fake_home, monkeypatch):
    monkeypatch.chdir(fake_home)
    Path("gone.json").write_text("{}")
    os.remove("gone.json")                               # the os.remove IS still an event, but the open is judged by what is left
    assert [e for e, _p, _t in guard.take()] == ["os.remove"]
    (fake_home / "gone2.json").write_text("{}")          # control: the absolute spelling of the same write IS reported
    os.remove(fake_home / "gone2.json")
    assert "open for writing" in {e for e, _p, _t in guard.take()}


def test_the_pending_state_is_judged_once_per_check(fake_home, monkeypatch):
    monkeypatch.chdir(fake_home)
    Path("once.json").write_text("{}")
    assert len(guard.take()) == 1 and guard.take() == []


def test_a_dir_fd_bare_name_write_into_a_guarded_root_is_reported_when_the_cwd_is_outside(fake_home, tmp_path, monkeypatch):
    """The untested direction: the descriptor points INTO the guarded root, the cwd is outside it. The cwd-resolved path is
    unguarded, so only the descriptor's directory can reveal the leak."""
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    _dirfd_bare_write(fake_home, "tg-2.wav")
    assert (fake_home / "tg-2.wav").exists() and not (outside / "tg-2.wav").exists()
    got = guard.take()
    assert [(e, p) for e, p, _t in got] == [("open for writing", str(fake_home / "tg-2.wav")),
                                            ("open for writing", str(fake_home / "tg-2.wav.lock"))], got


def test_control_a_dir_fd_write_outside_with_an_unrelated_guarded_descriptor_held_is_not_a_false_alarm(fake_home, tmp_path, monkeypatch):
    """dir_fd outside, cwd inside, and a second descriptor on a guarded directory is open: the guarded directories hold
    nothing new, so nothing is reported (a same-named OLD file there is not a write either)."""
    (fake_home / "tg-3.wav").write_text("old")
    guard.take()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(fake_home)
    held = os.open(fake_home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _dirfd_bare_write(elsewhere, "tg-3.wav")
    finally:
        os.close(held)
    assert (elsewhere / "tg-3.wav").exists()
    assert guard.take() == []


def test_control_a_dir_fd_write_into_a_guarded_root_is_not_seen_when_recording_is_off(fake_home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(guard._state(), "enabled", False)
    _dirfd_bare_write(fake_home, "tg-4.wav")
    assert guard.take() == []
