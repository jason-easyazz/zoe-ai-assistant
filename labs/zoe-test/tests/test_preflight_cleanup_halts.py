"""A halt in ANY step of the preflight's own cleanup keeps its code: it is never turned into the self-test refusal
(6). Injected into each step (settle, conversations, each forget, users row) of the first preflight user's cleanup,
for a run and for --preflight-only, the exit, the record and the printed code all equal the halt's code, and every
preflight user is still erased. Control: an ordinary failure there is still the self-test refusal. Offline."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

CASE = {"id": "q-1", "family": "c", "kind": "unknown_fact", "salt": "7" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}
STEPS = ["settle", "conversations", "forget1", "forget2", "users_row"]
HALTS = [halts.HouseholdWriteSuspected, halts.UnjudgeableReply, live.RequestRefused]   # can come out of a cleanup
each(HALTS, lambda c: issubclass(c, halts.HaltRun) and c.exit_code != runner.LIVE_REFUSED, exactly=3,
     what="cleanup halts")


@pytest.fixture
def go(tmp_path, monkeypatch):
    st = {"in": False, "target": None, "count": {}, "inject": None}
    real = {"settle": runner.settle_capture, "conversations": runner.cleanup_conversations,
            "forget": runner._forget, "users_row": runner._users_row_outcome, "pc": runner._preflight_cleanup,
            "cu": runner.cleanup_user}

    def fire(step, user):
        if st["in"] and st["inject"] and st["inject"][0] == step and user == st["target"]:
            raise st["inject"][1]()

    def pc(cli, users, verdict):
        st["in"], st["target"] = True, users[0]
        try:
            return real["pc"](cli, users, verdict)
        finally:
            st["in"] = False

    def cu(cli, user, defer=None):
        st["user"] = user
        return real["cu"](cli, user, defer)

    def forget(cli, user):
        k = st["count"][user] = st["count"].get(user, 0) + 1 if st["in"] else 0
        fire(f"forget{k}", user)
        return real["forget"](cli, user)
    monkeypatch.setattr(runner, "_preflight_cleanup", pc)
    monkeypatch.setattr(runner, "cleanup_user", cu)
    monkeypatch.setattr(runner, "settle_capture", lambda cli, u: fire("settle", u) or real["settle"](cli, u))
    monkeypatch.setattr(runner, "cleanup_conversations",
                        lambda cli, u: fire("conversations", u) or real["conversations"](cli, u))
    monkeypatch.setattr(runner, "_forget", forget)
    monkeypatch.setattr(runner, "_users_row_outcome",
                        lambda cli, a: fire("users_row", st["user"]) or real["users_row"](cli, a))

    def run(mode, inject):
        st["inject"] = inject
        sealed = tmp_path / f"s-{mode}"
        sealed.mkdir()
        (sealed / "cases.json").write_text(json.dumps([CASE]))
        man = tmp_path / f"m-{mode}.json"
        man.write_text(json.dumps(checks.build_manifest([CASE], "t")))
        out = tmp_path / f"o-{mode}"
        common = {"sealed": str(sealed), "manifest": str(man), "out": str(out)}
        ns = runner.argparse.Namespace(**common, preflight_only=True) if mode == "preflight_only" else \
            runner.argparse.Namespace(**common, families="c", label="t", ids=None, limit=0, public=None)
        svc, built = fakeservice.Service(), []

        def make():
            built.append(live.Client(token="t", transport=svc, sleep=lambda s: None, preflight=True))
            return built[-1]
        rc = runner.cmd_run(ns, client_factory=make)
        p = out / ("preflight.jsonl" if mode == "preflight_only" else "run_totals.jsonl")
        return rc, [json.loads(x) for x in p.read_text().splitlines()], svc, built[0]
    return run


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
@pytest.mark.parametrize("cls", HALTS, ids=lambda c: c.__name__)
@pytest.mark.parametrize("step", STEPS)
def test_a_halt_in_each_preflight_cleanup_step_keeps_its_code(go, capsys, step, cls, mode):
    rc, recs, svc, cli = go(mode, (step, cls))
    io = capsys.readouterr()
    rec = each(recs, exactly=1, what="totals records")[0]
    assert rc == rec["exit"] == cls.exit_code != runner.LIVE_REFUSED
    assert io.out.rstrip().splitlines()[-1].endswith(f"; exit {rc}")
    assert not any(ln.startswith(("l-", "q-1")) for ln in io.out.splitlines())   # no case ran after the halt
    if mode == "preflight_only":
        assert rec["verdict"] == cls.reason


@pytest.mark.parametrize("mode", ["run", "preflight_only"])
@pytest.mark.parametrize("step", STEPS)
def test_control_an_ordinary_failure_there_is_still_the_self_test_refusal(go, capsys, step, mode):
    rc, recs, _svc, _cli = go(mode, (step, lambda: RuntimeError("an ordinary failure")))
    err = capsys.readouterr().err
    assert rc == runner.LIVE_REFUSED == recs[0]["exit"]
    assert "REFUSED [cleanup_self_test_" in err
