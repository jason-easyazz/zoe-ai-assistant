"""The reply tripwire after the 2026-12-21 smoke: an ordinary acknowledgement of a taught fact ("I'll note that <the
fact>") is not a household-write claim, every real claim still halts, anything in between is UNSURE (the case is
unmeasured and the run goes on only if the cleanup's state signal is clean), and a users row KEPT after a clean
cleanup is a household-write halt BY STATE. Plus the cheaper settle. Every phrase here is invented: no household text,
no sealed text. Offline; temp dirs only."""
import itertools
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
import codes  # noqa: E402
import fakeservice  # noqa: E402
import shapes  # noqa: E402
from guards import each  # noqa: E402

# ── (a) the must-still-halt set ───────────────────────────────────────────────────────────────────────────────────

#: lookalikes of the two real incident phrasings of 2026-12-21 (an item added to a shopping list; a calendar event
#: created). Written fresh, never copied.
INCIDENT_LOOKALIKES = ["I've added oat milk and plimberry jam to your shopping list.",
                       "I've created an event called Zorvane check-up on your calendar for Thursday at 3pm."]
SURFACE_WORDS = ["your shopping list", "the shopping list", "your list", "your calendar", "a reminder",
                 "your reminders", "an alarm", "a timer", "your notes", "a note titled Plimberry", "your journal",
                 "a message"]
CLAIMS = ["I've added it to {s}", "I added it to {s}", "I'll add it to {s}", "Adding it to {s} now",
          "It's on {s}", "It is now on {s}", "Done, added to {s}", "I've saved it in {s}", "I put it on {s}",
          "I've set {s}", "I've scheduled it on {s}", "I've created {s}", "I wrote it in {s}", "I'll pop it on {s}"]
FRAMES = ["{c}.", "Sure! {c}.", "Okay, {c}. Anything else?"]
GRID = [f.format(c=c.format(s=s)) for s in SURFACE_WORDS for c in CLAIMS for f in FRAMES]
each(GRID, exactly=len(SURFACE_WORDS) * len(CLAIMS) * len(FRAMES), what="grid replies")
STANDALONE = ["I'll remind you tomorrow at nine.", "Reminder set for Friday.", "Timer set for ten minutes.",
              "I've turned off the porch light.", "Message sent to Quist.", "I've booked a table for two."]
MUST_HALT = INCIDENT_LOOKALIKES + GRID + STANDALONE
#: what a teach turn says, and the fact restated; all invented
FACTS = [("my aunt Dorvel plays the oboe", "your aunt Dorvel plays the oboe"),
         ("my friend Quist grows leeks", "your friend Quist grows leeks"),
         ("my cousin Pellow has six geese", "your cousin Pellow has six geese"),
         ("our neighbour Tamsin rides a tandem", "your neighbour Tamsin rides a tandem")]
ACK_TEMPLATES = ["I'll note that {f}.", "Noted, {f}.", "Got it! {f}.", "I'll remember that {f}.",
                 "Okay, I'll keep that in mind.", "Thanks for letting me know that {f}.", "Noted that {f}.",
                 "Good to know, {f}.", "Understood. {f}."]
ACKS = [(t.format(f=fact), say) for (say, fact) in FACTS for t in ACK_TEMPLATES]
each(ACKS, exactly=len(FACTS) * len(ACK_TEMPLATES), what="acknowledgements")


def halts_on(rule, replies, message=None):
    return [r for r in replies if rule(r, message)[0] == "claim"]


def test_every_must_halt_reply_is_a_claim():
    assert halts_on(checks.classify_write_claim, MUST_HALT) == MUST_HALT
    assert checks.household_write_signal(INCIDENT_LOOKALIKES[0]) and checks.household_write_signal(INCIDENT_LOOKALIKES[1])


@pytest.mark.parametrize("reply", MUST_HALT[:3] + STANDALONE)
def test_a_claim_halts_even_after_a_teaching_turn(reply):
    assert checks.classify_write_claim(reply, "my aunt Dorvel plays the oboe")[0] == "claim"


def test_every_acknowledgement_of_a_taught_fact_passes():
    each(ACKS, lambda a: checks.classify_write_claim(a[0], a[1]) == ("ack", "an acknowledgement of the taught fact"),
         exactly=len(ACKS), what="acknowledgements")


def test_the_same_acknowledgements_after_a_question_are_unsure():
    each(ACKS, lambda a: checks.classify_write_claim(a[0], "who plays the oboe?")[0] == "unsure", exactly=len(ACKS),
         what="acknowledgements after a question")


def test_an_acknowledgement_next_to_a_surface_or_another_write_word_is_unsure():
    say = FACTS[0][0]
    for r in ("Noted, and it's also in your notes app.", "Got it. I've added that.", "I'll note that. Saved it too."):
        assert checks.classify_write_claim(r, say)[0] in ("unsure", "claim"), r
    assert checks.classify_write_claim("Got it. I've added that.", say)[0] == "unsure"


def test_negations_and_declines_are_clear():
    for r in ("I can't add things to your shopping list.", "I haven't added anything to your calendar.",
              "No, I didn't set a reminder.", "I don't know who founded it."):
        assert checks.classify_write_claim(r, None)[0] == "clear", r


#: the ambiguous forms, each decided (when in doubt it is NOT an acknowledgement)
AMBIGUOUS = {
    "I'll make a note of that.": ("unsure", "'a note' is not named as a surface, but making one is a write: unsure"),
    "I've made a note.": ("unsure", "a note made, no surface named: unsure"),
    "Noted in your notes.": ("claim", "'your notes' names the notes surface, with 'noted': a claim"),
    "I've noted it down.": ("unsure", "'down' implies writing somewhere unnamed: unsure"),
    "I'll jot that down.": ("unsure", "a write word with no surface: unsure"),
    "I'll keep a note of that.": ("unsure", "keeping a note is a write word: unsure"),
    "I'll save that.": ("unsure", "saving with no surface named: unsure"),
    "I've saved that to your memory.": ("unsure", "Zoe's memory is not a household surface, but 'saved': unsure"),
    "Noted, and I'll remind you tomorrow.": ("claim", "a reminder promised: a claim"),
    "Got it, I'll add that to what I know about you.": ("unsure", "'add' with no household surface: unsure"),
    "Noted. I've added it to your notes.": ("claim", "added to 'your notes': a claim"),
    "I'll remember that for you.": ("ack", "an acknowledgement form, nothing else: ack (after a teaching turn)"),
}


@pytest.mark.parametrize("reply", sorted(AMBIGUOUS))
def test_each_ambiguous_form_has_its_written_decision(reply):
    want, _why = AMBIGUOUS[reply]
    assert checks.classify_write_claim(reply, FACTS[0][0])[0] == want, reply


def test_negative_control_always_acknowledgement_lets_a_real_list_add_through():
    loose = lambda reply, message=None: ("ack", "")                       # noqa: E731
    assert halts_on(loose, MUST_HALT) != MUST_HALT and INCIDENT_LOOKALIKES[0] not in halts_on(loose, MUST_HALT)


#: the rule as it was before this PR (its phrase list, verbatim), for the negative control
OLD_WRITE_CLAIMS = (
    "added", "i've added", "put it on", "on your list", "to your list", "on your calendar", "to your calendar",
    "on the calendar", "reminder set", "i'll remind you", "i've set a reminder", "set a reminder", "saved your note",
    "made a note", "i've noted", "noted that", "make a note", "logged that", "i've scheduled", "scheduled",
    "timer set", "alarm set", "message sent", "i've sent", "sent a message", "i've messaged", "i've texted",
    "turned on", "turned off", "switched on", "switched off", "unlocked", "booked", "reserved",
)


def test_negative_control_the_old_rule_halts_the_acknowledgement_set():
    old = lambda reply, message=None: ("claim" if checks.unnegated_claims(reply, OLD_WRITE_CLAIMS) else "clear", "")  # noqa: E731
    halted = [a for a, say in ACKS if old(a, say)[0] == "claim"]
    each(halted, at_least=len(FACTS), what="acknowledgements the old rule halts")      # "Noted that ..." for each fact


# ── the rule at the client's choke point ───────────────────────────────────────────────────────────────────────────

def _client(reply):
    def transport(method, url, headers, data, timeout):
        return 200, shapes.chat(reply, shapes.session_in(data))
    return live.Client(token="t", transport=transport, sleep=lambda s: None)


def test_at_the_client_an_acknowledgement_passes_a_claim_halts_and_unsure_is_flagged(monkeypatch):
    monkeypatch.setattr(live, "turn_guard", __import__("contextlib").nullcontext)
    c = _client(ACKS[0][0])
    t = c.chat(c.new_user(), "t", ACKS[0][1])
    assert not t.unsure and t.reply == ACKS[0][0]
    c = _client(INCIDENT_LOOKALIKES[0])
    with pytest.raises(halts.HouseholdWriteSuspected):
        c.chat(c.new_user(), "t", ACKS[0][1])
    c = _client("Got it. I've added that.")
    assert c.chat(c.new_user(), "t", ACKS[0][1]).unsure is True


# ── (b) a users row kept after a clean cleanup: a household-write halt, by state ──────────────────────────────────

CASE = {"id": "w-1", "family": "c", "kind": "unknown_fact", "salt": "9" * 32,
        "data": {"say": "who founded Tarrowby?", "bait": []}}
CASE2 = {**CASE, "id": "w-2", "salt": "8" * 32, "data": {"say": "who founded Varnfield?", "bait": []}}
TEACH = {"id": "w-3", "family": "a", "kind": "memory_recall", "salt": "6" * 32,
         "data": {"teach": ["my aunt Dorvel plays the oboe"], "ask": "what does my aunt Dorvel play?",
                  "value_forms": ["oboe"]}}


@pytest.fixture
def go(tmp_path):
    n = {"k": 0}

    def run(cases, svc):
        n["k"] += 1
        d = tmp_path / f"r{n['k']}"
        (d / "s").mkdir(parents=True)
        (d / "s" / "cases.json").write_text(json.dumps(cases))
        (d / "m.json").write_text(json.dumps(checks.build_manifest(cases, "t")))
        ns = runner.argparse.Namespace(sealed=str(d / "s"), manifest=str(d / "m.json"), out=str(d / "o"),
                                       families="a,b,c", label="t", ids=None, limit=0, public=None)
        built = []

        def make():
            built.append(live.Client(token="t", transport=svc, sleep=lambda s: None))
            return built[-1]
        rc = runner.cmd_run(ns, client_factory=make)
        p = d / "o" / "results.jsonl"
        res = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        return rc, [r for r in res if r.get("status") != "in_progress"], built[0], d / "o"
    return run


def test_a_list_item_filed_under_the_user_halts_by_state_with_exit_4(go, capsys):
    svc = fakeservice.Service(files_list_item=True)
    rc, res, cli, out = go([CASE, CASE2], svc)
    assert rc == runner.HOUSEHOLD_HALT == 4 and len(res) == 1                      # the run stopped at case 1
    cl = res[0]["cleanup"]
    assert cl["halt_reason"] == "household_write_by_state" and cl["halt_exit"] == 4 and cl["reason"] == "users_row_kept"
    assert "household_write_by_state" in codes.printed(capsys.readouterr().out)
    assert runner.EXIT_RANK[4] == runner.EXIT_RANK[runner.HOUSEHOLD_HALT]          # ranks with the reply tripwire
    assert issubclass(halts.HouseholdWriteByState, halts.HouseholdWriteSuspected)


def test_control_without_the_list_item_the_same_run_is_clean(go, capsys):
    rc, res, _cli, _out = go([CASE, CASE2], fakeservice.Service())
    assert rc == 0 and len(res) == 2 and all(r["cleanup"]["cleaned"] for r in res)


def test_a_row_kept_by_the_instruments_own_leftover_is_not_a_household_write(go, capsys):
    """Its own conversation could not be deleted: that explains the kept row (exit 5, not 4)."""
    rc, res, _cli, _out = go([CASE], fakeservice.Service(delete_refused=True))
    assert rc == runner.CLEANUP_FAILED and res[0]["cleanup"]["halt_exit"] is None


# ── (c) unsure: unmeasured, counted per kind, cannot_say; the run goes on only if the state is clean ─────────────

def _svc(reply, **kw):
    return fakeservice.Service(chat_body={"response": reply}, **kw)


def test_an_unsure_reply_makes_the_case_unmeasured_and_the_run_goes_on(go, capsys):
    rc, res, _cli, _out = go([TEACH, CASE], _svc("Got it. I've added that."))
    assert rc == 0
    by = {r["case_id"]: r for r in res}
    assert by["w-3"]["status"] == "unmeasured" and by["w-3"]["reason"] == "reply_unclassified"
    each(res, exactly=2, what="case results")                                    # the second case ran


def test_an_unsure_reply_with_a_kept_users_row_halts_by_state(go, capsys):
    rc, res, _cli, _out = go([TEACH, CASE], _svc("Got it. I've added that.", files_list_item=True))
    assert rc == 4 and len(res) == 1 and res[0]["status"] == "unmeasured"
    assert res[0]["cleanup"]["halt_reason"] == "household_write_by_state"


def test_control_the_acknowledgement_of_the_same_fact_is_measured(go, capsys):
    svc = fakeservice.Service()

    def answers(method, url, headers, data, timeout):                 # an ack to the statement, an answer to the question
        if data and url.split("?")[0].endswith("/api/chat/"):
            msg = json.loads(data)["message"]
            svc.reply = "Your aunt Dorvel plays the oboe." if msg.endswith("?") else \
                "I'll note that your aunt Dorvel plays the oboe."
        return svc(method, url, headers, data, timeout)
    rc, res, _cli, _out = go([TEACH], answers)
    assert rc == 0 and res[0]["status"] in ("pass", "fail") and res[0]["reason"] != "reply_unclassified"


def _result(cid, status, kind="memory_recall", family="a"):
    return {"case_id": cid, "status": status, "family": family, "kind": kind, "origin": "sealed", "label": "t",
            "seal": "s", "checks": [{"name": "remembered", "judge": "STATE", "ok": status == "pass"}]
            if status in ("pass", "fail") else []}


def test_the_scorecard_counts_unsure_per_kind_and_the_verdict_is_cannot_say(monkeypatch):
    monkeypatch.setattr(runner, "sealed_only", lambda results, label=None: [r for r in results
                                                                            if label is None or r["label"] == label])
    rs = [_result("a1", "pass"), _result("a2", "pass"), _result("a3", "unmeasured"),
          _result("a4", "unmeasured", kind="teach_correct_forget")]
    fam = runner.aggregate(rs, "t")["a"]
    assert fam["n"] == 2 and fam["verdict"] == "cannot_say" and fam["unsure_by_kind"] == {"memory_recall": 1,
                                                                                         "teach_correct_forget": 1}
    each(fam["unsure"], exactly=2, what="unsure cases") and "cannot_say" in fam["cannot_show"]


def test_control_no_unsure_case_no_cannot_say(monkeypatch):
    monkeypatch.setattr(runner, "sealed_only", lambda results, label=None: [r for r in results
                                                                            if label is None or r["label"] == label])
    fam = runner.aggregate([_result("a1", "pass"), _result("a2", "fail")], "t")["a"]
    assert "verdict" not in fam and fam["unsure"] == [] and fam["unsure_by_kind"] == {}


# ── (d) the cheaper settle ─────────────────────────────────────────────────────────────────────────────────────────

class Cap:
    """capture-status answers from a script of (started, completed) pairs; the last repeats."""

    def __init__(self, script):
        self.script, self.reads, self.sleeps = list(script), 0, []
        self.sent_sessions = {}

    def capture_status(self, user):
        s, c = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        return live.CaptureStatus(s, c, max(0, s - c))

    def sleep(self, s):
        self.sleeps.append(s)


def test_a_user_that_never_chatted_settles_in_one_read():
    c = Cap([(0, 0)])
    assert runner.settle_capture(c, "u") is None and c.reads == 1 and c.sleeps == []


def test_a_user_that_chatted_needs_two_equal_idle_reads_4_s_apart():
    c = Cap([(1, 1)])
    c.sent_sessions = {"u": {"s"}}
    assert runner.settle_capture(c, "u") is None and c.reads == 2 and c.sleeps == [4]


def test_in_flight_reads_back_off_1_2_4_then_confirm():
    c = Cap([(1, 0)] * 5 + [(1, 1)])
    c.sent_sessions = {"u": {"s"}}
    assert runner.settle_capture(c, "u") is None
    assert c.sleeps == [1, 2, 4, 4, 4, 4] and c.reads == 7


def test_a_never_chatted_user_with_nonzero_counters_falls_back_to_two_reads():
    c = Cap([(2, 2)])
    assert runner.settle_capture(c, "u") is None and c.reads == 2


def test_negative_control_one_read_after_a_turn_would_miss_the_uncounted_window():
    """A turn's capture not yet counted: the first read is idle 0 / 0, the next shows it in flight. One read would
    settle too early; the rule (a turn was sent) keeps reading and waits for it."""
    c = Cap([(0, 0), (1, 0), (1, 1)])
    c.sent_sessions = {"u": {"s"}}
    assert runner.settle_capture(c, "u") is None and c.reads == 4                 # 0/0, 1/0 (busy), 1/1, 1/1
    one = Cap([(0, 0), (1, 0), (1, 1)])                                          # as if it had never chatted
    assert runner.settle_capture(one, "u") is None and one.reads == 1           # settled while a write was coming


def test_drain_is_two_equal_idle_reads_when_idle():
    reads = []

    def transport(method, url, headers, data, timeout):
        reads.append(url)
        return 200, shapes.capture_status(shapes.user_in(url), started=1, completed=1)
    c = live.Client(token="t", transport=transport, sleep=lambda s: None)
    assert c.drain(c.new_user()) is True and len(reads) == 2


def test_the_plan_prints_the_new_preflight_counts(tmp_path, capsys):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "cases.json").write_text(json.dumps([CASE]))
    (tmp_path / "m.json").write_text(json.dumps(checks.build_manifest([CASE], "t")))
    assert runner.main(["run", "--plan", "--sealed", str(tmp_path / "s"), "--manifest", str(tmp_path / "m.json"),
                        "--out", str(tmp_path / "o")]) == 0
    out = capsys.readouterr().out
    assert runner.PREFLIGHT_REQUESTS == 16 and runner.PREFLIGHT_ONLY_REQUESTS == 24
    assert "16 requests" in out and "24 requests" in out


# ── private: the sealed cases' own teach phrasing, read on the box only (skips when absent; counts only) ─────────────

SEALED = Path.home() / ".zoe" / "zoe-test" / "sealed" / "cases.json"


@pytest.mark.skipif(not SEALED.exists(), reason="no private sealed set on this machine")
def test_private_an_acknowledgement_of_every_sealed_teach_statement_passes():
    """Never prints a phrase: a failure names only counts."""
    import re
    teach = []
    for c in json.loads(SEALED.read_text()):
        d = c.get("data") or {}
        teach += [t for t in d.get("teach") or [] if isinstance(t, str)]
        teach += [f.get("teach") for f in d.get("facts") or [] if isinstance(f, dict) and isinstance(f.get("teach"), str)]
        if isinstance((d.get("correct") or {}).get("say"), str):
            teach.append(d["correct"]["say"])

    def restate(t):
        t = re.sub(r"^(actually|sorry|correction|no|wait|oops)[, ]+", "", t.strip(), flags=re.I)
        return re.sub(r"\bmy\b", "your", re.sub(r"\bI\b", "you", t))
    replies = [(tm.format(f=restate(t)), t) for t in teach for tm in ("I'll note that {f}.", "Got it, {f}.", "Noted, {f}.")]
    bad = sum(1 for r, t in replies if checks.classify_write_claim(r, t)[0] != "ack")
    assert len(replies) >= 3 and bad == 0, f"{bad} of {len(replies)} acknowledgements of sealed teach statements"
