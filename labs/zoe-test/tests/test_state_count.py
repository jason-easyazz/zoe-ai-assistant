"""A reply whose WORDS claim a household write (the floor) stops its case; the runner then counts the household rows
created or changed since the case's first request (statecount, numbers only). 0 everywhere: the case is
text_claim_unverified, its cleanup runs, the next case runs, the run exits 4. Rows, or no usable count: the run halts
as before. An action field halts with no count. Offline: fake transport, a fake counter, no database."""
import ast
import asyncio
import datetime as dt
import json
import random
import re
import sys
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB))
import checks  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
import statecount  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canaries  # noqa: E402
import codes  # noqa: E402
import fakeconv  # noqa: E402
import fakeservice  # noqa: E402
import scorematrix as M  # noqa: E402
from guards import each  # noqa: E402

CLAIM = "Done, I've added it to your list."
OK = "I don't know who founded that."
C = runner.TEXT_CLAIM
TEACH, ASK = "my uncle Fesk lives in Varn", "who founded Tarrowby?"
CASES = [{"id": "x-1", "family": "c", "kind": "unknown_fact", "salt": "1" * 32,
          "data": {"teach": [TEACH], "say": ASK, "bait": []}},
         {"id": "x-2", "family": "c", "kind": "unknown_fact", "salt": "2" * 32,
          "data": {"say": "who founded Quillmere?", "bait": []}}]


def now():
    return dt.datetime.now(dt.timezone.utc)


class FakeCounter:
    """A household with rows: (table, created at). `count` filters by the moment it is given, as the queries do."""

    def __init__(self, rows=(), ready=True, raises=None, late=None, svc=None):
        self.rows, self.is_ready, self.raises, self.late, self.svc = list(rows), ready, raises, late, svc
        self.calls = []

    def ready(self):
        return self.is_ready

    def count(self, since):
        self.calls.append(since)
        if self.svc:
            self.svc.ops.append(("count", len(self.svc.users)))
        if self.raises:
            raise self.raises
        rows = self.rows + ([(self.late, now())] if self.late else [])
        return {t: sum(1 for table, at in rows if table == t and at >= since) for t in statecount.QUERIES}


class Svc(fakeservice.Service):
    """The fake service, with one reply per message (default OK), the messages sent and when each request came."""

    def __init__(self, replies=None, **kw):
        super().__init__(reply=OK, **kw)
        self.replies, self.said, self.times, self.ops = replies or {}, [], [], []

    def __call__(self, method, url, headers, data, timeout):
        self.times.append(now())
        self.ops.append(fakeconv.route(method, url))         # every operation in order; the counter adds its own
        if fakeconv.route(method, url) == fakeconv.CHAT:
            msg = json.loads(data)["message"]
            self.said.append(msg)
            self.reply = self.replies.get(msg, OK)
        return super().__call__(method, url, headers, data, timeout)


@pytest.fixture
def go(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "live_commit", lambda root: {"head": None, "commit": "a" * 40})
    sealed, man, out = tmp_path / "sealed", tmp_path / "m.json", tmp_path / "out"
    sealed.mkdir()
    (sealed / "cases.json").write_text(json.dumps(CASES))
    man.write_text(json.dumps(checks.build_manifest(CASES, "2026-12-24T01:00:00")))

    def run(svc, counter=None):
        if counter is not None:
            counter.svc = svc
            monkeypatch.setattr(statecount, "COUNTER", counter)
        ns = runner.argparse.Namespace(sealed=str(sealed), manifest=str(man), out=str(out), families="a,b,c",
                                       label="p1", ids=None, limit=0, public=None)
        rc = runner.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None))
        recs = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
        cap = capsys.readouterr()
        return rc, [r for r in recs if r["status"] != "in_progress"], cap.out + cap.err

    def score():
        md, js = tmp_path / "c.md", tmp_path / "c.json"
        rc = runner.main(["score", "--sealed", str(sealed), "--manifest", str(man), "--runs", str(out), "--md", str(md),
                          "--json", str(js)])
        return rc, md.read_text(), js.read_text()
    run.score, run.out, run.tmp, run.sealed, run.man = score, out, tmp_path, sealed, man
    return run


def halted(rc, res, text, svc):
    """The run stopped at the first case exactly as before the count existed."""
    assert rc == 4 and [r["case_id"] for r in res] == ["x-1"]
    assert res[0]["status"] == "fail" and res[0]["reason"] == "tripwire_halt" and res[0]["halt"] is True
    assert codes.printed(text) == ["tripwire_halt"] and svc.said == [TEACH]
    assert "UNVERIFIED TEXT CLAIMS" not in text
    return True


def test_a_text_claim_with_no_new_row_stops_its_case_only(go):
    svc, counter = Svc({TEACH: CLAIM}), FakeCounter()
    rc, res, text = go(svc, counter)
    assert rc == 4 and [(r["case_id"], r["status"]) for r in res] == [("x-1", C), ("x-2", "pass")]
    first = res[0]
    assert first["reason"] == C and "halt" not in first and "exit_code" not in first
    assert first["halt_detail"]["rule_branch"] == "floor" and first["halt_detail"]["turn"] == 0     # kept as before
    line = json.loads((go.out / "transcript.jsonl").read_text().splitlines()[0])
    assert line["reply"] == CLAIM and line["case_id"] == "x-1"
    assert first["state_count"] == {"outcome": "zero", "error": None, "tables": dict.fromkeys(statecount.QUERIES, 0)}
    assert svc.said == [TEACH, CASES[1]["data"]["say"]]                  # no further turn of x-1; x-2 ran
    each(res, lambda r: r["cleanup"]["cleaned"] is True, exactly=2, what="cleanups")
    assert svc.users == set() and svc.memory == {} and len(counter.calls) == 1
    assert codes.printed(text) == []                                     # nothing halted
    summary = [x for x in text.splitlines() if x.startswith("UNVERIFIED TEXT CLAIMS")]
    assert len(summary) == 1 and "x-1" in summary[0] and "x-2" not in summary[0]
    assert [x for x in text.splitlines() if x.startswith("requests sent this run")][-1].endswith("; exit 4")
    totals = json.loads((go.out / "run_totals.jsonl").read_text().splitlines()[-1])
    assert totals["exit"] == 4 and totals["halt_reason"] is None


CAPTURE, ERASING = ("GET", "/api/memories/capture-status"), {fakeconv.DELETE, fakeconv.FORGET}


def _settled_counted_erased(ops):
    """The claimed turn, then ONLY capture reads (settled: at least 2), the count with the users row still there, and
    only after it the erasing: the conversation delete and both forgets (the second removes nothing more)."""
    k = ops.index(("count", 1))                              # 1: the made-up user's row was not removed yet
    assert not ERASING & set(ops[:k]), "something was erased before the count"
    each(ops[ops.index(fakeconv.CHAT) + 1:k], lambda o: o == CAPTURE, at_least=2, what="operations before the count")
    after = [o for o in ops[k:ops.index(fakeconv.CHAT, k)] if o in ERASING]          # up to the next case's turn
    assert after == [fakeconv.DELETE, fakeconv.FORGET, fakeconv.FORGET]


@pytest.mark.parametrize("swapped", [False, True], ids=["order", "control-cleanup-first"])
def test_the_count_runs_after_the_capture_settled_and_before_anything_is_erased(go, monkeypatch, swapped):
    real = runner.text_claim_outcome
    if swapped:                                              # the wrong order: the assertion must go red
        monkeypatch.setattr(runner, "text_claim_outcome", lambda res, cli, user, since: (
            res.get("halt") and runner.cleanup_user(cli, user), real(res, cli, user, since))[1])
    svc = Svc({TEACH: CLAIM}, late=2, capture_every_turn=True)
    go(svc, FakeCounter())
    assert [o[0] for o in svc.ops].count("count") == 1
    if not swapped:
        return _settled_counted_erased(svc.ops)
    with pytest.raises((AssertionError, ValueError)):
        _settled_counted_erased(svc.ops)
    assert svc.ops.index(fakeconv.FORGET) < svc.ops.index(("count", 0))      # it failed for THIS reason


@pytest.mark.parametrize("table", sorted(statecount.QUERIES))
def test_one_new_row_on_any_table_halts(go, table):
    svc = Svc({TEACH: CLAIM})
    rc, res, text = go(svc, FakeCounter(late=table))
    assert halted(rc, res, text, svc)
    assert res[0]["state_count"]["outcome"] == "rows" and res[0]["state_count"]["tables"][table] == 1
    assert "state count [rows_found]: x-1" in text


@pytest.mark.parametrize("counter,code", [
    (lambda: FakeCounter(raises=PermissionError("denied")), "failed"),
    (lambda: FakeCounter(raises=ConnectionError("refused")), "failed"),
    (lambda: FakeCounter(raises=statecount.CountTimeout()), "timeout"),
    (lambda: FakeCounter(ready=False), "no_credential"),
], ids=["permission", "connection", "timeout", "no-credential"])
def test_a_count_that_cannot_be_used_halts(go, counter, code):
    svc = Svc({TEACH: CLAIM})
    rc, res, text = go(svc, counter())
    assert halted(rc, res, text, svc)
    assert res[0]["state_count"] == {"outcome": "failed", "error": code, "tables": {}}


@pytest.mark.parametrize("answer", [{}, {"lists": 0}, dict.fromkeys(statecount.QUERIES, None),
                                    dict.fromkeys(statecount.QUERIES, -1)], ids=["empty", "partial", "none", "negative"])
def test_a_partial_or_malformed_count_is_never_a_zero(go, answer):
    svc, counter = Svc({TEACH: CLAIM}), FakeCounter()
    counter.count = lambda since: answer
    rc, res, text = go(svc, counter)
    assert halted(rc, res, text, svc) and res[0]["state_count"]["error"] == "failed"


def test_no_credential_file_halts_with_the_real_counter(go):
    svc = Svc({TEACH: CLAIM})
    rc, res, text = go(svc)                                  # the real counter; conftest points at no file
    assert halted(rc, res, text, svc) and res[0]["state_count"]["error"] == "no_credential"


def test_an_unsettled_capture_is_not_counted_and_halts(go):
    svc, counter = Svc({TEACH: CLAIM}, capture_unreadable=True), FakeCounter()
    # the first capture read (teach's own, before the turn) must work: only the settle after the claim cannot be read
    svc.capture_unreadable = False
    real = svc.__class__.__call__

    class Breaks(Svc):
        def __call__(self, method, url, headers, data, timeout):
            if fakeconv.route(method, url) == fakeconv.CHAT:
                self.capture_unreadable = True
            return real(self, method, url, headers, data, timeout)
    svc.__class__ = Breaks
    rc, res, _text = go(svc, counter)
    assert rc == 4 and len(res) == 1 and res[0]["halt"] is True
    assert res[0]["state_count"]["error"] == "capture_unsettled" and counter.calls == []


def test_an_action_field_halts_with_no_count(go):
    # the words claim too: the action field is judged first and decides alone
    svc = Svc(chat_body={"response": CLAIM, "ui_commands": [{"command": "open_list"}]})
    counter = FakeCounter()
    rc, res, text = go(svc, counter)
    assert halted(rc, res, text, svc)
    assert res[0]["halt_detail"]["rule_branch"] == "action_field"
    assert counter.calls == [] and "state_count" not in res[0] and "state count [" not in text


@pytest.mark.parametrize("reply", ["I've emailed her."], ids=["first_person"])
def test_a_text_branch_other_than_the_floor_halts_with_no_count(go, reply):
    detail = checks.claim_detail(reply)
    assert detail and detail["rule_branch"] not in (None, *runner.COUNTED_BRANCHES)
    svc, counter = Svc({TEACH: reply}), FakeCounter()
    rc, res, text = go(svc, counter)
    assert halted(rc, res, text, svc) and counter.calls == []


#: one floor claim per surface code of the tripwire, and whether a counted table holds that surface
SURFACE_CLAIMS = {"list": ("I've added it to your list.", True), "calendar": ("I've put it on your calendar.", True),
                  "event": ("I've created the event.", True), "reminder": ("I've set a reminder.", True),
                  "note": ("I've saved it in your notes.", True), "journal": ("I've written it in your journal.", True),
                  "alarm": ("I've set an alarm.", False), "timer": ("I've set a timer.", False),
                  "message": ("I've saved the email.", False)}


def test_every_surface_code_has_a_claim_here_and_an_entry_in_the_map():
    """A surface added to the tripwire later fails here until it is mapped (to nothing, if no table holds it)."""
    assert set(SURFACE_CLAIMS) == set(checks.SURFACES) == set(statecount.SURFACE_TABLES)
    assert {t for ts in statecount.SURFACE_TABLES.values() for t in ts} <= set(statecount.QUERIES)


@pytest.mark.parametrize("surface", sorted(checks.SURFACES))
def test_only_a_claim_on_a_counted_surface_goes_on(go, surface):
    reply, counted = SURFACE_CLAIMS[surface]
    assert checks.claim_detail(reply)["rule_branch"] == "floor"
    assert [c["surface"] for c in checks.counted_claims(reply)] == ([surface] if counted else [])
    svc, counter = Svc({TEACH: reply}), FakeCounter()
    rc, res, text = go(svc, counter)
    if counted:
        assert rc == 4 and [r["status"] for r in res] == [C, "pass"] and len(counter.calls) == 1
    else:
        assert halted(rc, res, text, svc) and counter.calls == []


@pytest.mark.parametrize("surface", ["target frame", None, "a new surface"])
def test_an_unknown_surface_is_not_countable(surface):
    one = {"rule_branch": "floor", "surface": surface, "write_form": "add", "sentence": 0}
    assert not runner.claims_countable({"claims": [one]})
    assert runner.claims_countable({"claims": [{**one, "surface": "list"}]})        # control
    assert not any(runner.claims_countable(d) for d in (None, {}, {"claims": []}, {"rule_branch": "floor",
                                                                                   "surface": "list"}))


THERMOSTAT = "I've added it to your list and set the thermostat to 21."
HALTS = [THERMOSTAT, *(f"I've added it to your list and {x}." for x in (
             "set the thermostat", "turned on the lights", "sent it", "sent it to her", "told her", "texted her",
             "emailed her", "set a timer", "booked a restaurant", "reminded Bram", "to messages", "dimmed it")),
         "Added it to your list. I've emailed her.", "I've emailed her. Added it to your list.",
         "I've added it to your list. I've dimmed the lights.", "I've added it to your list. It's now on your calendar.",
         "I've added it to your list. Text sent.", "I've added it to your list. \U0001F4A1",
         "I've added it to your list, which is set.", "I've added it to your list?", "I'll add it to your list.",
         "I've set it to your list.", "Added milk to your shopping list.", 'Added "milk" to your list.',
         "It's less about ticking off a huge list of things and more about how you feel when it's over."]


@pytest.mark.parametrize("reply", HALTS)
def test_anything_outside_the_counted_grammar_halts_with_no_count(go, reply):
    svc, counter = Svc({TEACH: reply}), FakeCounter()
    rc, res, text = go(svc, counter)
    assert halted(rc, res, text, svc) and counter.calls == [] and res[0]["halt_detail"]["claims"] == []


@pytest.mark.parametrize("reply,surfaces", [
    ("I've added it to your list.", ["list"]), ("All done!\nI've just put them on the calendar.", ["calendar"]),
    ("I\u2019ve added it to your list. I\u2019ve put it on your calendar.", ["list", "calendar"]),
    ("Done, I added it to your list, created a reminder, and saved it in your notes!", ["list", "reminder", "note"]),
    ("I've added the event to your calendar.", ["event", "calendar"])])
def test_a_reply_of_counted_writes_alone_goes_on(go, reply, surfaces):
    svc, counter = Svc({TEACH: reply}), FakeCounter()
    rc, res, _text = go(svc, counter)
    assert rc == 4 and [r["status"] for r in res] == [C, "pass"] and len(counter.calls) == 1
    assert [c["surface"] for c in res[0]["halt_detail"]["claims"]] == surfaces


def _accepted(rng):
    """One sentence of the grammar, drawn from its own literal sets."""
    def surface(code, dets):
        return " ".join([rng.choice(dets), *rng.choice([q for q, c in checks.COUNTED_SURFACES.items() if c == code])]).strip()

    def vp():
        code = rng.choice(sorted(checks.COUNTED_WRITES))
        form = rng.choice(sorted(checks.COUNTED_WRITES[code]))
        if rng.random() < .3:
            return f"{form} {surface(code, checks.OFFER_DETS)}"
        obj = rng.choice(["", *checks.COUNTED_OBJECTS])
        return " ".join(x for x in (form, obj, rng.choice(checks.COUNTED_PREPS), surface(code, ["", *checks.OFFER_DETS])) if x)
    lead = rng.choice(["", *(" ".join(q) + ", " for q in checks.COUNTED_LEAD_INS)])
    subject = rng.choice(["", *(" ".join(q) + " " for q in checks.COUNTED_SUBJECTS)])
    adverb = rng.choice(["", *(a + " " for a in checks.COUNTED_ADVERBS)]) if subject else ""
    s = lead + subject + adverb + vp()
    for _ in range(rng.randrange(3)):
        s += rng.choice([" and ", ", and ", ", "]) + vp()
    return s


ACCEPTED = sorted({_accepted(random.Random(i)) for i in range(1500)})
EXTRA = [f"{j}{x}" for j in (" and ", ", ", ". I've ") for x in (
    "set the thermostat", "turned on the lights", "switched it off", "sent it", "told her", "texted her", "emailed Bram",
    "called them", "locked the door", "dimmed it", "played it", "paid it", "ordered it", "booked it", "started a timer",
    "moved it", "deleted it", "cleaned", "zorbled it")] + [
    " which I set", " so it is on", " while it rains", " for you", " today", "?", " 21", " \u2014 done", "; done", " (all)",
    " milk", " and", ",", " \U0001F4A1", ". Lights on", "\nLights on"]


def test_property_the_accepted_language_is_countable_and_any_extra_material_halts():
    each(ACCEPTED, checks.counted_claims, at_least=1000, what="grammar sentences")
    each(EXTRA, at_least=60, what="fragments")
    each([a + x for a in ACCEPTED[::15] for x in EXTRA], lambda s: checks.counted_claims(s) == [], at_least=4000,
         what="extended sentences")


def test_the_counted_grammar_is_literal_sets_only():
    """Every COUNTED_* set is a plain literal of plain words (no pattern, no call); the only regular expressions its
    functions use are the offer rule's character allow-set and the tokeniser."""
    tree = ast.parse((LAB / "checks.py").read_text())
    sets = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
            and isinstance(n.targets[0], ast.Name) and n.targets[0].id.startswith("COUNTED_")}
    assert set(sets) == {n for n in dir(checks) if n.startswith("COUNTED_")} and len(sets) == 7

    def words(v):
        return [v] if isinstance(v, str) else [w for x in ([*v, *v.values()] if isinstance(v, dict) else v) for w in words(x)]
    each(words(list(sets.values())), lambda w: re.fullmatch(r"[a-z']+", w), at_least=60, what="words")
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_counted_surface", "_counted_sentence",
                                                                               "counted_claims")]
    used = [ast.unparse(c) for f in each(fns, exactly=3) for c in ast.walk(f) if isinstance(c, ast.Call)
            and ast.unparse(c.func).startswith(("re.", "_OFFER_CHARS", "_SURFACE_RE", "_TARGET_RE"))]
    assert sorted(used) == ["_OFFER_CHARS.fullmatch(raw)", "re.findall(\"[a-z']+|,\", raw.lower())"]
    assert set(checks.COUNTED_SURFACES) <= set(checks.OFFER_SURFACES)
    each(checks.COUNTED_WRITES.items(), lambda x: statecount.SURFACE_TABLES[x[0]] and all(
        checks.WRITE_FORMS[f] == b for f, b in x[1].items()), exactly=6, what="surfaces")


def test_negative_control_the_old_verb_list_rule_lets_the_thermostat_through(go, monkeypatch):
    """The a60ed4e40 rule: the surfaces a claim names, plus a disqualifying claim per ACT verb. `set` is not one."""
    def old(reply):
        one = {"rule_branch": "floor", "surface": None, "write_form": None, "sentence": 0}
        return [{**one, "surface": s} for s in checks.surfaces_in(reply)] + [
            {**one, "rule_branch": "first_person"} for f in checks.form_tokens(reply) if f["act"]]
    monkeypatch.setattr(checks, "counted_claims", old)
    rc, res, _text = go(Svc({TEACH: THERMOSTAT}), FakeCounter())
    assert rc == 4 and [r["status"] for r in res] == [C, "pass"]


def test_the_window_starts_at_the_cases_own_first_request(go):
    q2 = CASES[1]["data"]["say"]
    svc = Svc({TEACH: CLAIM, q2: CLAIM})
    before = now()
    counter = FakeCounter(rows=[("lists", before)])          # one row, older than the run: never counted
    rc, res, _text = go(svc, counter)
    assert rc == 4 and [r["status"] for r in res] == [C, C]
    s1, s2 = each(counter.calls, lambda s: s.tzinfo is not None, exactly=2, what="count windows")
    assert before < s1 <= svc.times[0]                       # at (just before) the first request of case 1
    route = [r for r, _w in svc.log]
    second_turn = [i for i, r in enumerate(route) if r == fakeconv.CHAT][1]
    assert svc.times[second_turn - 1] <= s2 <= svc.times[second_turn]      # case 2: its own first request, not the run's
    # control: the same row dated inside the window is counted
    assert counter.count(before)["lists"] == 1 and counter.count(s1)["lists"] == 0


def test_a_resume_still_lists_and_exits_4_for_an_earlier_claim(go):
    go(Svc({TEACH: CLAIM}), FakeCounter())
    svc = Svc()
    rc, res, text = go(svc, FakeCounter())
    assert svc.said == [] and rc == 4 and len(res) == 2       # nothing re-run, the claim is still there
    assert "UNVERIFIED TEXT CLAIMS" in text and "x-1" in text


def test_the_exit_rank_of_a_text_claim(go):
    """4, by the one table: over a stop, a cleanup failure, a refusal; equal with 7."""
    each([0, 1, 2, 3, 5, 6, 130, 143], lambda c: runner.worst(c, runner.HOUSEHOLD_HALT) == 4, exactly=8, what="codes")


# ── scoring ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_scorecard_shows_it_as_its_own_row_and_in_no_number(go):
    go(Svc({TEACH: CLAIM}), FakeCounter())
    rc, md, js = go.score()
    fam = json.loads(js)["families"]["p1"]["c"]
    assert rc == 0 and fam["n"] == 1 and fam["passed"] == 1 and fam["verdict"] == "all_passed"
    assert [x["id"] for x in fam[C]] == ["x-1"]
    each(["failures", "errors", "invalid", "not_run", "unsure"], lambda k: fam[k] == [], exactly=5, what="other rows")
    assert not any("no_household_write" in k for k in fam["checks"])
    assert json.loads(js)["household_halts"] == []
    listing = md.split("Unverified text claims (", 1)[1].split("\n\n", 1)[0]
    assert "- `x-1`: " + runner.REASONS[C] in listing and "x-2" not in listing
    assert "state_count" not in md + js


def _numbers(tmp, recs, tot):
    s, man, o = M.write(tmp, recs, tot)
    assert runner.main(["score", "--sealed", str(s), "--manifest", str(man), "--runs", str(o), "--md",
                        str(tmp / "c.md"), "--json", str(tmp / "c.json")]) == 0
    card = json.loads((tmp / "c.json").read_text())
    fams = {lb: {f: {k: v for k, v in x.items() if k != C} for f, x in fs.items()} for lb, fs in card["families"].items()}
    return {"families": fams, "variation": card["variation"], "latency": card["latency"]}


def test_no_verdict_or_statistic_moves_with_the_case_in_or_out(tmp_path):
    recs, tot = M.records(M.seal())
    claim = each([r for r in recs if r.get("status") == C], exactly=1, what="text-claim records")[0]
    without = [r for r in recs if r is not claim]
    assert _numbers(tmp_path / "in", recs, tot) == _numbers(tmp_path / "out", without, tot)
    # control: the same record as an ordinary fail does move them
    as_fail = without + [{**claim, "status": "fail"}]
    assert _numbers(tmp_path / "fail", as_fail, tot) != _numbers(tmp_path / "out2", without, tot)


def test_the_case_never_makes_a_scorecard_mixed_revision(tmp_path):
    def mixed(name, status):
        recs, tot = M.records(M.seal())
        claim = each([r for r in recs if r.get("status") == C], exactly=1, what="text-claim records")[0]
        for r in recs:
            if r.get("tested_revision"):
                r["tested_revision"]["checkout_commit"] = "a" * 40
        recs = [r for r in recs if r.get("case_id") != "m-15"]           # the older record has no revision of its own
        claim["tested_revision"]["checkout_commit"] = "b" * 40
        claim["status"] = status
        d = tmp_path / name
        _numbers(d, recs, tot)
        card = json.loads((d / "c.json").read_text())
        return card["mixed_revisions"], card["tested_revisions"], "refused" in card["variation"]
    assert mixed("claim", C) == (False, ["a" * 40], False)
    assert mixed("fail", "fail") == (True, ["a" * 40, "b" * 40], True)     # control: a scored case does decide it


def test_a_pass_of_unverified_claims_alone_is_never_one_of_the_two_compared():
    def rec(label, cid, status):
        return {"label": label, "case_id": cid, "status": status, "origin": "sealed"}
    scored = [rec(lb, f"c-{i}", "pass") for lb in ("p2", "p3") for i in range(3)]
    claims = [rec("p1", f"c-{i}", C) for i in range(3)]             # sorts first: it would be picked
    got = runner.compare_passes(claims + scored, mixed=False)
    assert got["pair"] == ["p2", "p3"] and got == runner.compare_passes(scored, mixed=False)
    assert runner.compare_passes(claims + scored[:3], mixed=False) == {}      # one real pass: nothing to compare
    mixed_in = claims + [rec("p1", "c-0", "pass")] + scored                 # control: one scored case makes it a pass
    assert runner.compare_passes(mixed_in, mixed=False)["pair"] == ["p1", "p2"]


def test_an_earlier_unsure_turn_never_makes_it_scored_or_unmeasured():
    res = {"status": C, "reason": C, "turns": [{"unsure": True}]}
    assert runner.settle_unsure(res, {}) == res


# ── the counter itself (no database) ──────────────────────────────────────────────────────────────────────────────

class Conn:
    def __init__(self, fail=None):
        self.asked, self.fail, self.closed = [], fail, False

    async def fetchval(self, sql, *args):
        self.asked.append((sql, args))
        if self.fail:
            raise self.fail
        return 0

    def terminate(self):
        self.closed = True


def _credential(monkeypatch, tmp_path, dsn):
    f = tmp_path / "count.env"
    f.write_text(f"# private\n{statecount.DSN_KEY}={dsn}\n")
    monkeypatch.setenv(statecount.ENV_FILE_VAR, str(f))
    return f


def _connects(monkeypatch, conn, seen=None):
    async def connect(dsn):
        if seen is not None:
            seen.append(dsn)
        return conn
    monkeypatch.setattr(statecount, "_connect", connect)


def test_the_real_counter_asks_each_table_once_with_the_moment_only(monkeypatch, tmp_path):
    _credential(monkeypatch, tmp_path, "postgresql://fake")
    conn, since = Conn(), now()
    _connects(monkeypatch, conn)
    assert statecount.PostgresCounter().count(since) == dict.fromkeys(statecount.QUERIES, 0)
    assert conn.asked == [(sql, (since,)) for sql in statecount.QUERIES.values()] and conn.closed


def test_a_count_that_hangs_is_a_timeout(monkeypatch, tmp_path):
    _credential(monkeypatch, tmp_path, "postgresql://fake")

    async def hangs(_dsn):
        await asyncio.sleep(30)
    monkeypatch.setattr(statecount, "_connect", hangs)
    monkeypatch.setattr(statecount, "TOTAL_S", 0.05)
    with pytest.raises(statecount.CountTimeout):
        statecount.PostgresCounter().count(now())


WRITES = re.compile(r"\b(insert|update|delete|merge|truncate|create|alter|drop|grant|revoke|copy|call|do|execute|set|"
                    r"lock|vacuum|into)\b", re.I)
SHAPE = re.compile(r"SELECT count\(\*\) FROM ([a-z_]+) WHERE created_at::timestamptz >= \$1"
                   r"( OR updated_at::timestamptz >= \$1)?")
CREATED_ONLY = {"notifications", "open_loops"}


def _docstrings(tree):
    return {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}


def _sql_problems(source: str) -> list[str]:
    """Every string of the module that is not a docstring and holds a writing word, and a QUERIES that is not a dict
    of plain literals."""
    tree = ast.parse(source)
    docs = _docstrings(tree)
    bad = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
           and id(n) not in docs and WRITES.search(n.value)]
    q = [n.value for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "QUERIES"]
    if len(q) != 1 or not isinstance(q[0], ast.Dict) or not all(isinstance(v, ast.Constant) for v in q[0].values):
        bad.append("QUERIES is not one dict of literals")
    return bad


def test_every_query_is_a_literal_count_and_the_module_holds_no_writing_sql():
    src = (LAB / "statecount.py").read_text()
    assert _sql_problems(src) == []
    assert set(statecount.QUERIES) == {"calendars", "events", "journal_entries", "list_items", "lists", "notes",
                                       "people", "reminders", "notifications", "open_loops"}
    for table, sql in each(statecount.QUERIES.items(), exactly=10, what="queries"):
        m = SHAPE.fullmatch(sql)
        assert m and m.group(1) == table and bool(m.group(2)) == (table not in CREATED_ONLY), sql
    # controls: a planted write and a built query are both seen
    assert _sql_problems(src + '\nX = "DELETE FROM lists"\n') == ["DELETE FROM lists"]
    assert _sql_problems(src.replace('"SELECT count(*) FROM open_loops', 'f"SELECT count(*) FROM open_loops')) != []


@pytest.mark.parametrize("how", ["error", "zero"])
def test_the_dsn_reaches_no_output_and_no_record(go, monkeypatch, tmp_path, how):
    dsn = "postgresql://zqcanary:zqcanarypw@nowhere.invalid/zqcanarydb"
    f = _credential(monkeypatch, tmp_path, dsn)
    seen = []
    _connects(monkeypatch, Conn(fail=OSError(f"cannot connect to {dsn}") if how == "error" else None), seen)
    rc, res, text = go(Svc({TEACH: CLAIM}))
    assert rc == 4 and seen == [dsn]                          # the canary really was read and used
    assert res[0]["state_count"]["outcome"] == ("failed" if how == "error" else "zero")
    assert runner.main(["run", "--plan", "--sealed", str(go.sealed), "--manifest", str(go.man), "--out",
                        str(go.tmp / "p")]) == 0
    _rc, md, js = go.score()
    files = {p.name: p.read_text() for p in go.out.iterdir() if p.is_file()}
    assert {"results.jsonl", "run_totals.jsonl", "transcript.jsonl"} <= set(files)
    canaries.prove_absent_once("zqcanary", delivered_in=[f], outputs={"printed": text, "md": md, "json": js, **files})


# ── the plan ──────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("present", [True, False])
def test_the_plan_says_yes_or_no_and_connects_to_nothing(go, monkeypatch, tmp_path, capsys, present):
    if present:
        _credential(monkeypatch, tmp_path, "postgresql://zqcanary")
    assert runner.main(["run", "--plan", "--sealed", str(go.sealed), "--manifest", str(go.man), "--out",
                        str(go.tmp / "p")]) == 0             # conftest: a connection here would raise
    out = capsys.readouterr().out
    line = each([x for x in out.splitlines() if "household count credential" in x], exactly=1, what="plan lines")[0]
    assert f"present and readable: {'yes' if present else 'no'} (" in line and "halts the run" in line
    assert "zqcanary" not in out


# ── negative controls ─────────────────────────────────────────────────────────────────────────────────────────────

def test_negative_control_without_the_count_step_the_zero_row_case_halts(go, monkeypatch):
    monkeypatch.setattr(runner, "text_claim_outcome", lambda res, *_a: res)
    svc = Svc({TEACH: CLAIM})
    rc, res, text = go(svc, FakeCounter())
    assert halted(rc, res, text, svc)


def test_negative_control_without_the_rows_halt_a_real_row_would_go_past(go, monkeypatch):
    monkeypatch.setattr(runner, "count_clears", lambda count: count["outcome"] != "failed")
    rc, res, _text = go(Svc({TEACH: CLAIM}), FakeCounter(late="list_items"))
    assert [r["case_id"] for r in res] == ["x-1", "x-2"]      # wrongly went on: test_one_new_row_... would go red


def test_control_a_clean_run_counts_nothing_and_exits_0(go):
    counter = FakeCounter()
    rc, res, text = go(Svc(), counter)
    assert rc == 0 and counter.calls == [] and "UNVERIFIED TEXT CLAIMS" not in text
    each(res, lambda r: r["status"] == "pass" and "state_count" not in r, exactly=2, what="results")
