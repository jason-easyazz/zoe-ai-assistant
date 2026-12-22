"""Every file the lab writes that can hold replies, case text, user ids or scores is 0600 BEFORE its first byte, and its
directories are 0700 when created, under a permissive umask (022). Offline; temp dirs only."""
import contextlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeconv  # noqa: E402
from guards import each  # noqa: E402
import shapes  # noqa: E402


@pytest.fixture
def umask022():
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


@pytest.fixture
def first_write_modes(monkeypatch):
    """Intercept os.write in the runner: record the file's mode through the open descriptor at every write."""
    seen = []
    real = os.write

    def spy(fd, data):
        seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real(fd, data)
    monkeypatch.setattr(runner.os, "write", spy)
    return seen


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_private_write_is_0600_before_the_first_byte(tmp_path, umask022, first_write_modes):
    target = tmp_path / "new" / "deeper" / "results.jsonl"
    runner._private_write(target, "reply text\n")
    runner._private_write(target, "more\n", append=True)
    each(first_write_modes, lambda m: m == 0o600, what="first writes")
    assert _mode(target) == 0o600
    for d in (tmp_path / "new", tmp_path / "new" / "deeper"):
        assert _mode(d) == 0o700


def test_an_existing_wide_file_and_dir_are_narrowed_before_writing(tmp_path, umask022, first_write_modes):
    d = tmp_path / "old"
    d.mkdir(mode=0o755)
    f = d / "card.md"
    f.write_text("old")
    os.chmod(f, 0o644)
    runner._private_write(f, "new scorecard")
    assert first_write_modes == [0o600] and _mode(f) == 0o600 and _mode(d) == 0o700
    assert f.read_text() == "new scorecard"


def test_control_create_then_chmod_is_caught(tmp_path, umask022, first_write_modes):
    """The old order (create with the umask, write, chmod afterwards) shows 0644 at the first write."""
    def old_order(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)    # what open(path, "w") does
        try:
            runner.os.write(fd, text.encode())
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
    old_order(tmp_path / "x" / "r.jsonl", "reply")
    assert first_write_modes == [0o644]                  # the check above would fail for this order
    assert _mode(tmp_path / "x") == 0o755                # and its directory is not private either


def test_every_file_a_run_and_a_score_write_is_private(tmp_path, umask022, first_write_modes, monkeypatch):
    """A whole offline run plus scoring: results (with the in_progress marker) and both scorecards."""
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: True)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)

    def transport(method, url, headers, data, timeout):
        if "/api/chat/" in url:
            return 200, shapes.chat("I'm not sure.", shapes.session_in(data))
        if "capture-status" in url:
            return 200, shapes.capture_status(shapes.user_in(url), started=1, completed=1)
        if "for-prompt" in url:
            return 200, shapes.packet("")
        return 200, shapes.forget(shapes.user_in(url), removed=0)
    cases = [{"id": "u", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
              "salt": "11" * 16}]
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(cases, "t")))
    out = tmp_path / "runs" / "night"
    ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(out), families="c", label="t",
                                   ids=None, limit=0, public=None)
    assert runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=fakeconv.Conversations(transport),
                                                                 sleep=lambda s: None)) == 0
    cards = tmp_path / "scorecards"
    assert runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(out),
                        "--md", str(cards / "c.md"), "--json", str(cards / "c.json"),
                        "--live-root", str(tmp_path / "nolive")]) == 0
    written = [out / "results.jsonl", cards / "c.md", cards / "c.json"]
    each(written, lambda p: _mode(p) == 0o600, at_least=3, what="written files")
    each((tmp_path / "runs", out, cards), lambda d: _mode(d) == 0o700, exactly=3, what="directories")
    assert len(first_write_modes) >= 4 and set(first_write_modes) == {0o600}   # marker + final record + md + json
