"""A spoken correction edits the reminder just set; the phone answers what was settled (``ZOE_REMINDER_CORRECTION``, issue #2979).

The owner's scenario, on a real in-memory store (the table pair of ``test_reminder_one_job_per_reminder`` plus ``created_at`` and
alembic 0086's request-id column) and its fake scheduler: "Remind me to call Sam Friday at three", then "No, four", then on the phone
"What did we settle on?". Every read-back is from the STORE (``reminders`` rows) and the SCHEDULER (``proactive_scheduled`` unfired
rows and the fake APScheduler's job set), never from a reply. Names and words are invented. Logs are not asserted on words.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

import intent_router as ir
import proactive.triggers.reminder_scan as scan
import proactive.triggers.reminders as rem
import reminder_service as svc
import write_receipts
from conversation_context import ConversationContext
from tests.test_reminder_one_job_per_reminder import _SCHEMA, world  # noqa: F401  (the fixture is the point)
from tests.test_reminder_request_id import _migration

pytestmark = pytest.mark.ci_safe

A, B = "member-a", "member-b"
PANEL = "panel:hall"
_EXTRA = """
CREATE TABLE notifications (id TEXT, user_id TEXT, type TEXT, title TEXT, message TEXT, data TEXT, delivered INT, created_at TEXT);
ALTER TABLE reminders ADD COLUMN request_id TEXT;
ALTER TABLE reminders ADD COLUMN request_fp TEXT;
ALTER TABLE reminders ADD COLUMN created_at TEXT;
CREATE TRIGGER stamp_created AFTER INSERT ON reminders BEGIN
  UPDATE reminders SET created_at = COALESCE(NEW.created_at, CURRENT_TIMESTAMP), updated_at = COALESCE(NEW.updated_at, CURRENT_TIMESTAMP)
  WHERE id = NEW.id;
END;
INSERT INTO users (id, name, role) VALUES ('member-a', 'A', 'admin'), ('member-b', 'B', 'admin');
"""


@pytest.fixture
def pick(world, monkeypatch):   # noqa: F811
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA + _EXTRA)
    conn.execute(_migration()._INDEX)
    world.db.conn = conn

    @contextlib.asynccontextmanager
    async def _ctx():
        yield world.db

    async def _user(_db, uid):
        return {"user_id": uid, "role": "admin", "username": uid} if uid in (A, B) else None
    monkeypatch.setattr("database.get_db_ctx", _ctx)
    monkeypatch.setattr(ir, "_load_direct_execution_user", _user)
    monkeypatch.setattr(ir, "_JUST_SET_REMINDER", {})
    monkeypatch.setattr(write_receipts, "record", lambda *a, **k: None)
    monkeypatch.setattr(scan, "_LOOKAHEAD_HOURS", 24 * 9)     # a Friday is inside it: the job set can be read back
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "1")
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")
    for name in ("_match_same_person_reply", "_match_pending_offer_reply", "reminder_offer_reply_text"):
        monkeypatch.setattr(ir, name, _none)
    monkeypatch.setattr(ir, "ack_answers_offer", _false)
    import reminder_turn_id as rti
    # The turn identity is a contextvar a test binds (the retry test): cleared before AND after every test, so one test failing
    # half-way cannot leave its request id bound for the next (a leaked id made a later create a refused "replay").
    rti._TURN_IDENTITY.set(None)
    rti._TURN_PART.set(0)
    yield world
    rti._TURN_IDENTITY.set(None)
    rti._TURN_PART.set(0)


async def _none(*_a, **_k):
    return None


async def _false(*_a, **_k):
    return False


class Panel:
    """What ``voice_command`` does with one utterance: detect (with the panel's context), activate, tag the conversation, execute."""

    def __init__(self, who=A):
        self.who, self.ctx = who, ConversationContext()

    def say(self, text: str):
        async def _turn():
            intent = await ir.detect_and_extract_intent(text, self.who, context=self.ctx)
            if intent is None:
                return None, None
            self.ctx.activate(intent.name, getattr(intent, "slots", {}), text)
            intent.conversation = PANEL
            if intent.name not in ("reminder_create", "reminder_correct", "reminder_cancel"):
                return intent.name, None
            return intent.name, await ir.execute_intent(intent, self.who)
        return asyncio.run(_turn())


def _friday():
    return ir._parse_date("friday", today=scan.zoe_now().date())


def _active(w):
    return [dict(r) for r in w.db.conn.execute(
        "SELECT id, user_id, title, due_date, due_time, schedule_generation FROM reminders WHERE deleted = 0 AND is_active = 1")]


def _unfired(w):
    return [dict(r) for r in w.db.conn.execute("SELECT id, item_id, send_at, schedule_generation FROM proactive_scheduled WHERE fired = 0")]


def _at_local(day: str, hhmm: str) -> datetime:
    return scan.build_run_at(day, int(hhmm[:2]), int(hhmm[3:]), datetime.now(timezone.utc))


def _exactly_one_friday_four(w):
    """THE read-back: one active reminder, Friday 16:00 household-local, in the store AND the scheduler; nothing at 15:00."""
    rows = _active(w)
    assert [(r["title"], r["due_date"], r["due_time"]) for r in rows] == [("call Sam", _friday(), "16:00")], rows
    assert not [r for r in rows if r["due_time"] == "15:00"]
    (job,) = _unfired(w)
    assert job["item_id"] == rows[0]["id"] and job["schedule_generation"] == rows[0]["schedule_generation"]
    (live,) = w.jobs.values()
    assert abs(live["run_at"] - _at_local(_friday(), "16:00")) < timedelta(minutes=1)
    return rows[0]


# ---- the owner's scenario ---------------------------------------------------------------------------------------------------

def test_correction_after_the_save_edits_the_same_reminder_and_replaces_its_job(pick):
    panel = Panel()
    name, reply = panel.say("Remind me to call Sam Friday at three.")
    assert name == "reminder_create" and reply.startswith("Reminder set")
    (made,) = _active(pick)
    assert made["due_time"] == "15:00"                            # a bare "three": the appointment rule, afternoon
    (old_job,) = _unfired(pick)
    name, reply = panel.say("No, four.")
    assert name == "reminder_correct"
    row = _exactly_one_friday_four(pick)
    assert row["id"] == made["id"] and row["schedule_generation"] == made["schedule_generation"] + 1
    assert old_job["id"] not in {j["id"] for j in _unfired(pick)}           # the 3 pm row is gone from the unfired set
    assert reply.startswith("Okay, ") and reply.endswith("at 4 pm.") and "set up yet" not in reply      # read from the row
    # the 3 pm job, had it been claimed before the edit, voids itself at fire time (the generation moved)
    assert asyncio.run(rem._reminder_job_superseded(made["id"], old_job["schedule_generation"])) is True
    asyncio.run(pick.due())                                       # the clock runs past both times: ONE delivery
    assert len(pick.deliveries) == 1


def test_phone_same_member_hears_friday_at_four_and_nobody_else_learns_anything(pick):
    import reminder_correction as rc

    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    panel.say("No, four.")
    reply = asyncio.run(rc.settled_reply({"user_id": A, "role": "admin"}))
    assert reply.startswith("We settled on Call Sam, ") and reply.endswith("at 4 pm.")
    assert asyncio.run(rc.settled_reply({"user_id": B, "role": "admin"})) is None          # another member
    assert asyncio.run(rc.settled_reply({"user_id": "guest", "role": "guest"})) is None    # a guest
    assert asyncio.run(rc.settled_reply({})) is None                                       # nobody signed in


def test_phone_route_answers_only_the_question_shape_and_only_with_the_flag(pick, monkeypatch):
    from routers import chat

    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    got = asyncio.run(chat._settled_on("What did we settle on?", {"user_id": A, "role": "admin"}))
    assert got.reply.endswith("at 3 pm.")
    assert asyncio.run(chat._settled_on("what time did we say", {"user_id": A, "role": "admin"})).reply
    assert asyncio.run(chat._settled_on("what did we have for dinner", {"user_id": A, "role": "admin"})) is None
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "0")
    assert asyncio.run(chat._settled_on("What did we settle on?", {"user_id": A, "role": "admin"})) is None


def test_nothing_recent_falls_through_to_main(pick):
    import reminder_correction as rc

    assert asyncio.run(rc.settled_reply({"user_id": A, "role": "admin"})) is None
    Panel().say("Remind me to call Sam Friday at three.")
    pick.db.conn.execute("UPDATE reminders SET created_at = '2000-01-01 00:00:00', updated_at = '2000-01-01 00:00:00'")
    assert asyncio.run(rc.settled_reply({"user_id": A, "role": "admin"})) is None


@pytest.mark.parametrize("said", ["Remind me to call Sam Friday at three, no, four.",
                                  "Remind me to call Sam on Friday at 3, sorry, make it 4"])
def test_correction_in_the_same_breath_saves_the_last_time_once(pick, said):
    name, reply = Panel().say(said)
    assert name == "reminder_create" and reply.startswith("Reminder set")
    _exactly_one_friday_four(pick)


def test_two_corrections_in_a_row_the_last_wins_on_the_same_row(pick):
    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    (made,) = _active(pick)
    panel.say("No, four.")
    name, reply = panel.say("no, make it five")
    (row,) = _active(pick)
    assert name == "reminder_correct" and row["id"] == made["id"] and row["due_time"] == "17:00" and reply.endswith("at 5 pm.")
    assert len(_unfired(pick)) == 1 and len(pick.jobs) == 1


def test_a_retried_turn_after_a_lost_reply_neither_duplicates_nor_double_applies(pick):
    import reminder_turn_id as rti

    panel = Panel()
    for _ in range(2):                                            # the create's reply was lost: the same utt_id again
        rti.bind_turn("voice", "hall", "c" * 32)
        _, first = panel.say("Remind me to call Sam Friday at three.")
    assert len(_active(pick)) == 1
    replies = []
    for _ in range(2):                                            # the correction's reply was lost: said again
        rti.bind_turn("voice", "hall", "d" * 32)
        replies.append(panel.say("No, four.")[1])
    row = _exactly_one_friday_four(pick)
    assert replies[0] == replies[1] and row["schedule_generation"] == 1          # the retry wrote nothing


# ---- nothing written ---------------------------------------------------------------------------------------------------------

def test_no_reminder_just_set_is_one_question_and_no_write(pick):
    panel = Panel()
    panel.ctx.activate("reminder_create", {}, "")                 # the panel was just talking about a reminder that was never made
    panel.ctx.reminder_by = A                                     # (detected for A, as the detector stamps it)
    name, reply = panel.say("No, four.")
    assert name == "reminder_correct" and reply == svc.SPOKEN["correct_which"] and _active(pick) == []


def _by_member(w):
    return {r["user_id"]: (r["title"], r["due_time"], r["schedule_generation"]) for r in _active(w)}


def test_shared_panel_another_member_bare_number_takes_no_correction_path(pick):
    """Review (Codex P1, #3006): per-speaker sessions off, the panel's ONE context is everyone's. Member B made a reminder of
    their own a moment ago elsewhere; member A then sets one at the panel; B says "four". A's context must not turn B's bare
    number into a correction: no correction path, B's reminder unchanged, A's unchanged. Control: A's own "four" corrects A's."""
    Panel(who=B).say("Remind me to water the ferns Friday at five.")          # B's own recent reminder, another conversation
    panel_a = Panel(who=A)
    panel_a.say("Remind me to call Sam Friday at three.")
    before = _by_member(pick)
    assert {k: v[:2] for k, v in before.items()} == {A: ("call Sam", "15:00"), B: ("water the ferns", "17:00")}, before
    at_panel_b = Panel(who=B)
    at_panel_b.ctx = panel_a.ctx                                              # the same panel, the same shared context
    name, reply = at_panel_b.say("Four.")
    assert name != "reminder_correct" and reply is None                       # main's turn: nothing about A's reminder told
    assert _by_member(pick) == before                                         # nothing written to either member's reminder
    # an unknown speaker at the same panel: the same
    unknown = asyncio.run(ir.detect_and_extract_intent("Four.", "", context=panel_a.ctx))
    assert unknown is None or unknown.name != "reminder_correct"
    assert _by_member(pick) == before
    # control: the member who set it corrects it
    name, reply = panel_a.say("Four.")
    assert name == "reminder_correct" and reply.endswith("at 4 pm.")
    after = _by_member(pick)
    assert after[A][:2] == ("call Sam", "16:00") and after[B] == before[B]


def test_two_candidates_after_a_restart_is_one_question_and_no_write(pick):
    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    panel.say("Remind me to feed the cat Friday at nine.")
    before = _active(pick)
    ir._JUST_SET_REMINDER.clear()                                 # the process restarted: the in-memory note and context are gone
    name, reply = Panel().say("No, four.")
    assert name == "reminder_correct" and reply == svc.SPOKEN["correct_which"] and _active(pick) == before


def test_after_a_restart_the_one_reminder_just_made_is_found_in_the_store(pick):
    Panel().say("Remind me to call Sam Friday at three.")
    ir._JUST_SET_REMINDER.clear()                                 # restart between the create and the correction
    name, reply = Panel().say("No, four.")                        # a fresh panel context too
    assert name == "reminder_correct" and reply.endswith("at 4 pm.")
    _exactly_one_friday_four(pick)


def test_after_the_window_a_correction_with_no_context_is_main_s_turn(pick):
    Panel().say("Remind me to call Sam Friday at three.")
    ir._JUST_SET_REMINDER.clear()
    pick.db.conn.execute("UPDATE reminders SET created_at = '2000-01-01 00:00:00'")
    name, _ = Panel().say("No, four.")
    assert name != "reminder_correct" and [r["due_time"] for r in _active(pick)] == ["15:00"]


def test_another_member_at_the_same_panel_cannot_correct_it(pick):
    panel = Panel(A)
    panel.say("Remind me to call Sam Friday at three.")
    panel.who = B                                                 # a different member speaks within the window
    name, reply = panel.say("No, four.")
    # the shared context is A's: B takes no correction path at all (main's turn), not even a question about A's reminder
    assert name != "reminder_correct" and reply is None and [r["due_time"] for r in _active(pick)] == ["15:00"]


@pytest.mark.parametrize("said", ["Friday", "four", "on Friday", "no"])
def test_a_bare_day_or_time_with_no_reminder_context_creates_nothing(pick, said):
    name, reply = Panel().say(said)
    assert name not in ("reminder_create", "reminder_correct") and _active(pick) == []


# ---- honest outcomes ----------------------------------------------------------------------------------------------------------

def test_a_failed_create_is_never_spoken_as_set(pick, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("the store is down")
    monkeypatch.setattr(svc, "create_reminder_record", boom)
    _, reply = Panel().say("Remind me to call Sam Friday at three.")
    assert reply == svc.SPOKEN["create_unsure"] and "set" not in reply.split("saved")[0] and _active(pick) == []


@pytest.mark.parametrize("failure", ["raises", "refused"])
def test_a_correction_after_a_failed_second_create_asks_and_never_edits_the_first(pick, monkeypatch, failure):
    """Review (Codex, #3006): set A, then a second create that fails or is refused, then "No, four": the failed create dropped the
    conversation's note, so the store fallback found A (made seconds ago) and moved it. The create just before the correction made
    nothing: one question, nothing written, A untouched."""
    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    (made,) = _active(pick)

    async def fail(*_a, **_k):
        if failure == "refused":
            raise svc.ReminderRefused("not_owner")
        raise RuntimeError("the store is down")
    monkeypatch.setattr(svc, "create_reminder_record", fail)
    name, _ = panel.say("Remind me to feed the cat Friday at nine.")
    assert name == "reminder_create"
    name, reply = panel.say("No, four.")
    assert name == "reminder_correct" and reply == svc.SPOKEN["correct_which"]
    assert _active(pick) == [made] and len(_unfired(pick)) == 1                 # A still Friday 15:00, its one job kept


@pytest.mark.parametrize("said", ["Remind me to call Sam on December 20 at 15:00",
                                  "Remind me to call Sam on December 20 at three, no, four",
                                  "Remind me to call Sam on the third of December at three, no, four",
                                  "Remind me to call Sam on the 3rd at three, no, four",
                                  "Remind me to call Sam next week at three, no, four"])
def test_an_explicit_date_is_never_defaulted_to_today(said):
    """Review (Codex, #3006): a date this parser does not read ("on December 20") was left in the title and the reminder set for
    TODAY. Such words are not this parser's: None, and main's parsers read the date."""
    import reminder_correction as rc
    from datetime import date

    assert rc.create_slots(said, today=date(2026, 12, 16)) is None


def test_settled_question_is_recognised_in_the_intent_router_and_reads_no_flag_otherwise(pick, monkeypatch):
    """Review (Codex, #3006): the sentence shape lives in ``intent_router`` (no NLU in a router); chat only presents the answer."""
    import typed_env
    from routers import chat

    assert not hasattr(chat, "_SETTLED_ON_RE")
    Panel().say("Remind me to call Sam Friday at three.")
    assert asyncio.run(ir.settled_on_reply("What did we settle on?", {"user_id": A, "role": "admin"})).endswith("at 3 pm.")
    reads = []
    real = typed_env.flag
    monkeypatch.setattr(ir, "flag", lambda name, *a, **k: reads.append(name) or real(name, *a, **k))
    assert asyncio.run(ir.settled_on_reply("what did we have for dinner", {"user_id": A, "role": "admin"})) is None
    assert reads == []


def test_the_voice_fallback_for_no_answer_says_not_saved():
    src = (ir.__file__.rsplit("/", 1)[0] + "/routers/voice_tts.py")
    text = open(src, encoding="utf-8").read()
    assert '"I set that reminder."' not in text and '_rem_spoken["create_not_saved"]' in text
    after = text[text.index('_rem_spoken["create_not_saved"]'):][:400]      # the card stays durable, as on main
    assert ("_broadcast_reminder_ui(panel_id=panel_id, summary=reply_text, turn_key=_turn_key, durable=True, "
            "deliver_to=_deliver_to)") in after


def test_a_failed_correction_says_so_and_leaves_the_row(pick, monkeypatch):
    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")

    async def boom(*_a, **_k):
        raise RuntimeError("write failed")
    monkeypatch.setattr(svc, "update_reminder_record", boom)
    _, reply = panel.say("No, four.")
    assert reply == svc.SPOKEN["correct_not_saved"].format(when=reply.split("still ", 1)[1][:-1])
    assert reply.endswith("at 3 pm.") and [r["due_time"] for r in _active(pick)] == ["15:00"] and len(_unfired(pick)) == 1


def test_saved_but_scheduling_raises_is_said_and_the_scan_recovers_it(pick, monkeypatch):
    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    real = scan.schedule_due_reminder

    async def boom(*_a, **_k):
        raise RuntimeError("scheduler down")
    monkeypatch.setattr(scan, "schedule_due_reminder", boom)
    _, reply = panel.say("No, four.")
    assert reply.endswith(svc.SPOKEN["alert_pending"]) and "at 4 pm." in reply
    (row,) = _active(pick)
    assert row["due_time"] == "16:00" and _unfired(pick) == [] and pick.jobs == {}     # saved; no 3 pm job left; none at 4 yet
    monkeypatch.setattr(scan, "schedule_due_reminder", real)
    asyncio.run(scan.ReminderScanTrigger().check(pick.db))        # the existing slow-loop scan books it
    _exactly_one_friday_four(pick)


@pytest.mark.parametrize("decision,expect_time", [("allow", "16:00"), ("not_checked", "16:00"), ("refuse", "15:00")])
def test_the_correction_through_the_kernel_door(pick, monkeypatch, decision, expect_time):
    """ZOE_OS_REMINDERS=kernel: allowed and unreachable (not_checked) write; a refusal is final and said, nothing written."""
    import kernel_door
    import os_shadow

    panel = Panel()
    panel.say("Remind me to call Sam Friday at three.")
    asks = []

    async def ask(area, verb, user_id, **kw):
        asks.append((area, verb))
        return (decision, "not_owner" if decision == "refuse" else "", None, None)
    monkeypatch.setenv("ZOE_OS_REMINDERS", "kernel")
    monkeypatch.setattr(os_shadow, "ask_door", ask)
    monkeypatch.setattr(kernel_door, "wrote", lambda *a, **k: None)
    with kernel_door.request_scope():                             # the request's one erase-stamp snapshot, as the middleware takes it
        _, reply = panel.say("No, four.")
    assert asks == [("reminders", "reminder.edit")]
    assert [r["due_time"] for r in _active(pick)] == [expect_time]
    if decision == "refuse":
        assert reply == svc.ReminderRefused("not_owner").line() and len(_unfired(pick)) == 1
    else:
        _exactly_one_friday_four(pick)


# ---- the brain's edit tool is the same edit ---------------------------------------------------------------------------------

def test_the_mcp_edit_cancels_the_old_job_and_bumps_the_generation(pick):
    import mcp_server

    Panel().say("Remind me to call Sam Friday at three.")
    (made,) = _active(pick)
    (old_job,) = _unfired(pick)
    out = asyncio.run(mcp_server._execute_tool(pick.db, "reminder_update", {"reminder_id": made["id"], "due_time": "4pm"},
                                               {"user_id": A}))
    assert out["status"] == "updated"
    _exactly_one_friday_four(pick)                                # "4pm" stored as 16:00 (normalised), one job at 16:00
    assert asyncio.run(rem._reminder_job_superseded(made["id"], old_job["schedule_generation"])) is True


def test_control_main_s_bare_tool_update_left_the_old_job_eligible(pick):
    """What the tool did on main: the row moved, the generation did not, so the 3 pm job was not superseded (auditor's repro)."""
    Panel().say("Remind me to call Sam Friday at three.")
    (made,) = _active(pick)
    (old_job,) = _unfired(pick)
    pick.db.conn.execute("UPDATE reminders SET due_time='16:00',updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?", (made["id"], A))
    assert asyncio.run(rem._reminder_job_superseded(made["id"], old_job["schedule_generation"])) is False
    assert len(_unfired(pick)) == 1


def test_the_mcp_edit_stays_owner_only(pick):
    import mcp_server

    Panel().say("Remind me to call Sam Friday at three.")
    pick.db.conn.execute("UPDATE reminders SET visibility = 'family'")
    (made,) = _active(pick)
    out = asyncio.run(mcp_server._execute_tool(pick.db, "reminder_update", {"reminder_id": made["id"], "due_time": "16:00"},
                                               {"user_id": B}))
    assert "not found" in out["error"] and [r["due_time"] for r in _active(pick)] == ["15:00"]


# ---- the bare-hour rules ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("said,anchor,want", [
    ("four", "15:00", "16:00"), ("4", "15:00", "16:00"), ("4 p.m.", "09:00", "16:00"), ("four am", "15:00", "04:00"),
    ("ten", "09:00", "10:00"), ("four thirty", "15:00", "16:30"), ("4:30", "15:00", "16:30"), ("twelve", "15:00", "12:00"),
    ("three", None, "15:00"), ("six", None, "18:00"), ("seven", None, "07:00"), ("eleven", None, "11:00"), ("12", None, "12:00"),
    ("16:00", None, "16:00"), ("04:30", "15:00", "04:30"), ("04:30", None, "04:30"), ("08:00", "15:00", "08:00"),
    ("4:30", None, "16:30"), ("four thirty", None, "16:30"), ("four o'clock", "15:00", "16:00"), ("banana", None, None), ("25", None, None),
])
def test_clock(said, anchor, want):
    import reminder_correction as rc

    assert rc.clock(said, anchor) == want


# ---- flag off: main's paths ---------------------------------------------------------------------------------------------------

def test_flag_off_a_correction_is_main_s_turn_and_nothing_is_imported(pick, monkeypatch):
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "0")
    sys.modules.pop("reminder_correction", None)
    panel = Panel()
    name, reply = panel.say("Remind me to call Sam Friday at three.")
    assert name == "reminder_create"
    (made,) = _active(pick)
    assert made["title"] == "call Sam Friday at three" and made["due_time"] is None      # main's fast parser, unchanged
    name, _ = panel.say("No, four.")
    assert name != "reminder_correct" and _active(pick) == [made]
    assert "reminder_correction" not in sys.modules


def test_flag_off_an_ordinary_turn_reads_no_flag(pick, monkeypatch):
    import typed_env

    reads = []
    real = typed_env.flag
    monkeypatch.setattr(typed_env, "flag", lambda name, *a, **k: reads.append(name) or real(name, *a, **k))
    monkeypatch.setattr(ir, "flag", typed_env.flag)
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "0")
    Panel().say("turn on the kitchen light")
    assert "ZOE_REMINDER_CORRECTION" not in reads
    Panel().say("No, four.")                                       # the shape: ONE read, then main's
    assert reads.count("ZOE_REMINDER_CORRECTION") == 1


# ---- end to end through the REAL voice_command (the panel's spoken lane) ---------------------------------------------------------

@pytest.mark.parametrize("flags", ["rig", "rig+card"])
def test_voice_command_end_to_end_no_four_edits_the_reminder(pick, monkeypatch, flags):
    """The real ``voice_command`` with the LIVE conversation flags the lane-parity rig carries (expert tiers, correction-apply,
    hold-the-fact, router) - and, in the second case, the just-added event card on too: every stage before intent detection
    (lock/step-up, the event card, an open form, a pending confirmation, the conversation tiers, the STT snap, the device
    confirm, the Pi hybrid lane, Skybridge) lets "No, four." through, and the reminder correction edits the SAME row. The brain
    is never reached. The rig's fake store serves the lane's own tables; reminders live on this file's real sqlite store."""
    import database
    import db_pool
    from tests.lane_parity_rig import Rig

    extra = {"ZOE_REMINDER_CORRECTION": "1", "ZOE_REMINDER_REQUEST_ID": "1"}
    if flags == "rig+card":
        extra["ZOE_PANEL_EVENT_CARD"] = "1"
    rig = Rig(user=A).install(monkeypatch, flags=extra)

    @contextlib.asynccontextmanager
    async def _ctx(*_a, **_k):
        yield pick.db
    for mod in (database, db_pool):
        monkeypatch.setattr(mod, "get_db_ctx", _ctx, raising=False)
    first = asyncio.run(rig.voice("Remind me to call Sam Friday at three."))
    (made,) = _active(pick)
    assert made["due_time"] == "15:00" and first.reply.startswith("Reminder set"), first.row()
    second = asyncio.run(rig.voice("No, four."))
    row = _exactly_one_friday_four(pick)
    assert row["id"] == made["id"] and second.reply.endswith("at 4 pm.") and second.stage == "voice:reminder_correct", second.row()
    assert not second.brain_reached and not first.brain_reached


def test_voice_command_end_to_end_flag_off_no_four_is_not_an_edit(pick, monkeypatch):
    """Control: the same two turns with the flag off - "No, four." edits nothing (main's lane)."""
    import database
    import db_pool
    from tests.lane_parity_rig import Rig

    rig = Rig(user=A).install(monkeypatch, flags={"ZOE_REMINDER_CORRECTION": "0"})

    @contextlib.asynccontextmanager
    async def _ctx(*_a, **_k):
        yield pick.db
    for mod in (database, db_pool):
        monkeypatch.setattr(mod, "get_db_ctx", _ctx, raising=False)
    asyncio.run(rig.voice("Remind me to call Sam Friday at three."))
    before = _active(pick)
    second = asyncio.run(rig.voice("No, four."))
    assert second.stage != "voice:reminder_correct" and _active(pick) == before


_SETTLED_GATE = "_is_settled_on_question(message_for_processing) and _settled_on_enabled()"


def _run_settled_gate(chat, message, monkeypatch, gate=_SETTLED_GATE, flag_on=False):
    """Evaluate the chat fast-tier gate exactly as written at the call sites, counting flag reads and import statements.
    The flag read is a stub answering ``flag_on`` (typed_env's own internals are the one read, not the gate's cost)."""
    import builtins

    reads, imports = [], []
    real_import = builtins.__import__
    monkeypatch.setattr(chat, "_typed_flag", lambda name, *a, **k: reads.append(name) or flag_on)
    with monkeypatch.context() as m:
        m.setattr(builtins, "__import__", lambda name, *a, **k: imports.append(name) or real_import(name, *a, **k))
        imports.clear()                                   # only the gate's own imports count
        got = eval(gate, vars(chat), {"message_for_processing": message})  # noqa: S307 - the call sites' own expression
    return bool(got), reads, imports


def test_flag_off_chat_turn_matches_the_shape_before_anything_else(monkeypatch):
    """Review (Codex, #3006): a chat turn not shaped like "what did we settle on" pays nothing for this feature (no flag read,
    no import, no await); a shaped turn with the flag off pays the one flag read. Both fast-tier call sites use the same gate."""
    import inspect
    from routers import chat

    src = inspect.getsource(chat)
    assert src.count(f"(await _settled_on(message_for_processing, user) if {_SETTLED_GATE} else None)") == 2
    assert src.count("await _settled_on(") == 2          # no ungated call left

    # The real read the stub below stands in for: off by default, on when set.
    monkeypatch.delenv("ZOE_REMINDER_CORRECTION", raising=False)
    assert chat._settled_on_enabled() is False
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "1")
    assert chat._settled_on_enabled() is True

    assert _run_settled_gate(chat, "what did we have for dinner", monkeypatch) == (False, [], [])
    assert _run_settled_gate(chat, "What did we settle on?", monkeypatch) == (False, ["ZOE_REMINDER_CORRECTION"], [])
    assert _run_settled_gate(chat, "what did we have for dinner", monkeypatch, flag_on=True) == (False, [], [])
    assert _run_settled_gate(chat, "What did we settle on?", monkeypatch, flag_on=True)[0] is True

    # Negative control: the old order (flag first) reads the flag on every turn, and this harness sees it.
    flag_first = "_settled_on_enabled() and _is_settled_on_question(message_for_processing)"
    assert _run_settled_gate(chat, "what did we have for dinner", monkeypatch, gate=flag_first)[1] == ["ZOE_REMINDER_CORRECTION"]

    # Negative control for the import counter: a function-local import is seen.
    assert _run_settled_gate(chat, "x", monkeypatch, gate="__import__('types') and False")[2] == ["types"]


# ---- real panel transcripts (invented content): "on Friday", no comma, digit with a full stop ------------------------------------

_PANEL_A = "Remind me to call Sam on Friday at three"
_PANEL_B = "No four."
_PANEL_C = "Remind me to call Sam on Friday at 3."


@pytest.mark.parametrize("said", [_PANEL_A, _PANEL_C])
def test_panel_transcript_create_stores_friday_three_pm(pick, said):
    name, reply = Panel().say(said)
    assert name == "reminder_create" and reply.startswith("Reminder set"), reply
    rows = _active(pick)
    assert [(r["title"], r["due_date"], r["due_time"]) for r in rows] == [("call Sam", _friday(), "15:00")], rows


def test_panel_transcript_no_four_without_a_comma_edits_the_same_reminder(pick):
    panel = Panel()
    panel.say(_PANEL_A)
    (made,) = _active(pick)
    name, _ = panel.say(_PANEL_B)
    assert name == "reminder_correct"
    assert _exactly_one_friday_four(pick)["id"] == made["id"]


def test_panel_transcript_no_four_flag_off_edits_nothing(pick, monkeypatch):
    panel = Panel()
    panel.say(_PANEL_A)
    monkeypatch.setenv("ZOE_REMINDER_CORRECTION", "0")
    before = _active(pick)
    name, _ = panel.say(_PANEL_B)
    assert name != "reminder_correct" and _active(pick) == before
