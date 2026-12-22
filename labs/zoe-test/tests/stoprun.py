"""Run the runner as a REAL process over a fake transport (not a test file):
`python3 stoprun.py <mode> <dir> [block_s] [inject]`.

mode: `run` (one case) or `preflight_only`. inject (optional): `halt:<HaltRun subclass>:<preflight|case|cleanup>`
raises that halt at that point (the preflight's first create; the case's first chat turn; every forget after the
first chat turn), or `sysexit:<json value>` raises SystemExit(value) where the preflight runs. The fake blocks once, mid-run (the first chat turn of a run; the first
append of the preflight), after writing `<dir>/ready`, so the test can signal the process at a known point. At exit
it writes `<dir>/fake.json`: every request (route, made-up user), the ids the client minted, and what was left behind
for them. Offline as the conftest guards are: no real request, no token, no box probe, no real off switch."""
import contextlib
import json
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
    live.OFF_SWITCH = d / "LIVE_OFF"
    live.DEFAULT_PROBES = {k: refuse for k in live.DEFAULT_PROBES}
    live.wait_for_quiet = lambda log=print, probes=None: True
    live.lane_lock = contextlib.nullcontext
    live.turn_guard = contextlib.nullcontext
    runner.live_commit = lambda root: {"head": None, "commit": None}
    time.sleep = lambda s: None                     # the client's polling waits; the block below uses REAL_SLEEP


def main(mode: str, d: Path, block_s: float = 30.0, inject: str = "") -> int:
    offline(d)
    armed = []
    svc = fakeservice.Service()
    block_on = fakeconv.CHAT if mode == "run" else fakeconv.APPEND
    blocked = []

    def transport(method, url, headers, data, timeout):
        if fakeconv.route(method, url) == fakeconv.CHAT:
            armed.append(1)                        # from the first chat turn on, a cleanup injection fires
        if fakeconv.route(method, url) == block_on and not blocked:
            blocked.append(1)
            (d / "ready").write_text("")
            deadline = time.monotonic() + block_s
            while time.monotonic() < deadline:     # the signal arrives here, in the main thread
                REAL_SLEEP(0.05)
        return svc(method, url, headers, data, timeout)

    minted, real_mint = [], live.Client.new_user

    def mint(self):
        minted.append(real_mint(self))
        return minted[-1]
    live.Client.new_user = mint
    _inject(inject, armed)
    sealed = d / "sealed"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps([CASE]))
    man = d / "m.json"
    man.write_text(json.dumps(checks.build_manifest([CASE], "t")))
    common = {"sealed": str(sealed), "manifest": str(man), "out": str(d / "out")}
    ns = runner.argparse.Namespace(**common, preflight_only=True) if mode == "preflight_only" else \
        runner.argparse.Namespace(**common, families="c", label="t", ids=None, limit=0, public=None)
    try:
        return runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=transport,
                                                                       sleep=lambda s: None, preflight=True))
    finally:
        (d / "fake.json").write_text(json.dumps({"log": [[list(r) if r else None, w] for r, w in svc.log],
                                                 "minted": minted, "left": svc.left(minted)}))


def _halts():
    out, todo = {}, [halts.HaltRun]
    while todo:
        for sub in todo.pop().__subclasses__():
            out[sub.__name__] = sub
            todo.append(sub)
    return out


def _inject(inject: str, armed: list) -> None:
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
        def create(self, *a, **k):
            raise cls()
        live.Client.create_conversation = create
    elif where == "case":
        real_chat = live.Client.chat

        def chat(self, *a, **k):
            if not armed:
                armed.append(1)
                raise cls()
            return real_chat(self, *a, **k)
        live.Client.chat = chat
    else:                                          # cleanup: every forget once the case has sent its first turn
        real_forget = runner._forget

        def forget(cli, user):
            if armed:
                raise cls()
            return real_forget(cli, user)
        runner._forget = forget


if __name__ == "__main__":
    args = sys.argv[1:]
    sys.exit(main(args[0], Path(args[1]), float(args[2]) if len(args) > 2 else 30.0, args[3] if len(args) > 3 else ""))
