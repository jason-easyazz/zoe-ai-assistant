"""The approval-and-outcome record (``zoe_os/confirmations.py``; provenance, the sent fact and the fence in ``zoe_os/door.py``).

Every rule of the module docstring has a test here, and every test names the control that was run against it (the code broken
in one place, the test seen to fail, the code restored). Invented people, ids and devices only; a temporary database; no model.
"""
from __future__ import annotations

import json
import random
import threading
from collections import Counter

import pytest

from zoe_os import confirmations as C
from zoe_os import door, home_door, lists, lookups_door, memory_door, messages_door, wire
from zoe_os.capability import ADULT, CHILD, GUEST, Person
from zoe_os.client import Client
from zoe_os.kernel import Kernel
from zoe_os.server import KernelServer
from zoe_os.spine import Refused

OWNER, KID = "member-ova", "member-kip"
PEOPLE = (Person(OWNER, ADULT), Person(KID, CHILD, guardians=(OWNER,)))
LOCK, LAMP, PLUG = "lock.demo_0001", "light.demo_lamp_0001", "switch.demo_plug_0001"
HALL = "panel-hall"
H = C.args_hash({"entity": LOCK, "act": "open"})
#: home verbs are ``<kind>.<act>.<who>`` (``home_door``): a lock is always for adults; the lamp is set for everyone and the plug
#: (a ``switch.*``, which the household may call any kind) for the household, so a child may use it and a guest may not
OPEN, CLOSE, LAMP_ON, LAMP_OFF, PLUG_ON = "lock.open.adults", "lock.close.adults", "light.on.everyone", "light.off.everyone", "plug.on.household"
LAMP_SET = "light.set.everyone"
SET_DEVICE = "device.set.plug.household"
ACTS = [*home_door.VERBS, *messages_door.VERBS, *lists.VERBS, *lookups_door.VERBS, *memory_door.VERBS]
DENIED = {"say": "Denied. It did not run. Do not run it again or ask again; a new request needs a fresh ask."}


class Box:
    """One kernel on one database file, with a clock the test moves. ``restart`` abandons the running kernel with NO close and
    NO report (what a kill leaves: whatever was committed) and starts another on the same file."""

    def __init__(self, tmp_path, name="k.db"):
        self.path, self.now, self.roles = str(tmp_path / name), 1000.0, {}
        self.dead = []
        self.restart()

    def restart(self):
        if getattr(self, "k", None) is not None:
            self.dead.append(self.k)
        self.k = Kernel(self.path, list(PEOPLE), clock=lambda: self.now)
        for member, role in self.roles.items():
            self.role(member, role)
        self.k.grants.install({"skill": "door", "acts": ACTS})
        self.k.grants.install({"skill": "lister", "acts": list(lists.VERBS)})
        self.c, self.db = self.k.confirmations, self.k.spine._db
        return self

    def role(self, member, role):
        """``member``'s role is now ``role``: what the daemon's roster re-read does in place when people.json changes it
        (``ShadowServer.apply_roster``). A child made a guest has NARROWER access (a device set ``household`` is closed to them);
        made a child again, wider. Kept across a restart, as the file would be."""
        self.roles[member] = role
        self.k.grants.people[member] = Person(member, role, guardians=(OWNER,) if member == KID else ())

    def ask(self, person=OWNER, verb=OPEN, target=LOCK, *, area="home", n=1, skill="door", **over):
        kw = {"surface": HALL, "args_hash": H, "utterance": f"utt-{n}", "question": f"q-{n}", "started_by": "member_spoken",
              "turn": f"turn-{n}", "target": target} | over
        made = self.c.ask(skill, area, verb, person, **kw)["confirmation"]
        self.now += 0.001                # each question a moment after the last: "newest" is by time (``ts``), as in life
        return made

    def yes(self, row, n=1, person=OWNER, *, answer="yes", answer_id=None, **over):
        kw = {"surface": HALL, "question": f"q-{n}", "confirmation": row} | over
        return self.c.answer("door", answer, answer_id or f"ans-{row}", person, **kw)

    def state(self, row):
        return self.c.state("door", row)["state"]

    def states(self):
        return dict(self.db.execute("SELECT id, state FROM confirmations"))

    def goes(self, row) -> int:
        """How many times the kernel gave the go-ahead for this row: the receipts that cite it."""
        return sum(1 for (p,) in self.db.execute("SELECT payload FROM events WHERE kind = 'action_receipt'")
                   if (d := json.loads(p or "{}")).get("outcome") == "allowed" and d.get("confirmation") == row)

    def close(self):
        for k in (*self.dead, self.k):
            k.close()


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.close()


def why(fn, *a, **kw) -> str:
    """The fixed reason code of the refusal ``fn`` raises ("ok" when it does not)."""
    try:
        fn(*a, **kw)
    except Refused as exc:
        return str(exc)              # the fixed code: the door's own refusals and the client's carry it as their text
    return "ok"


def refusal_reasons(box) -> list:
    return [json.loads(p)["reason"] for (p,) in box.db.execute("SELECT payload FROM events WHERE kind = 'refusal' ORDER BY seq")
            if "reason" in json.loads(p)]


# ---- 1. provenance -------------------------------------------------------------------------------------------------------------
def test_who_started_the_work_is_recorded_and_an_older_ask_is_recorded_as_before(box):
    """Control run: with ``payload["started_by"] = started_by`` dropped from ``Door.ask`` the first assertion fails."""
    k = box.k
    new = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP, started_by="member_touch")
    old = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP)
    assert k.spine._get(new["seq"]).payload["started_by"] == "member_touch"
    assert k.spine._get(new["seq"]).payload | {"started_by": 0} == k.spine._get(old["seq"]).payload | {"started_by": 0}
    assert "started_by" not in k.spine._get(old["seq"]).payload
    before = k.spine.last_seq
    for bad in ("owner", "", 7, "MEMBER_SPOKEN"):
        with pytest.raises(ValueError):
            k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP, started_by=bad)
    assert k.spine.last_seq == before                                # a code outside the closed set: malformed, nothing written
    assert set(door.NOBODY) < set(door.STARTED_BY) and len(door.STARTED_BY) == 8


@pytest.mark.parametrize("origin", sorted(door.NOBODY))
def test_work_nobody_started_never_does_a_guarded_thing_and_never_asks(box, origin):
    """Control run: with ``started_by in NOBODY`` replaced by ``False`` in ``Door.ask`` every ``nobody_asked`` here is "ok"
    (and a row is made)."""
    k = box.k
    ask = lambda area, verb, **kw: why(k.door.ask, "door", area, verb, OWNER, started_by=origin, **kw)   # noqa: E731
    for verb, target in ((OPEN, LOCK), (CLOSE, LOCK), ("cover.open.adults", "cover.demo_0001"), ("cover.close.adults", "cover.demo_0001")):
        assert ask("home", verb, target=target) == door.NOBODY_ASKED, verb
    assert ask("home", SET_DEVICE, target=PLUG) == door.NOBODY_ASKED
    for verb in messages_door.VERBS:
        assert ask("messages", verb, owner=OWNER) == door.NOBODY_ASKED, verb
    assert ask("home", LAMP_ON, target=LAMP) == "ok"              # it may still do the ordinary thing its table allows
    assert ask("lists", "item.add", target="list-qov", parts=["item-1"], owner=OWNER, visibility="household") == "ok"
    assert why(box.ask, verb=LAMP_ON, target=LAMP, started_by=origin) == door.NOBODY_ASKED      # and it never ASKS, whatever for
    assert box.states() == {}
    assert refusal_reasons(box).count(door.NOBODY_ASKED) == 10       # each one recorded


def test_work_a_person_or_their_routine_started_is_decided_by_the_table_alone(box):
    """Control run: with the ``started_by in NOBODY`` condition replaced by ``started_by is not None`` these are refused."""
    for origin in sorted(set(door.STARTED_BY) - door.NOBODY):
        assert why(box.k.door.ask, "door", "home", OPEN, OWNER, target=LOCK, started_by=origin) == "ok", origin
        assert why(box.k.door.ask, "door", "home", OPEN, KID, target=LOCK, started_by=origin) == door.ADULTS_ONLY
    assert why(box.ask, started_by="routine") == "ok"


def test_the_guarded_verbs_are_the_secure_class_and_every_send_and_nothing_else(box):
    """Control run: with ``guarded=VERBS`` dropped from ``messages_door.AREA`` the messages line fails."""
    guarded = {name: set(area.guarded) for name, area in box.k.door.areas.items() if area.guarded}
    assert guarded == {"home": {v for v in home_door.VERBS if v.startswith(("lock.", "cover.", "device.set."))},
                       "messages": set(messages_door.VERBS)}
    assert [name for name, area in box.k.door.areas.items() if area.fenced] == ["home"]


# ---- 2. the question -----------------------------------------------------------------------------------------------------------
def test_a_question_is_decided_by_the_areas_table_first_and_a_refusal_makes_no_row(box):
    """Control run: with the ``self._decide(row, stamps, question=True)`` line dropped from ``Confirmations.ask`` the child's
    question gets a row."""
    assert why(box.ask, person=KID) == door.ADULTS_ONLY
    assert why(box.ask, person="member-zzz") == door.UNKNOWN_PERSON
    for bad in ({"args_hash": "abc"}, {"args_hash": H.upper()}, {"ttl_s": 0}, {"ttl_s": C.MAX_TTL_S + 1}, {"started_by": "owner"},
                {"surface": "not an id"}, {"question": None}, {"turn": None}, {"utterance": ""}):
        with pytest.raises(ValueError):
            box.ask(**bad)
    with pytest.raises(ValueError):
        box.ask(area="nowhere")
    assert box.states() == {}
    before = box.k.spine.last_seq
    row = box.ask()
    assert box.states() == {row: "asked"} and box.k.spine.last_seq == before         # a question writes its row and no event
    assert box.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0] == 0          # and opens nothing


def test_a_row_holds_ids_codes_and_a_hash_and_nothing_else(box):
    """Every column, so a new one cannot arrive unseen. Control run: with ``target if spec.fenced else None`` replaced by
    ``None`` in ``Confirmations.ask`` the ``fence`` column differs."""
    row = box.ask(owner=None, visibility="household", ttl_s=45)
    cols = [c[0] for c in box.db.execute("SELECT * FROM confirmations WHERE 1 = 0").description]
    got = dict(zip(cols, box.db.execute("SELECT * FROM confirmations WHERE id = ?", (row,)).fetchone()))
    assert got == {"id": row, "ts": 1000.0, "expires": 1045.0, "state": "asked", "skill": "door", "person": OWNER, "via": None,
                   "surface": HALL, "area": "home", "verb": OPEN, "target": LOCK, "parts": "[]", "owner": None,
                   "visibility": "household", "args_hash": H, "turn": "turn-1", "utterance": "utt-1", "question": "q-1",
                   "started_by": "member_spoken", "fence": LOCK, "answer": None, "answer_id": None, "intent": None, "ended": None}
    assert C.args_hash({"b": 1, "a": [2, "x"]}) == C.args_hash({"a": [2, "x"], "b": 1}) != C.args_hash({"a": [2, "y"], "b": 1})


# ---- 3. a yes is bound to one row ------------------------------------------------------------------------------------------------
def test_a_tap_that_names_one_row_and_another_rows_question_is_refused_and_changes_nothing(box):
    """Control run: with the ``row["question"] != question`` check dropped from the bound branch of ``answer`` the tap for
    card 2 confirms row 1."""
    a, b = box.ask(n=1), box.ask(n=2)
    assert why(box.yes, a, n=2) == C.WRONG_QUESTION
    assert why(box.yes, b, n=1) == C.WRONG_QUESTION
    assert why(box.yes, a, person=KID) == C.NOT_YOURS                              # another person's yes ("Mum said yes")
    assert why(box.yes, a, surface="panel-den") == C.NOT_YOURS                     # another surface
    assert why(box.yes, a, via="panel") == C.NOT_YOURS                             # nobody identified
    assert why(box.c.answer, "lister", "yes", "ans-9", OWNER, surface=HALL, question="q-1", confirmation=a) == C.NO_SUCH
    assert why(box.yes, "0" * 32) == C.NO_SUCH
    assert box.states() == {a: "asked", b: "asked"}
    assert box.yes(b, n=2) == {"confirmation": b, "answer": "yes"} and box.states() == {a: "asked", b: "confirmed"}


def test_the_first_answer_wins_and_the_same_answer_twice_is_the_same_result_and_runs_once(box):
    """Controls run: (a) with the ``prior`` block dropped from ``answer`` the second delivery is ``already_answered``, not the
    same result; (b) with the ``row["state"] != ASKED`` check dropped the later "no" is accepted."""
    row = box.ask()
    first = box.yes(row)
    assert box.yes(row) == first == {"confirmation": row, "answer": "yes"}
    assert why(box.yes, row, answer="no", answer_id="ans-other") == C.ALREADY_ANSWERED        # a later no does not undo the yes
    assert why(box.yes, row, answer="no") == C.ALREADY_ANSWERED                               # nor does the same id saying no
    assert why(box.yes, row, answer_id="ans-other") == C.ALREADY_ANSWERED                     # nor a second yes
    assert box.state(row) == "confirmed"
    go = box.c.run("door", row, H)
    assert box.yes(row) == first                                     # delivered again AFTER the run: still the same, and no go
    assert why(box.c.run, "door", row, H) == C.ALREADY_RUN
    assert box.goes(row) == 1 and box.state(row) == "executing"
    assert box.k.door.report("door", go["ask"], "done", sent=1)["outcome"] == "done"
    assert box.yes(row) == first and why(box.c.run, "door", row, H) == C.ALREADY_RUN and box.goes(row) == 1


def test_an_answer_id_already_used_for_one_row_answers_no_other(box):
    """Control run: with ``confirmation not in (None, prior[0])`` dropped from ``answer`` the reused id reports row 2 answered."""
    a, b = box.ask(n=1), box.ask(n=2)
    box.yes(a, answer_id="ans-x")
    assert why(box.yes, b, n=2, answer_id="ans-x") == C.ALREADY_ANSWERED
    assert box.states() == {a: "confirmed", b: "asked"}


# ---- 4. the yes is re-checked ----------------------------------------------------------------------------------------------------
def test_what_was_approved_is_what_runs_or_nothing_runs(box):
    """Control run: with the ``args_hash != row["args_hash"]`` branch dropped from ``run`` the changed arguments get the go."""
    row = box.ask()
    box.yes(row)
    assert why(box.c.run, "door", row, C.args_hash({"entity": LOCK, "act": "open", "code": 1})) == C.CHANGED
    assert box.state(row) == "did_not_run" and box.goes(row) == 0
    assert why(box.c.run, "door", row, H) == C.ALREADY_RUN           # the yes is spent: the right arguments need a fresh question
    assert box.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0] == 0
    with pytest.raises(ValueError):
        box.c.run("door", row, "not-a-hash")


def test_a_person_who_lost_the_right_after_the_question_cannot_say_yes_to_it(box):
    """Control run: with the ``self._decide(row, stamps, question=True)`` call dropped from ``answer`` the child's yes is
    accepted (state ``confirmed``)."""
    row = box.ask(KID, PLUG_ON, PLUG)
    box.role(KID, GUEST)                                              # their standing narrowed before the answer
    assert why(box.yes, row, person=KID) == door.ADULTS_ONLY
    assert box.state(row) == "did_not_run"
    assert why(box.yes, row, person=KID) == C.ALREADY_ANSWERED and box.goes(row) == 0


def test_a_person_who_lost_the_right_after_the_yes_gets_no_run(box):
    """Control run: with ``Door.ask``'s table call answered ``Decision(True)`` whenever ``more`` is given (the run) the
    action gets the go."""
    row = box.ask(KID, PLUG_ON, PLUG)
    box.yes(row, person=KID)
    box.role(KID, GUEST)
    assert why(box.c.run, "door", row, H) == door.ADULTS_ONLY
    assert box.state(row) == "did_not_run" and box.goes(row) == 0


def test_a_question_nobody_answered_in_time_and_a_yes_nobody_ran_in_time_are_expired(box):
    """Control run: with the expiry lines dropped from ``Confirmations._row`` the late yes is accepted and the late run goes."""
    late, slow = box.ask(n=1), box.ask(n=2)
    box.yes(slow, n=2)
    box.now += C.DEFAULT_TTL_S                                        # exactly at the limit counts as past it
    assert why(box.yes, late) == C.EXPIRED and why(box.c.run, "door", slow, H) == C.EXPIRED
    assert box.states() == {late: "expired", slow: "expired"} and box.goes(slow) == 0
    assert why(box.yes, late, n=1, confirmation=None, newest_utterance="utt-1") == C.NOTHING_ASKED     # a bare yes finds nothing


# ---- 5. run once, outcome with the sent fact ---------------------------------------------------------------------------------------
def test_executing_is_entered_with_the_receipt_and_the_open_ask_before_anything_is_sent(box):
    """Control run: with ``then=`` dropped from ``run``'s call the row is still ``confirmed`` after the go-ahead."""
    row = box.ask(started_by="member_touch")
    box.yes(row)
    go = box.c.run("door", row, H)
    receipt = box.k.spine._get(go["seq"]).payload
    assert receipt["outcome"] == "allowed" and receipt["confirmation"] == row and receipt["started_by"] == "member_touch"
    assert receipt["entity"] == LOCK and receipt["turn"] == "turn-1"
    assert box.db.execute("SELECT state, intent FROM confirmations WHERE id = ?", (row,)).fetchone() == ("executing", go["ask"])
    assert box.db.execute("SELECT receipt_seq FROM intents WHERE id = ?", (go["ask"],)).fetchone() == (None,)     # open: write-ahead


def test_if_saving_the_executing_state_fails_the_action_is_never_given_the_go(box, monkeypatch):
    """The call is recorded BEFORE anything runs, in one transaction: a failed save leaves no receipt, no open ask, and the
    caller is given no go-ahead. Control run: with the ``then`` call moved out of ``open_ask`` (after the append) in
    ``Door.ask`` the receipt and the intent are left behind."""
    row = box.ask()
    box.yes(row)
    before, real = box.k.spine.last_seq, box.db

    class FailsToSave:
        @staticmethod
        def execute(sql, *a):
            if "intent = ?" in sql:
                raise RuntimeError("the disk said no")
            return real.execute(sql, *a)
    monkeypatch.setattr(box.c, "db", FailsToSave)
    with pytest.raises(RuntimeError):
        box.c.run("door", row, H)
    monkeypatch.undo()
    assert box.k.spine.last_seq == before and box.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0] == 0
    assert box.state(row) == "confirmed" and box.goes(row) == 0


@pytest.mark.parametrize("sent, answer, state, fenced", [
    (0, None, "did_not_run", False), (1, "done", "done", False), (1, None, "uncertain", True), (1, "failed", "uncertain", True),
    (None, "done", "done", False), (None, "failed", "uncertain", True)])
def test_the_outcome_is_the_sent_fact(box, sent, answer, state, fenced):
    """not sent = did not run; sent and answered done = done; sent otherwise = uncertain. ``sent=None`` is the older
    ``door_report`` on a confirmation's ask: only ``done`` is known to be done.
    Control run: with ``told`` in ``Door.report`` taken from the caller's word (``told = outcome or "done"``) three cases fail."""
    row = box.ask()
    box.yes(row)
    go = box.c.run("door", row, H)
    out = box.k.door.report("door", go["ask"], answer, sent=sent)
    receipt = box.k.spine._get(out["seq"]).payload
    assert box.state(row) == state
    assert receipt["outcome"] == out["outcome"] == (answer if sent is None else state) and receipt.get("sent") == sent
    assert bool(box.db.execute("SELECT 1 FROM uncertain_targets WHERE target = ?", (LOCK,)).fetchone()) is fenced
    assert why(box.c.run, "door", row, H) == C.ALREADY_RUN and box.goes(row) == 1          # whatever happened, never again
    again = box.ask(n=2) if not fenced else None                     # did_not_run / done: asking again is a fresh row
    assert again is None or (again != row and box.state(again) == "asked")


def test_a_report_that_contradicts_itself_is_malformed(box):
    """Control run: with the ``sent`` checks dropped from ``Door.report`` "not sent, yet done" is recorded as did_not_run."""
    go = box.k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP)
    before = box.k.spine.last_seq
    for sent, answer in ((0, "done"), (0, "failed"), (2, None), (True, None), ("1", None), (1, "maybe"), (None, None), (None, "uncertain")):
        with pytest.raises(ValueError):
            box.k.door.report("door", go["ask"], answer, sent=sent)
    assert box.k.spine.last_seq == before


# ---- 6. restart ------------------------------------------------------------------------------------------------------------------
def test_a_kernel_killed_while_a_row_was_executing_starts_up_uncertain_and_never_runs_it_again(box):
    """The kernel is abandoned mid-run (no close, no report) and another is started on the same file.
    Control run: with the state argument dropped from ``recover``'s ``_close_intent`` call the row is still ``executing``."""
    row = box.ask()
    first = box.yes(row)
    go = box.c.run("door", row, H)
    box.restart()
    assert [e.payload["outcome"] for e in box.k.recovered] == ["uncertain"]
    assert box.state(row) == "uncertain"
    assert why(box.c.run, "door", row, H) == C.ALREADY_RUN and box.goes(row) == 1
    assert box.yes(row) == first and box.goes(row) == 1              # the yes delivered again after the restart buys nothing
    assert box.db.execute("SELECT receipt_seq IS NOT NULL FROM intents WHERE id = ?", (go["ask"],)).fetchone() == (1,)
    with pytest.raises(ValueError):
        box.k.door.report("door", go["ask"], "done", sent=1)        # a late "done" cannot rewrite it
    assert why(box.k.door.ask, "door", "home", CLOSE, OWNER, target=LOCK, started_by="member_touch") == door.UNCERTAIN_TARGET
    box.restart()                                                    # a second start changes nothing
    assert box.k.recovered == [] and box.state(row) == "uncertain" and box.goes(row) == 1


def test_read_only_is_a_closed_list_and_only_its_verbs_are_safe_to_ask_again_after_a_kill(box):
    """A lookup left running by a dead kernel changed nothing: ``did_not_run``. Every other verb (the lock above, a verb added
    tomorrow) is ``uncertain``. Control run: with ``READ_ONLY = frozenset()`` in ``door.py`` the lookup's row is ``uncertain``."""
    assert door.READ_ONLY == set(lookups_door.VERBS)
    assert not door.READ_ONLY & {v for name, a in box.k.door.areas.items() if name != "lookups" for v in a.verbs}
    look = box.ask(verb="lookup.web_search", target=None, area="lookups", n=1)
    lamp = box.ask(verb=LAMP_ON, target=LAMP, n=2)
    for row, n in ((look, 1), (lamp, 2)):
        box.yes(row, n=n)
        box.c.run("door", row, H)
    box.restart()
    assert box.states() == {look: "did_not_run", lamp: "uncertain"}
    assert [e.payload["outcome"] for e in box.k.recovered] == ["uncertain", "uncertain"]      # the receipts: as they always were
    assert why(box.c.run, "door", look, H) == C.ALREADY_RUN and box.goes(look) == 1          # asked again = a NEW row


def test_a_question_and_a_yes_survive_a_restart_and_a_decline_stays_declined(box):
    """Control run: with the ``row["state"] != ASKED`` check dropped from ``answer`` the yes after the decline is accepted."""
    asked, approved, declined = box.ask(n=1), box.ask(n=2), box.ask(n=3)
    box.yes(approved, n=2)
    assert box.yes(declined, n=3, answer="no") == {"confirmation": declined, "answer": "no"} | DENIED     # final, and it says so
    assert box.yes(declined, n=3, answer="no") == {"confirmation": declined, "answer": "no"} | DENIED
    box.restart()
    assert box.states() == {asked: "asked", approved: "confirmed", declined: "declined"}
    assert why(box.yes, declined, n=3, answer_id="ans-late") == C.ALREADY_ANSWERED and why(box.c.run, "door", declined, H) == C.DECLINED
    assert box.state(declined) == "declined"
    fresh = box.ask(n=3)                                             # the same action asked again: a new row, a fresh question
    assert fresh not in (asked, approved, declined) and box.states()[fresh] == "asked"
    box.yes(asked)                                                   # the question asked before the restart can still be answered
    assert why(box.c.run, "door", asked, H) == "ok" and why(box.c.run, "door", approved, H) == "ok"
    assert why(box.c.run, "door", asked, H) == C.ALREADY_RUN and (box.goes(asked), box.goes(approved), box.goes(declined)) == (1, 1, 0)
    assert why(box.c.run, "door", fresh, H) == C.NOT_CONFIRMED


# ---- 7. withdrawn, stale ---------------------------------------------------------------------------------------------------------
def test_a_stop_for_a_turn_withdraws_every_row_it_opened_and_no_later_yes_revives_one(box):
    """Control run: with ``withdraw``'s UPDATE made to match no row the later yes is accepted and the confirmed row runs."""
    a, b = box.ask(n=1), box.ask(n=2, turn="turn-1")
    other, running = box.ask(n=3), box.ask(n=4, turn="turn-1")
    box.yes(b, n=2)
    box.yes(running, n=4)
    box.c.run("door", running, H)
    assert box.c.withdraw("lister", "turn-1") == {"withdrawn": 0}                 # another skill's stop reaches nothing here
    assert box.c.withdraw("door", "turn-1") == {"withdrawn": 2}
    assert box.states() == {a: "withdrawn", b: "withdrawn", other: "asked", running: "executing"}   # what already left is not un-sent
    assert why(box.yes, a) == C.WITHDRAWN and why(box.c.run, "door", b, H) == C.WITHDRAWN
    assert why(box.yes, a, confirmation=None, newest_utterance="utt-1") in (C.NOTHING_ASKED, C.STALE)
    assert box.yes(b, n=2) == {"confirmation": b, "answer": "yes"} and box.state(b) == "withdrawn"   # the old yes again: no change
    assert box.c.withdraw("door", "turn-1") == {"withdrawn": 0} and box.goes(a) == box.goes(b) == 0


def test_a_bare_yes_answers_only_the_newest_question_they_saw_with_nothing_said_since(box):
    """Control run: with the ``row["question"] != question or newest_utterance != row["utterance"]`` check dropped from
    ``answer`` every stale yes below confirms the newest row."""
    old, new = box.ask(n=1), box.ask(n=2)
    den = box.ask(n=3, surface="panel-den")
    bare = lambda **kw: why(box.yes, None, **kw)                     # noqa: E731
    assert bare(n=1, newest_utterance="utt-1") == C.STALE            # the last question they saw is the OLDER one
    assert bare(n=2, newest_utterance="utt-9") == C.STALE            # they said something else after the question
    assert bare(n=2) == C.STALE                                      # the caller does not say what they last said: not guessed
    assert bare(n=2, newest_utterance="utt-2", person=KID) == C.NOTHING_ASKED     # nobody asked THEM
    assert bare(n=2, newest_utterance="utt-2", via="panel") == C.NOTHING_ASKED
    assert bare(n=2, newest_utterance="utt-2", surface="panel-shed") == C.NOTHING_ASKED
    assert box.states() == {old: "asked", new: "asked", den: "asked"}
    said = box.yes(None, n=2, newest_utterance="utt-2", answer_id="utt-10")
    assert said == {"confirmation": new, "answer": "yes"} and box.states() == {old: "asked", new: "confirmed", den: "asked"}
    assert box.yes(None, n=2, newest_utterance="utt-2", answer_id="utt-10") == said        # the same yes delivered again
    assert bare(n=2, newest_utterance="utt-2", answer_id="utt-11") == C.STALE              # a NEW yes: the newest open row is the old one
    assert box.yes(None, n=1, newest_utterance="utt-1", answer="no", answer_id="utt-12") == {"confirmation": old, "answer": "no"} | DENIED


def test_narrowing_a_persons_access_ends_their_open_rows_at_once_and_widening_revives_none(box):
    """Control run: with ``withdraw_pending``'s UPDATE made to match no row the child's yes is accepted after the role
    comes back."""
    plug, plug2 = box.ask(KID, PLUG_ON, PLUG, n=1), box.ask(KID, PLUG_ON, PLUG, n=2)
    note, mine, running = box.ask(KID, "lookup.web_fetch", None, area="lookups", n=3), box.ask(n=4), box.ask(KID, PLUG_ON, PLUG, n=5)
    box.yes(plug2, n=2, person=KID)
    box.yes(running, n=5, person=KID)
    box.c.run("door", running, H)
    box.role(KID, GUEST)                                                          # their access narrowed
    with pytest.raises(ValueError):
        box.c.withdraw_pending(KID, "nowhere")
    assert box.c.withdraw_pending(KID, "home") == {"withdrawn": 2}                # the area that narrowed, asked and confirmed
    assert box.states() == {plug: "withdrawn", plug2: "withdrawn", note: "asked", mine: "asked", running: "executing"}
    box.role(KID, CHILD)                                                          # widened again (narrowing is the caller's to tell)
    assert why(box.yes, plug, person=KID) == C.ACCESS_CHANGED and why(box.c.run, "door", plug2, H) == C.ACCESS_CHANGED
    assert box.goes(plug) == box.goes(plug2) == 0
    assert box.c.withdraw_pending(KID) == {"withdrawn": 1} and box.states()[note] == "withdrawn" and box.states()[mine] == "asked"
    assert box.state(box.ask(KID, PLUG_ON, PLUG, n=6)) == "asked"             # a fresh ask is decided by today's table


def test_the_requesters_current_standing_decides_never_whoever_is_at_the_panel_now(box):
    """The child asked; an adult standing at the same panel cannot say the yes, and the child's own yes is decided by the
    child's standing today. Control run: with ``NOT_YOURS`` no longer refused in ``answer`` the adult's yes confirms the row."""
    row = box.ask(KID, PLUG_ON, PLUG)
    assert why(box.yes, row, person=OWNER) == C.NOT_YOURS and box.state(row) == "asked"
    box.role(KID, GUEST)
    assert why(box.yes, row, person=KID) == door.ADULTS_ONLY and box.goes(row) == 0


# ---- 8. concurrency --------------------------------------------------------------------------------------------------------------
def test_two_concurrent_confirms_run_the_action_once(box):
    """Eight threads deliver the same yes and each asks for the go-ahead. Control run: with the ``row["state"] != CONFIRMED``
    check dropped from ``run`` eight go-aheads are given."""
    row, gate, got = box.ask(), threading.Barrier(8), []

    def tap():
        gate.wait()
        box.yes(row)
        got.append(why(box.c.run, "door", row, H))
    threads = [threading.Thread(target=tap) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == [C.ALREADY_RUN] * 7 + ["ok"] and box.goes(row) == 1
    assert box.db.execute("SELECT COUNT(*) FROM intents").fetchone()[0] == 1


# ---- 9. uncertain until read -----------------------------------------------------------------------------------------------------
def test_a_target_whose_write_may_have_landed_takes_no_write_until_its_state_is_read(box):
    """Control run: with the ``uncertain_targets`` check dropped from ``Door.ask`` every ``uncertain_target`` here is "ok".
    (A SET, not an off: a stop always works on a fenced target, ``test_a_stop_always_works_on_a_fenced_target...``.)"""
    k = box.k
    go = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP, started_by="member_touch")
    assert k.door.report("door", go["ask"], None, sent=1)["outcome"] == "uncertain"       # it left; nothing came back
    assert why(k.door.ask, "door", "home", LAMP_SET, OWNER, target=LAMP, started_by="member_touch") == door.UNCERTAIN_TARGET
    assert why(k.door.ask, "door", "home", LAMP_ON, KID, target=LAMP, started_by="routine") == door.UNCERTAIN_TARGET
    assert why(box.ask, verb=LAMP_ON, target=LAMP) == door.UNCERTAIN_TARGET            # and no question is asked about it
    assert why(k.door.ask, "door", "home", LAMP_ON, OWNER, target="light.demo_lamp_0002", started_by="member_touch") == "ok"
    assert why(k.door.ask, "door", "home", LAMP_ON, "member-zzz", target=LAMP, started_by="member_touch") == door.UNKNOWN_PERSON     # the table's no comes first
    assert why(box.c.read, "lister", "home", LAMP) == door.NOT_IN_MANIFEST               # a skill with no home verb lifts nothing
    assert why(k.door.ask, "door", "home", LAMP_SET, OWNER, target=LAMP, started_by="member_touch") == door.UNCERTAIN_TARGET
    for bad in (("lists", LAMP), ("nowhere", LAMP), ("home", "not an id"), ("home", None)):
        with pytest.raises(ValueError):
            box.c.read("door", *bad)
    assert box.c.read("door", "home", LAMP) == {"cleared": 1} and box.c.read("door", "home", LAMP) == {"cleared": 0}
    assert why(k.door.ask, "door", "home", LAMP_SET, OWNER, target=LAMP, started_by="member_touch") == "ok"


def test_a_stop_always_works_on_a_fenced_target_and_every_other_home_write_waits_for_the_read(box):
    """Every home verb, against a target whose last write ended uncertain. "Stop always works" (owner invariant): the acts of
    production's never-held-up quiet stops (``QUIET_FREE``: off, quieter) pass on every kind but a lock or a cover (those
    could open the house); everything else is refused until the state is read. Control run: with ``verb not in
    spec.unfenced`` dropped from ``Door.ask`` every stop here is ``uncertain_target``."""
    k = box.k
    unfenced = set(home_door.UNFENCED)
    assert unfenced == {v for v in home_door.VERBS if v.split(".")[1] in ("off", "quieter")
                        and not v.startswith(("lock.", "cover."))} | {"cover.close.adults"}
    # a media player's pause / stop is ``media.off`` (production's ``_MEDIA_OFF``); a cover's stop is ``cover.close``
    assert {"media.off.everyone", "media.off.adults", "media.quieter.adults", "light.off.household", "scene.off",
            "cover.close.adults"} <= unfenced
    assert home_door.COVER_STOP in home_door.CLOSE_FREE and not any(home_door.opens(v) for v in unfenced)
    assert not unfenced & {v for v in home_door.VERBS if v.startswith(("lock.", "cover.open", "cover.on", "cover.off", "cover.set"))}
    # a NEW stop or pause verb (a cover's own ``stop`` act, say) must be classified here, not fall into the fence unseen
    assert all(v in unfenced for v in home_door.VERBS if "stop" in v or "pause" in v)
    assert {v for v in home_door.VERBS if v.startswith("cover.")} == {f"cover.{a}.adults" for a in ("on", "off", "set", "open", "close")}
    go = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP, started_by="member_touch")
    k.door.report("door", go["ask"], None, sent=1)                   # uncertain: LAMP is fenced
    for verb in home_door.VERBS:
        want = "ok" if verb in home_door.UNFENCED else door.UNCERTAIN_TARGET
        assert why(k.door.ask, "door", "home", verb, OWNER, target=LAMP, started_by="member_touch") == want, verb
        if verb.startswith(("lock.", "cover.open")):
            assert want == door.UNCERTAIN_TARGET, verb
    assert box.db.execute("SELECT COUNT(*) FROM uncertain_targets").fetchone()[0] == 1          # a stop does not lift it


def test_a_record_write_left_open_by_a_dead_kernel_fences_its_target_from_its_own_receipt(box):
    """An ask made with ``started_by`` (``door_ask_by``) and no confirmation row, open when the kernel died: its target is
    fenced at the next start. An older caller's plain ``door_ask`` is not (as before the record). Control run: with the
    ``fence_of(...)`` argument dropped from ``Dispatcher.recover``'s ``_close_intent`` call the lamp is not fenced."""
    k = box.k
    k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP, started_by="member_spoken")
    k.door.ask("door", "home", LAMP_ON, OWNER, target="light.demo_lamp_0002")
    box.restart()
    assert [e.payload["outcome"] for e in box.k.recovered] == ["uncertain", "uncertain"]
    assert why(box.k.door.ask, "door", "home", LAMP_SET, OWNER, target=LAMP, started_by="member_touch") == door.UNCERTAIN_TARGET
    assert why(box.k.door.ask, "door", "home", LAMP_SET, OWNER, target="light.demo_lamp_0002", started_by="member_touch") == "ok"
    assert why(box.k.door.ask, "door", "home", LAMP_OFF, OWNER, target=LAMP, started_by="member_touch") == "ok"             # and a stop still works


def test_only_an_uncertain_end_fences_and_only_a_fenced_areas_target(box):
    """Control run: with ``told == "uncertain"`` dropped from the ``fence =`` line in ``Door.report`` the did-not-run lamp is
    fenced."""
    k = box.k
    for sent, answer in ((0, None), (1, "done")):
        go = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP)
        k.door.report("door", go["ask"], answer, sent=sent)
    go = k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP)
    k.door.report("door", go["ask"], "failed")                       # the older report: recorded as before, fences nothing
    go = k.door.ask("door", "lists", "item.add", OWNER, target="list-qov", owner=OWNER)
    assert k.door.report("door", go["ask"], None, sent=1)["outcome"] == "uncertain"
    assert box.db.execute("SELECT COUNT(*) FROM uncertain_targets").fetchone()[0] == 0
    assert why(k.door.ask, "door", "lists", "item.add", OWNER, target="list-qov", owner=OWNER) == "ok"


# ---- 10. forget ------------------------------------------------------------------------------------------------------------------
def test_forgetting_a_person_removes_every_row_that_names_them(box):
    """Control run: with the ``DELETE FROM confirmations`` line dropped from ``Spine.forget`` the child's rows are still there."""
    theirs, about, mine = box.ask(KID, PLUG_ON, PLUG, n=1), box.ask(OWNER, SET_DEVICE, PLUG, owner=KID, n=2), box.ask(n=3)
    box.yes(theirs, person=KID)
    box.c.run("door", theirs, H)
    box.k.spine.forget(KID, actor=OWNER)
    assert box.states() == {mine: "asked"}
    assert KID not in json.dumps(box.db.execute("SELECT * FROM confirmations").fetchall())
    assert why(box.yes, theirs, person=KID) == C.NO_SUCH and about not in box.states()


def test_an_area_forget_removes_that_persons_rows_of_that_area_and_no_other(box):
    """Control run: with the ``DELETE FROM confirmations WHERE area=?`` line dropped from ``Spine.forget`` the child's home row
    is still there."""
    home, look, mine = box.ask(KID, PLUG_ON, PLUG, n=1), box.ask(KID, "lookup.web_fetch", None, area="lookups", n=2), box.ask(n=3)
    box.k.spine.forget(KID, actor=OWNER, area="home")
    assert box.states() == {look: "asked", mine: "asked"}
    assert why(box.yes, home, person=KID) == C.NO_SUCH


ROW = "zoe_member-ova_0123456789abcdef01234567"      # an invented memory row id of OWNER's, as production mints them


def test_a_row_keeps_only_the_target_the_door_keeps_and_a_memorys_forget_reaches_it(box):
    """Caller text in an id-shaped target (a word) is never stored: the row keeps what the door keeps (None). A real row id is
    kept, and production's told forget of that one memory deletes every row about it. Controls run: (a) with the
    ``accepted_target`` line dropped from ``Confirmations.ask`` the word is stored; (b) with the ``DELETE FROM confirmations``
    line dropped from ``Door.ask`` the row about the forgotten memory is still there."""
    worded = box.ask(verb="memory.correct", target="asthma", area="memory", owner=OWNER, n=1)
    real = box.ask(verb="memory.correct", target=ROW, area="memory", owner=OWNER, n=2)
    other = box.ask(n=3)
    targets = dict(box.db.execute("SELECT id, target FROM confirmations"))
    assert targets[worded] is None and targets[real] == ROW
    assert "asthma" not in json.dumps(box.db.execute("SELECT * FROM confirmations").fetchall())
    told = box.k.door.ask("door", "memory", "memory.forget", OWNER, target=ROW, owner=OWNER)
    box.k.door.report("door", told["ask"], "done")
    assert box.states() == {worded: "asked", other: "asked"}


KID_ROW = "zoe_member-kip_89abcdef0123456789abcdef"     # an invented memory row id of KID's


def rows_about_memory(box) -> tuple[list, int, int]:
    """Every confirmation row, byte for byte, and a row about OWNER's memory plus one about KID's, asked by their owners."""
    theirs = box.ask(verb="memory.correct", target=ROW, area="memory", owner=OWNER, visibility="private", n=1)
    kids = box.ask(KID, "memory.correct", KID_ROW, area="memory", owner=KID, visibility="private", n=2)
    return box.db.execute("SELECT * FROM confirmations ORDER BY id").fetchall(), theirs, kids


def test_a_members_forget_of_another_members_row_that_is_refused_deletes_none_of_their_rows(box):
    """A child tells a forget of an adult's private memory: objected (``not_owner``), and the adult's rows are untouched.
    Control run: on 62a9f9c28 (the delete before the checks in ``Door.ask``) the adult's row is gone."""
    before, theirs, _ = rows_about_memory(box)
    assert why(box.k.door.ask, "door", "memory", "memory.forget", KID, target=ROW, owner=OWNER, visibility="private") == "not_owner"
    assert box.db.execute("SELECT * FROM confirmations ORDER BY id").fetchall() == before


def test_a_forget_from_a_caller_whose_manifest_lacks_the_verb_deletes_nothing(box):
    """Control run: on 62a9f9c28 the ``lister`` (no memory verb) deletes the adult's row."""
    before, _, _ = rows_about_memory(box)
    assert why(box.k.door.ask, "lister", "memory", "memory.forget", OWNER, target=ROW, owner=OWNER) == door.NOT_IN_MANIFEST
    assert box.db.execute("SELECT * FROM confirmations ORDER BY id").fetchall() == before


def test_a_refused_area_forget_deletes_nothing_and_an_allowed_one_and_an_allowed_told_forget_do(box):
    """The area forget deletes inside ``Spine.forget``'s erase, after every check (that ordering was already right on
    62a9f9c28, so this test passes there too: it pins the order, and the positive cases)."""
    before, theirs, kids = rows_about_memory(box)
    with pytest.raises(Refused):
        box.k.spine.forget(OWNER, actor=KID, area="memory")         # a child may not forget an adult
    assert box.db.execute("SELECT * FROM confirmations ORDER BY id").fetchall() == before
    told = box.k.door.ask("door", "memory", "memory.forget", OWNER, target=ROW, owner=OWNER, visibility="private")
    box.k.door.report("door", told["ask"], "done")
    assert theirs not in box.states() and kids in box.states()       # the allowed told forget: that one memory's rows only
    box.k.spine.forget(KID, actor=OWNER, area="memory")
    assert kids not in box.states()


def test_a_wire_caller_withdraws_pending_rows_only_in_areas_its_manifest_holds(box):
    """Control run: on 62a9f9c28 (no ``skill``) the ``lister`` ends the child's home question."""
    row = box.ask(KID, PLUG_ON, PLUG)
    assert why(box.c.withdraw_pending, KID, "home", skill="lister") == door.NOT_IN_MANIFEST
    assert box.c.withdraw_pending(KID, skill="lister") == {"withdrawn": 0} and box.state(row) == "asked"
    assert box.c.withdraw_pending(KID, "home", skill="door") == {"withdrawn": 1}


def statements(box, fn):
    """Every SQL statement ``fn`` runs on the kernel's store."""
    seen: list = []
    box.db.set_trace_callback(seen.append)
    try:
        fn()
    finally:
        box.db.set_trace_callback(None)
    return seen


def test_an_older_callers_ask_and_report_never_touch_the_records_tables_on_a_store_that_never_used_them(box):
    """A legacy ``door_ask`` / ``door_report`` (no ``started_by``, no ``sent``) runs exactly main's queries: no statement
    names ``confirmations`` or ``uncertain_targets``, on a home write, a told memory forget, and a report of either. The
    positive control: the record's own ask and report do touch them. Control run: on 1af9b34b3 the legacy home ask reads
    ``uncertain_targets`` and the legacy report updates ``confirmations``."""
    k = box.k
    asks = []
    legacy = statements(box, lambda: (
        asks.append(k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP)),
        k.door.report("door", asks[-1]["ask"], "done"),
        asks.append(k.door.ask("door", "memory", "memory.forget", OWNER, target=ROW, owner=OWNER)),
        k.door.report("door", asks[-1]["ask"], "done")))
    assert legacy and not [q for q in legacy if "confirmations" in q or "uncertain_targets" in q]
    record = statements(box, lambda: k.door.report("door", k.door.ask("door", "home", LAMP_ON, OWNER, target=LAMP,
                                                                     started_by="member_touch")["ask"], None, sent=1))
    assert [q for q in record if "uncertain_targets" in q] and [q for q in record if "confirmations" in q]


def test_a_replayed_answer_is_checked_for_its_person_surface_and_question_before_it_is_replayed(box):
    """Control run: on 1af9b34b3 another person's resend of a known answer id is answered as a replay (the row id and yes)."""
    row = box.ask()
    box.yes(row)
    assert why(box.yes, row, person=KID) == C.NOT_YOURS
    assert why(box.yes, row, surface="panel-den") == C.NOT_YOURS
    assert why(box.yes, row, n=2) == C.WRONG_QUESTION
    assert box.yes(row) == {"confirmation": row, "answer": "yes"}     # the same person, surface and question: the replay


# ---- 11. the wire ----------------------------------------------------------------------------------------------------------------
NEW_OPS = ("door_ask_by", "door_outcome", "confirm_ask", "confirm_answer", "confirm_run", "confirm_withdraw", "confirm_withdraw_pending",
           "confirm_state", "target_read")


def test_the_records_ops_over_the_socket_and_an_older_callers_ask_beside_them(box, tmp_path):
    """A real socket, the real client. Control run: with ``started_by=a["started_by"]`` dropped from ``_op_door_ask_by`` the
    night job's ``lock.open`` is allowed."""
    srv = KernelServer(box.k, str(tmp_path / "k.sock"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(srv.path, "door", srv.issue("door"))
    try:
        assert {op for op in NEW_OPS if callable(getattr(Client, op, None))} == set(NEW_OPS) <= set(wire.OPS)
        old = c.call("door_ask", area="home", verb=LAMP_ON, person=OWNER, target=LAMP)       # the older op, served as before
        assert set(old) == {"ask", "seq"} and c.call("door_report", ask=old["ask"], outcome="done") == {"seq": old["seq"] + 1, "outcome": "done"}
        assert why(c.door_ask_by, "home", OPEN, OWNER, "night_job", target=LOCK) == door.NOBODY_ASKED
        lamp = c.door_ask_by("home", LAMP_ON, OWNER, "member_touch", target=LAMP)
        assert c.door_outcome(lamp["ask"], sent=True)["outcome"] == "uncertain"
        assert why(c.door_ask_by, "home", LAMP_ON, OWNER, "member_touch", target=LAMP) == door.UNCERTAIN_TARGET
        assert set(c.call("door_ask", area="home", verb=LAMP_ON, person=OWNER, target=LAMP)) == {"ask", "seq"}   # older: as main
        assert c.target_read("home", LAMP) == {"cleared": 1}
        q = c.confirm_ask("home", OPEN, OWNER, target=LOCK, turn="turn-1", started_by="member_spoken", surface=HALL,
                          args_hash=H, utterance="utt-1", question="q-1", ttl_s=60)
        assert q["record"] == C.RECORD == 1 and q["expires"] == box.now + 60
        row = q["confirmation"]
        assert c.confirm_state(row) == {"confirmation": row, "state": "asked", "expires": q["expires"]}
        assert why(c.confirm_run, row, H) == C.NOT_CONFIRMED
        assert c.confirm_answer("yes", "ans-1", OWNER, surface=HALL, question="q-1", confirmation=row) == {"confirmation": row, "answer": "yes"}
        go = c.confirm_run(row, H)
        assert why(c.confirm_run, row, H) == C.ALREADY_RUN
        assert c.door_outcome(go["ask"], sent=True, answer="done") == {"seq": go["seq"] + 2, "outcome": "done"}
        assert c.confirm_state(row)["state"] == "done" and c.confirm_withdraw("turn-1") == {"withdrawn": 0}
        assert c.confirm_withdraw_pending(OWNER, "home") == {"withdrawn": 0} == c.confirm_withdraw_pending(KID)
        assert C.SAY[C.ALREADY_RUN].startswith("That approval was already used") and C.ALREADY_RUN != C.EXPIRED
        for op, args in (("confirm_ask", {"area": "home", "verb": OPEN, "person": OWNER}), ("door_outcome", {"ask": 1, "sent": True}),
                         ("confirm_run", {"confirmation": row, "args_hash": H, "words": "x"}), ("door_ask_by", {"area": "home", "verb": LAMP_ON, "person": OWNER})):
            with pytest.raises(wire.WireError):
                c.call(op, **args)
    finally:
        c.close()
        srv.shutdown()


RECORD_OPS = ("door_ask_by", "door_outcome", "confirm_ask", "confirm_answer", "confirm_run")


@pytest.fixture
def daemon(tmp_path_factory):
    """The real shadow daemon's kernel and server, built in process on a temp state directory (``shadow_daemon.build``)."""
    import tempfile
    from pathlib import Path

    import shadow_daemon
    from test_shadow_daemon import settled

    state = Path(tempfile.mkdtemp(prefix="zc"))                  # short: a socket path is <= 107 bytes
    state.chmod(0o700)
    settled(state)
    roster(state, OWNER="adult", KID="child")
    k, srv, _ = shadow_daemon.build(state)
    yield k, srv, state
    k.close()


def roster(state, **roles) -> None:
    """people.json as zoe-data writes it (a new file moved into place), ``NAME=role`` per member; names map to ids below."""
    import os
    ids = {"OWNER": OWNER, "KID": KID, "NEW": "member-nyx", "PLAIN": "member-pud", "LATE": "member-qix"}
    people = [{"id": ids[n], "role": r, **({"guardians": [OWNER]} if n == "KID" else {})} for n, r in roles.items()]
    (state / "people.json.new").write_text(json.dumps({"people": people}))
    os.replace(state / "people.json.new", state / "people.json")


def record_ops_see_the_file(k, srv, state) -> dict:
    """Each record op, called through the daemon right after people.json changed: does it decide from the NEW file?"""
    import types
    brain, plug, seen = types.SimpleNamespace(name="brain"), "switch.demo_plug_0001", {}
    common = {"surface": HALL, "args_hash": H, "started_by": "member_spoken"}

    def op(name, **a):
        with k.spine._lock:
            return getattr(srv, "_op_" + name)(brain, a)

    def refused(name, **a) -> bool:
        try:
            op(name, **a)
        except Refused:
            return True
        return False
    kid = op("confirm_ask", area="home", verb=PLUG_ON, person=KID, target=plug, utterance="u1", question="q1", turn="t1", **common)
    own = op("confirm_ask", area="home", verb=OPEN, person=OWNER, target=LOCK, utterance="u2", question="q2", turn="t2", **common)
    op("confirm_answer", answer="yes", answer_id="a2", person=OWNER, surface=HALL, question="q2", confirmation=own["confirmation"])
    roster(state, OWNER="adult", KID="child", NEW="adult")                       # a member joins: they may act at once
    seen["door_ask_by"] = not refused("door_ask_by", area="home", verb=LAMP_ON, person="member-nyx", target=LAMP,
                                      started_by="member_spoken")
    roster(state, OWNER="adult", KID="child", NEW="adult", PLAIN="adult")
    seen["confirm_ask"] = not refused("confirm_ask", area="home", verb=OPEN, person="member-pud", target=LOCK, utterance="u3",
                                      question="q3", turn="t3", **common)
    roster(state, OWNER="adult", KID="guest", NEW="adult", PLAIN="adult")       # the child's access narrows
    seen["confirm_answer"] = refused("confirm_answer", answer="yes", answer_id="a1", person=KID, surface=HALL, question="q1",
                                     confirmation=kid["confirmation"])
    roster(state, OWNER="child", KID="guest", NEW="adult", PLAIN="adult")       # the approver is no longer an adult
    seen["confirm_run"] = refused("confirm_run", confirmation=own["confirmation"], args_hash=H)
    go = op("door_ask_by", area="home", verb=LAMP_ON, person=OWNER, target="light.demo_lamp_0002", started_by="member_spoken")
    roster(state, OWNER="child", KID="guest", NEW="adult", PLAIN="adult", LATE="adult")
    op("door_outcome", ask=go["ask"], sent=1, answer="done")
    seen["door_outcome"] = "member-qix" in srv.roster                           # the report re-read the file first
    return seen


def test_each_record_op_through_the_daemon_decides_from_the_roster_file_as_it_is_now(daemon):
    """Behavioural: people.json changes between two ops and the second sees the change, for every record op the daemon
    overrides. The control is the next test (``sync_roster`` a no-op: every one of these is False)."""
    k, srv, state = daemon
    assert record_ops_see_the_file(k, srv, state) == dict.fromkeys(RECORD_OPS, True)


def test_control_with_no_roster_re_read_no_record_op_sees_the_change(daemon, monkeypatch):
    """The negative control of the test above, kept as a test: with ``sync_roster`` a no-op, no op sees the new file."""
    k, srv, state = daemon
    monkeypatch.setattr(srv, "sync_roster", lambda: "")
    assert record_ops_see_the_file(k, srv, state) == dict.fromkeys(RECORD_OPS, False)


@pytest.mark.parametrize("name", RECORD_OPS)
def test_the_daemon_re_reads_the_roster_before_the_record_op_runs(daemon, monkeypatch, name):
    """Spy: ``sync_roster`` is called, and BEFORE the kernel's op (an override that called it after, or never, reads
    ``["op", "sync"]`` or ``["op"]``). The behavioural control is ``test_control_with_no_roster_re_read...``."""
    import types
    k, srv, state = daemon
    calls, real = [], getattr(KernelServer, "_op_" + name)
    monkeypatch.setattr(srv, "sync_roster", lambda: calls.append("sync") or "")
    monkeypatch.setattr(KernelServer, "_op_" + name, lambda self, conn, a: calls.append("op") or {})
    with k.spine._lock:
        getattr(srv, "_op_" + name)(types.SimpleNamespace(name="brain"), {})
    assert calls == ["sync", "op"] and real is not None


# ---- 12. no sequence runs a row twice --------------------------------------------------------------------------------------------
def test_no_sequence_of_ask_answer_decline_withdraw_expire_restart_runs_one_row_twice(tmp_path):
    """Seeded random sequences over three rows per kernel. For every row: at most one go-ahead, only after an accepted yes, and
    never once it was declined, withdrawn or expired first. Control run: with the ``row["state"] != CONFIRMED`` check dropped
    from ``run`` a row gets several go-aheads (and a declined one runs)."""
    rng, ran, refused = random.Random(20261128), 0, Counter()
    for seq in range(40):
        box = Box(tmp_path, f"p{seq}.db")
        rows, went, approved, ended, asks = [], Counter(), set(), set(), {}
        try:
            for _ in range(70):
                step = rng.choice(("ask", "yes", "yes", "bare", "no", "withdraw", "expire", "restart", "run", "run", "run", "report"))
                row = rng.choice(rows) if rows else None
                n = rows.index(row) + 1 if row else 0
                try:
                    if step == "ask" and len(rows) < 3:
                        rows.append(box.ask(n=len(rows) + 1, ttl_s=rng.choice((30, 300))))
                    elif step == "restart":
                        box.restart()
                        box.c.read("door", "home", LOCK)             # production reads the lock again, so the fence lifts
                    elif step == "expire":
                        box.now += rng.choice((1, 31))
                    elif row is None:
                        continue
                    elif step in ("yes", "no"):
                        box.yes(row, n=n, answer=step, answer_id=f"ans-{row}-{rng.randrange(2)}")
                        (approved if step == "yes" else ended).add(row)
                    elif step == "bare":
                        approved.add(box.yes(None, n=n, newest_utterance=f"utt-{n}", answer_id=f"bare-{row}")["confirmation"])
                    elif step == "withdraw":
                        if box.c.withdraw("door", f"turn-{n}")["withdrawn"]:
                            ended.add(row)
                    elif step == "run":
                        asks[row] = box.c.run("door", row, H if rng.randrange(5) else C.args_hash({}))["ask"]
                        went[row] += 1
                        assert row in approved and row not in ended, (seq, row)
                    elif step == "report" and row in asks:
                        box.k.door.report("door", asks.pop(row), rng.choice((None, "done")), sent=1)
                        box.c.read("door", "home", LOCK)
                except Refused as exc:
                    refused[str(exc)] += 1
                except ValueError:
                    pass                                             # a report on an ask the restart already closed
            for row in rows:
                assert went[row] <= 1 and box.goes(row) == went[row], (seq, row)
            ran += sum(went.values())
        finally:
            box.close()
    assert ran >= 20 and refused[C.ALREADY_RUN] >= 20, (ran, refused)     # the sequences really did try to run rows again
