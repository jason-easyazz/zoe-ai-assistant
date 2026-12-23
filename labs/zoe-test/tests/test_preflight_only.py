"""`run --preflight-only`: exactly the live preflight and the end-of-run cleanup proof for its two users, nothing else.
No case is loaded or run, no chat turn is sent; exit 0 pass / 6 refused (with its step code) / 5 cleanup not proved;
one private record of codes only. It honours the gate, the off switch and the box waits exactly as a run does.
Offline: fakeconv over a plain fake, temp dirs."""
import contextlib
import json
import os
import stat
import urllib.request
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeconv  # noqa: E402
from guards import each  # noqa: E402
import shapes  # noqa: E402
import codes  # noqa: E402
import canaries  # noqa: E402
import endseq  # noqa: E402


CAPTURE = ("GET", "/api/memories/capture-status")


class Inner:
    """The non-conversation routes: an idle memory capture, two clean forgets that report no users row left; anything
    else is a request the preflight must not send."""

    def __init__(self):
        self.unexpected = []

    def __call__(self, method, url, headers, data, timeout):
        r = fakeconv.route(method, url)
        if r == fakeconv.FORGET:
            return 200, shapes.forget_seen(url)                 # #3142's answer: no row to remove
        if r == CAPTURE:
            return 200, shapes.capture_status(shapes.user_in(url), started=0, completed=0)
        self.unexpected.append(r)
        return 404, None


def expected_log():
    """The derived request log: what a clean preflight sends (by its own run), then the end-of-run cleanup, which runs
    the FULL sequence again for each of its two users (1 settle read: they never chat; list, 2 forgets)."""
    conv = fakeconv.Conversations(Inner())
    cli = live.Client(token="t", transport=conv, sleep=lambda s: None, preflight=True)
    assert runner.preflight(cli) is None
    return [r for r, _w in conv.log] + ([CAPTURE] + [fakeconv.LIST, fakeconv.FORGET, fakeconv.FORGET]) * 2


def extra_requests(log, expected):
    """Every request in `log` beyond the expected sequence (order kept), as (index, route)."""
    return [(i, r) for i, r in enumerate(log) if i >= len(expected) or r != expected[i]]


@pytest.fixture
def run(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: waits.append("quiet") or True)

    @contextlib.contextmanager
    def lane():
        waits.append("lane")
        yield
    monkeypatch.setattr(live, "lane_lock", lane)

    def no_cases(*_a, **_k):
        raise AssertionError("a case was loaded or run")
    for name in ("sealed_cases", "load_cases", "run_case"):
        monkeypatch.setattr(runner, name, no_cases)
    out = tmp_path / "out"

    def go(conv=None, factory=True):
        argv = ["run", "--preflight-only", "--sealed", str(tmp_path / "nosuch"), "--out", str(out)]
        if not factory:
            return runner.main(argv), None, waits, out
        built = []

        def make():
            built.append(live.Client(token="t", transport=conv, sleep=lambda s: None, preflight=True))
            return built[0]
        ns = runner.argparse.Namespace(preflight_only=True, sealed=str(tmp_path / "nosuch"), out=str(out))
        rc = runner.cmd_run(ns, client_factory=make)
        return rc, built[0] if built else None, waits, out
    return go


def records(out):
    p = out / "preflight.jsonl"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_it_sends_exactly_the_preflight_and_its_cleanup_proof_and_nothing_else(run, capsys):
    inner = Inner()
    conv = fakeconv.Conversations(inner)
    rc, cli, waits, out = run(conv)
    expected = expected_log()
    from collections import Counter
    # pinned independently of the code path: neither preflight user ever sends a chat turn, so each settle is ONE
    # capture-status read (2 in the self-test, 2 at the end): 24 in all, as runner pins
    assert Counter(expected) == Counter({fakeconv.CREATE: 1, fakeconv.APPEND: 1, fakeconv.LIST: 7, fakeconv.READ: 2,
                                         fakeconv.DELETE: 1, fakeconv.FORGET: 8, CAPTURE: 4})
    assert len(expected) == runner.PREFLIGHT_ONLY_REQUESTS == 24
    assert rc == 0 and extra_requests([r for r, _w in conv.log], expected) == [] and len(conv.log) == len(expected)
    assert fakeconv.CHAT not in [r for r, _w in conv.log] and inner.unexpected == []        # no turn, nothing else
    assert conv.rows == {} and waits[:2] == ["quiet", "lane"]                              # box rules before any request
    assert "preflight passed" in capsys.readouterr().out
    rec = records(out)
    assert rec == [{**rec[0], "kind": "preflight_only", "verdict": "pass", "residue_users_rows": 0, "cleanup": "proved",
                    "exit": 0}]
    assert rec[0]["requests"]["total"] == len(conv.log) == runner.PREFLIGHT_ONLY_REQUESTS


def test_negative_control_the_checker_sees_one_extra_request():
    expected = expected_log()
    assert extra_requests(expected[:3] + [fakeconv.CHAT] + expected[3:], expected) != []
    assert extra_requests(expected + [fakeconv.LIST], expected) == [(len(expected), fakeconv.LIST)]
    assert extra_requests(expected, expected) == []


def test_a_refusal_surfaces_its_step_code(run, capsys):
    conv = fakeconv.Conversations(Inner(), scoped=False)
    rc, _cli, _w, out = run(conv)
    assert rc == runner.LIVE_REFUSED and codes.printed(capsys.readouterr().err) == ["sessions_not_owner_scoped"]
    assert records(out)[0]["verdict"] == "sessions_not_owner_scoped" and records(out)[0]["cleanup"] == "proved"


@pytest.mark.parametrize("route,k", [(fakeconv.CREATE, 1), (fakeconv.APPEND, 1), (fakeconv.READ, 2)])
def test_each_injected_step_failure_is_its_own_code(run, route, k, capsys):
    conv = fakeconv.Conversations(Inner(), inject={route: k})
    rc, _c, _w, out = run(conv)
    want = {fakeconv.CREATE: "preflight_create_failed", fakeconv.APPEND: "preflight_append_failed",
            fakeconv.READ: "preflight_other_read_failed"}[route]
    assert conv.fired.get(route) == 1 and rc == runner.LIVE_REFUSED and records(out)[0]["verdict"] == want
    io = capsys.readouterr()
    assert codes.printed(io.err) == [want] and codes.printed(io.out) == []       # that step only; cleanup proved


def test_a_cleanup_that_cannot_be_proved_exits_5(run, capsys):
    conv = fakeconv.Conversations(Inner(), delete_lies=True)
    rc, _c, _w, out = run(conv)
    assert conv.fired.get("delete_lies", 0) >= 1 and rc == runner.CLEANUP_FAILED
    assert records(out)[0]["cleanup"] == "cleanup_failed" and records(out)[0]["exit"] == 5
    io = capsys.readouterr()
    assert codes.printed(io.err) == ["cleanup_self_test_left"] and codes.printed(io.out) == ["conversations_left"]


def test_the_off_switch_refuses_before_a_client_is_built(run, tmp_path, monkeypatch, capsys):
    Path(live.OFF_SWITCH).write_text("")
    rc, _c, waits, out = run(factory=False)                 # the REAL client path: refused before it is built
    assert rc == runner.LIVE_REFUSED and waits == [] and not out.exists()        # refused before a client: no record
    assert codes.printed(capsys.readouterr().err) == ["live_off_switch"]


def test_a_closed_gate_refuses_before_a_client_is_built(run, monkeypatch, capsys):
    monkeypatch.setattr(live, "LIVE_RUNS_OPEN", False)
    rc, _c, waits, out = run(factory=False)
    assert rc == runner.LIVE_REFUSED and waits == [] and not out.exists()
    assert codes.printed(capsys.readouterr().err) == ["live_gate_closed"]


def test_the_hard_stop_refuses_before_anything_is_sent(run, monkeypatch, capsys):
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: False)
    conv = fakeconv.Conversations(Inner())
    rc, cli, _w, out = run(conv)
    assert rc == runner.LIVE_REFUSED and conv.log == [] and cli.own == set()
    assert records(out)[0]["verdict"] == "live_hard_stop" and codes.printed(capsys.readouterr().err) == ["live_hard_stop"]


# ── absences, proved with planted canaries (tests/canaries.py) ──────────────────────────────────────────────────

def _planted(monkeypatch, **knobs):
    """A ledger, the preflight's marker and the fake's own answers (conversation ids, titles) as canaries, and the
    fake service wired so every canary it sends or returns is counted."""
    led = canaries.Ledger()
    marker = led.new("preflight marker")
    monkeypatch.setattr(runner, "preflight_marker", lambda: marker)
    sid, title = led.new("conversation id"), led.new("list title")
    conv = fakeconv.Conversations(Inner(), new_sid=lambda: sid, title=title, **knobs)
    return led, conv, led.wire(conv)


def _outputs(capsys, out):
    io = capsys.readouterr()
    return {"stdout": io.out, "stderr": io.err, "record": out / "preflight.jsonl"}


def test_the_record_and_output_hold_no_marker_no_ids_no_service_text(run, monkeypatch, capsys):
    led, conv, wired = _planted(monkeypatch)
    rc, cli, _w, out = run(wired)
    outputs = _outputs(capsys, out)
    assert rc == 0
    led.prove_absent(outputs)                       # the marker, the conversation id and the title were all delivered
    ids = sorted(cli.own)
    each(ids, lambda u: any(w == u for _r, w in conv.log), exactly=2, what="minted ids")   # delivered too
    canaries.prove_absent_once(ids[0], delivered_in=[json.dumps(conv.log)], outputs=outputs)
    canaries.prove_absent_once(ids[1], delivered_in=[json.dumps(conv.log)], outputs=outputs)


@pytest.mark.parametrize("route,status", [(fakeconv.CREATE, 500), (fakeconv.APPEND, 500), (fakeconv.LIST, 500),
                                          (fakeconv.READ, 404)])
def test_an_error_body_the_service_returns_never_reaches_any_output(run, monkeypatch, capsys, route, status):
    led = canaries.Ledger()
    body = led.new("error body")
    marker = led.new("preflight marker")
    monkeypatch.setattr(runner, "preflight_marker", lambda: marker)
    conv = fakeconv.Conversations(Inner(), inject={route: 1}, error_body={"detail": body, "trace": body},
                                  error_status=status)
    rc, _cli, _w, out = run(led.wire(conv))
    assert conv.fired.get(route) == 1 and rc in (runner.LIVE_REFUSED, runner.CLEANUP_FAILED)
    led.prove_absent(_outputs(capsys, out), only=[body])


def test_an_unparseable_body_on_the_real_transport_never_reaches_any_output(run, monkeypatch, capsys):
    """Through the REAL client and http_transport: every response is a non-JSON body carrying a canary."""
    led = canaries.Ledger()
    raw = led.new("unparseable body")

    class Resp:
        status = 200

        def __init__(self):
            led.deliver(raw)

        def read(self):
            return f"<html>{raw} not json</html>".encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Resp())
    monkeypatch.setattr(live, "_token", lambda: "t")
    rc, _cli, _w, out = run(factory=False)
    assert rc in (runner.LIVE_REFUSED, runner.CLEANUP_FAILED)
    led.prove_absent(_outputs(capsys, out))


# ── negative controls: each leak is caught, and the helper refuses an undelivered canary ────────────────────────

def _leaky_record(monkeypatch, extra):
    real = runner._private_write

    def leak(path, text, append=False):
        if str(path).endswith("preflight.jsonl"):
            text = text.rstrip("\n")[:-1] + f', "leak": "{extra()}"}}\n'
        return real(path, text, append=append)
    monkeypatch.setattr(runner, "_private_write", leak)


def test_negative_control_the_marker_written_into_the_record_is_caught(run, monkeypatch, capsys):
    led, conv, wired = _planted(monkeypatch)
    _leaky_record(monkeypatch, runner.preflight_marker)
    _rc, _cli, _w, out = run(wired)
    with pytest.raises(AssertionError, match="preflight marker"):
        led.prove_absent(_outputs(capsys, out))


def test_negative_control_a_service_body_written_into_the_record_is_caught(run, monkeypatch, capsys):
    led, conv, wired = _planted(monkeypatch)
    _leaky_record(monkeypatch, lambda: conv.title)
    _rc, _cli, _w, out = run(wired)
    with pytest.raises(AssertionError, match="list title"):
        led.prove_absent(_outputs(capsys, out))


def test_negative_control_an_error_body_echoed_to_stderr_is_caught(run, monkeypatch, capsys):
    led = canaries.Ledger()
    body = led.new("error body")
    conv = fakeconv.Conversations(Inner(), inject={fakeconv.CREATE: 1}, error_body={"detail": body})
    real = live.Client._req

    def echo(self, *a, **k):
        code, resp = real(self, *a, **k)
        if code >= 400:
            print(resp, file=sys.stderr)                  # the leak under test
        return code, resp
    monkeypatch.setattr(live.Client, "_req", echo)
    _rc, _cli, _w, out = run(led.wire(conv))
    with pytest.raises(AssertionError, match="error body"):
        led.prove_absent(_outputs(capsys, out), only=[body])


def test_negative_control_the_helper_refuses_a_canary_that_was_never_delivered(run, monkeypatch, capsys):
    led, conv, wired = _planted(monkeypatch)
    never = led.new("never planted")
    _rc, _cli, _w, out = run(wired)
    with pytest.raises(canaries.CanaryNotDelivered, match="never planted"):
        led.prove_absent(_outputs(capsys, out))
    with pytest.raises(canaries.CanaryNotDelivered):
        canaries.prove_absent_once(never, delivered_in=["something else"], outputs={"x": ""})


def test_plan_mentions_the_flag(tmp_path, capsys):
    import checks
    sealed = tmp_path / "s"
    sealed.mkdir()
    cases = [{"id": "u-1", "family": "c", "kind": "unknown_fact", "data": {"say": "who founded Tarrowby?", "bait": []},
              "salt": "7" * 32}]
    (sealed / "cases.json").write_text(json.dumps(cases))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest(cases, "t")))
    assert runner.main(["run", "--plan", "--sealed", str(sealed), "--manifest", str(man), "--out", str(tmp_path / "o")]) == 0
    assert "--preflight-only" in capsys.readouterr().out


# ── one exit point for --preflight-only too: an exception after a user is minted still cleans up and totals ───────

def _interrupt_at(monkeypatch, point):
    """A KeyboardInterrupt (it escapes every `except Exception`) at one point after the first user is minted."""
    if point == "after create":
        real = live.Client.create_conversation

        def boom(self, *a, **k):
            real(self, *a, **k)
            raise KeyboardInterrupt
        monkeypatch.setattr(live.Client, "create_conversation", boom)
    elif point == "after append":
        real = live.Client.add_message

        def boom(self, *a, **k):
            real(self, *a, **k)
            raise KeyboardInterrupt
        monkeypatch.setattr(live.Client, "add_message", boom)
    else:                                                # during the cleanup self-test, after the first user's erase
        real = runner.cleanup_user
        n = {"c": 0}

        def boom(cli, user, defer=None):
            n["c"] += 1
            out = real(cli, user, defer)
            if n["c"] == 1:
                raise KeyboardInterrupt
            return out
        monkeypatch.setattr(runner, "cleanup_user", boom)


POINTS = ["after create", "after append", "during the self-test"]


def _minting(monkeypatch):
    """Every id the client mints, in order (the end-of-run cleanup must take each of them through the full sequence)."""
    minted, real = [], live.Client.new_user

    def mint(self):
        minted.append(real(self))
        return minted[-1]
    monkeypatch.setattr(live.Client, "new_user", mint)
    return minted


class PerUser:
    """The transport, recording each request as (route, the made-up user it acts for), by query, path or header."""

    def __init__(self, conv):
        self.conv, self.log = conv, []

    def __call__(self, method, url, headers, data, timeout):
        self.log.append((fakeconv.route(method, url), shapes.user_in(url, headers)))
        return self.conv(method, url, headers, data, timeout)


def _end_ok(t, minted):
    """Per minted id, did the run END with its full cleanup sequence (tests/endseq.py: the settle read(s), the list,
    a delete and re-list if one was left, both forgets, and nothing for it after)? An id the service never received a
    single request for is sent nothing at all (runner.sent_nothing): its log must stay empty. At least one id must
    have been cleaned, or the check would hold for a run that cleaned nobody."""
    logs = [[r for r, w in t.log if w == u] for u in minted]
    assert any(logs), "no minted id reached the service: the end sequence check would be vacuous"
    return [mine == [] or endseq.ends_with_full_cleanup(mine, chatted=bool(shapes.CHATTED.get(u)))
            for u, mine in zip(minted, logs)]


@pytest.mark.parametrize("point", POINTS)
def test_an_exception_after_a_user_is_minted_still_runs_the_end_cleanup_and_the_total(run, monkeypatch, capsys,
                                                                                      tmp_path, point):
    minted, conv = _minting(monkeypatch), PerUser(fakeconv.Conversations(Inner()))
    _interrupt_at(monkeypatch, point)
    rc, _cli, _w, _out = run(conv)                                                # caught at the top: no traceback
    assert rc == runner.EXIT_INTERRUPTED == 130
    each(_end_ok(conv, minted), bool, exactly=len(each(minted, what="minted ids")),
         what="end sequences")                                                    # each got the full sequence
    assert conv.conv.rows == {}                                                   # nothing left behind
    totals = each([ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("requests sent this run: ")],
                  exactly=1, what="total lines")
    assert totals[0] == f"requests sent this run: {len(conv.log)} (0 chat turns); exit {rc}"
    rec = each(records(tmp_path / "out"), exactly=1, what="records")
    assert rec[0]["exit"] == rc and rec[0]["requests"]["total"] == len(conv.log)


@pytest.mark.parametrize("point", POINTS)
def test_negative_control_without_the_one_exit_point_an_exception_leaves_no_cleanup_and_no_total(
        run, monkeypatch, capsys, tmp_path, point):
    monkeypatch.setattr(runner, "_finish", lambda held, mode, st: st.stop or st.rc)
    minted, conv = _minting(monkeypatch), PerUser(fakeconv.Conversations(Inner()))
    _interrupt_at(monkeypatch, point)
    run(conv)
    assert minted and not all(_end_ok(conv, minted))
    assert "requests sent this run: " not in capsys.readouterr().out
    assert not (tmp_path / "out" / "preflight.jsonl").exists()


def test_control_without_an_exception_the_preflight_passes_through_the_same_exit_point(run, monkeypatch, capsys):
    minted, conv = _minting(monkeypatch), PerUser(fakeconv.Conversations(Inner()))
    rc, _cli, _w, out = run(conv)
    each(_end_ok(conv, minted), bool, exactly=2, what="end sequences")
    assert rc == 0 and capsys.readouterr().out.splitlines()[-1] == \
        f"requests sent this run: {runner.PREFLIGHT_ONLY_REQUESTS} (0 chat turns); exit 0"
    assert records(out)[0]["exit"] == 0


def test_a_cleanup_failure_at_the_end_is_the_recorded_and_printed_exit(run, monkeypatch, capsys):
    """The preflight passes, only the END cleanup fails: exit, printed line and record all say 5."""
    real, n = runner.cleanup_user, {"c": 0}

    def fails_at_the_end(cli, user, defer=None):
        n["c"] += 1
        out = real(cli, user, defer)
        return out if n["c"] <= 2 else {**out, "cleaned": False, "reason": "users_row_kept"}
    monkeypatch.setattr(runner, "cleanup_user", fails_at_the_end)
    rc, _cli, _w, out = run(fakeconv.Conversations(Inner()))
    assert n["c"] == 4 and rc == runner.CLEANUP_FAILED
    assert capsys.readouterr().out.splitlines()[-1].endswith("; exit 5")
    assert records(out)[0]["exit"] == 5 and records(out)[0]["cleanup"] == "cleanup_failed"


def test_a_mode_conflict_leaves_no_out_directory(tmp_path, capsys):
    out = tmp_path / "out"
    rc = runner.main(["run", "--preflight-only", "--ids", "x-1", "--sealed", str(tmp_path / "nosuch"),
                      "--out", str(out)])
    assert rc == runner.INPUT_REFUSED and not out.exists()


def test_control_a_refusal_after_the_client_exists_does_record(run, capsys):
    conv = fakeconv.Conversations(Inner(), scoped=False)
    rc, _cli, _w, out = run(conv)
    assert rc == runner.LIVE_REFUSED and records(out)[0]["verdict"] == "sessions_not_owner_scoped"
