"""Every exception that must STOP a run is a HaltRun, and no generic `except Exception` in the runner or the live client
can swallow one: raised from inside a case at each generic-catch site, each halting exception halts the run with its
own exit code, and the made-up user's cleanup still runs. Offline; fake transport; temp dirs only."""
import contextlib
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeconv  # noqa: E402
from guards import each  # noqa: E402
import shapes  # noqa: E402


def _all_subclasses(cls):
    out = set()
    for sub in cls.__subclasses__():
        out |= {sub} | _all_subclasses(sub)
    return out


HALTING = sorted(_all_subclasses(halts.HaltRun), key=lambda c: c.__name__)
EXPECTED = {"HouseholdWriteSuspected": 4, "UnjudgeableReply": 4, "SealError": 3, "ResultsCorrupt": 2,
            "InputShapeError": 2, "LiveRunsRefused": 6, "RequestRefused": 7}
assert len(HALTING) == len(EXPECTED) == 7, "the parametrised halting list is built at import: it must not be empty"


def test_the_halting_exceptions_are_exactly_these():
    assert {c.__name__: c.exit_code for c in HALTING} == EXPECTED
    each(HALTING, lambda c: c.reason in runner.REASONS, exactly=len(EXPECTED), what="halting exceptions")


class Fake:
    """Answers like the service; raises `exc` at the chosen site: 'chat' (inside the case) or 'forget' (in cleanup)."""

    def __init__(self, exc=None, at=None):
        self.exc, self.at, self.forgets = exc, at, 0

    def __call__(self, method, url, headers, data, timeout):
        path = urllib.parse.urlsplit(url).path
        if path.startswith("/api/chat/"):
            if self.at == "chat":
                raise self.exc("raised inside the case")
            return 200, shapes.chat("I'm not sure.", shapes.session_in(data))
        if path.endswith("/forget-synthetic"):
            self.forgets += 1
            if self.at == "forget" and self.forgets == 1:
                raise self.exc("raised inside cleanup")
            return 200, shapes.forget(shapes.user_in(url), removed=0)
        if path == "/api/memories/capture-status":
            return 200, shapes.capture_status(shapes.user_in(url), started=1, completed=1)
        return 200, shapes.packet("")


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: True)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)
    cases = [{"id": "c-1", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
              "salt": "11" * 16},
             {"id": "c-2", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Varnfield?", "bait": []},
              "salt": "22" * 16}]
    sealed = tmp_path / "s"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(cases, "t")))

    def go(fake):
        out = tmp_path / "o"
        ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(out), families="c", label="p1",
                                       ids=None, limit=0, public=None)
        rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=fakeconv.Conversations(fake), sleep=lambda s: None))
        recs = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
        return rc, [r for r in recs if r["status"] != "in_progress"]
    return go


@pytest.mark.parametrize("exc", HALTING, ids=lambda c: c.__name__)
def test_raised_inside_a_case_it_halts_with_its_exit_code_and_cleanup_runs(run, exc):
    fake = Fake(exc, "chat")
    rc, recs = run(fake)
    assert rc == exc.exit_code
    assert len(recs) == 1 and recs[0]["halt"] is True and recs[0]["reason"] == exc.reason   # the run stopped there
    assert fake.forgets == 4 and recs[0]["cleanup"]["memory_cleaned"] is True  # 2 in the case's cleanup + 2 in the end-of-run cleanup (every minted id, the full sequence)


@pytest.mark.parametrize("exc", HALTING, ids=lambda c: c.__name__)
def test_raised_out_of_run_case_at_the_runner_catch_it_halts(run, monkeypatch, exc):
    def boom(case, cli, user):
        raise exc("raised out of run_case")
    monkeypatch.setattr(runner, "run_case", boom)
    fake = Fake()
    rc, recs = run(fake)
    assert rc == exc.exit_code and len(recs) == 1 and recs[0]["halt"] is True and recs[0]["reason"] == exc.reason
    assert fake.forgets == 4  # 2 in the case's cleanup + 2 in the end-of-run cleanup (every minted id, the full sequence)


@pytest.mark.parametrize("exc", HALTING, ids=lambda c: c.__name__)
def test_raised_inside_cleanup_it_halts_and_the_second_forget_still_runs(run, exc):
    fake = Fake(exc, "forget")
    rc, recs = run(fake)
    assert rc == exc.exit_code and len(recs) == 1 and recs[0]["cleanup"]["halt_reason"] == exc.reason
    assert recs[0]["status"] != "fail" or recs[0].get("reason") != exc.reason    # the halt came from cleanup, not the case
    assert fake.forgets == 4 and recs[0]["cleanup"]["memory_cleaned"] is False  # 2 in the case's cleanup + 2 in the end-of-run cleanup (every minted id, the full sequence)


@pytest.mark.parametrize("exc", HALTING, ids=lambda c: c.__name__)
def test_the_live_clients_generic_catches_re_raise_a_halt(monkeypatch, exc):
    def urlopen(*a, **k):
        raise exc("inside the HTTP edge")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(exc):
        live.http_transport("GET", "http://127.0.0.1:9/x", {}, None, 1)

    def run_(*a, **k):
        raise exc("inside a box guard")
    monkeypatch.setattr(subprocess, "run", run_)
    with pytest.raises(exc):
        live.busy("test")


def test_control_an_ordinary_exception_is_an_error_and_the_run_goes_on(run, monkeypatch):
    class Ordinary(Exception):
        pass
    fake = Fake(Ordinary, "chat")
    rc, recs = run(fake)
    assert rc == 0
    each(recs, lambda r: r["status"] == "error" and not r.get("halt"), exactly=2, what="records")
    assert fake.forgets == 8  # 2 cases: 2 + 2 each
