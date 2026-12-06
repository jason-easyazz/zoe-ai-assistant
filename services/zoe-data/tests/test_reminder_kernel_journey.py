"""A reminder's four stages, proved ONE AT A TIME through a REAL Zoe OS kernel (issue #2819).

A reminder is only "done" when four separate things happened, and a green end-to-end test can hide any one of them:

  1. DECISION  the kernel was asked, said ``allow``, and recorded ``allowed`` then ``done`` receipts naming the new row's id;
  2. COMMIT    exactly ONE ``reminders`` row exists, and the write receipt the reply guard checks is there;
  3. SCHEDULE  exactly ONE unfired ``proactive_scheduled`` row and ONE job;
  4. DELIVERY  exactly ONE delivery per channel at the due time, and none after a further five minutes.

The kernel is ``labs/zoe-os/shadow_daemon.py`` (the production entry point, the process the door talks to) on a scratch state
folder; the store, the clock, the job scheduler and the delivery channels are the Scenario World's
(``tests/scenarios/sim_household.py``: SQLite with the real migrations, a clock you move, ``house.delivered``). Nothing is faked
about the kernel: replace it by a fake and the kernel-record assertions fail (control below). (``labs/zoe-os/tests/kernel_proc.py``
is the lab launcher for the sealed-skill boundary tests: it serves no ``door_ask``, so it cannot take a door's ask.)

Variants:
  * the kernel is down: ``not_checked``, one row, one delivery;
  * LOST REPLY BEFORE THE COMMIT: the kernel records its ``allowed`` but its answer is delayed past ``os_shadow.ASK_DEADLINE_S``
    (0.150): the door fails open, ONE row is committed and delivered once; the kernel's own entry never gets its ``done`` and ends
    ``uncertain`` after the kernel restarts (the delay is a launcher that sleeps after the real handler returns);
  * zoe-data restarts between create and due time: the job is rebuilt by ``reconcile_scheduled_jobs`` while the old process's job
    also fires: one delivery, because of the claim;
  * LOST REPLY AFTER THE COMMIT, then the client retries: today a SECOND reminder (strict xfail: no idempotency key). "The same id
    with different arguments must not cause a second write" is BLOCKED by the same missing key: ``ReminderCreate`` and the route
    carry no request id, so there is nothing to retry against and no test can be written for it;
  * DELIVERY: an accepting sender versus one that accepts nothing (see the section at the end for what holds today and the gaps).

ISOLATION: the test refuses to run when the database URL is live, or when the kernel socket or state folder resolves under the
real ``~/.zoe`` (where the live kernel keeps ``os-shadow``). It never reads or writes the live database or kernel.

Negative controls (each run once by hand when written; the test went red, the code was restored by checksum):
  * ``proactive.triggers.reminders._claim_scheduled_for_fire`` patched to always grant the claim: the restart variant delivers twice;
  * the real kernel replaced by ``test_kernel_door.AreaKernel`` (a fake): the kernel-record assertions of the happy path fail.
Invented members only (``demo-a``, ``demo-b``); the repo is public.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import pytest

import kernel_door
import os_shadow
import reminder_service as rs
from models import ReminderCreate

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "scenarios")]
from sim_household import Household  # noqa: E402

REPO = HERE.parents[2]
DAEMON = REPO / "labs" / "zoe-os" / "shadow_daemon.py"
LIVE_HOME = Path.home() / ".zoe"

pytestmark = [pytest.mark.ci_safe, pytest.mark.skipif(
    not DAEMON.is_file(), reason="the lab Zoe OS kernel is not in this tree (labs/zoe-os/shadow_daemon.py)")]

ADULT, CHILD = "demo-a", "demo-b"
TITLE = "take the bread out"
SOCK_MAX = 100


# ── isolation ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _under_live(path: str) -> bool:
    real = os.path.realpath(path)
    live = os.path.realpath(str(LIVE_HOME))
    return real == live or real.startswith(live + os.sep)


def assert_isolated(state: Path, socket_path: Path | None = None) -> None:
    """Refuse to run against anything live: a database URL that reaches the live server, or a kernel state folder or socket under
    the real ``~/.zoe`` (the live kernel's ``os-shadow``)."""
    sys.path[:0] = [str(REPO / "scripts" / "perf")]
    try:
        import harness_scratch
    finally:
        sys.path.pop(0)
    dsn = os.environ.get("POSTGRES_URL", "")
    if dsn:
        harness_scratch.assert_not_live(dsn, os.environ.get("ZOE_LIVE_DSN"))
    for label, path in (("kernel state folder", state), ("kernel socket", socket_path or state / "k.sock")):
        if _under_live(str(path)):
            raise RuntimeError(f"refusing: the {label} resolves under the real ~/.zoe ({LIVE_HOME})")


def test_the_guard_refuses_live_paths(tmp_path):
    with pytest.raises(RuntimeError):
        assert_isolated(LIVE_HOME / "os-shadow")
    with pytest.raises(RuntimeError):
        assert_isolated(tmp_path, LIVE_HOME / "os-shadow" / "k.sock")
    assert_isolated(tmp_path)                                    # a scratch folder passes


def done_targets(rows: list, action: str) -> list:
    """The reminder id each ``done`` receipt closes. A ``done`` names no id itself; the kernel links it to the ``allowed`` receipt it
    closes (``caused_by``), and THAT names the reminder. A ``done`` with no such cause names nothing (``None``)."""
    by_seq = {seq: payload for seq, payload, _ in rows}
    out = []
    for _seq, payload, causes in rows:
        if payload.get("action") == action and payload.get("outcome") == "done":
            named = [by_seq[c].get("reminder") for c in causes if c in by_seq and by_seq[c].get("outcome") == "allowed"]
            out.append(named[0] if len(named) == 1 else None)
    return out


def test_control_a_done_receipt_naming_another_reminder_is_caught():
    """The check the happy path makes (``done_targets == [the new row's id]``) must go red when the ``done`` closes ANOTHER reminder's
    ask, or closes nothing."""
    rows = [(1, {"action": "reminder.create", "outcome": "allowed", "reminder": "id-new"}, []),
            (2, {"action": "reminder.create", "outcome": "allowed", "reminder": "id-other"}, []),
            (3, {"action": "reminder.create", "outcome": "done"}, [2])]
    assert done_targets(rows, "reminder.create") == ["id-other"] != ["id-new"]
    assert done_targets([rows[0], (3, rows[2][1], [])], "reminder.create") == [None]
    assert done_targets([rows[0], (3, rows[2][1], [1])], "reminder.create") == ["id-new"]          # and the right link passes


# ── the real kernel, on a scratch folder ───────────────────────────────────────────────────────────────────────────────────────
class Kernel:
    """``shadow_daemon.py`` as a child process. ``freeze`` / ``thaw`` stop and resume it (a reply that arrives too late);
    ``restart`` is a kill and a new start on the same folder (recovery then runs, as after a crash)."""

    def __init__(self, state: Path, people: list) -> None:
        self.state, self.people, self.proc, self.script = state, people, None, state / "slow_daemon.py"

    def start(self, delay_s: float = 0.0) -> None:
        """``delay_s`` > 0: the REAL daemon, with its ``door_ask`` handler sleeping that long AFTER it has decided and recorded
        (a reply that arrives too late). The kernel's own logic is untouched."""
        if os_shadow.read_marker(str(self.state)) is None:      # as the install tool leaves it, a minute later (no real wait)
            wall, mono, boot = os_shadow.clock()
            os_shadow.write_marker(str(self.state), wall - 60, mono - 60, boot, os_shadow.SETTLE_S)
        os.chmod(self.state, 0o700)
        (self.state / "people.json").write_text(json.dumps({"people": self.people}))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZOE_", "OSLAB_"))}
        cmd = [sys.executable, "-B", str(DAEMON), "--dir", str(self.state)]
        if delay_s:
            self.script.write_text(
                "import sys, time\nsys.path[:0] = [%r]\nimport shadow_daemon as sd\n"
                "real = sd.ShadowServer._op_door_ask\n"
                "def slow(self, conn, a):\n    out = real(self, conn, a)\n    time.sleep(%r)\n    return out\n"
                "sd.ShadowServer._op_door_ask = slow\nraise SystemExit(sd.main(['--dir', %r]))\n"
                % (str(DAEMON.parent), delay_s, str(self.state)))
            cmd = [sys.executable, "-B", str(self.script)]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env=env)
        assert self.proc.stdout.readline().startswith("zoe-os shadow kernel up")
        os_shadow._reset_for_tests()
        self._wait_accepting()

    def _wait_accepting(self, timeout: float = 15.0) -> None:
        end, last = time.monotonic() + timeout, None
        while time.monotonic() < end:
            k = os_shadow._Kernel()
            try:
                k.call("panel", "describe")
                return
            except (OSError, os_shadow.KernelUnavailable, os_shadow.KernelProtocol) as exc:
                last = exc
                time.sleep(0.05)
            finally:
                for skill in list(k.conns):
                    k.drop(skill)
        raise AssertionError(f"the kernel never answered a round trip: {type(last).__name__}")

    def kill(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=10)
            self.proc.stdout.close()
            self.proc = None

    def restart(self) -> None:
        self.kill()
        self.start()

    def events(self, kind: str) -> list:
        db = self.state / "kernel" / "zoe-os.db"
        if not db.exists():
            return []
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
            rows = con.execute("SELECT payload FROM events WHERE kind = ?", (kind,)).fetchall()
        return [json.loads(p) for (p,) in rows]

    def receipt_rows(self) -> list:
        """``[(seq, payload, caused_by seqs)]`` of every action receipt, as the kernel stored them."""
        db = self.state / "kernel" / "zoe-os.db"
        if not db.exists():
            return []
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
            rows = con.execute("SELECT seq, payload, caused_by FROM events WHERE kind = 'action_receipt'").fetchall()
        return [(seq, json.loads(p), json.loads(c) if c else []) for seq, p, c in rows]

    def done_targets(self, action: str) -> list:
        return done_targets(self.receipt_rows(), action)

    def receipts(self, action: str, outcome: str | None = None) -> list:
        return [p for p in self.events("action_receipt")
                if p.get("action") == action and (outcome is None or p.get("outcome") == outcome)]

    async def wait_receipts(self, action: str, outcome: str, n: int = 1, timeout: float = 8.0) -> list:
        end = time.monotonic() + timeout
        while time.monotonic() < end and len(self.receipts(action, outcome)) < n:
            await asyncio.sleep(0.05)
        return self.receipts(action, outcome)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """One household (Scenario World store, clock, scheduler, delivery) + one real kernel, both on scratch folders."""
    state = tmp_path if len(str(tmp_path / "k.sock")) <= SOCK_MAX else Path(tempfile.mkdtemp(prefix="rjk"))
    assert_isolated(state)
    house = Household(monkeypatch)
    # the household's members are the ones the kernel is told about (the roster the service would write)
    house.store.insert("users", id=ADULT, name="Demo A", role="user")
    house.store.insert("auth_users", user_id=ADULT, username=ADULT, role="user")
    kernel = Kernel(state, [{"id": ADULT, "role": "adult"}, {"id": CHILD, "role": "child", "guardians": [ADULT]}])
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_REMINDERS", "kernel")
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)       # a cold child process on a busy box; the lost-reply test restores 0.150
    monkeypatch.setattr(kernel_door, "STRICT_SCOPE", True, raising=False)
    house.kernel = kernel
    calls: list = []
    real_record = rs.write_receipts.record

    def spy(user_id, kind, row_id="", source=""):
        calls.append((user_id, kind, row_id, source))
        return house.real_record(user_id, kind, row_id, source)       # through to the real store (a control swaps this out)

    monkeypatch.setattr(rs.write_receipts, "record", spy)
    house.receipt_calls, house.real_record = calls, real_record
    kernel.start()
    try:
        yield house
    finally:
        os_shadow._reset_for_tests()
        kernel.kill()
        if state is not tmp_path:
            shutil.rmtree(state, ignore_errors=True)


def _payload(minutes: int = 4) -> ReminderCreate:
    due = house_now_plus(minutes)
    return ReminderCreate(title=TITLE, due_date=due[0], due_time=due[1])


_CLOCK = {}


def house_now_plus(minutes: int):
    from datetime import timedelta

    t = _CLOCK["house"].clock.now() + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M")


async def make_reminder(house, user_id: str = ADULT) -> dict:
    _CLOCK["house"] = house
    with kernel_door.request_scope():
        return await rs.create_reminder_record(_payload(), user={"user_id": user_id, "role": "user"}, db=house.store.handle(),
                                               stamps_at=rs.stamps_now())


def assert_write_receipt(house, rid: str) -> None:
    """The write receipt the reply guard reads: the service CALLED ``write_receipts.record`` for this row (seen by the spy), AND the
    receipt is STORED: read back from the user's list by this row's id (unique, so another test's leftover turn context or receipts
    cannot hide or fake it). A ``record`` that silently drops the receipt fails the second half."""
    assert [c for c in house.receipt_calls if c[:3] == (ADULT, "reminder", rid)] == [(ADULT, "reminder", rid, "create_reminder_record")]
    stored = [r for r in rs.write_receipts.since(ADULT, 0.0) if r.kind == "reminder" and r.row_id == rid]
    assert len(stored) == 1, f"record() was called but stored {len(stored)} receipts for this row"


def count(house, table: str, where: str = "1=1", params=()) -> int:
    return len(house.store.rows(table, where, params))


class KnownGap(AssertionError):
    """Raised ONLY by the last line of a known-gap test, after its setup and preconditions passed. Each strict xfail below is
    ``xfail(strict=True, raises=KnownGap)``: a setup crash or a broken precondition is some other exception, so the test is RED, not
    an "expected failure"; and a fixed gap is an unexpected pass, which strict also turns red."""


def _the_gap_is_still_there(present: bool, what: str) -> None:
    if present:
        raise KnownGap(what)


def _marker(test, name: str):
    return next(m for m in test.pytestmark if m.name == name)


# ── the four stages, one at a time ─────────────────────────────────────────────────────────────────────────────────────────────
async def test_happy_path_decision_commit_schedule_delivery(world):
    house, k = world, world.kernel
    made = await make_reminder(house)
    rid = made["id"]
    # 1. DECISION: the kernel said allow, then closed it done; both name this row's id
    done = await k.wait_receipts("reminder.create", "done")
    allowed = k.receipts("reminder.create", "allowed")
    assert [p.get("reminder") for p in allowed] == [rid] and [p.get("owner") for p in allowed] == [ADULT], allowed
    assert len(done) == 1 and len(k.receipts("reminder.create")) == 2, k.receipts("reminder.create")
    assert k.done_targets("reminder.create") == [rid], k.receipt_rows()          # the done closes THIS reminder's ask, not another's
    assert k.receipts("reminder.create", "uncertain") == []
    # 2. COMMIT: exactly one row, and the write receipt the reply guard reads
    assert count(house, "reminders", "deleted = 0") == 1
    assert_write_receipt(house, rid)
    # 3. SCHEDULE: one unfired scheduled row and one job
    assert count(house, "proactive_scheduled", "fired = 0 AND item_id = ?", (rid,)) == 1
    assert len(house.scheduler.jobs) == 1
    # 4. DELIVERY: once per channel at the time, and nothing more after five minutes
    assert await house.advance(minutes=3) == [] and house.delivered == []
    assert len(await house.advance(minutes=1)) == 1
    assert sorted((d["to"], d["via"]) for d in house.delivered) == [(ADULT, "panel"), (ADULT, "push")], house.delivered
    await house.advance(minutes=5)
    assert len(house.delivered) == 2, house.delivered
    assert not house.violations(), house.violations()


# ── variants ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Lines(logging.Handler):
    """The door's own log line per ask (``ZOE_OS_ACT ... decision=...``)."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list = []

    def emit(self, record) -> None:
        msg = record.getMessage()
        if "ZOE_OS_ACT" in msg:
            self.lines.append(msg)

    def decisions(self) -> list:
        return [dict(f.split("=", 1) for f in line.split() if "=" in f).get("decision") for line in self.lines]


@pytest.fixture
def acts():
    handler, lg = _Lines(), logging.getLogger("os_shadow")
    old = (lg.level, lg.propagate)
    lg.setLevel(logging.INFO)
    lg.addHandler(handler)
    yield handler
    lg.removeHandler(handler)
    lg.setLevel(old[0])


async def _one_reminder_one_delivery(house, rid: str) -> None:
    """Stages 2-4, shared: one row, one unfired scheduled row, one job; then one delivery per channel, and no more."""
    assert count(house, "reminders", "deleted = 0") == 1
    assert count(house, "proactive_scheduled", "fired = 0 AND item_id = ?", (rid,)) == 1
    assert len(house.scheduler.jobs) == 1
    await house.advance(minutes=4)
    assert sorted((d["to"], d["via"]) for d in house.delivered) == [(ADULT, "panel"), (ADULT, "push")], house.delivered
    await house.advance(minutes=5)
    assert len(house.delivered) == 2, house.delivered
    assert not house.violations(), house.violations()


async def test_kernel_down_not_checked_still_one_row_and_one_delivery(world, acts):
    world.kernel.kill()
    made = await make_reminder(world)
    assert acts.decisions() == ["not_checked"], acts.lines
    await _one_reminder_one_delivery(world, made["id"])


async def test_lost_reply_before_commit_one_row_one_delivery_kernel_entry_ends_uncertain(world, acts, monkeypatch):
    house, k = world, world.kernel
    k.kill()
    k.start(delay_s=0.8)                                         # the answer is decided and recorded, then arrives 0.8 s late
    assert os_shadow.ASK_DEADLINE_S == 2.0
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 0.150)      # the live budget
    made = await make_reminder(house)                            # the door gave up at 150 ms and let the change through
    assert acts.decisions() == ["not_checked"], acts.lines
    allowed = await k.wait_receipts("reminder.create", "allowed")     # the kernel DID record its allow ...
    assert [p.get("reminder") for p in allowed] == [made["id"]]
    assert k.receipts("reminder.create", "done") == []                # ... but was never told the change was made
    k.restart()                                                       # recovery: an ask that never closed is UNCERTAIN, not "done"
    uncertain = k.receipts("reminder.create", "uncertain")
    assert len(uncertain) == 1, k.events("action_receipt")
    assert k.receipts("reminder.create", "done") == []
    await _one_reminder_one_delivery(house, made["id"])


async def test_zoe_data_restart_between_create_and_due_time_still_one_delivery(world, monkeypatch):
    house = world
    made = await make_reminder(house)
    (old_job,) = house.scheduler.jobs.values()                        # the old process's job (a persisted job store would keep it)
    house.scheduler.jobs.clear()                                      # the restart: the new process's scheduler is empty
    monkeypatch.setattr("proactive.scheduler.job_exists", lambda job_id: job_id in house.scheduler.jobs)
    import proactive.engine as engine

    assert await engine.reconcile_scheduled_jobs() == 1               # the startup reconcile rebuilds the job
    assert len(house.scheduler.jobs) == 1
    await house.advance(minutes=4)
    await old_job.func(**old_job.kwargs)                              # and the old job (misfire catch-up) fires too
    assert sorted((d["to"], d["via"]) for d in house.delivered) == [(ADULT, "panel"), (ADULT, "push")], house.delivered
    await house.advance(minutes=5)
    assert len(house.delivered) == 2, house.delivered
    assert count(house, "reminders", "deleted = 0") == 1 and made["id"]
    assert not house.violations(), house.violations()


@pytest.mark.xfail(strict=True, raises=KnownGap, reason="no idempotency key yet: a retry creates a second reminder")
async def test_retry_after_a_lost_reply_after_the_commit_makes_one_reminder(world):
    """The commit LANDED but the caller never got the response, so the client asks again with the same words. The route takes no
    request id (``ReminderCreate`` has none), so today the second call is a second reminder, and so a second delivery. When a
    key lands this flips to a pass and the mark must come off; the companion case, the SAME key with DIFFERENT arguments must not
    write a second row, cannot be written until then."""
    first = await make_reminder(world)
    assert first["id"] and count(world, "reminders", "deleted = 0") == 1       # setup: the first create committed one row
    await make_reminder(world)                                                  # the retry
    _the_gap_is_still_there(count(world, "reminders", "deleted = 0") != 1, "the retry made a second reminder")


async def test_control_a_setup_crash_in_the_retry_gap_test_is_red_not_xfail(world, monkeypatch):
    async def crash(*_a, **_k):
        raise RuntimeError("setup crashed")

    monkeypatch.setattr(sys.modules[__name__], "make_reminder", crash)
    assert _marker(test_retry_after_a_lost_reply_after_the_commit_makes_one_reminder, "xfail").kwargs["raises"] is KnownGap
    with pytest.raises(RuntimeError):                                           # not KnownGap: pytest would report a failure
        await test_retry_after_a_lost_reply_after_the_commit_makes_one_reminder(world)


async def test_control_a_record_that_drops_the_receipt_fails_the_commit_stage(world):
    """``record`` is still CALLED (the spy sees it) but stores nothing: the commit-stage receipt assertion must go red."""
    world.real_record = lambda *a, **k: None
    made = await make_reminder(world)
    assert [c for c in world.receipt_calls if c[2] == made["id"]]              # it was called ...
    with pytest.raises(AssertionError, match="stored 0 receipts"):             # ... and the stored-receipt half catches the drop
        assert_write_receipt(world, made["id"])


# ── control: the fake kernel cannot pass the real-receipt assertions ─────────────────────────────────────────────────────────
async def test_control_a_fake_kernel_leaves_no_receipts_in_the_real_state_folder(world, monkeypatch):
    """Point the door at a fake kernel (``test_kernel_door.AreaKernel``, answers allow on a socket and keeps nothing) instead of
    the real one: the reminder is made and the door was asked, but the real kernel's record holds NOTHING, which is exactly
    what the happy path's receipt assertions (``allowed`` then ``done``, naming the row) would catch."""
    from test_kernel_door import AreaKernel

    fake, fake_dir = AreaKernel(), Path(tempfile.mkdtemp(prefix="fk"))
    try:
        (fake_dir / "creds.json").write_text(json.dumps({"socket": fake.path, "creds": {s: c.hex() for s, c in fake.creds.items()}}))
        (fake_dir / "people.json").write_text(json.dumps({"people": [ADULT]}))
        monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(fake_dir))
        os_shadow._reset_for_tests()
        made = await make_reminder(world)
        assert made["id"] and count(world, "reminders", "deleted = 0") == 1
        assert world.kernel.receipts("reminder.create") == []        # so the happy path's receipt assertions fail on a fake
    finally:
        os_shadow._reset_for_tests()
        fake.close()
        shutil.rmtree(fake_dir, ignore_errors=True)


# ── DELIVERY: a sender that accepts versus one that accepts nothing ─────────────────────────────────────────────────────────────
# Send ATTEMPTS are counted apart from deliveries ACCEPTED (what a phone would have received). The panel's spoken lane is the
# household's (``house.delivered`` via="panel"); the phone push is the REAL ``engine._send_push`` over a counting
# ``routers.push.send_push_to_user``. Today:
#   HOLDS  an accepted send is fired once and never re-sent by a second fire of the same job (the claim);
#   HOLDS  a send that is accepted by nobody (returns 0 or raises: ``_send_push`` turns both into 0) is NOT counted as delivered:
#          the reminder lands in the in-app notification centre (``notifications`` row, ``delivered = 0``) instead;
#   HOLDS  the phone ledger keeps an UNCERTAIN send (transport died mid-send) as ``uncertain`` and never re-sends it (at most once),
#          and releases a send that provably never left (``retry``);
#   GAP    when nothing is accepted AND the in-app fallback also fails, the row is still marked ``fired = 1`` (the engine logs
#          "marked fired without push/in-app delivery"): the reminder is lost, no retry (strict xfail below);
#   GAP    when the ``fired = 1`` write itself fails AFTER an accepted send, the claim is released and a retry delivers the
#          reminder again (the documented at-least-once residual of ``_fire_reminder``; strict xfail below).
class Sender:
    """A phone-push sender. ``mode``: ``accept`` (reaches one device), ``nothing`` (reaches none), ``raise`` (the transport fails)."""

    def __init__(self, mode: str) -> None:
        self.mode, self.attempts, self.accepted = mode, 0, 0

    async def __call__(self, user_id, message, extra=None, **_k) -> int:
        self.attempts += 1
        if self.mode == "raise":
            raise ConnectionError("push service unreachable")
        if self.mode == "accept":
            self.accepted += 1
            return 1
        return 0


@pytest.fixture
def delivery(monkeypatch):
    import proactive.engine as engine

    real_send_push = engine._send_push                 # the production one, taken BEFORE the household swaps in its inbox
    house = Household(monkeypatch)
    house.store.insert("users", id=ADULT, name="Demo A", role="user")
    house.store.insert("auth_users", user_id=ADULT, username=ADULT, role="user")
    monkeypatch.setattr(engine, "_send_push", real_send_push)
    monkeypatch.delenv("ZOE_OS_REMINDERS", raising=False)         # no kernel in this section: delivery only
    house.use_sender = lambda mode: _install_sender(monkeypatch, mode)
    return house


def _install_sender(monkeypatch, mode: str) -> Sender:
    import routers.push as push_router

    sender = Sender(mode)

    async def send(user_id, message=None, extra=None, **k):
        return await sender(user_id, message, extra)

    monkeypatch.setattr(push_router, "send_push_to_user", send)
    return sender


def _scheduled_id(house) -> str:
    (row,) = house.store.rows("proactive_scheduled")
    return row["id"]


async def _due(house, mode: str):
    sender = house.use_sender(mode)
    await make_reminder(house)
    house._due = _scheduled_id(house)
    await house.advance(minutes=4)
    return sender


def _in_app(house) -> list:
    return house.store.rows("notifications", "type = 'reminder'")


async def test_delivery_accepting_sender_is_fired_once_and_never_resent(delivery):
    house = delivery
    sender = await _due(house, "accept")
    assert (sender.attempts, sender.accepted) == (1, 1)
    assert [d["via"] for d in house.delivered] == ["panel"]                       # the spoken lane; the push is the sender's
    assert house.store.rows("proactive_scheduled")[0]["fired"] == 1 and _in_app(house) == []
    from proactive.triggers.reminders import _fire_reminder

    await _fire_reminder(house._due)                                               # the same job fires again (a retry)
    assert (sender.attempts, len(house.delivered)) == (1, 1)
    assert not house.violations(), house.violations()


@pytest.mark.parametrize("mode", ["nothing", "raise"])
async def test_delivery_a_sender_that_accepts_nothing_is_not_counted_as_delivered(delivery, mode):
    house = delivery
    sender = await _due(house, mode)
    assert (sender.attempts, sender.accepted) == (1, 0)                            # tried once, nothing was accepted
    notes = _in_app(house)
    assert len(notes) == 1 and not notes[0]["delivered"], notes                    # the in-app centre holds it, unread
    assert not house.violations(), house.violations()


class _FailsOn:
    """The engine's database handle, except that a statement containing ``needle`` raises (a store that fails at that write)."""

    def __init__(self, inner, needle: str) -> None:
        self.inner, self.needle = inner, needle

    def execute(self, sql, params=()):
        if self.needle in " ".join(str(sql).split()):
            raise RuntimeError("store write failed")
        return self.inner.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _break_engine_writes(monkeypatch, needle: str) -> None:
    import contextlib

    import proactive.engine as engine

    inner_ctx = engine._get_compat_db

    @contextlib.asynccontextmanager
    async def ctx(*a, **k):
        async with inner_ctx(*a, **k) as db:
            yield _FailsOn(db, needle)

    monkeypatch.setattr(engine, "_get_compat_db", ctx)


@pytest.mark.xfail(strict=True, raises=KnownGap,
                   reason="nothing accepted and the in-app fallback fails too: the row is still marked fired=1 "
                          "(engine logs 'marked fired without push/in-app delivery'), so the reminder is lost")
async def test_delivery_nothing_accepted_anywhere_is_not_marked_fired(delivery, monkeypatch):
    house = delivery
    _break_engine_writes(monkeypatch, "INSERT INTO notifications")
    sender = await _due(house, "nothing")
    assert (sender.attempts, sender.accepted) == (1, 0) and _in_app(house) == []          # setup: tried once, nothing took it
    (row,) = house.store.rows("proactive_scheduled")
    _the_gap_is_still_there(row["fired"] == 1, "marked fired with nothing delivered anywhere (expected: still owed)")


@pytest.mark.xfail(strict=True, raises=KnownGap,
                   reason="the fired=1 write fails AFTER an accepted send: the claim is released and a retry delivers "
                          "again (the documented at-least-once residual of _fire_reminder)")
async def test_delivery_retry_after_a_failed_fired_mark_does_not_deliver_twice(delivery, monkeypatch):
    house = delivery
    sender = house.use_sender("accept")
    await make_reminder(house)
    sched = _scheduled_id(house)
    from proactive.triggers.reminders import _fire_reminder

    house.clock.advance(minutes=4)
    with monkeypatch.context() as m:
        _break_engine_writes(m, "SET fired = 1")
        with pytest.raises(RuntimeError):
            await _fire_reminder(sched)                                            # accepted by the phone, then the mark fails
    assert sender.accepted == 1                                                    # setup: the phone took it once
    await _fire_reminder(sched)                                                    # the retry (reconcile / listener)
    _the_gap_is_still_there(sender.accepted != 1 or len([d for d in house.delivered if d["via"] == "panel"]) != 1,
                            f"the phone got it {sender.accepted} times")


async def test_control_a_setup_crash_in_a_delivery_gap_test_is_red_not_xfail(delivery, monkeypatch):
    assert _marker(test_delivery_nothing_accepted_anywhere_is_not_marked_fired, "xfail").kwargs["raises"] is KnownGap
    assert _marker(test_delivery_retry_after_a_failed_fired_mark_does_not_deliver_twice, "xfail").kwargs["raises"] is KnownGap

    async def crash(*_a, **_k):
        raise RuntimeError("setup crashed")

    monkeypatch.setattr(sys.modules[__name__], "_due", crash)
    with pytest.raises(RuntimeError):
        await test_delivery_nothing_accepted_anywhere_is_not_marked_fired(delivery, monkeypatch)
    assert not issubclass(RuntimeError, KnownGap)


# the phone LEDGER (reminder_delivery, ZOE_REMINDER_PHONE_DELIVERY=on): at most once per (reminder, channel)
@pytest.fixture
def phone(delivery, monkeypatch):
    import reminder_delivery as rd

    monkeypatch.setenv("ZOE_REMINDER_PHONE_DELIVERY", "on")

    async def adult(_uid):
        return "adult"

    async def prefs(_uid):
        return {rd.PREF_KEY: {"channels": ["web_push"]}}

    async def one(_uid):
        return 1

    monkeypatch.setattr(rd, "_audience", adult)
    monkeypatch.setattr(rd, "_member_prefs", prefs)
    monkeypatch.setattr(rd, "_subscription_count", one)

    class P:
        sent = 0
        mode = "raise_mid_send"

    async def send(_uid, _title, _body, _url):
        P.sent += 1
        if P.mode == "raise_mid_send":
            raise ConnectionError("link died mid-send")        # may or may not have reached the phone
        if P.mode == "raise_before_send":
            raise TypeError("bad call")                         # provably never left the box
        return 1

    monkeypatch.setattr(rd, "_send_web_push", send)
    P.rd, P.house = rd, delivery
    P.sent = 0
    return P


def _ledger(house) -> list:
    return [r["value"] for r in house.store.rows("app_settings", "key LIKE 'reminder_phone:%'")]


async def test_phone_ledger_an_unknown_receipt_is_kept_uncertain_and_never_resent(phone):
    rd = phone.rd
    first = await rd.deliver(ADULT, "reminder", "x", "", dedupe_id="r1", sensitive=False, dry_run=False)
    assert first.outcomes["web_push"] == "failed:ConnectionError" and phone.sent == 1
    assert _ledger(phone.house) == ["uncertain"]                  # the ledger says "we do not know", not "delivered"
    phone.mode = "ok"
    again = await rd.deliver(ADULT, "reminder", "x", "", dedupe_id="r1", sensitive=False, dry_run=False)
    assert again.outcomes["web_push"] == "skipped:duplicate" and phone.sent == 1      # at most once: not re-sent


async def test_phone_ledger_a_send_that_never_left_is_released_and_retried(phone):
    rd = phone.rd
    phone.mode = "raise_before_send"
    first = await rd.deliver(ADULT, "reminder", "x", "", dedupe_id="r2", sensitive=False, dry_run=False)
    assert first.outcomes["web_push"].startswith("failed:") and _ledger(phone.house) == []     # claim released
    phone.mode = "ok"
    second = await rd.deliver(ADULT, "reminder", "x", "", dedupe_id="r2", sensitive=False, dry_run=False)
    assert second.outcomes["web_push"] == "delivered" and phone.sent == 2 and _ledger(phone.house) == ["sent"]
