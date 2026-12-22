"""The end-of-run cleanup guards EACH minted id and EACH step of every id's cleanup: anything raised for id 1 of 3
(an ordinary exception, SystemExit, KeyboardInterrupt, a halt) at each step leaves ids 2 and 3 fully cleaned, id 1's
later steps still attempted, the exit 5 (or the halt's code, by rank), and per-id codes in the record. Memory is
PLANTED for every id when the end-of-run cleanup starts, so "cleaned" is proved by its removal. Offline; temp dirs."""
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

CASE = {"id": "p-1", "family": "c", "kind": "unknown_fact", "salt": "5" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}
NOTHING = {"users_rows": [], "memory": {}, "conversations": [], "pending": []}
STEPS = ["settle", "conversations", "forget1", "forget2", "users_row"]
LOGGED = ["settle", "conversations", "forget", "forget", "users_row"]      # as the step calls are logged
KINDS = {"exception": lambda: RuntimeError("injected"), "system_exit": lambda: SystemExit(3),
         "keyboard_interrupt": lambda: KeyboardInterrupt(), "halt": lambda: halts.HouseholdWriteSuspected()}
LOW_HALT = lambda: live.LiveRunsRefused()          # exit 6: ranks BELOW a household-write halt (4)  # noqa: E731
REASON = {"settle": "capture_unreadable", "conversations": "conversation_list_failed", "forget1": "forget_raised",
          "forget2": "forget_raised", "users_row": "users_row_step_failed"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A run of one case with the preflight: three minted ids. During the END-OF-RUN cleanup only, every step call is
    logged as (step, user), and `inject` (step, kind) raises for the first id."""
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps([CASE]))
    man = tmp_path / "m.json"
    man.write_text(json.dumps(checks.build_manifest([CASE], "t")))
    svc = fakeservice.Service()
    w = {"svc": svc, "ending": False, "calls": [], "inject": None, "first": None, "forgets": {}}
    real = {"settle": runner.settle_capture, "conversations": runner.cleanup_conversations,
            "forget": runner._forget, "users_row": runner._users_row_outcome, "end": runner._end_of_run_cleanup}

    def fire(step, user):
        if w["ending"]:
            w["calls"].append((step if not step.startswith("forget") else "forget", user))
            if w["inject"] and w["inject"][0] == step and user == w["first"] and not w.get("fired"):
                w["fired"] = True                               # once: a stop's step is run again, and succeeds
                raise KINDS[w["inject"][1]]()
            for st_, make, n in w.get("many", ()):              # (step, exception factory, id position 0..2)
                if st_ == step and user == w["ids"][n]:
                    raise make()

    def settle(cli, user):
        fire("settle", user)
        return real["settle"](cli, user)

    def convs(cli, user):
        fire("conversations", user)
        return real["conversations"](cli, user)

    def forget(cli, user):
        k = w["forgets"][user] = w["forgets"].get(user, 0) + 1 if w["ending"] else w["forgets"].get(user, 0)
        fire(f"forget{k}", user)
        return real["forget"](cli, user)

    def users_row(cli, answers):
        fire("users_row", w["current"])
        return real["users_row"](cli, answers)

    real_cleanup_user = runner.cleanup_user

    def cleanup_user(cli, user, defer=None):
        w["current"] = user
        return real_cleanup_user(cli, user, defer)

    def end(cli, per_id=None):
        w["ending"], w["first"], w["ids"] = True, sorted(cli.own)[0], sorted(cli.own)
        for u in cli.own:                                   # planted: proved gone only by a real erasure
            svc.memory.setdefault(u, []).append("a planted fact")
        return w["end_fn"](cli, per_id)
    w["end_fn"] = real["end"]
    for name, fn in (("settle_capture", settle), ("cleanup_conversations", convs), ("_forget", forget),
                     ("_users_row_outcome", users_row), ("cleanup_user", cleanup_user), ("_end_of_run_cleanup", end)):
        monkeypatch.setattr(runner, name, fn)

    def go():
        out = tmp_path / "out"
        ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(out), families="c", label="t",
                                       ids=None, limit=0, public=None)
        built = []

        def make():
            built.append(live.Client(token="t", transport=svc, sleep=lambda s: None, preflight=True))
            return built[-1]
        rc = runner.cmd_run(ns, client_factory=make)
        p = out / "run_totals.jsonl"
        recs = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        return rc, recs, built[0]
    w["go"] = go
    return w


def _steps_of(w, user):
    return [s for s, u in w["calls"] if u == user]


@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize("step", STEPS)
def test_anything_raised_for_id_1_at_each_step_leaves_ids_2_and_3_cleaned(world, capsys, step, kind):
    world["inject"] = (step, kind)
    rc, recs, cli = world["go"]()
    ids = sorted(cli.own)
    first, rest = ids[0], ids[1:]
    each(ids, exactly=3, what="minted ids")
    for u in each(rest, exactly=2, what="other ids"):                   # fully cleaned, every step once
        assert _steps_of(world, u) == LOGGED, (u, _steps_of(world, u))
        assert world["svc"].left([u]) == NOTHING
    stop = kind == "keyboard_interrupt"
    i = STEPS.index(step)
    again = LOGGED[:i + 1] + LOGGED[i:] if stop else LOGGED              # a stop: the interrupted step runs again
    assert _steps_of(world, first) == again              # id 1's later steps were attempted
    rec = each(recs, exactly=1, what="totals records")[0]
    per = {r["n"]: r for r in each(rec["end_cleanup"], exactly=3, what="per-id records")}
    assert sorted(per) == [1, 2, 3] and not any(u in json.dumps(rec) for u in ids)        # codes only, no id
    if stop:                                     # DATA: the step was redone, id 1 cleaned; the stop is the exit
        assert rc == rec["exit"] == 130 == rec["stop"] == per[1]["stop"] and per[1]["exit"] is None
        assert world["svc"].left([first]) == NOTHING
    else:
        want = 4 if kind == "halt" else 5
        assert rc == rec["exit"] == want
        assert per[1]["exit"] == want and per[1]["reason"] == ("tripwire_halt" if kind == "halt" else REASON[step])
    each([2, 3], lambda n: per[n]["exit"] is None and per[n]["reason"] is None, exactly=2, what="clean ids")


def test_control_no_injection_cleans_all_three_and_exits_0(world, capsys):
    rc, recs, cli = world["go"]()
    each(sorted(cli.own), lambda u: _steps_of(world, u) == LOGGED and world["svc"].left([u]) == NOTHING, exactly=3,
         what="minted ids")
    assert rc == 0 and each(recs[0]["end_cleanup"], lambda r: r["exit"] is None, exactly=3, what="per-id records")


class Foreign(BaseException):
    """Not the instrument's: a test's own guard. It must still fail the test, but only after every id was cleaned."""


def test_a_foreign_base_exception_for_id_1_still_cleans_ids_2_and_3_then_propagates(world, capsys, tmp_path):
    KINDS["foreign"] = Foreign
    try:
        world["inject"] = ("settle", "foreign")
        with pytest.raises(Foreign):
            world["go"]()
    finally:
        del KINDS["foreign"]
    left = [u for u, m in world["svc"].memory.items() if m]
    assert left == []                                                   # ids 2 and 3 (and 1's later steps) cleaned
    assert (tmp_path / "out" / "run_totals.jsonl").exists()             # the record was written before it propagated


def test_negative_control_a_whole_loop_guard_leaves_ids_2_and_3_uncleaned(world, capsys):
    def whole_loop(cli, per_id=None):                                  # the old shape: one guard around every id
        for u in sorted(cli.own):
            runner.cleanup_user(cli, u)
    world["end_fn"] = whole_loop
    KINDS["foreign"] = Foreign
    try:
        world["inject"] = ("settle", "foreign")
        with pytest.raises(Foreign):
            world["go"]()
    finally:
        del KINDS["foreign"]
    left = [u for u, m in world["svc"].memory.items() if m]
    assert len(left) == 2 and world["first"] not in left               # ids 2 and 3 keep the planted memory


# ── the WORST halt wins, by the one rank rule, within one user and across users ────────────────────────────────────

@pytest.mark.parametrize("order", ["low_then_4", "4_then_low"])
def test_within_one_user_the_worst_halt_wins_in_either_order(world, capsys, order):
    a, b = (LOW_HALT, halts.HouseholdWriteSuspected) if order == "low_then_4" else (halts.HouseholdWriteSuspected,
                                                                                    LOW_HALT)
    world["many"] = [("settle", a, 0), ("forget1", b, 0)]
    rc, recs, _cli = world["go"]()
    per = {r["n"]: r for r in each(recs[0]["end_cleanup"], exactly=3, what="per-id records")}
    assert rc == recs[0]["exit"] == 4 and per[1]["exit"] == 4 and per[1]["reason"] == "tripwire_halt"


@pytest.mark.parametrize("order", ["low_then_4", "4_then_low"])
def test_across_users_the_worst_halt_wins_in_either_order(world, capsys, order):
    a, b = (LOW_HALT, halts.HouseholdWriteSuspected) if order == "low_then_4" else (halts.HouseholdWriteSuspected,
                                                                                    LOW_HALT)
    world["many"] = [("settle", a, 0), ("settle", b, 1)]
    rc, recs, _cli = world["go"]()
    per = {r["n"]: r for r in each(recs[0]["end_cleanup"], exactly=3, what="per-id records")}
    assert rc == recs[0]["exit"] == 4 and sorted([per[1]["exit"], per[2]["exit"]]) == [4, 6]


def test_negative_control_first_halt_wins_would_report_6(world, capsys, monkeypatch):
    """The old rule inside one user (`halt = halt or exc`): the low halt raised first would be the user's code."""
    class FirstWins(runner._Steps):
        def run(self, name, fn, default=None):
            before = self.halt
            out = super().run(name, fn, default)
            if before is not None:
                self.halt = before
            return out
    monkeypatch.setattr(runner, "_Steps", FirstWins)
    world["many"] = [("settle", LOW_HALT, 0), ("forget1", halts.HouseholdWriteSuspected, 0)]
    _rc, recs, _cli = world["go"]()
    per = {r["n"]: r for r in recs[0]["end_cleanup"]}
    assert per[1]["exit"] == 6 != 4
