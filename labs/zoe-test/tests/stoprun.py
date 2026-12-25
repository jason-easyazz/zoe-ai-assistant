"""Run the runner as a REAL process over a fake transport (not a test file):

    python3 stoprun.py <run|preflight_only> <dir> [--body-gate] [--end-gate] [--inject SPEC]

--body-gate  the first chat turn of a run (the first append of the preflight) waits at a gate: it writes
             `<dir>/body-ready`, then waits until `<dir>/body-go` exists (a signal raised out of the body ends it).
--end-gate   the first request of the END-OF-RUN cleanup waits the same way (`end-ready` / `end-go`): a signal that
             arrives there arrives during the finish, deterministically.
--report-gate  the finish's report step (after the freeze: cleanup done, exit computed; before the record and the
             total line) waits at a gate (`report-ready` / `report-go`).
--record-gate  the record write (inside it, the record's text already composed) waits at a gate (`record-*`).
--freeze-before / --freeze-after  a gate immediately before / immediately after the freeze step (`freeze-*`).
--break-total-line  stdout fails (a broken pipe) for the final total line only; every other line is written.
--cleanup-gate  a gate at the first capture-status read of a CASE's or the PREFLIGHT's cleanup after the first
             chat turn or the injected halt (`cleanup-*`): a stop there arrives during that cleanup.
--old-reraise  (a negative control only) the old rule: a stop returned by cleanup_user is raised at once.
--window-gate NAME  a gate at the named masked window (runner._window: top-halt, case-halt, halt-annotate, freeze,
             finish-start),
             once (`window-*`).
--no-lock    (a negative control only) runner._file_lock does nothing: no record file is locked.
--no-early-block  (a negative control only) the block at the top of the halt-annotation handler does nothing.
--no-mask    (a negative control only) runner._block / runner._release do nothing: today's unmasked behaviour.
--no-normalise  (a negative control only) replaces runner.os_exit_code by the identity.
--inject     `halt:<HaltRun subclass>:<preflight|case|cleanup|preflight_cleanup>` raises that halt there (the
             preflight's first create, once it was sent; the case's first chat turn; every forget after the first chat turn; the first
             forget of the preflight's own cleanup), or `sysexit:<json value>` raises
             SystemExit(value) where the preflight runs.
At exit it writes `<dir>/fake.json`: every request (route, made-up user), the minted ids, what was left for them.
Offline as the conftest guards are: no real request, no token, no box probe, no real off switch."""
import contextlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import checks  # noqa: E402
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
import statecount  # noqa: E402
import fakeconv  # noqa: E402
import fakeservice  # noqa: E402

REAL_SLEEP = time.sleep
CASE = {"id": "s-1", "family": "c", "kind": "unknown_fact", "salt": "1" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}


def offline(d: Path) -> None:
    def refuse(*_a, **_k):
        raise SystemExit("stoprun: a real request or box read was attempted")
    urllib.request.urlopen = refuse
    live._token = refuse
    os.environ[statecount.ENV_FILE_VAR] = str(d / "no-count.env")       # no count credential, and no connection
    statecount._connect = refuse
    live.OFF_SWITCH = d / "LIVE_OFF"
    live.DEFAULT_PROBES = {k: refuse for k in live.DEFAULT_PROBES}
    live.wait_for_quiet = lambda log=None, probes=None: True
    live.lane_lock = contextlib.nullcontext
    live.turn_guard = contextlib.nullcontext
    runner.live_commit = lambda root: {"head": None, "commit": None}
    time.sleep = lambda s: None                     # the client's polling waits; the gates use REAL_SLEEP


def gate(d: Path, name: str) -> None:
    (d / f"{name}-ready").write_text("")
    deadline = time.monotonic() + 60
    while not (d / f"{name}-go").exists() and time.monotonic() < deadline:
        REAL_SLEEP(0.01)                            # a signal is handled here, in the main thread


def main(mode: str, d: Path, opts: list[str]) -> int:
    offline(d)
    svc = fakeservice.Service()
    body_on = fakeconv.CHAT if mode == "run" else fakeconv.APPEND
    state = {"body": "--body-gate" in opts, "end": False, "end_gate": "--end-gate" in opts, "armed": False,
             "halted": False, "cleanup_gate": "--cleanup-gate" in opts}
    inject = opts[opts.index("--inject") + 1] if "--inject" in opts else ""
    if "--window-gate" in opts:
        want, fired = opts[opts.index("--window-gate") + 1], []

        def window(name):
            if name == want and not fired:
                fired.append(1)
                gate(d, "window")
        runner._window = window
    if "--no-lock" in opts:
        runner._file_lock = lambda path: contextlib.nullcontext()
    if "--no-early-block" in opts:
        runner._block_at_halt = lambda st: None
    if "--no-mask" in opts:
        runner._block = lambda st: None
        runner._release = lambda st: None
    if "--old-reraise" in opts:
        real_cu = runner.cleanup_user

        def cu(cli, user, defer=None):
            out = real_cu(cli, user, defer)
            if out.get("stop"):
                raise runner.StopRun(out["stop"])
            return out
        runner.cleanup_user = cu
    if "--no-normalise" in opts:
        runner.os_exit_code = lambda code: code

    def transport(method, url, headers, data, timeout):
        r = fakeconv.route(method, url)
        if r == fakeconv.CHAT:
            state["armed"] = True                  # from the first chat turn on, a cleanup injection fires
        if state["body"] and r == body_on:
            state["body"] = False
            gate(d, "body")
        if (state["cleanup_gate"] and not state["end"] and (state["armed"] or state["halted"])
                and r == ("GET", "/api/memories/capture-status")):
            state["cleanup_gate"] = False
            gate(d, "cleanup")
        if state["end"] and state["end_gate"]:
            state["end_gate"] = False
            gate(d, "end")
        return svc(method, url, headers, data, timeout)

    real_end = runner._end_of_run_cleanup

    def end_of_run(cli, per_id=None):
        state["end"] = True
        return real_end(cli, per_id)
    runner._end_of_run_cleanup = end_of_run
    if "--report-gate" in opts:
        real_step = runner._finish_step

        def step(name, fn, problems, st, default=None):
            if name == "report":
                gate(d, "report")
            return real_step(name, fn, problems, st, default)
        runner._finish_step = step
    if "--freeze-before" in opts or "--freeze-after" in opts:
        real_freeze = runner._freeze

        def freeze(st, compute):
            if "--freeze-before" in opts:
                gate(d, "freeze")
            code = real_freeze(st, compute)
            if "--freeze-after" in opts:
                gate(d, "freeze")
            return code
        runner._freeze = freeze
    if "--break-total-line" in opts:
        real_out = sys.stdout

        class BreaksOnTheTotal:
            def write(self, text):
                if text.startswith("requests sent this run: "):
                    raise BrokenPipeError("the reader went away")
                return real_out.write(text)

            def flush(self):
                return real_out.flush()

            def fileno(self):
                raise ValueError("no descriptor")        # the writer then replaces the object, not fd 1
        sys.stdout = BreaksOnTheTotal()
    if "--record-gate" in opts:
        real_write = runner._private_write

        def write(path, text, append=False):
            if Path(path).name in ("run_totals.jsonl", "preflight.jsonl"):
                gate(d, "record")
            return real_write(path, text, append)
        runner._private_write = write
    minted, real_mint = [], live.Client.new_user

    def mint(self):
        minted.append(real_mint(self))
        return minted[-1]
    live.Client.new_user = mint
    _inject(inject, state)
    sealed = d / "sealed"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps([CASE]))
    man = d / "m.json"
    man.write_text(json.dumps(checks.build_manifest([CASE], "t")))
    common = {"sealed": str(sealed), "manifest": str(man), "out": str(d / "out")}
    ns = runner.argparse.Namespace(**common, preflight_only=True) if mode == "preflight_only" else \
        runner.argparse.Namespace(**common, families="c", label="t", ids=None, limit=0, public=None)
    built = []

    def make():
        built.append(live.Client(token="t", transport=transport, sleep=lambda s: None, preflight=True))
        return built[-1]
    try:
        return runner.cmd_run(ns, client_factory=make)
    finally:
        chatted = sorted(u for c in built for u, ss in c.sent_sessions.items() if ss)
        (d / "fake.json").write_text(json.dumps({"log": [[list(r) if r else None, w] for r, w in svc.log],
                                                 "minted": minted, "left": svc.left(minted), "chatted": chatted,
                                                 "output_failed": live.OUTPUT_FAILED}))


def _halts():
    out, todo = {}, [halts.HaltRun]
    while todo:
        for sub in todo.pop().__subclasses__():
            out[sub.__name__] = sub
            todo.append(sub)
    return out


def _inject(inject: str, state: dict) -> None:
    if not inject:
        return
    kind, _, rest = inject.partition(":")
    if kind == "sysexit":
        value = json.loads(rest)

        def leave(cli):
            cli.new_user()
            raise SystemExit(value)
        runner.guarded_preflight = leave
        return
    name, _, where = rest.partition(":")
    cls = _halts()[name]
    if where == "preflight":
        real_create = live.Client.create_conversation

        def create(self, *a, **k):
            real_create(self, *a, **k)               # the halt follows a request the service answered, as a real one
            raise cls()                              # does (an id never sent anything is sent no cleanup either)
        live.Client.create_conversation = create
    elif where == "case":
        real_chat, fired = live.Client.chat, []

        def chat(self, *a, **k):
            if not fired:
                fired.append(1)
                state["halted"] = True
                raise cls()
            return real_chat(self, *a, **k)
        live.Client.chat = chat
    elif where == "preflight_cleanup":
        real_pc, real_forget, inside = runner._preflight_cleanup, runner._forget, []

        def pc(cli, users, verdict):
            inside.append(1)
            return real_pc(cli, users, verdict)

        def forget(cli, user):
            if inside and not state["halted"]:
                state["halted"] = True
                raise cls()
            return real_forget(cli, user)
        runner._preflight_cleanup, runner._forget = pc, forget
    else:                                          # cleanup: every forget once the case has sent its first turn
        real_forget = runner._forget

        def forget(cli, user):
            if state["armed"]:
                raise cls()
            return real_forget(cli, user)
        runner._forget = forget


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], Path(sys.argv[2]), sys.argv[3:]))
