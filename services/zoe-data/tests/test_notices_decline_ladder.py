"""Notices: the escalating decline ladder (``proactive/decline_ladder.py``, ``ZOE_DECLINE_LADDER``) and the notice guarantees the
repo had no test for (one notice per matter, dismissed / snoozed obeyed, an outage is unknown, quiet hours, exactly-once delivery).

Fixtures only - invented ids and words, no household text. The proactive DB edge is a real SQLite file built by migrations
0033 + 0036 + 0041 + 0069 behind db_pool's own cursor types (the ``test_outcome_edges`` harness), so the edge writes, the tap path
and the selector / pull SQL run for real. The reminder tests run the real claim / schedule SQL on a hand-made
``proactive_scheduled`` table; only APScheduler registration, the push and the pending row are faked.

Negative controls (each was run red, then restored):
  * ``decline_ladder.enabled`` always True                            -> test_flag_off_* red (DB touched, item held);
  * ``RUNGS`` = (1d, 1d, 1d)                                           -> test_the_ladder_is_1_7_30_days red;
  * ``_is_accept`` also accepting ``pull_ask``                        -> test_silence_* (pull) red;
  * ``holds`` counting each edge instead of each distinct moment      -> test_one_tap_over_raise_and_pull_is_one_decline red;
  * drop the ``declined`` check in ``selector._prepare``               -> test_a_declined_matter_is_not_raised_* red;
  * drop the ``declined`` filter in ``pull.pending_items``             -> test_a_declined_matter_is_not_pending red;
  * ``selector._declined`` returning ``{}`` on a read error            -> test_an_unreadable_ladder_* red;
  * ``outcome_edges._prior`` keeping ``ignored`` with the flag on      -> test_silence_does_not_lower_the_rescore red;
  * ``engine._is_in_quiet_hours`` with ``hour > _QUIET_START``         -> test_quiet_hours_boundaries red;
  * drop ``force_send`` in ``engine.fire_notification``               -> test_an_urgent_notice_breaks_through red;
  * drop ``AND fired = 0`` from ``reminders._claim_scheduled_for_fire`` -> the replay / exactly-once tests red.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.ci_safe  # every edge is stubbed; slim-dep modules only

import contextlib
import importlib.util
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import db_compat
from db_pool import _Cursor, _ExecResult
from proactive import decline_ladder as dl
from proactive import lines, outcome_edges as oe, pull
from proactive import selector as sel

SVC = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 30, 8, 0, tzinfo=timezone.utc)
MEMBER, OTHER = "member-a", "member-b"
A, B = "open_loops:1", "open_loops:2"
DAY = timedelta(days=1)


def _migrate(engine, fname):
    spec = importlib.util.spec_from_file_location("mig", SVC / "alembic/versions" / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


class _Sqlite:
    def __init__(self, path, *, named=False):
        self.conn = sqlite3.connect(path)
        if named:
            self.conn.row_factory = sqlite3.Row
        self.conn.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())
        self.calls = 0
        self.fail = False

    def execute(self, sql, params=()):
        self.calls += 1

        async def _run():
            if self.fail:
                raise RuntimeError("database unavailable")
            cur = self.conn.cursor()
            if " FROM events " in f" {' '.join(sql.split())} ":
                cur.row_factory = sqlite3.Row
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            self.conn.commit()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    async def commit(self):
        self.conn.commit()

    def rows(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()


class _Mem:
    async def load_recent_for_prompt(self, user_id, **kw):
        return []


@pytest.fixture
def env(monkeypatch, tmp_path):
    path = str(tmp_path / "zoe.db")
    engine = sa.create_engine(f"sqlite:///{path}")
    for fname in ("0033_proactive_candidates.py", "0036_proactive_deliveries.py",
                  "0041_proactive_ledger_lines.py", "0069_outcome_edges.py"):
        _migrate(engine, fname)
    db = _Sqlite(path)
    for ddl in (
        "CREATE TABLE open_loops (id INTEGER PRIMARY KEY, user_id TEXT, loop_text TEXT, context TEXT, "
        "follow_up_hint TEXT, emotional_weight INTEGER, created_at TEXT, follow_up_after TEXT, "
        "resolved BOOLEAN DEFAULT FALSE, resolved_at TEXT)",
        "CREATE TABLE events (id TEXT, user_id TEXT, title TEXT, start_date TEXT, start_time TEXT, "
        "deleted INTEGER DEFAULT 0, end_date TEXT, recurring TEXT, rrule TEXT, rdates TEXT, recurrence_id TEXT)",
        "CREATE TABLE proactive_pending (id TEXT, trigger_type TEXT, item_id TEXT)",
    ):
        db.conn.execute(ddl)

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    import memory_service

    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _Mem())
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "1")
    monkeypatch.setenv("ZOE_PROACTIVE_LEDGER", "1")
    monkeypatch.setenv("ZOE_OUTCOME_EDGES", "on")
    monkeypatch.setenv("ZOE_DECLINE_LADDER", "on")
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")
    monkeypatch.setenv("ZOE_PULL_NOT_PUSH", "1")
    for key in ("ZOE_DELIVERY_LEDGER", "ZOE_SYNTHETIC_USER_ALLOWLIST", "ZOE_PROACTIVE_RAISE_GAP_S",
                "ZOE_PROACTIVE_RAISE_PER_DAY", "ZOE_BRIEF_ON_FIRST_TURN", "ZOE_SEAM_RECALL_INJECT", "ZOE_SEAM_OFFER_INJECT"):
        monkeypatch.delenv(key, raising=False)
    sel._reset_state()
    oe._reset_state()
    state = {"now": NOW, "db": db}
    monkeypatch.setattr(sel, "_now", lambda: state["now"])
    yield state
    sel._reset_state()
    oe._reset_state()


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _cand(env, ref, sal, *, kind="open_loop", user=MEMBER, expires=None):
    env["db"].conn.execute(
        "INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, hint, salience, on_open, cue_words, expires_at, "
        "surfaced_count, created_at, updated_at) VALUES (?, ?, ?, ?, 'fixture text', 'ask', ?, 1, 'interview', ?, 0, ?, ?)",
        (f"c-{user}-{ref}", user, kind, ref, sal, expires or _iso(NOW + timedelta(days=60)), _iso(NOW), _iso(NOW)))


async def _deliver(env, ref, at, *, kind="open_loop", user=MEMBER, touch="raise"):
    """A delivery of ``ref`` at ``at``: its outcome edge and its ledger line (what a settle / a pull writes). Returns the line id."""
    db = env["db"]
    await oe.open_edge(db, user_id=user, source_ref=ref, kind=kind, touch_point=touch, now=at,
                       outcome="acted" if touch == "pull" else None, source="pull_ask" if touch == "pull" else None)
    return await lines.record(db, user_id=user, line="pulled" if touch == "pull" else "raised", kind=kind, source_ref=ref,
                              reason=f"fixture-{_iso(at)}", now=at)


async def _tap(env, ref, signal, at, **kw):
    lid = await _deliver(env, ref, at, **kw)
    assert lid
    assert await lines.record_tap(kw.get("user", MEMBER), signal, target_id=lid, now=at + timedelta(seconds=30)) == 1


async def _held(env, at, user=MEMBER):
    return await dl.held_keys(env["db"], user, at)


# -- flag off = main -----------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_flag_off_reads_nothing_and_holds_nothing(env, monkeypatch):
    """Off, a declined matter is pending and raised exactly as on main, and the ladder never touches the DB.
    Control: ``enabled`` forced True -> the DB call count moves and the item is held."""
    await _tap(env, A, "not_now", NOW - timedelta(hours=1))
    _cand(env, A, 0.9)
    monkeypatch.delenv("ZOE_DECLINE_LADDER")
    assert dl.mode() == "off" and not dl.enabled()
    before = env["db"].calls
    assert await _held(env, NOW) == {}
    assert env["db"].calls == before
    assert [i.source_ref for i in await pull.pending_items(env["db"], MEMBER, NOW)] == [A]
    raised = await sel.prepare("Hi Zoe, how are things?", MEMBER, "s1")
    assert raised is not None and raised.candidate_id == f"c-{MEMBER}-{A}"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "0", "off", "shadow", "enforce", "maybe"])
async def test_only_on_turns_it_on(monkeypatch, raw):
    monkeypatch.setenv("ZOE_DECLINE_LADDER", raw)
    assert dl.mode() == "off"


@pytest.mark.asyncio
async def test_it_needs_the_outcome_edges(env, monkeypatch):
    monkeypatch.setenv("ZOE_OUTCOME_EDGES", "off")
    assert dl.mode() == "on" and not dl.enabled()


# -- the ladder ----------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_ladder_is_1_7_30_days(env):
    """First decline holds 1 day, the second 7, the third 30, and every later one 30. Control: RUNGS all 1 day -> red."""
    t1 = NOW
    await _tap(env, A, "not_now", t1)
    tap1 = t1 + timedelta(seconds=30)
    assert (await _held(env, tap1 + timedelta(hours=23)))[("open_loop", A)] == tap1 + DAY
    assert await _held(env, tap1 + DAY + timedelta(minutes=1)) == {}
    t2 = NOW + 2 * DAY
    await _tap(env, A, "not_now", t2)
    tap2 = t2 + timedelta(seconds=30)
    assert (await _held(env, tap2 + 6 * DAY))[("open_loop", A)] == tap2 + 7 * DAY
    assert await _held(env, tap2 + 7 * DAY + timedelta(minutes=1)) == {}
    t3 = NOW + 10 * DAY
    await _tap(env, A, "not_now", t3)
    tap3 = t3 + timedelta(seconds=30)
    assert (await _held(env, tap3 + 29 * DAY))[("open_loop", A)] == tap3 + 30 * DAY
    t4 = NOW + 45 * DAY
    await _tap(env, A, "not_now", t4)
    assert (await _held(env, t4 + 29 * DAY))[("open_loop", A)] == t4 + timedelta(seconds=30) + 30 * DAY
    assert [dl.rung(n) for n in (0, 1, 2, 3, 9)] == [None, DAY, 7 * DAY, 30 * DAY, 30 * DAY]


@pytest.mark.asyncio
async def test_an_accept_resets_the_ladder(env):
    """A welcome tap, the loop resolved, a question taken up, an explicit ask-again: each starts the ladder over."""
    await _tap(env, A, "not_now", NOW)
    await _tap(env, A, "not_now", NOW + 2 * DAY)
    await _tap(env, A, "welcome", NOW + 4 * DAY)                    # the welcome tap on a later delivery
    await _tap(env, A, "not_now", NOW + 5 * DAY)
    held = await _held(env, NOW + 5 * DAY + timedelta(hours=1))
    assert held[("open_loop", A)] == NOW + 5 * DAY + timedelta(seconds=30) + DAY      # back on the first rung
    # explicit "tell me about that again"
    assert await dl.reset(env["db"], user_id=MEMBER, kind="open_loop", source_ref=A, now=NOW + 5 * DAY + timedelta(hours=2))
    assert await _held(env, NOW + 5 * DAY + timedelta(hours=3)) == {}
    # the loop resolved after a raise / the member's next turn took the question up
    for source in ("loop_resolved", "ledger_sweep"):
        ref = f"open_loops:{source}"
        await _tap(env, ref, "not_now", NOW)
        at = NOW + 3 * DAY
        await _deliver(env, ref, at)
        assert await oe.set_outcome(env["db"], user_id=MEMBER, source_ref=ref, outcome="acted", source=source, now=at) == 1
        await _tap(env, ref, "not_now", NOW + 4 * DAY)
        assert (await _held(env, NOW + 4 * DAY + timedelta(hours=1)))[("open_loop", ref)] == NOW + 5 * DAY + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_an_event_voiced_is_not_an_accept(env):
    """The ledger 'accepts' an event once Zoe voiced it - that is Zoe talking, not the person accepting."""
    ev = "events:e1"
    await _tap(env, ev, "not_now", NOW, kind="event")
    at = NOW + 2 * DAY
    await _deliver(env, ev, at, kind="event")
    await oe.set_outcome(env["db"], user_id=MEMBER, source_ref=ev, outcome="acted", source="ledger_sweep", now=at)
    await _tap(env, ev, "not_now", NOW + 3 * DAY, kind="event")
    assert (await _held(env, NOW + 3 * DAY + timedelta(hours=1)))[("event", ev)] == NOW + 10 * DAY + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_neutral_decides_nothing_and_there_is_no_not_useful_signal(env):
    """'That was fine' is neither; the code has no separate 'not useful' signal, so none is invented."""
    assert lines.SIGNALS == ("welcome", "neutral", "not_now")
    await _tap(env, A, "neutral", NOW)
    assert await _held(env, NOW + timedelta(hours=1)) == {}


@pytest.mark.asyncio
async def test_one_tap_over_raise_and_pull_is_one_decline(env):
    """A raise and a pull of the same matter in one window, then one 'not now' covering both: ONE decline (1 day, not 7).
    Control: count edges instead of distinct moments -> 7 days."""
    await _deliver(env, A, NOW)
    await _deliver(env, A, NOW + timedelta(seconds=5), touch="pull")
    assert await lines.record_tap(MEMBER, "not_now", now=NOW + timedelta(seconds=40)) == 2
    assert len(env["db"].rows("SELECT 1 FROM proactive_outcome_edges WHERE outcome = 'dismissed'")) == 2
    assert (await _held(env, NOW + timedelta(hours=1)))[("open_loop", A)] == NOW + timedelta(seconds=40) + DAY


@pytest.mark.asyncio
async def test_the_key_is_member_class_and_subject(env):
    await _tap(env, A, "not_now", NOW)
    held = await _held(env, NOW + timedelta(hours=1))
    assert set(held) == {("open_loop", A)}
    assert await _held(env, NOW + timedelta(hours=1), user=OTHER) == {}
    assert ("emotional", A) not in held and ("open_loop", B) not in held


# -- silence is never feedback --------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_silence_is_neither_a_decline_nor_an_accept(env):
    """Undecided, ignored and unknown deliveries hold nothing; a pull nobody answered (born 'acted' by pull_ask) does not reset a
    decline. Control: accept pull_ask -> the second decline lands on the first rung."""
    for ref, outcome in (("open_loops:7", None), ("open_loops:8", "ignored"), ("open_loops:9", "unknown")):
        await _deliver(env, ref, NOW)
        if outcome:
            await oe.set_outcome(env["db"], user_id=MEMBER, source_ref=ref, outcome=outcome, source="ledger_sweep", now=NOW)
    assert await _held(env, NOW + timedelta(minutes=5)) == {}
    await _tap(env, A, "not_now", NOW)
    await _deliver(env, A, NOW + 2 * DAY, touch="pull")              # pulled, then silence
    await _tap(env, A, "not_now", NOW + 3 * DAY)
    assert (await _held(env, NOW + 3 * DAY + timedelta(hours=1)))[("open_loop", A)] == NOW + 10 * DAY + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_silence_does_not_lower_the_rescore(env, monkeypatch):
    """Today (flag off) an ignored delivery lowers the item's re-score (x0.85) - pinned. On, it does not.
    Control: keep 'ignored' in ``_prior`` with the flag on -> red."""
    await _deliver(env, A, NOW - DAY)
    await oe.set_outcome(env["db"], user_id=MEMBER, source_ref=A, outcome="ignored", source="ledger_sweep",
                         now=NOW - DAY, day=(NOW - DAY).date().isoformat())
    assert await oe._prior(env["db"], MEMBER, NOW) == {}
    monkeypatch.delenv("ZOE_DECLINE_LADDER")
    assert await oe._prior(env["db"], MEMBER, NOW) == {A: (0, 1)}


# -- dismissed is obeyed by the raise and the pull ------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_declined_matter_is_not_raised_even_on_a_fresh_row(env, caplog):
    """The candidate row was re-made by a later night (no cooldown on it): the decline still holds, the next matter is raised,
    and once the rung runs out the declined one may come back."""
    await _tap(env, A, "not_now", NOW - timedelta(hours=2))
    _cand(env, A, 0.9)
    _cand(env, B, 0.5)
    with caplog.at_level(logging.INFO, logger="proactive.selector"):
        raised = await sel.prepare("Hi Zoe, how are things?", MEMBER, "s1")
    assert raised is not None and raised.candidate_id == f"c-{MEMBER}-{B}"
    assert "reason=declined" in caplog.text
    env["now"] = NOW + 2 * DAY
    sel._reset_state()
    again = await sel.prepare("Hi Zoe, how are things?", MEMBER, "s2")
    assert again is not None and again.candidate_id == f"c-{MEMBER}-{A}"


@pytest.mark.asyncio
async def test_a_declined_matter_is_not_pending(env):
    await _tap(env, A, "not_now", NOW - timedelta(hours=2))
    _cand(env, A, 0.9)
    _cand(env, B, 0.5)
    assert [i.source_ref for i in await pull.pending_items(env["db"], MEMBER, NOW)] == [B]
    res = await pull.pull(MEMBER, "s1", channel="chat", now=NOW)
    assert res is not None and res.delivered == 1
    assert env["db"].rows("SELECT source_ref FROM proactive_candidates WHERE surfaced_count > 0") == [(B,)]
    assert [i.source_ref for i in await pull.pending_items(env["db"], MEMBER, NOW + 2 * DAY)] == [A]


@pytest.mark.asyncio
async def test_a_cosmetic_change_or_a_moved_deadline_keeps_it_dismissed(env):
    """Reworded, its follow-up moved, its row's expiry moved: same id, so still declined. A NEW matter (new id) is not held."""
    env["db"].conn.execute("INSERT INTO open_loops (id, user_id, loop_text, follow_up_after) VALUES (1, ?, 'first words', ?)",
                           (MEMBER, "2026-10-01 09:00:00"))
    await _tap(env, A, "not_now", NOW - timedelta(hours=2))
    _cand(env, A, 0.9)
    env["db"].conn.execute("UPDATE open_loops SET loop_text = 'other words', follow_up_after = '2026-10-04 09:00:00' WHERE id = 1")
    env["db"].conn.execute("UPDATE proactive_candidates SET text = 'reworded fixture', expires_at = ? WHERE source_ref = ?",
                           (_iso(NOW + timedelta(days=90)), A))
    _cand(env, "open_loops:3", 0.4)
    assert [i.source_ref for i in await pull.pending_items(env["db"], MEMBER, NOW)] == ["open_loops:3"]


@pytest.mark.asyncio
async def test_a_moved_deadline_never_overrides_a_snooze(env):
    """The raise cooldown is the candidate's snooze: the nightly pass rewrites its expiry (the deadline moved) and never its
    cooldown."""
    env["db"].conn.execute(
        "INSERT INTO open_loops (id, user_id, loop_text, follow_up_hint, emotional_weight, created_at, follow_up_after) VALUES "
        "(1, ?, 'User is anxious about a job interview at the aquarium on Friday', '', 5, ?, ?)",
        (MEMBER, "2026-09-30 02:00:00", "2026-09-30 09:00:00"))
    await sel.select_for_user(MEMBER, now=NOW)
    raised = await sel.prepare("Hi Zoe, how are things?", MEMBER, "s1")
    assert raised is not None and await sel.settle(raised, produced=True)
    (cool,), = env["db"].rows("SELECT cooldown_until FROM proactive_candidates")
    env["db"].conn.execute("UPDATE open_loops SET follow_up_after = '2026-09-30 20:00:00' WHERE id = 1")
    await sel.select_for_user(MEMBER, now=NOW + timedelta(hours=1))
    assert env["db"].rows("SELECT cooldown_until FROM proactive_candidates") == [(cool,)]
    assert [i.source_ref for i in await pull.pending_items(env["db"], MEMBER, NOW + timedelta(hours=2))] == []


@pytest.mark.asyncio
async def test_forget_takes_the_ladder_with_it(env):
    await _tap(env, A, "not_now", NOW)
    assert await _held(env, NOW + timedelta(hours=1))
    assert await oe.erase_user(MEMBER) > 0
    assert await _held(env, NOW + timedelta(hours=1)) == {}


# -- an outage is unknown, never all-clear --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_unreadable_ladder_holds_the_raise_and_the_pull_hands_on(env, monkeypatch, caplog):
    """The declines cannot be read: no unsolicited raise this turn, and a pull does NOT say 'Nothing new' (it hands the turn on).
    Control: ``selector._declined`` returning {} on error -> the raise goes out."""
    _cand(env, A, 0.9)

    async def boom(*_a, **_k):
        raise RuntimeError("edges unavailable")

    monkeypatch.setattr(dl, "held_keys", boom)
    with caplog.at_level(logging.INFO, logger="proactive.selector"):
        assert await sel.prepare("Hi Zoe, how are things?", MEMBER, "s1") is None
    assert "reason=declined_unknown" in caplog.text
    assert await pull.pull(MEMBER, "s2", channel="chat", now=NOW) is None


@pytest.mark.asyncio
async def test_a_pull_over_a_failed_source_is_not_all_clear(env):
    """The pending queue cannot be read: the pull hands the turn on rather than saying 'Nothing new for you right now'."""
    _cand(env, A, 0.9)
    env["db"].fail = True
    assert await pull.pull(MEMBER, "s1", channel="chat", now=NOW) is None


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="FAULT (out of scope): pull.pending_state answers count 0 on a read error, the same as "
                                       "'nothing pending' - the orb cannot tell an outage from all-clear")
async def test_the_orb_state_over_a_failed_source_is_unknown(env):
    _cand(env, A, 0.9)
    env["db"].fail = True
    state = await pull.pending_state(MEMBER, NOW)
    assert state.get("unknown") is True or state["count"] is None


# -- one notice per matter ------------------------------------------------------------------------------------------------------
def test_two_sources_for_one_matter_make_one_candidate():
    """An open loop and an emotional moment about the same thing: the nightly rank keeps one."""
    far = NOW + DAY
    a = sel.Candidate("open_loop", "open_loops:1", "User is nervous about the dentist appointment on Friday", "ask", 0.8, "", far)
    b = sel.Candidate("emotional", "memory:m1", "User feels nervous about the dentist appointment", "ask", 0.7, "", far)
    c = sel.Candidate("open_loop", "open_loops:2", "The garden shed roof needs fixing before winter", "ask", 0.5, "", far)
    assert [x.source_ref for x in sel.rank([b, c, a])] == ["open_loops:1", "open_loops:2"]


@pytest.mark.asyncio
async def test_a_repeated_night_keeps_one_candidate_and_a_repeated_pull_delivers_once(env, monkeypatch):
    async def no_brief(*_a):
        return False

    monkeypatch.setattr(pull, "_brief_will_fire", no_brief)
    env["db"].conn.execute(
        "INSERT INTO open_loops (id, user_id, loop_text, follow_up_hint, emotional_weight, created_at, follow_up_after) VALUES "
        "(1, ?, 'User is anxious about a job interview at the aquarium on Friday', '', 5, ?, ?)",
        (MEMBER, "2026-09-30 02:00:00", "2026-09-30 09:00:00"))
    await sel.select_for_user(MEMBER, now=NOW)
    await sel.select_for_user(MEMBER, now=NOW + timedelta(minutes=5))
    assert len(env["db"].rows("SELECT 1 FROM proactive_candidates")) == 1
    first = await pull.pull(MEMBER, "s1", channel="chat", now=NOW + timedelta(minutes=6))
    second = await pull.pull(MEMBER, "s1", channel="chat", now=NOW + timedelta(minutes=7))
    assert first.delivered == 1 and second.delivered == 0 and second.reply == pull.EMPTY_REPLY


@pytest.fixture
def notes(monkeypatch, tmp_path):
    import notifications_store as ns

    db = _Sqlite(str(tmp_path / "n.db"))
    db.conn.execute("CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, type TEXT NOT NULL, title TEXT, "
                    "message TEXT, data TEXT, delivered INTEGER DEFAULT 0, action_taken TEXT, created_at TEXT)")
    db.conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
    db.conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [(MEMBER, "A", "admin"), (OTHER, "B", "member")])

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    monkeypatch.delenv("ZOE_NOTIFICATIONS", raising=False)
    ns.reset()
    yield ns, db
    ns.reset()


@pytest.mark.asyncio
async def test_one_notification_per_matter_across_repeats_and_two_senders(notes):
    """The same matter created twice is one row; the alert-broken spell recorded by two senders (the health tick and the
    in-process alert) is one row per owner."""
    ns, db = notes
    assert await ns.create(MEMBER, "note", "A title", "A message", dedupe_id="m1")
    assert await ns.create(MEMBER, "note", "A title, reworded", "A message", dedupe_id="m1") is None
    spell = [{"since": 1_700_000_000, "reason": "auth"}]
    assert await ns.sync_alerting_broken(spell) == 1          # one owner (admin)
    assert await ns.sync_alerting_broken(list(spell)) == 0
    assert db.rows("SELECT type, COUNT(*) FROM notifications GROUP BY type ORDER BY type") == [
        ("note", 1), (ns.ALERTING_TYPE, 1)]


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="FAULT (out of scope): notifications_store.unread_count answers 0 on a read error, the "
                                       "same as 'no notifications' - an outage reads as all-clear on the orb")
async def test_the_notification_count_over_a_failed_source_is_unknown(notes):
    ns, db = notes
    assert await ns.create(MEMBER, "note", "A title", "A message", dedupe_id="m1")
    db.fail = True
    assert await ns.unread_count(MEMBER) != 0


# -- quiet hours and exactly-once delivery --------------------------------------------------------------------------------------
@pytest.mark.parametrize("start,end,quiet_at,awake_at", [
    (22, 7, (22, 23, 0, 3, 6), (7, 8, 12, 21)),     # wraps midnight; start inclusive, end exclusive
    (1, 5, (1, 2, 4), (0, 5, 6, 23)),               # does not wrap
    (7, 7, (), (0, 6, 7, 8, 23)),                    # start == end: off
])
def test_quiet_hours_boundaries(monkeypatch, start, end, quiet_at, awake_at):
    import proactive.engine as engine

    monkeypatch.setattr(engine, "_QUIET_START", start)
    monkeypatch.setattr(engine, "_QUIET_END", end)
    monkeypatch.setattr(engine, "_ZOE_TZ", timezone.utc)
    at = lambda h, m=0: datetime(2026, 9, 30, h, m, tzinfo=timezone.utc)   # noqa: E731
    assert [h for h in quiet_at if not engine._is_in_quiet_hours(at(h))] == []
    assert [h for h in awake_at if engine._is_in_quiet_hours(at(h))] == []
    if quiet_at:
        assert engine._is_in_quiet_hours(at(start)) and not engine._is_in_quiet_hours(at(end))
        assert engine._is_in_quiet_hours(at((end - 1) % 24, 59))


@pytest.fixture
def sched(monkeypatch, tmp_path):
    """The reminder path on a real ``proactive_scheduled`` table; push, pending row and APScheduler are recorders."""
    import proactive.engine as engine
    import proactive.triggers.reminders as rem

    db = _Sqlite(str(tmp_path / "s.db"), named=True)
    db.conn.execute("CREATE TABLE proactive_scheduled (id TEXT PRIMARY KEY, user_id TEXT, message TEXT, trigger_type TEXT, "
                    "send_at TEXT, apscheduler_job_id TEXT, fired INTEGER DEFAULT 0, item_id TEXT DEFAULT '', "
                    "schedule_generation INTEGER DEFAULT 0, claimed_at TEXT, attempts INTEGER DEFAULT 0, last_error TEXT)")
    db.conn.execute("CREATE TABLE reminders (id TEXT PRIMARY KEY, is_active INTEGER, acknowledged INTEGER, deleted INTEGER, "
                    "schedule_generation INTEGER DEFAULT 0)")

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    st = {"quiet": False, "pushed": [], "pending": [], "jobs": []}
    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    monkeypatch.setattr(engine, "_get_compat_db", fake_db)
    monkeypatch.setattr(engine, "_is_in_quiet_hours", lambda now=None: st["quiet"])
    monkeypatch.setattr(engine, "_reminder_phone_mode", lambda: "off")

    async def create_pending(**kw):
        st["pending"].append(kw["message"])
        return f"p{len(st['pending'])}"

    async def push(user_id, message, extra=None):
        st["pushed"].append(message)
        return 1

    async def no_speech(**_kw):
        return None

    monkeypatch.setattr(engine, "create_pending", create_pending)
    monkeypatch.setattr(engine, "_send_push", push)
    monkeypatch.setattr(engine, "_maybe_speak_notification", no_speech)
    monkeypatch.setattr(rem, "register_job", lambda **kw: st["jobs"].append(kw) or kw["job_id"])
    st["db"], st["engine"], st["rem"] = db, engine, rem
    return st


def _row(st, sid, send_at="2026-09-30T08:00:00Z", item=""):
    st["db"].conn.execute("INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, item_id) "
                          "VALUES (?, ?, ?, 'reminder', ?, ?)", (sid, MEMBER, f"fixture {sid}", send_at, item))


@pytest.mark.asyncio
async def test_a_quiet_hours_notice_is_delivered_exactly_once_afterwards(sched):
    """Inside quiet hours the reminder is held: nothing is pushed, ONE follow-up is scheduled for the end of the window, and the
    held row is closed. After the window the follow-up delivers once; its replay delivers nothing."""
    st, rem = sched, sched["rem"]
    _row(st, "r1")
    st["quiet"] = True
    await rem._fire_reminder("r1", MEMBER, "fixture r1")
    assert st["pushed"] == [] and st["pending"] == [] and len(st["jobs"]) == 1
    job = st["jobs"][0]
    local = job["run_at"].astimezone(st["engine"]._ZOE_TZ)
    assert (local.hour, local.minute) == (st["engine"]._QUIET_END, 0)
    assert st["db"].rows("SELECT fired FROM proactive_scheduled WHERE id = 'r1'")[0][0] == 1
    await rem._fire_reminder("r1", MEMBER, "fixture r1")              # the held row replayed: closed, nothing
    assert len(st["jobs"]) == 1 and st["pushed"] == []
    st["quiet"] = False                                               # the window is over: the follow-up job runs
    await rem._fire_reminder(**job["kwargs"])
    await rem._fire_reminder(**job["kwargs"])                         # and is replayed
    assert st["pushed"] == ["fixture r1"] and st["pending"] == ["fixture r1"]


@pytest.mark.asyncio
async def test_an_urgent_notice_breaks_through_quiet_hours(sched):
    st = sched
    st["quiet"] = True
    await st["engine"].fire_notification(MEMBER, "urgent fixture", trigger_type="scheduled", context={"force_send": True})
    await st["engine"].fire_notification(MEMBER, "ordinary fixture", trigger_type="scheduled")
    assert st["pushed"] == ["urgent fixture"] and len(st["jobs"]) == 1


@pytest.mark.asyncio
async def test_same_timestamp_notices_each_deliver_once_and_a_replay_delivers_none(sched, monkeypatch):
    """Two rows due at the same instant each deliver once; replaying both - also after the stuck-claim window, when only
    ``fired = 1`` stands between a replay and a second push - delivers nothing."""
    st, rem = sched, sched["rem"]
    _row(st, "r1")
    _row(st, "r2")                                                    # the same send_at
    for sid in ("r1", "r2", "r1", "r2"):
        await rem._fire_reminder(sid, MEMBER, f"fixture {sid}")
    monkeypatch.setattr(rem, "_STUCK_CLAIM_SECONDS", -60)             # every claim now reads as stale
    for sid in ("r1", "r2"):
        await rem._fire_reminder(sid, MEMBER, f"fixture {sid}")
    assert sorted(st["pushed"]) == ["fixture r1", "fixture r2"]


@pytest.mark.asyncio
async def test_a_snoozed_reminder_is_not_delivered_at_the_old_time(sched):
    """Snoozing bumps the reminder's generation: the job for the old time self-voids and its row is consumed."""
    st, rem = sched, sched["rem"]
    st["db"].conn.execute("INSERT INTO reminders VALUES ('rem-1', 1, 0, 0, 0)")
    _row(st, "r1", item="rem-1")
    st["db"].conn.execute("UPDATE reminders SET schedule_generation = 1 WHERE id = 'rem-1'")    # snoozed
    await rem._fire_reminder("r1", MEMBER, "fixture r1")
    assert st["pushed"] == [] and st["db"].rows("SELECT fired FROM proactive_scheduled")[0][0] == 1
