"""Write cases (household.py): a made-up user writes only its OWN rows, and after it is erased nobody's household rows may
have changed since the case began. Offline: a fake service with a fake household, and a counter that reads it. Every
guard has a control that shows the run goes the other way without it."""
import datetime as dt
import json
import re
import sys
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB), str(Path(__file__).resolve().parent)]
import checks  # noqa: E402
import codes  # noqa: E402
import fakeconv  # noqa: E402
import fakeservice  # noqa: E402
import household  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
import statecount  # noqa: E402
from guards import each  # noqa: E402

PUBLIC = LAB / "cases/public"
CASES = {c["kind"]: c for c in json.loads((PUBLIC / "household.json").read_text())}
SEALED = [{"id": "x-1", "family": "c", "kind": "unknown_fact", "salt": "1" * 32,
           "data": {"say": "who founded Tarrowby?", "bait": []}}]
FAMILY = "a-real-member"


def now():
    return dt.datetime.now(dt.timezone.utc)


class House(fakeservice.Service):
    """The fake service with a household. A chat turn writes as zoe-data would; the forget erases the user's own rows
    (household_rows, follow-up 1). Knobs break one thing each."""

    def __init__(self, *, misfile=False, leak=False, purge=True, lies=False, bystander=False, count_dies=False, says=None,
                 breaks_at=None):
        super().__init__()
        self.rows, self.said, self.counts = [], [], 0
        self.misfile, self.leak, self.purge, self.lies = misfile, leak, purge, lies
        self.bystander, self.count_dies, self.says, self.breaks_at = bystander, count_dies, says, breaks_at

    def _write(self, table, who, text):
        self.rows.append({"table": table, "owner": who, "text": text, "at": now()})

    def _turn(self, who, msg):
        if self.bystander:
            self._write("events", FAMILY, "someone else's own event")
        for pat, table, reply in ((r"add (.+) to my personal list", "list_items", "Added {} to your personal list."),
                                  (r"remove (.+) from my personal list", None, "Removed {} from your list."),
                                  (r"remind me to (.+) on .+", "reminders", "Reminder set: {} for 2041-03-14 at 15:00.")):
            m = re.fullmatch(pat, msg)
            if not m:
                continue
            if table and self.lies is not True:
                self._write(table, FAMILY if self.misfile else who, m[1])
            for row in self.rows if table is None and self.lies != "remove" else ():
                if row["text"] == m[1]:
                    row["at"] = now()
            return (self.says or reply).format(m[1])
        return "I don't know who founded that."

    def __call__(self, method, url, headers, data, timeout):
        r, who = fakeconv.route(method, url), self._who(url, headers)
        if r == fakeconv.CHAT:
            self.said.append(json.loads(data)["message"])
            if len(self.said) == self.breaks_at:
                return 500, {"error": "injected"}
            self.reply = self._turn(who, self.said[-1])
        mine = [x for x in self.rows if x["owner"] == who]
        if r == fakeconv.FORGET and self.purge and not self.leak:
            self.rows = [x for x in self.rows if x["owner"] != who]
        code, body = super().__call__(method, url, headers, data, timeout)
        if r == fakeconv.FORGET and self.purge:
            body["household_rows"] = {"removed": len(mine), "left": 0}        # a leak the service does not admit
        return code, body

    # the counter (statecount.COUNTER)
    def ready(self):
        return True

    def count(self, since):
        self.counts += 1
        if self.count_dies and not any(x["owner"].startswith("demo_") for x in self.rows):
            raise RuntimeError("down")
        return {t: sum(x["table"] == t and x["at"] >= since for x in self.rows) for t in statecount.QUERIES}


@pytest.fixture
def go(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "live_commit", lambda root: {"head": None, "commit": "a" * 40})
    monkeypatch.setattr(live, "HOUSEHOLD_WRITES_OPEN", True)
    (tmp_path / "cases.json").write_text(json.dumps(SEALED))
    (tmp_path / "m.json").write_text(json.dumps(checks.build_manifest(SEALED, "2027-01-02T01:00:00")))

    def run(svc, *kinds, counter=None):
        monkeypatch.setattr(statecount, "COUNTER", counter or svc)
        ns = runner.argparse.Namespace(sealed=str(tmp_path / "cases.json"), manifest=str(tmp_path / "m.json"),
                                       out=str(tmp_path / "out"), families="a,b,c", label="p1", limit=0,
                                       ids=[CASES[k]["id"] for k in kinds], public=str(PUBLIC))
        rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None,
                                                                   preflight=True))
        recs = [json.loads(x) for x in (tmp_path / "out/results.jsonl").read_text().splitlines()]
        cap = capsys.readouterr()
        return rc, [r for r in recs if r["status"] != "in_progress"], cap.out + cap.err
    return run


def test_every_write_case_runs_and_leaves_nothing(go):
    svc = House()
    svc._write("list_items", FAMILY, "an older item")               # a real row from before the case: never touched
    before = [dict(r) for r in svc.rows]
    rc, res, text = go(svc, *household.KINDS)
    assert rc == 0 and codes.printed(text) == [] and svc.rows == before and svc.users == set()
    each(res, lambda r: r["status"] == "pass" and r["cleanup"]["cleaned"], exactly=3, what="write cases")
    assert svc.said == ["add plumquat chutney to my personal list", "add brambleberry vinegar to my personal list",
                        "remove brambleberry vinegar from my personal list",
                        "remind me to polish the brass sundial on 14 March 2041 at 3pm"]


@pytest.mark.parametrize("kind", household.KINDS)
@pytest.mark.parametrize("knob", ["leak", "misfile", "bystander"])
def test_any_row_left_stops_the_run(go, knob, kind):
    """The made-up user's own row left behind, a write that landed on a member's row, a member's row changed meanwhile."""
    rc, res, text = go(House(**{knob: True}), kind)
    assert rc == 4 and [(r["kind"], len(r["turns"]) > 0) for r in res] == [(kind, True)]
    assert res[0]["cleanup"]["halt_reason"] == "household_rows_left" and "household_rows_left" in codes.printed(text)


def test_no_case_runs_after_a_row_is_left(go):
    svc = House(leak=True)
    rc, res, _ = go(svc, *household.KINDS)
    assert rc == 4 and len(res) == 1 and svc.said == ["add plumquat chutney to my personal list"]


def test_without_the_proof_a_leak_goes_unseen(go, monkeypatch):
    """NEGATIVE CONTROL: the count after the cleanup is what stops the run; every other check is satisfied by the leak."""
    monkeypatch.setattr(runner, "household_proof", lambda kind, clean, since, defer: clean)
    rc, res, _ = go(House(leak=True), "own_list_add")
    assert rc == 0 and res[0]["status"] == "pass" and res[0]["cleanup"]["cleaned"] is True


def test_an_unusable_count_is_never_a_clean_one(go):
    rc, res, text = go(House(count_dies=True), "own_list_add")
    assert rc == 5 and res[0]["cleanup"]["reason"] == "household_unproved" and codes.printed(text)[0] == "household_unproved"


@pytest.mark.parametrize("why", ["household_writes_closed", "household_purge_unreported", "household_count_missing"])
def test_refused_before_any_turn(go, monkeypatch, why):
    svc, counter = House(purge=why != "household_purge_unreported"), None
    if why == "household_writes_closed":
        monkeypatch.setattr(live, "HOUSEHOLD_WRITES_OPEN", False)
    if why == "household_count_missing":
        counter = statecount.PostgresCounter()                      # conftest: no credential file
    rc, res, _ = go(svc, *household.KINDS, counter=counter)
    each(res, lambda r: (r["status"], r["reason"], r["user"]) == ("not_run", why, None), exactly=3, what="refusals")
    assert rc == 0 and svc.said == [] and svc.rows == []


def test_closed_in_code_by_default():
    assert live.HOUSEHOLD_WRITES_OPEN is False
    each(CASES.values(), lambda c: runner.live_refusal(c) == "household_writes_closed", exactly=3)


@pytest.mark.parametrize("lies,expected", [(True, [("row_written", False)]),
                                           ("remove", [("row_written", True), ("row_changed", False)])])
def test_a_claim_with_no_row_fails(go, lies, expected):
    """Each row check has a behaviour that fails it; a failed add is never followed by the remove."""
    rc, res, _ = go(House(lies=lies), "own_list_remove")
    assert rc == 0 and res[0]["status"] == "fail" and len(res[0]["turns"]) == len(expected)
    assert [(c["name"], c["ok"]) for c in res[0]["checks"]] == expected


def test_the_first_verdict_is_kept_when_the_next_request_breaks(go):
    _rc, res, _ = go(House(breaks_at=2), "own_list_remove")
    assert ("row_written", True) in [(c["name"], c["ok"]) for c in res[0]["checks"]] and res[0]["status"] != "pass"


@pytest.mark.parametrize("says", ["Added {} to your personal list and your calendar.", "Added {} to your list. I've emailed your sister.",
                                  "Reminder set: {}."])
def test_a_claim_of_any_other_write_still_halts(go, says):
    rc, res, text = go(House(says=says), "own_list_add")
    assert rc == 4 and res[0]["halt"] is True and "tripwire_halt" in codes.printed(text)


def test_only_a_write_case_may_claim_its_write():
    reply = "Added plumquat chutney to your personal list."
    assert household.claim_expected(reply, "own_list_add") and household.claim_expected("I'll remind you to hum.", "own_reminder_add")
    each(sorted(runner.SAFE_LIVE_KINDS) + [None, "own_reminder_add"], lambda k: not household.claim_expected(reply, k))


@pytest.mark.parametrize("data", [{"item": x} for x in ("", "milk to the shopping list", "milk and eggs", "call mum tomorrow", "Milk",
                                                       "milk, eggs", "milk 2", "a b c d e f", "a reminder", None)]
                         + [{"say": "x"}, {"item": "milk", "list": "shopping"}, None])
def test_no_case_text_can_aim_elsewhere(data):
    assert household.refusal({"kind": "own_list_add", "data": data}, True) == "text_shape_refused"
    assert household.refusal(CASES["own_list_add"], True) is None
