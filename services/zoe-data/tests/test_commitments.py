"""The commitment tracker (``commitments.py``, migration 0044; ``ZOE_COMMITMENTS`` = off | shadow | enforce, default shadow).

Zoe's OWN reply makes a timed promise ("I'll remind you at 5", "I'll check back tomorrow about the dentist"); a row is recorded; at the
due time a deterministic check says it was kept, or she makes it now, or she owns it up ONCE in the pull queue. Groups, each with a
break-the-fix control (the ``test_control_*`` tests and the flag arms; each was run red before commit - see the PR):

  extraction    cue + time in ONE sentence of Zoe's reply; offers, conditions, questions, negations and time-less sentences are not promises
  user words    a promise-shaped USER turn records nothing, whatever Zoe replied
  walls         off the record, distress, guests: nothing recorded; a normal turn beside them is (the control)
  recording     shadow records and acts on nothing; off records nothing; recording is idempotent per reply
  due check     kept (a reminder exists, however it was made) / fulfilled late / owned up once / the pull delivers it once
  check-back    armed in the pull queue held until due; delivered once; "never asked" is void, not a breach
  language      the cue words are DATA (no English literal in the code); Spanish works from its file alone
  wiring        brain_dispatch records from the reply stream with the tool names; the selector leaves the candidate alone

Synthetic data only. The DB edge is a real SQLite file built by migrations 0033 + 0036 + 0041 + 0044 behind ``db_compat``.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.ci_safe

import ast
import asyncio
import contextlib
import importlib.util
import json
import logging
import sqlite3
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import commitments as cm
import db_compat
import memory_provenance as mp
import user_erase_gate as erase_gate
from db_pool import _Cursor, _ExecResult
from proactive import lines, pull
from proactive import selector as sel
from zoneinfo import ZoneInfo

SVC = Path(__file__).resolve().parents[1]
UTC = timezone.utc
UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2026, 10, 10, 6, 0, tzinfo=UTC)         # Sat 14:00 Perth; the household clock is UTC in these tests
MEMBER, OTHER = "member-a", "member-b"
PROMISE_5 = "Sure, I'll remind you at 5 about the dentist."
DUE_5 = datetime(2026, 10, 10, 17, 0, tzinfo=UTC)


class _Sqlite:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        async def _run():
            await asyncio.sleep(0)
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            self.conn.commit()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    async def commit(self):
        self.conn.commit()

    def rows(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()


def _migrate(engine, fname):
    spec = importlib.util.spec_from_file_location("mig_" + fname[:4], SVC / "alembic/versions" / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


@pytest.fixture
def env(monkeypatch, tmp_path):
    path = str(tmp_path / "zoe.db")
    engine = sa.create_engine(f"sqlite:///{path}")
    for name in ("0033_proactive_candidates.py", "0036_proactive_deliveries.py", "0041_proactive_ledger_lines.py",
                 "0044_reply_sources_commitments.py"):
        _migrate(engine, name)
    db = _Sqlite(path)
    db.conn.execute(
        "CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT, title TEXT, description TEXT, reminder_type TEXT, category TEXT, "
        "priority TEXT, due_date TEXT, due_time TEXT, recurring_pattern TEXT, is_active INTEGER DEFAULT 1, acknowledged INTEGER DEFAULT 0, "
        "snoozed_until TEXT, visibility TEXT, deleted INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT, schedule_pending INTEGER NOT NULL DEFAULT 1)")
    db.conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, role TEXT, name TEXT)")        # create_reminder_record ensures the member's row
    db.conn.execute("CREATE TABLE proactive_pending (id TEXT, trigger_type TEXT, item_id TEXT)")
    db.conn.execute("CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT, type TEXT, title TEXT, message TEXT, data TEXT, "
                    "delivered INTEGER DEFAULT 0, created_at TEXT)")
    db.conn.execute("CREATE TABLE IF NOT EXISTS proactive_scheduled (id TEXT, item_id TEXT, fired INTEGER DEFAULT 0, send_at TEXT)")   # schedule_due_reminder's idempotency read
    db.conn.create_function("NOW", 0, lambda: NOW.strftime("%Y-%m-%d %H:%M:%S+00"))      # reminder_service's notification row
    db.conn.commit()
    import proactive.triggers.reminder_scan as reminder_scan
    monkeypatch.setattr(reminder_scan, "_ZOE_TZ", UTC_ZONE)         # read from the environment at first import: pin it to this clock

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    for key in (cm.ENV, "ZOE_PULL_NOT_PUSH", "ZOE_DELIVERY_LEDGER", "ZOE_PROACTIVE_LEDGER", "ZOE_RESTRAINT", "ZOE_MEMORY_PROVENANCE_ANSWERS",
                "ZOE_BRIEF_ON_FIRST_TURN", "ZOE_SYNTHETIC_USER_ALLOWLIST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "1")
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")
    monkeypatch.setenv("ZOE_RESTRAINT", "off")
    sel._reset_state()
    lines._reset_state()
    state = {"now": NOW, "db": db, "scheduled": []}
    monkeypatch.setattr(pull, "_now", lambda: state["now"])
    monkeypatch.setattr(lines, "_now", lambda: state["now"])
    monkeypatch.setattr(sel, "_now", lambda: state["now"])

    async def fake_schedule(user_id, message, send_at, item_id=""):
        state["scheduled"].append((user_id, message, item_id))
        return "x"

    import proactive.triggers.reminders as trig
    monkeypatch.setattr(trig, "schedule_reminder", fake_schedule)
    mp.reset()
    erase_gate.reset()
    monkeypatch.setattr(cm, "_pending", set())          # module globals through monkeypatch: restored after the test, never leaked
    monkeypatch.setattr(cm, "_last_purge", 0.0)
    yield state
    sel._reset_state()
    lines._reset_state()
    mp.reset()


@pytest.fixture(autouse=True)
def _household_is_utc(monkeypatch):
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")       # the pure extraction tests too: "5" means 17:00 UTC here


def run(coro):
    return asyncio.run(coro)


def rows(env, sql="SELECT * FROM commitments ORDER BY due_at"):
    return env["db"].rows(sql)


def promise(env, reply=PROMISE_5, *, user=MEMBER, session="s1", message="remind me later", tools=(), reply_id="r1", at=None):
    """Zoe's reply ended: the hook records its promises (background task awaited)."""
    async def go():
        mp.note_user_turn(user, message, session)
        mp.claim_turn(user, message)
        ok = cm.schedule_record(user, session, reply_id, reply, message, tools, now=at or NOW)
        await cm.flush()
        return ok
    return run(go())


def reminder(env, *, user=MEMBER, due_date="2026-10-10", due_time="17:00", created=None, deleted=0, ack=0, title="Dentist"):
    created = created or NOW
    env["db"].conn.execute(
        "INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted, created_at) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (f"rem{env['db'].conn.execute('SELECT COUNT(*) FROM reminders').fetchone()[0]}", user, title, due_date, due_time, ack, deleted,
         created.strftime("%Y-%m-%d %H:%M:%S.123456+00")))
    env["db"].conn.commit()


def sweep(at):
    return run(cm.sweep(now=at))


def lines_of(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("COMMITMENT")]


# ── extraction (pure) ────────────────────────────────────────────────────────

def ex(reply, now=NOW):
    return cm.extract(reply, now=now)


@pytest.mark.parametrize("reply,kind,due,about", [
    ("Sure, I'll remind you at 5 about the dentist.", "remind", datetime(2026, 10, 10, 17, 0, tzinfo=UTC), "about the dentist"),
    ("I'll check back tomorrow about the dentist.", "check_back", datetime(2026, 10, 11, 9, 0, tzinfo=UTC), "about the dentist"),
    ("Don't worry, I'll remind you at 5 to call your mum.", "remind", DUE_5, "to call your mum"),
    ("I'll remind you in 20 minutes.", "remind", datetime(2026, 10, 10, 6, 20, tzinfo=UTC), ""),
    ("I will remind you tomorrow morning about the school pickup.", "remind", datetime(2026, 10, 11, 9, 0, tzinfo=UTC),
     "about the school pickup"),
    ("I'll remind you on Friday at 9am to book the vet.", "remind", datetime(2026, 10, 16, 9, 0, tzinfo=UTC), "to book the vet"),
    ("I'll ping you at 5 p.m. tomorrow about swimming.", "remind", datetime(2026, 10, 11, 17, 0, tzinfo=UTC), "about swimming"),
    ("I'm going to follow up on Monday.", "check_back", datetime(2026, 10, 12, 9, 0, tzinfo=UTC), ""),
    ("I’ll remind you at noon tomorrow.", "remind", datetime(2026, 10, 11, 12, 0, tzinfo=UTC), ""),
    ("I'll set a reminder for tonight at 8.", "remind", datetime(2026, 10, 10, 20, 0, tzinfo=UTC), ""),
])
def test_a_timed_first_person_future_promise_is_extracted(reply, kind, due, about):
    got = ex(reply)
    assert [(p.kind, p.due, p.about) for p in got] == [(kind, due, about)], reply


@pytest.mark.parametrize("reply", [
    "Let me know and I'll add it.",                                 # the owner's example: not a timed promise
    "Want me to remind you at 5?",                                  # a question
    "If you like, I'll remind you at 5.",                           # a condition
    "I can remind you at 5.",                                       # an offer
    "Once you tell me the time I'll remind you.",                   # a condition and no time
    "I'll remind you.",                                             # a cue and no time
    "I won't remind you at 5.",                                     # negated
    "I'll not check back tomorrow.",                                # negated
    "I'll remind you not to forget your keys at 5.",                # a negation inside the cue's own clause
    "I reminded you at 5 yesterday.",                               # past
    "The meeting is at 5 tomorrow.",                                # a time and no cue
    "You asked me to remind you at 5.",                             # her words about the USER's ask, not her promise
    "Happy to remind you at 5 if that helps.",
    "I'll remind you at 25 o'clock.",                               # no such time
    "I'll remind you in 3 months.",                                 # a unit the data does not know
    "",
])
def test_an_offer_a_condition_a_question_a_negation_or_a_time_less_sentence_is_not_a_promise(reply):
    assert ex(reply) == [], reply


def test_a_promise_in_the_past_is_not_tracked():
    assert ex("I'll remind you this morning about the bins.", now=datetime(2026, 10, 10, 14, 0, tzinfo=UTC)) == []
    assert ex("I'll remind you at 5 today.", now=datetime(2026, 10, 10, 19, 0, tzinfo=UTC)) == []


def test_an_ambiguous_clock_picks_the_next_future_one():
    # "at 5" said at 06:00 is 17:00 today only if 05:00 has passed - it has
    assert ex("I'll remind you at 5.", now=datetime(2026, 10, 10, 6, 0, tzinfo=UTC))[0].due == DUE_5
    assert ex("I'll remind you at 5.", now=datetime(2026, 10, 10, 3, 0, tzinfo=UTC))[0].due == datetime(2026, 10, 10, 5, 0, tzinfo=UTC)


def test_the_household_timezone_decides_what_5_means(monkeypatch):
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    got = ex("I'll remind you at 5pm.", now=datetime(2026, 10, 10, 2, 0, tzinfo=UTC))[0]
    assert got.due == datetime(2026, 10, 10, 9, 0, tzinfo=UTC)          # 17:00 Perth (UTC+8)


def test_at_most_three_promises_per_reply_and_duplicates_collapse():
    got = ex("I'll remind you at 5. I'll remind you at 5. I'll check back tomorrow. I'll check back on Monday. I'll remind you at 9pm.")
    assert len(got) == 3 and len({(p.kind, p.due) for p in got}) == 3


def test_spanish_comes_from_its_data_file_alone():
    got = ex("Te recordaré mañana por la mañana sobre el dentista.")
    assert [(p.kind, p.lang, p.about, p.due) for p in got] == [("remind", "es", "sobre el dentista", datetime(2026, 10, 11, 9, 0, tzinfo=UTC))]
    assert ex("Si quieres, te recordaré a las 5.") == []                                            # a condition
    assert ex("Volveré a preguntarte mañana.")[0].kind == "check_back"


def test_a_language_without_a_commitments_section_contributes_nothing():
    assert cm._lex("fr") is None and ex("Je te rappellerai à 17 heures.") == []


def test_no_english_cue_word_is_in_the_code():
    """The words are data (lexicons_data/<lang>.json "commitments"): no string constant in the module holds a promise cue or a time word."""
    tree = ast.parse((SVC / "commitments.py").read_text())
    consts = [n.value.lower() for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    # docstrings and the log/SQL strings aside, none of these may appear as code data
    needles = ("remind you", "check back", "tomorrow", "tonight", "this morning", "o'clock", "afternoon", "follow up", "let me know")
    doc_nodes = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                 and n.body and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}
    bad = [c for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc_nodes
           for c in [n.value.lower()] if any(w in c for w in needles)]
    assert bad == [], bad
    assert consts      # (the walk found strings at all)


# ── the user's words are never a promise ─────────────────────────────────────

@pytest.mark.parametrize("user_turn", ["Remind me at 5 about the dentist", "I'll remind you at 5 about the dentist",
                                       "I'll check back tomorrow about the dentist", "please remind me tomorrow morning"])
def test_a_promise_shaped_user_turn_records_nothing_when_zoe_replies_without_a_promise(env, user_turn):
    assert promise(env, "Okay, noted.", message=user_turn) is False
    assert rows(env) == []


def test_extract_is_only_ever_given_the_reply_so_a_user_sentence_cannot_reach_it():
    import inspect
    assert list(inspect.signature(cm.extract).parameters) == ["reply", "now"]
    assert "message" not in inspect.getsource(cm.extract) and "user_turn" not in inspect.getsource(cm.extract)


def test_the_user_turn_is_read_only_by_the_walls_never_for_a_promise(env, monkeypatch):
    """Even a user turn that is nothing but a promise cannot be recorded: the recorder receives the user's turn for the off-record /
    distress walls and nothing else (break-the-fix: feed it the user turn AS the reply and a row appears - so the separation is what holds)."""
    assert promise(env, "Okay.", message="I'll remind you at 5 about the dentist") is False and rows(env) == []
    assert promise(env, "I'll remind you at 5 about the dentist", message="x") is True and len(rows(env)) == 1


# ── walls ────────────────────────────────────────────────────────────────────

def test_an_off_the_record_turn_records_no_promise_and_a_normal_turn_does(env, caplog):
    caplog.set_level(logging.INFO)
    assert promise(env, PROMISE_5, message="Off the record: I have a dentist appointment for my bad tooth") is False
    assert rows(env) == []
    assert any("event=skipped reason=off_record" in m for m in lines_of(caplog))
    assert promise(env, PROMISE_5, message="Remind me about the dentist later", session="s2", reply_id="r2") is True     # the control
    assert len(rows(env)) == 1


def test_a_bare_off_the_record_cue_arms_the_next_turn_and_its_promise_is_not_recorded(env):
    mp.note_user_turn(MEMBER, "off the record", "s1")
    assert mp.claim_turn(MEMBER, "off the record") is False
    assert promise(env, PROMISE_5, message="I have a dentist appointment about my tooth") is False
    assert rows(env) == []


def test_a_distress_turn_records_no_promise(env):
    assert promise(env, "I'm here with you. I'll check back tomorrow.", message="I want to die") is False
    assert rows(env) == []


@pytest.mark.parametrize("guest", ["guest", "voice-guest", "anonymous", "guest-ab12", ""])
def test_a_guest_records_no_promise(env, guest):
    assert promise(env, PROMISE_5, user=guest) is False
    assert rows(env) == []


def test_control_without_the_off_record_wall_the_promise_is_recorded(env, monkeypatch):
    monkeypatch.setattr(mp, "is_off_record", lambda *a, **k: False)
    monkeypatch.setattr(mp, "reply_is_off_record", lambda *a, **k: False)
    assert promise(env, PROMISE_5, message="Off the record: I have a dentist appointment for my bad tooth") is True
    assert len(rows(env)) == 1


# ── recording ────────────────────────────────────────────────────────────────

def test_shadow_is_the_default_records_and_logs_without_words(env, caplog):
    caplog.set_level(logging.INFO)
    assert cm.mode() == "shadow"
    assert promise(env, PROMISE_5, tools=("add_reminder",)) is True
    (r,) = rows(env)
    assert (r["kind"], r["due_at"], r["about"], r["status"], r["lang"], r["user_id"], r["session_id"]) == \
           ("remind", "2026-10-10T17:00:00Z", "about the dentist", "open", "en", MEMBER, "s1")
    assert json.loads(r["tools"]) == ["add_reminder"]
    got = lines_of(caplog)
    assert got and all("dentist" not in m and "remind you" not in m.lower() and "at 5" not in m for m in got)
    assert "event=recorded kind=remind lang=en" in got[0] and "tool=1" in got[0]


def test_off_records_nothing_and_a_flag_value_of_zero_is_off(env, monkeypatch):
    for v in ("off", "0", "false", "no"):
        monkeypatch.setenv(cm.ENV, v)
        assert cm.mode() == "off" and promise(env, PROMISE_5) is False
    assert rows(env) == [] and sweep(DUE_5 + timedelta(hours=1)) == {}


def test_a_garbled_flag_value_is_shadow_and_1_is_enforce(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enfroce")
    assert cm.mode() == "shadow"
    monkeypatch.setenv(cm.ENV, "1")
    assert cm.mode() == "enforce"


def test_recording_the_same_reply_twice_makes_one_row(env):
    promise(env)
    promise(env)
    assert len(rows(env)) == 1


def test_the_same_promise_in_another_conversation_is_its_own_row(env):
    promise(env, session="s1", reply_id="r1")
    promise(env, session="s2", reply_id="r2")
    assert len(rows(env)) == 2


def test_a_missing_table_costs_only_the_record(env):
    env["db"].conn.execute("DROP TABLE commitments")
    assert promise(env) is True          # scheduled; the failed insert is swallowed
    assert sweep(DUE_5 + timedelta(hours=1)) == {}


# ── the due-time check: remind ───────────────────────────────────────────────

def test_a_reminder_that_exists_means_the_promise_was_kept(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, tools=("add_reminder",))
    reminder(env)                                                      # made during the turn, due at 17:00
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"kept": 1}
    assert rows(env)[0]["status"] == "kept" and rows(env)[0]["resolution"] == "reminder_exists"
    assert rows(env, "SELECT * FROM proactive_candidates") == [] and env["scheduled"] == []


def test_a_reminder_made_by_someone_else_or_for_another_time_does_not_count(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    reminder(env, user=OTHER)                                          # another member's
    reminder(env, due_time="21:00")                                    # the wrong time
    reminder(env, created=NOW - timedelta(days=2))                     # made long before the promise
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"fulfilled": 1}


def test_a_reminder_the_member_deleted_or_acknowledged_still_counts_as_kept(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    reminder(env, deleted=1)
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"kept": 1}
    promise(env, "I'll remind you at 7pm.", session="s2", reply_id="r2")
    reminder(env, due_time="19:00", ack=1)
    assert sweep(datetime(2026, 10, 10, 19, 2, tzinfo=UTC)) == {"kept": 1}


def test_a_missed_reminder_is_made_late_through_the_reminder_path(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, tools=())                                             # she said it and called no tool
    late = DUE_5 + timedelta(minutes=3)
    assert sweep(late) == {"fulfilled": 1}
    (made,) = rows(env, "SELECT * FROM reminders")
    assert made["title"] == "The dentist" and made["user_id"] == MEMBER and made["is_active"] == 1 and made["deleted"] == 0
    assert made["due_date"] == "2026-10-10" and made["due_time"] == "17:04"
    assert env["scheduled"] == [(MEMBER, "The dentist", made["id"])]
    r = rows(env)[0]
    assert (r["status"], r["resolution"], r["reminder_id"]) == ("fulfilled", "reminder_made_late", made["id"])
    assert sweep(late + timedelta(minutes=5)) == {}                    # once
    assert len(rows(env, "SELECT * FROM reminders")) == 1
    assert all("dentist" not in m.lower() for m in lines_of(caplog))


def test_a_stale_miss_is_owned_up_once_in_the_pull_and_never_pushed(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    stale = DUE_5 + timedelta(hours=3)                                 # past the fulfil grace: making it now would be noise
    assert sweep(stale) == {"owned": 1}
    assert rows(env, "SELECT * FROM reminders") == [] and env["scheduled"] == []
    (c,) = rows(env, "SELECT * FROM proactive_candidates")
    assert (c["kind"], c["user_id"], c["cooldown_until"]) == ("commitment", MEMBER, None)
    assert c["text"] == "I said I'd remind you about the dentist and didn't - want me to now?"
    assert rows(env)[0]["status"] == "owned"
    env["now"] = stale + timedelta(minutes=1)
    res = run(pull.pull(MEMBER, "s9", channel="chat", now=env["now"]))
    assert res.delivered == 1 and res.reply == "I said I'd remind you about the dentist and didn't - want me to now?"
    again = run(pull.pull(MEMBER, "s9", channel="chat", now=env["now"] + timedelta(minutes=1)))
    assert again.reply == pull.EMPTY_REPLY                             # said ONCE
    assert sweep(stale + timedelta(minutes=10)) == {"surfaced": 1}
    assert rows(env)[0]["status"] == "surfaced"
    assert sweep(stale + timedelta(hours=1)) == {}


def test_a_miss_with_no_subject_is_owned_up_not_guessed(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll remind you at 5.")
    assert sweep(DUE_5 + timedelta(minutes=3)) == {"owned": 1}         # in grace, but nothing to title a reminder with
    assert rows(env, "SELECT text FROM proactive_candidates")[0]["text"] == "I said I'd remind you and didn't - want me to now?"


def test_shadow_checks_and_logs_but_makes_nothing(env, caplog):
    caplog.set_level(logging.INFO)
    promise(env)
    assert cm.mode() == "shadow"
    assert sweep(DUE_5 + timedelta(minutes=3)) == {"would_fulfil": 1}
    assert rows(env)[0]["status"] == "missed" and rows(env)[0]["resolution"] == "shadow:would_fulfil"
    assert rows(env, "SELECT * FROM reminders") == [] and rows(env, "SELECT * FROM proactive_candidates") == []
    assert env["scheduled"] == []
    assert any("event=check kind=remind verdict=would_fulfil" in m for m in lines_of(caplog))
    promise(env, "I'll remind you at 9pm about the bins.", session="s2", reply_id="r2")
    assert sweep(datetime(2026, 10, 10, 23, 0, tzinfo=UTC)) == {"would_ownup": 1}


def test_a_promise_is_not_checked_before_it_is_due(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    assert sweep(DUE_5 - timedelta(minutes=1)) == {} and rows(env)[0]["status"] == "open"


def test_two_sweeps_at_once_act_once(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)

    async def both():
        return await asyncio.gather(cm.sweep(now=DUE_5 + timedelta(minutes=3)), cm.sweep(now=DUE_5 + timedelta(minutes=3)))
    a, b = run(both())
    assert (a.get("fulfilled", 0) + b.get("fulfilled", 0)) == 1 and len(rows(env, "SELECT * FROM reminders")) == 1


def test_control_without_the_due_check_the_broken_promise_goes_unnoticed(env, monkeypatch):
    """Break-the-fix: stub the check and nothing is fulfilled or owned up - which is exactly the pre-0044 behaviour."""
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)

    async def blind(*a, **k):
        return ""
    monkeypatch.setattr(cm, "_check_remind", blind)
    assert sweep(DUE_5 + timedelta(minutes=3)) == {}
    assert rows(env)[0]["status"] == "open" and rows(env, "SELECT * FROM reminders") == [] \
        and rows(env, "SELECT * FROM proactive_candidates") == []


# ── the due-time check: check back ───────────────────────────────────────────

def test_a_check_back_is_armed_in_the_pull_queue_held_until_due_and_delivered_once(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll check back tomorrow about the dentist.")
    due = datetime(2026, 10, 11, 9, 0, tzinfo=UTC)
    (c,) = rows(env, "SELECT * FROM proactive_candidates")
    assert c["kind"] == "commitment" and c["cooldown_until"] == "2026-10-11T09:00:00Z"
    assert c["text"] == "I said I'd check back with you about the dentist - how's it going?"
    early = run(pull.pull(MEMBER, "s9", channel="chat", now=NOW + timedelta(hours=1)))
    assert early.reply == pull.EMPTY_REPLY                             # not before she said she would
    env["now"] = due + timedelta(minutes=30)
    got = run(pull.pull(MEMBER, "s9", channel="chat", now=env["now"]))
    assert got.delivered == 1 and "check back with you about the dentist" in got.reply
    assert sweep(due + timedelta(minutes=35)) == {"kept": 1} and rows(env)[0]["resolution"] == "pulled"
    assert run(pull.pull(MEMBER, "s9", channel="chat", now=due + timedelta(minutes=40))).reply == pull.EMPTY_REPLY


def test_a_check_back_nobody_asked_for_closes_void_after_the_patience_window(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll check back tomorrow about the dentist.")
    due = datetime(2026, 10, 11, 9, 0, tzinfo=UTC)
    assert sweep(due + timedelta(hours=1)) == {}                       # still waiting to be asked
    assert rows(env)[0]["status"] == "open"
    assert sweep(due + timedelta(seconds=cm.CHECKBACK_PATIENCE_S + 600)) == {"void": 1}
    assert (rows(env)[0]["status"], rows(env)[0]["resolution"]) == ("void", "never_asked")
    assert rows(env, "SELECT expires_at FROM proactive_candidates")[0]["expires_at"] <= "2026-10-12T09:11:00Z"


def test_shadow_does_not_arm_a_check_back(env):
    promise(env, "I'll check back tomorrow about the dentist.")
    assert rows(env, "SELECT * FROM proactive_candidates") == []
    assert sweep(datetime(2026, 10, 11, 10, 0, tzinfo=UTC)) == {"would_arm": 1}


def test_the_commitment_candidate_is_left_alone_by_the_nightly_selector_and_the_raise(env, monkeypatch):
    """The nightly pass expires every candidate it did not re-select; a commitment candidate is not its to expire, and the brain
    never raises it in its own words (the pull delivers Zoe's stored sentence)."""
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll check back tomorrow about the dentist.")
    env["db"].conn.execute("CREATE TABLE open_loops (id INTEGER PRIMARY KEY, user_id TEXT, loop_text TEXT, context TEXT, follow_up_hint TEXT, "
                           "emotional_weight INTEGER, created_at TEXT, follow_up_after TEXT, resolved BOOLEAN DEFAULT FALSE, resolved_at TEXT)")
    env["db"].conn.execute("CREATE TABLE events (id TEXT, user_id TEXT, title TEXT, start_date TEXT, start_time TEXT, deleted INTEGER DEFAULT 0, end_date TEXT, recurring TEXT, rrule TEXT, rdates TEXT, recurrence_id TEXT)")
    import memory_service

    class _Mem:
        async def load_recent_for_prompt(self, user_id, **kw):
            return []
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _Mem())
    env["now"] = NOW + timedelta(hours=2)
    run(sel.select_for_user(MEMBER, now=env["now"]))
    (c,) = rows(env, "SELECT expires_at FROM proactive_candidates")
    assert c["expires_at"] > "2026-10-11T09:00:00Z"                    # not expired by the nightly pass
    assert run(sel._load(MEMBER)) == []                                # and not in the raise path's rows


def test_control_the_nightly_pass_would_expire_an_unexempted_candidate(env):
    """Break-the-fix: a candidate of any OTHER kind that the nightly pass did not re-select IS expired by the same statement."""
    stamp = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    env["db"].conn.execute(
        "INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, salience, expires_at, created_at, updated_at) "
        "VALUES ('x', ?, 'open_loop', 'open_loops:1', 't', 0.5, '2030-01-01T00:00:00Z', ?, '2026-10-09T00:00:00Z')", (MEMBER, stamp))
    env["db"].conn.execute(
        "INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, salience, expires_at, created_at, updated_at) "
        "VALUES ('y', ?, 'commitment', 'commitments:1', 't', 0.5, '2030-01-01T00:00:00Z', ?, '2026-10-09T00:00:00Z')", (MEMBER, stamp))
    env["db"].conn.commit()
    import re
    src = (SVC / "proactive/selector.py").read_text()
    stmt = re.search(r'"UPDATE proactive_candidates SET expires_at = \? WHERE user_id = \? AND updated_at < \? "\s*"AND expires_at > \? AND kind <> \'commitment\'"', src)
    assert stmt, "the nightly expiry no longer exempts commitments"
    env["db"].conn.execute("UPDATE proactive_candidates SET expires_at = ? WHERE user_id = ? AND updated_at < ? AND expires_at > ? "
                           "AND kind <> 'commitment'", (stamp, MEMBER, stamp, stamp))
    left = {r["id"]: r["expires_at"] for r in rows(env, "SELECT id, expires_at FROM proactive_candidates")}
    assert left["x"] == stamp and left["y"] == "2030-01-01T00:00:00Z"


# ── forgetting, wiring, retention ────────────────────────────────────────────

def test_forgetting_a_person_drops_the_promises_that_name_them(env):
    import memory_forget_cascade as fc
    promise(env, "I'll remind you at 5 to call Marisol.")
    promise(env, "I'll remind you at 9pm about the bins.", session="s2", reply_id="r2")
    assert len(rows(env)) == 2
    assert run(cm.erase_entity(MEMBER, fc._name_re("Marisol"))) == 1
    assert [r["about"] for r in rows(env)] == ["about the bins"]


def test_closed_rows_are_purged_after_the_retention_and_open_ones_never(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    monkeypatch.setattr(cm, "RETENTION_S", 3600)
    promise(env)
    reminder(env)
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"kept": 1}
    promise(env, "I'll remind you on Friday at 9am about the bins.", session="s2", reply_id="r2")      # still open, due in 6 days
    monkeypatch.setattr(cm, "_last_purge", 0.0)
    sweep(DUE_5 + timedelta(hours=2))
    assert [(r["about"], r["status"]) for r in rows(env)] == [("about the bins", "open")]


def test_brain_dispatch_records_from_the_reply_stream_with_the_tool_names(env):
    import brain_dispatch

    async def inner():
        yield '__TOOL__:{"phase": "start", "id": "a", "name": "add_reminder"}'
        yield "Sure, I'll remind you "
        yield "at 5 about the dentist."

    async def go():
        mp.note_user_turn(MEMBER, "remind me at five about the dentist", "s1")
        out = [d async for d in brain_dispatch._provenance_tracked_stream(inner(), "remind me at five about the dentist", "s1", MEMBER)]
        await cm.flush()
        return out
    out = run(go())
    assert out[1:] == ["Sure, I'll remind you ", "at 5 about the dentist."]
    (r,) = rows(env)
    assert json.loads(r["tools"]) == ["add_reminder"] and r["kind"] == "remind" and r["about"] == "about the dentist"


def test_the_stream_is_the_very_object_when_both_bookkeepers_are_off(env, monkeypatch):
    import brain_dispatch

    async def s():
        yield "hi"
    monkeypatch.setenv(cm.ENV, "off")
    monkeypatch.setenv("ZOE_MEMORY_PROVENANCE_ANSWERS", "0")
    stream = s()
    assert brain_dispatch._provenance_tracked_stream(stream, "hi", "s1", MEMBER) is stream


def test_control_without_the_guards_an_offer_or_a_condition_becomes_a_promise(monkeypatch):
    """Break-the-fix (in the test): empty the lexicon's guards and the offers the extraction tests refuse ARE recorded."""
    import dataclasses
    real = cm._lex
    monkeypatch.setattr(cm, "_lex", lambda lang: (lambda lx: dataclasses.replace(lx, guards=()) if lx else None)(real(lang)))
    assert ex("If you like, I'll remind you at 5.") != [] and ex("Let me know and I'll remind you at 5.") != []


def test_control_without_the_negators_a_refusal_becomes_a_promise(monkeypatch):
    import dataclasses
    real = cm._lex
    monkeypatch.setattr(cm, "_lex", lambda lang: (lambda lx: dataclasses.replace(lx, negators=()) if lx else None)(real(lang)))
    assert ex("I'll remind you not to forget your keys at 5.") != []        # with the negators this is refused (the negative list below)


def test_control_a_user_sentence_handed_to_the_extractor_is_a_promise(env):
    """The separation is what holds: handed the user's words as if they were Zoe's reply, the same extractor records them."""
    assert [p.kind for p in cm.extract("I'll remind you at 5 about the dentist", now=NOW)] == ["remind"]


def test_control_without_the_wall_a_distress_turn_records_its_promise(env, monkeypatch):
    monkeypatch.setattr(mp, "_distress", lambda text: False)
    monkeypatch.setattr(mp, "is_off_record", lambda *a, **k: False)
    monkeypatch.setattr(mp, "reply_is_off_record", lambda *a, **k: False)
    assert promise(env, "I'm here with you. I'll check back tomorrow.", message="I want to die") is True


def test_a_brain_fallback_reply_promises_nothing(env):
    import brain_dispatch
    from zoe_flue_client import _FALLBACK_TEXT
    brain_dispatch._provenance_commit(MEMBER, _FALLBACK_TEXT, "hi", "s1", (0, 0.0), ())
    assert rows(env) == []


# ── review round 1 (Greptile on #1981): each test fails when its fix is reverted ─────────────────

def _first_connection_waits(monkeypatch):
    """``get_compat_db`` whose FIRST caller waits on a gate before it is handed a connection (a pool under load); every later caller
    passes at once. Returns the gate."""
    real = db_compat.get_compat_db
    state = {"calls": 0, "gate": None}

    @contextlib.asynccontextmanager
    async def slow():
        state["calls"] += 1
        if state["calls"] == 1:
            await state["gate"].wait()
        async with real() as db:
            yield db
    monkeypatch.setattr(db_compat, "get_compat_db", slow)
    return state


def test_forgetting_a_member_also_drops_their_queued_commitment_sentences(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll check back tomorrow about the dentist.")
    promise(env, "I'll check back tomorrow about the dentist.", user=OTHER, session="s2", reply_id="r2")
    assert len(rows(env, "SELECT * FROM proactive_candidates")) == 2
    assert run(cm.forget_user(MEMBER)) == 1
    assert [r["user_id"] for r in rows(env, "SELECT user_id FROM proactive_candidates")] == [OTHER]      # the control: not everyone's
    assert [r["user_id"] for r in rows(env)] == [OTHER]
    after_due = datetime(2026, 10, 11, 10, 0, tzinfo=UTC)
    assert run(pull.pull(MEMBER, "s9", channel="chat", now=after_due)).reply == pull.EMPTY_REPLY
    assert "dentist" in run(pull.pull(OTHER, "s9", channel="chat", now=after_due)).reply


def test_a_recording_waiting_for_a_connection_does_not_land_after_the_member_was_erased(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    state = _first_connection_waits(monkeypatch)

    async def go():
        state["gate"] = asyncio.Event()
        mp.note_user_turn(MEMBER, "remind me later", "s1")
        mp.claim_turn(MEMBER, "remind me later")
        assert cm.schedule_record(MEMBER, "s1", "r1", "I'll check back tomorrow about the dentist.", "remind me later", (), now=NOW)
        await asyncio.sleep(0)                       # the recording is now waiting for its connection
        erase = asyncio.ensure_future(cm.forget_user(MEMBER))
        await asyncio.sleep(0.01)
        assert not erase.done()                      # the erase queues behind the write in flight
        state["gate"].set()
        await asyncio.gather(erase, cm.flush())
    run(go())
    assert rows(env) == [] and rows(env, "SELECT * FROM proactive_candidates") == []


def test_a_recording_scheduled_before_an_erase_is_dropped_when_it_finally_runs(env):
    promises = ex(PROMISE_5)
    run(cm.forget_user(MEMBER))
    assert run(cm.record(MEMBER, "s1", "r1", promises, (), now=NOW, scheduled_at=0)) == 0      # scheduled in the world before the erase
    assert rows(env) == []
    assert run(cm.record(MEMBER, "s1", "r2", promises, (), now=NOW)) == 1                      # a reply AFTER the erase is a new conversation


def test_a_sweep_step_in_flight_when_the_member_is_erased_leaves_nothing_behind(env, monkeypatch):
    """The sweep claimed a promise and is arming its sentence; the erase cannot interleave: it waits for the step, then removes the lot
    (reverted: the erase runs in the middle and the candidate is inserted after it)."""
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    real_arm = cm._arm_candidate
    erase_tasks = []

    async def arm_while_erased(db, *a, **k):
        erase_tasks.append(asyncio.ensure_future(cm.forget_user(MEMBER)))
        await asyncio.sleep(0.02)                    # the erase gets every chance to run now
        return await real_arm(db, *a, **k)
    monkeypatch.setattr(cm, "_arm_candidate", arm_while_erased)

    async def go():
        got = await cm.sweep(now=DUE_5 + timedelta(hours=3))
        await asyncio.gather(*erase_tasks)
        return got
    assert run(go()) == {"owned": 1}
    assert rows(env) == [] and rows(env, "SELECT * FROM proactive_candidates") == []


def test_a_promise_whose_subject_was_forgotten_is_never_stored_or_acted_on(env, monkeypatch):
    import memory_tombstones
    monkeypatch.setenv(cm.ENV, "enforce")
    memory_tombstones.clear_all()
    promise(env, "I'll remind you at 5 to call Marisol.")
    promise(env, "I'll remind you at 9pm about the bins.", session="s2", reply_id="r2")
    memory_tombstones.add(MEMBER, "Marisol")                     # forgotten AFTER the promise was recorded
    try:
        assert sweep(DUE_5 + timedelta(minutes=3)) == {"forgotten": 1}
        assert [r["about"] for r in rows(env)] == ["about the bins"] and env["scheduled"] == []
        assert rows(env, "SELECT * FROM reminders") == [] and rows(env, "SELECT * FROM proactive_candidates") == []
        assert promise(env, "I'll remind you at 7pm to call Marisol.", session="s3", reply_id="r3") is True       # scheduled ...
        assert [r["about"] for r in rows(env)] == ["about the bins"]                                                 # ... but not stored
    finally:
        memory_tombstones.clear_all()


def test_the_forgotten_name_check_never_runs_while_a_connection_is_borrowed(env, monkeypatch):
    """The durable ledger borrows its own connection from the same pool: asked while a write connection is held, concurrent writers
    could fill the pool and wait on each other. Break it (ask inside the ``async with``) and this goes red."""
    import memory_forgotten
    monkeypatch.setenv(cm.ENV, "enforce")
    open_now = {"n": 0, "asked_while_open": 0, "asked": 0}
    real = db_compat.get_compat_db

    @contextlib.asynccontextmanager
    async def counted():
        open_now["n"] += 1
        try:
            async with real() as db:
                yield db
        finally:
            open_now["n"] -= 1

    async def matches(user_id, text, *, near=False):
        open_now["asked"] += 1
        open_now["asked_while_open"] += int(open_now["n"] > 0)
        return False

    monkeypatch.setattr(db_compat, "get_compat_db", counted)
    monkeypatch.setattr(memory_forgotten, "matches", matches)
    promise(env, "I'll remind you at 5 to call Marisol.")
    assert sweep(DUE_5 + timedelta(minutes=3))
    assert open_now["asked"] >= 2 and open_now["asked_while_open"] == 0


@pytest.mark.parametrize("verdict,stored", [("commit", 1), ("cancel", 0)])
def test_a_speculative_turn_saves_its_promise_only_when_it_commits(env, monkeypatch, verdict, stored):
    """A speculative voice turn whose verdict is a cancel is never heard: its promise must not be saved (enforce would later make a
    reminder or check-back the member never heard). Negative control: the 'commit' arm - the same flow with a commit saves it - and
    removing the ``defer_until_commit`` wrap turns the cancel arm red."""
    import voice_speculation as vs
    monkeypatch.setenv(cm.ENV, "enforce")

    async def go():
        gate = vs.open_gate(f"commit-{verdict}")
        token = vs.bind(gate)
        try:
            mp.note_user_turn(MEMBER, "remind me later", "s1")
            mp.claim_turn(MEMBER, "remind me later")
            assert cm.schedule_record(MEMBER, "s1", "r1", PROMISE_5, "remind me later", now=NOW) is True
        finally:
            vs.unbind(token)
        await asyncio.sleep(0.05)
        before = rows(env)                      # verdict still pending: nothing is saved yet
        gate.resolve(verdict)
        await cm.flush()
        await asyncio.sleep(0.05)
        vs.close_gate(gate)
        return before

    assert run(go()) == []
    assert len(rows(env)) == stored


@pytest.mark.parametrize("quiet", [True, False])
def test_the_slow_loop_checks_promises_in_quiet_hours_and_speaks_nothing(monkeypatch, quiet):
    """A promise due at 23:00 is checked at 23:00. Inside the quiet window the loop runs the bookkeeping sweep and NOTHING else: no
    trigger check (no database borrowed for triggers), no notification fired. Control: outside the window the same loop runs the
    triggers too (quiet=False), so the quiet arm is not passing because the loop does nothing."""
    import proactive.engine as engine
    calls = {"sweep": 0, "fired": 0, "triggers": 0}

    async def fake_sweep(*, now=None):
        calls["sweep"] += 1
        return {}

    async def fake_fire(**kw):
        calls["fired"] += 1

    class _Trigger:
        trigger_type = "t"

        async def check(self, db):
            calls["triggers"] += 1
            return [types.SimpleNamespace(user_id=MEMBER, message="hi", trigger_type="t", item_id="", context={})]

    @contextlib.asynccontextmanager
    async def fake_db():
        yield object()

    ticks = {"n": 0}

    async def one_tick(_s):
        ticks["n"] += 1
        if ticks["n"] > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(cm, "sweep", fake_sweep)
    monkeypatch.setattr(engine, "_is_in_quiet_hours", lambda now=None: quiet)
    monkeypatch.setattr(engine, "fire_notification", fake_fire)
    monkeypatch.setattr(engine, "_get_compat_db", fake_db)
    monkeypatch.setattr(engine, "_slow_triggers", [_Trigger()])
    monkeypatch.setattr(engine.asyncio, "sleep", one_tick)

    with pytest.raises(asyncio.CancelledError):
        run(engine._slow_loop())
    assert calls["sweep"] == 1
    if quiet:
        assert calls["triggers"] == 0 and calls["fired"] == 0
    else:
        assert calls["triggers"] == 1 and calls["fired"] == 1


def test_a_reply_with_no_speculative_turn_is_recorded_as_before(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    assert promise(env) is True
    assert len(rows(env)) == 1


def test_a_reminder_about_something_else_does_not_keep_the_promise(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)                                                   # the dentist, at 5
    reminder(env, title="Take the bins out")                       # same member, same time, another subject
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"fulfilled": 1}
    (made,) = rows(env, "SELECT title FROM reminders WHERE title = 'The dentist'")
    assert made["title"] == "The dentist"


@pytest.mark.parametrize("title", ["Dentist", "The dentist appointment", "Dentists - bring forms", "dentist's"])
def test_a_reminder_about_the_same_subject_keeps_the_promise(env, monkeypatch, title):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    reminder(env, title=title)
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"kept": 1}


def test_function_words_do_not_make_two_subjects_the_same(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll remind you at 5 to take the bins out.")
    reminder(env, title="Call the dentist")                        # shares "the" only
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"fulfilled": 1}


def test_a_promise_with_no_subject_is_kept_by_a_reminder_at_the_time(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env, "I'll remind you at 5.")
    reminder(env, title="Anything")
    assert sweep(DUE_5 + timedelta(minutes=2)) == {"kept": 1}


def test_a_swept_row_that_is_still_waiting_cannot_starve_a_later_promise(env, monkeypatch):
    """SWEEP_BATCH waiting check-backs (open until asked) used to be the same earliest rows on every pass, so a later reminder promise
    was never checked. Never-checked rows now go first, then the least recently checked."""
    monkeypatch.setenv(cm.ENV, "enforce")
    monkeypatch.setattr(cm, "SWEEP_BATCH", 3)
    for i in range(4):
        promise(env, "I'll check back in 20 minutes about the dentist.", session=f"w{i}", reply_id=f"w{i}")
    promise(env, PROMISE_5, session="late", reply_id="late")        # due 17:00, long after the check-backs' 06:20
    at = DUE_5 + timedelta(minutes=30)                             # past the fulfil grace: she owns it up
    sweep(at)                                                      # the first three waiting rows take the whole batch
    sweep(at + timedelta(minutes=6))                               # the never-checked ones (the 4th waiting row, the reminder) go first
    assert rows(env, "SELECT status FROM commitments WHERE reply_id = 'late'")[0]["status"] == "owned"


def test_write_failures_are_logged_at_warning(env, caplog):
    caplog.set_level(logging.DEBUG)
    env["db"].conn.execute("DROP TABLE commitments")
    promise(env)
    sweep(DUE_5 + timedelta(hours=1))
    run(cm.forget_user(MEMBER))
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == "commitments"]
    assert len(warned) >= 3, [r.getMessage() for r in caplog.records]
    assert all("dentist" not in r.getMessage().lower() for r in warned)


def test_the_kill_switch_stops_sentences_that_are_already_queued(env, monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    stale = DUE_5 + timedelta(hours=3)
    assert sweep(stale) == {"owned": 1}
    env["now"] = stale + timedelta(minutes=1)
    assert run(pull.pending_state(MEMBER, env["now"]))["count"] == 1                    # the control: enforcing, it is pending
    for off in ("shadow", "off"):
        monkeypatch.setenv(cm.ENV, off)
        assert run(pull.pending_state(MEMBER, env["now"]))["count"] == 0, off
        res = run(pull.pull(MEMBER, "s9", channel="chat", now=env["now"]))
        assert res.reply == pull.EMPTY_REPLY and res.delivered == 0, off
    monkeypatch.setenv(cm.ENV, "enforce")
    assert run(pull.pull(MEMBER, "s9", channel="chat", now=env["now"])).delivered == 1   # nothing was consumed while it was off


def test_the_late_reminder_goes_through_the_reminder_service(env, monkeypatch):
    import reminder_service
    calls = []
    real = reminder_service.create_reminder_record

    async def spy(payload, **kw):
        calls.append((payload.title, kw["user"]["user_id"], kw["now_utc"]))
        return await real(payload, **kw)
    monkeypatch.setattr(reminder_service, "create_reminder_record", spy)
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    late = DUE_5 + timedelta(minutes=3)
    assert sweep(late) == {"fulfilled": 1}
    assert calls == [("The dentist", MEMBER, late)]
    (n,) = rows(env, "SELECT type, user_id, message FROM notifications")                # the service's own creation notification
    assert (n["type"], n["user_id"], n["message"]) == ("reminder_created", MEMBER, "Reminder added: The dentist")


def test_the_late_reminder_is_scheduled_exactly_once(env, monkeypatch):
    """create_reminder_record schedules on create; commitments registers its own +45 s job. Both ran => two jobs => the reminder
    was delivered twice (Codex thread on the schedule-on-create PR)."""
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    assert sweep(DUE_5 + timedelta(minutes=3)) == {"fulfilled": 1}
    assert len(env["scheduled"]) == 1, env["scheduled"]


def test_a_role_that_may_not_create_reminders_gets_none_and_the_promise_is_owned_up(env, monkeypatch):
    env["db"].conn.execute("INSERT INTO users VALUES (?, 'guest', 'x')", (MEMBER,))
    env["db"].conn.commit()
    monkeypatch.setenv(cm.ENV, "enforce")
    promise(env)
    assert sweep(DUE_5 + timedelta(minutes=3)) == {"owned": 1}
    assert rows(env, "SELECT * FROM reminders") == [] and env["scheduled"] == []


def test_open_promises_and_still_open_read_only_this_members_open_rows(env, monkeypatch):
    """The now card's readers (roadmap Next 1): open or owned-up promises only, this member only, soonest first; a subject naming
    something forgotten is left out; ``still_open`` answers the ids that are still open."""
    db = env["db"]
    rows = [("p1", MEMBER, "open", "2026-11-05T17:00:00Z", "the plumber"), ("p2", MEMBER, "kept", "2026-11-04T09:00:00Z", "the bins"),
            ("p3", "other-member", "open", "2026-11-04T08:00:00Z", "not theirs"), ("p4", MEMBER, "owned", "2026-11-06T08:00:00Z", "the car"),
            ("p5", MEMBER, "open", "2026-11-04T07:00:00Z", "Forgotten Person")]
    for pid, uid, status, due, about in rows:
        db.conn.execute("INSERT INTO commitments (id, user_id, session_id, reply_id, kind, due_at, about, lang, status, created_at) "
                        "VALUES (?, ?, 's', 'r', 'check_back', ?, ?, 'en', ?, ?)", (pid, uid, due, about, status, due))
        db.conn.execute("INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, hint, salience, on_open, cue_words, "
                        "expires_at, surfaced_count, created_at, updated_at) VALUES (?, ?, 'commitment', ?, 't', '', 0.9, 0, '', ?, 0, ?, ?)",
                        ("c" + pid, uid, f"commitments:{pid}", "2999-01-01T00:00:00Z", due, due))        # ARMED: only a check-back with a queued candidate is listed
    db.conn.commit()

    async def forgotten(_uid, about, **_k):
        return about == "Forgotten Person"

    monkeypatch.setattr(cm, "_names_forgotten", forgotten)
    got = run(cm.open_promises(MEMBER, 2))
    assert [r[0] for r in got] == ["p1", "p4"] and got[0][3] == "the plumber"
    assert run(cm.still_open(MEMBER, ["p1", "p2", "p3", "p4"])) == {"p1": "the plumber", "p4": "the car"}
    db.conn.execute("DELETE FROM proactive_candidates WHERE source_ref = 'commitments:p1'")        # unarmed: ``armed=True`` no longer lists it
    db.conn.commit()
    assert run(cm.still_open(MEMBER, ["p1", "p4"], armed=True)) == {"p4": "the car"} and [r[0] for r in run(cm.open_promises(MEMBER, 2))] == ["p4"]


def test_the_promise_readers_fail_closed_on_a_forget_ledger_outage(env, monkeypatch):
    """Review 5 December (#2796): ``open_promises`` / ``still_open`` use the STRICT ledger read; when the ledger cannot be read the
    promise is treated as forgotten (left out), while the record / sweep default stays fail-open."""
    import memory_forgotten

    db = env["db"]
    db.conn.execute("INSERT INTO commitments (id, user_id, session_id, reply_id, kind, due_at, about, lang, status, created_at) "
                    "VALUES ('p1', ?, 's', 'r', 'remind', '2026-11-05T17:00:00Z', 'the plumber', 'en', 'open', '2026-11-05T17:00:00Z')",
                    (MEMBER,))
    db.conn.commit()
    seen = []

    async def ledger(_uid, _text, near=False, strict=False):
        seen.append(strict)
        if strict:
            raise RuntimeError("ledger unreadable")
        return False

    monkeypatch.setattr(memory_forgotten, "matches", ledger)
    assert run(cm.open_promises(MEMBER, 2)) == [] and run(cm.still_open(MEMBER, ["p1"])) == {}
    assert seen and all(seen), "the reader asks the strict ledger"
    assert run(cm._names_forgotten(MEMBER, "the plumber")) is False, "record / sweep keep their fail-open default"
