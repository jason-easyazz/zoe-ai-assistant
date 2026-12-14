"""The shadow client against the REAL Zoe OS lab kernel: the wire cannot drift silently.

Runs ``labs/zoe-os/shadow_daemon.py`` as a subprocess (the production entry point, on a temp state dir) and drives ``os_shadow`` against
its socket: a list add matches, a forget removes the kernel's record, a member outside the roster is never proposed. Also pins the
client's constants and every op / argument it sends against ``zoe_os.wire``.

A forget is checked on the BYTES: every file in the state directory (the kernel's database, its WAL and shared-memory files, the daemon's
own files and the client's park file) is scanned for planted, invented markers, and the same scan before the forget is the control.

SKIPPED, with a named reason, when ``labs/zoe-os`` is not in this tree (the lab stack is unmerged draft PRs): the zoe-data side can land
without it, and this test starts proving the contract the day both are present. Test code may read ``labs/``; zoe-data never imports it.
Lab only: hand-run, one short kernel process, SQLite in a temp dir.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import pytest

kernel_door = pytest.importorskip("kernel_door")
os_shadow = pytest.importorskip("os_shadow", reason="the zoe-data shadow client (os_shadow.py) is not in this tree: nothing to hold to the wire")

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[3]
LAB = REPO / "labs" / "zoe-os"
DAEMON = LAB / "shadow_daemon.py"
pytestmark = [pytestmark, pytest.mark.skipif(
    not DAEMON.is_file(),
    reason="the lab Zoe OS kernel is not in this tree (labs/zoe-os/shadow_daemon.py): the shadow wire contract is unproven here")]

# invented, distinctive markers: each is searched for in raw bytes, so none may be a substring of anything else the kernel writes
MEMBER = "member-qv7a"
OTHER = "member-b"
ITEM = "zqx-plum-anchovy-item"
ITEM_AGAIN = "zqx-quince-kelp-item"
LIST = "zqx-larder-list"
#: the room AF_UNIX gives a socket path (108 bytes with the NUL on Linux), with a margin
SOCK_MAX = 100


@pytest.fixture
def state(tmp_path):
    """The daemon's state directory: ``tmp_path`` when ``k.sock`` inside it fits a Unix socket path, else a short temp dir that is
    removed afterwards (a long ``--basetemp`` must not turn into a bind error)."""
    if len(str(tmp_path / "k.sock")) <= SOCK_MAX:
        yield tmp_path
        return
    short = Path(tempfile.mkdtemp(prefix="osc"))
    try:
        yield short
    finally:
        shutil.rmtree(short, ignore_errors=True)


def start(state: Path, people: list, monkeypatch) -> subprocess.Popen:
    if os_shadow.read_marker(str(state)) is None:      # as the install tool leaves it, a minute later (no real wait)
        wall, mono, boot = os_shadow.clock()
        os_shadow.write_marker(str(state), wall - 60, mono - 60, boot, os_shadow.SETTLE_S)
    (state / "people.json").write_text(json.dumps({"people": people}))
    proc = subprocess.Popen([sys.executable, "-B", str(DAEMON), "--dir", str(state)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().startswith("zoe-os shadow kernel up")
    except BaseException:
        stop(proc)
        raise
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "shadow")
    os_shadow._reset_for_tests()
    _wait_accepting(proc)
    getattr(os_shadow, "revive", lambda: True)()                      # what zoe-data's start-up does (a turn never starts the worker)
    return proc


def _wait_accepting(proc: subprocess.Popen, timeout: float = 10.0) -> None:
    """The daemon's "up" line says it has BUILT, not that it answers: wait for one authenticated round trip (``describe``, a read) on
    a throwaway connection, so the first real call (a forget, which has no budget but the client's 0.5 s per socket operation) never
    meets a daemon still loading. Bounded; a daemon that never answers fails here, loudly, rather than as a parked forget."""
    end = time.monotonic() + timeout
    last: BaseException | None = None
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
    stop(proc)
    raise AssertionError(f"the kernel daemon never answered a round trip in {timeout}s: {type(last).__name__}")


def stop(proc: subprocess.Popen) -> None:
    os_shadow._reset_for_tests()
    proc.terminate()
    proc.wait(timeout=10)
    proc.stdout.close()


@pytest.fixture
def real_kernel(state, monkeypatch):
    proc = start(state, [MEMBER, OTHER], monkeypatch)
    try:
        yield state
    finally:
        stop(proc)


def settle(total, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if sum(os_shadow.counters().values()) >= total:
            return
        time.sleep(0.02)
    raise AssertionError(f"counters never reached {total}: {os_shadow.counters()}")


needs_forget = pytest.mark.skipif(
    not hasattr(os_shadow, "forget_user"),
    reason="this os_shadow has no forget_user (it arrives with the shadow train, #2631): the forget half of the contract runs again "
           "on its own once that is on main")


async def _request(coro):
    """The test plays the request (strict scope): the awaited work runs inside the ONE snapshot the middleware takes as it begins."""
    with kernel_door.request_scope():
        return await coro


def forget(member: str) -> int:
    return asyncio.run(os_shadow.forget_user(member))


def holds(state: Path, marker: str, *, kernel: bool | None = None) -> list:
    """The files under ``state`` whose raw bytes contain ``marker`` (relative names, sorted). ``kernel``: True = only the kernel's
    database files, False = only the daemon's and the client's own files, None = every regular file (the socket is not a file)."""
    found = []
    for root, _dirs, names in os.walk(state):
        for name in names:
            path = Path(root) / name
            rel = path.relative_to(state).as_posix()
            if kernel is not None and rel.startswith("kernel/") != kernel:
                continue
            if stat.S_ISREG(path.lstat().st_mode) and marker.encode() in path.read_bytes():
                found.append(rel)
    return sorted(found)


def kernel_db(state: Path) -> sqlite3.Connection:
    """A read-only look at the kernel's record (test inspection only; closed before the next kernel call)."""
    return sqlite3.connect(f"file:{state / 'kernel' / 'zoe-os.db'}?mode=ro", uri=True)


def known(state: Path) -> list:
    return json.loads((state / "known-people.json").read_text())["people"]


def what_still_names(state: Path, member: str) -> dict:
    """Every place in the kernel's record that names ``member``, by table (and event kind)."""
    with closing(kernel_db(state)) as db:
        return {
            "event_subject": db.execute("SELECT COUNT(*) FROM events WHERE subject = ?", (member,)).fetchone()[0],
            "people_links": db.execute("SELECT COUNT(*) FROM people WHERE person = ?", (member,)).fetchone()[0],
            "intents": db.execute("SELECT COUNT(*) FROM intents WHERE person = ?", (member,)).fetchone()[0],
            "event_payload_kinds": sorted(r[0] for r in db.execute(
                "SELECT DISTINCT kind FROM events WHERE instr(payload, ?) > 0", (json.dumps(member),))),
        }


#: what is left naming a forgotten member: NOTHING. The kernel's whole-person forget writes the notice and the ledger under a keyed
#: hash of the id (``subject_hash``, ``forget_ledger.subject``) and tombstones the member's grant records; the shadow's record-only grant
#: stays in memory (no new event names them until a restart re-grants a member still on the roster).
NOTHING_NAMES = {"event_subject": 0, "people_links": 0, "intents": 0, "event_payload_kinds": []}


def test_the_client_constants_and_ops_agree_with_the_kernels_wire_module():
    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import wire
    finally:
        sys.path.remove(str(LAB))
    assert os_shadow.WIRE_VERSION == wire.VERSION
    assert os_shadow.MAX_REPLY <= wire.MAX_REPLY
    sent = {"publish": {"kind", "subject", "payload"}, "act": {"action", "on_behalf_of", "args", "caused_by"},
            "forget": {"subject", "actor", "entity", "topic", "stamp", "area"}}
    for op, names in sent.items():
        assert op in wire.OPS and names <= set(wire.OPS[op]), op
        assert wire.check_args(op, {k: v for k, v in {"kind": "utterance", "subject": "s", "payload": {}, "action": "a", "on_behalf_of": "p",
                                                      "args": {}, "caused_by": [1], "actor": "p", "stamp": os_shadow.erase_stamp("p"),
                                                      "area": "memory"}.items()
                                         if k in wire.OPS[op]}) == ""


@needs_forget
def test_a_real_list_add_matches_and_the_forget_leaves_none_of_it_readable(real_kernel):
    state = real_kernel
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name=LIST, item=ITEM)
    settle(1)
    assert os_shadow.counters() == {"match": 1}                       # event + verified receipt + read-back, over the real socket
    with closing(kernel_db(state)) as db:
        receipts = [r[0] for r in db.execute("SELECT seq FROM events WHERE kind = 'action_receipt' AND subject = ?", (MEMBER,))]
    assert len(receipts) == 1
    for marker in (ITEM, LIST):                                         # control: the scan finds what is there
        assert holds(state, marker, kernel=True), marker
    assert what_still_names(state, MEMBER)["people_links"] >= 2

    assert forget(MEMBER) >= 2                                          # the utterance and its receipt (and what derives from them)

    for marker in (ITEM, LIST):                                         # the item and the receipt's arguments: in NO file, kernel or not
        assert holds(state, marker) == [], marker
    with closing(kernel_db(state)) as db:
        assert db.execute("SELECT tombstoned, payload, subject, mentions, caused_by FROM events WHERE seq = ?",
                          (receipts[0],)).fetchone() == (1, None, None, None, None)
    # nothing the member did is left, and nothing in the kernel's record names them in plaintext: no event, no link, no action
    # bookkeeping, no notice or ledger row (hashed), no grant record (tombstoned). Still on the roster: people.json names them.
    assert what_still_names(state, MEMBER) == NOTHING_NAMES
    assert holds(state, MEMBER, kernel=True) == []
    assert MEMBER in known(state)

    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item="rice")
    settle(2)
    assert os_shadow.counters() == {"match": 2}                       # the kernel is still serving after a forget
    # The kernel's own rule, pinned so nobody reads it as a client fault: it shields, for this member, the free text of what it
    # forgot ("forgotten means forever"), so the SAME item again is a counted refusal; anything else of theirs is recorded afresh.
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item=ITEM)
    settle(3)
    assert os_shadow.counters() == {"match": 2, "kernel_refused_live_did": 1}
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item="oats")
    settle(4)
    assert os_shadow.counters() == {"match": 3, "kernel_refused_live_did": 1}


def test_the_real_kernel_refuses_a_member_it_has_no_grant_from_and_the_client_names_it(real_kernel):
    # a roster member the daemon granted works; one NOT in people.json is stopped by the client before the socket
    os_shadow.note_add("member-z", source="spoken", list_type="shopping", list_name="Shopping", item="x")
    settle(1)
    assert os_shadow.counters() == {"member_not_in_roster": 1}


def test_an_oversized_item_is_a_named_refusal_not_a_crash(real_kernel):
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item="x" * 600)
    settle(1)
    assert os_shadow.counters() == {"kernel_refused_live_did": 1}       # the kernel's own argument check (wrong argument type)


# ---- the widened verbs, against the real kernel (os_shadow.note_act and the daemon's four acts) -------------------------------------
needs_verbs = pytest.mark.skipif(not hasattr(os_shadow, "note_act"),
                                 reason="this os_shadow predates the widened verbs (note_act): only list add is in the contract here")


@needs_verbs
@needs_forget
def test_a_reminder_an_alarm_and_a_remove_match_against_the_real_kernel(real_kernel, monkeypatch):
    import proactive.triggers.reminder_scan as scan
    from datetime import timedelta

    monkeypatch.setenv("ZOE_OS_SHADOW_VERBS", "list_add,list_remove,reminder_create,alarm_create")
    when = scan.zoe_now() + timedelta(minutes=45)
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item="oat milk")
    os_shadow.note_list_remove(MEMBER, source="skybridge", list_type="shopping", list_name="Shopping", item="oat milk")
    os_shadow.note_reminder_create(MEMBER, source="service", note="call the plumber", due_date=when.date().isoformat(),
                                   due_time=when.strftime("%H:%M"), recurring=False)
    os_shadow.note_alarm_create(MEMBER, source="service", time_hhmm="06:45", repeat="once")
    settle(4)
    assert os_shadow.counters_by_verb() == {v: {"match": 1} for v in ("list_add", "list_remove", "reminder_create", "alarm_create")}
    assert forget(MEMBER) >= 8                                          # four utterances and four receipts, all the member's


@needs_verbs
@needs_forget
def test_the_real_kernel_refuses_what_its_schema_cannot_take_and_the_client_names_it(real_kernel, monkeypatch):
    monkeypatch.setenv("ZOE_OS_SHADOW_VERBS", "alarm_create")
    os_shadow.note_alarm_create(MEMBER, source="service", time_hhmm="7:5", repeat="once")      # never sent: the client stops it
    # a repeating alarm is something the kernel's one-time alarm.set cannot say: the client counts it and never sends it either
    # (os_shadow.kernel_args; this line used to expect a match, from before the client stopped sending them)
    os_shadow.note_alarm_create(MEMBER, source="service", time_hhmm="06:45", repeat="weekdays")
    os_shadow.note_alarm_create(MEMBER, source="service", time_hhmm="06:45", repeat="once")    # what the verb CAN say: sent, matches
    settle(3)
    assert os_shadow.counters_by_verb() == {"alarm_create": {"not_expressible": 2, "match": 1}}


def removed_and_forgotten(state: Path, monkeypatch) -> subprocess.Popen:
    """MEMBER adds an item, is taken off the roster, and the next daemon (returned, still running) forgets them."""
    proc = start(state, [MEMBER, OTHER], monkeypatch)
    try:
        os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name=LIST, item=ITEM)
        settle(1)
        assert os_shadow.counters() == {"match": 1}
    finally:
        stop(proc)
    proc = start(state, [OTHER], monkeypatch)                           # MEMBER was taken off the roster
    try:
        assert known(state) == sorted([MEMBER, OTHER])                  # still forgettable: the kernel holds their record
        assert holds(state, MEMBER, kernel=False) == ["known-people.json"]      # control: the daemon's copy of the id is there
        assert forget(MEMBER) >= 2                                      # their old record is reached and erased
    except BaseException:
        stop(proc)
        raise
    return proc


@needs_forget
def test_a_member_taken_off_the_roster_is_forgotten_and_the_daemon_keeps_no_copy_of_their_id(state, monkeypatch):
    proc = removed_and_forgotten(state, monkeypatch)
    try:
        assert known(state) == [OTHER]                                  # rewritten once the kernel's forget had succeeded
        assert stat.S_IMODE((state / "known-people.json").stat().st_mode) == 0o600
        assert holds(state, MEMBER, kernel=False) == []                 # no daemon or client file holds the id, temp files included
        assert holds(state, ITEM) == [] and holds(state, LIST) == []
        assert what_still_names(state, MEMBER) == NOTHING_NAMES
        assert forget(MEMBER) == 0                                      # nothing is left to reach: the kernel no longer knows them
        assert forget("member-never") == 0                              # a stranger: the kernel never knew them
    finally:
        stop(proc)
    proc = start(state, [OTHER], monkeypatch)
    try:
        assert known(state) == [OTHER]                                  # a restart does not bring the id back
    finally:
        stop(proc)


@needs_forget
def test_a_forgotten_member_who_acts_again_is_recorded_afresh_and_stays_forgettable_off_the_roster(state, monkeypatch):
    """A whole-person forget erases what the member did and shields their words; it does not shield the PERSON: a member still on the
    roster who acts again is recorded afresh, and that new record is what keeps them forgettable once they leave the roster."""
    proc = start(state, [MEMBER, OTHER], monkeypatch)
    try:
        os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name=LIST, item=ITEM)
        settle(1)
        assert forget(MEMBER) >= 2
        os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="Shopping", item=ITEM_AGAIN)
        settle(2)
        assert os_shadow.counters() == {"match": 2}
    finally:
        stop(proc)
    proc = start(state, [OTHER], monkeypatch)
    try:
        assert known(state) == sorted([MEMBER, OTHER])                  # their NEW record keeps them forgettable
        assert forget(MEMBER) >= 2
        assert known(state) == [OTHER]
        assert holds(state, ITEM_AGAIN) == [] and holds(state, MEMBER, kernel=False) == []
    finally:
        stop(proc)


@needs_forget
def test_after_a_removed_member_is_forgotten_no_kernel_file_holds_their_id(state, monkeypatch):
    proc = removed_and_forgotten(state, monkeypatch)
    try:
        assert holds(state, MEMBER, kernel=True) == []
    finally:
        stop(proc)


# ---- the lists door (ZOE_OS_LISTS=kernel) against the real kernel -------------------------------------------------------------------------
def test_the_lists_door_client_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``list_service`` asks the REAL daemon: an adult's household delete is allowed and closed ``done``; a child's is refused with the
    kernel's own code and nothing is written; a stranger is refused; the panel may add. The kernel's file holds ids only."""
    import list_service

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import lists as kernel_lists, wire
    finally:
        sys.path.remove(str(LAB))
    assert tuple(os_shadow.DOOR_VERBS) == tuple(kernel_lists.VERBS)
    assert {kernel_lists.UNKNOWN_PERSON, kernel_lists.NOT_OWNER, kernel_lists.ADULTS_ONLY, kernel_lists.NOT_IN_MANIFEST} \
        <= set(os_shadow.DOOR_REFUSALS)
    assert {"verb", "person", "via", "list", "items", "owner", "visibility", "turn", "stamps"} == set(wire.OPS["list_ask"])
    assert {"ask", "outcome", "stamps"} == set(wire.OPS["list_report"])
    assert os_shadow.KERNEL_ERASED == kernel_lists.ERASED and kernel_lists.ERASED not in os_shadow.DOOR_REFUSALS

    class DB:
        def __init__(self):
            self.writes = []

        async def fetch(self, sql, *args):
            return [{"id": "list-zqx", "user_id": MEMBER, "visibility": "family"}]

        async def execute(self, sql, *params):
            self.writes.append(sql.split()[0])

    kid = "member-kid"
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"},
                         {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_LISTS", "kernel")
        monkeypatch.setenv("ZOE_OS_LISTS_ASK_MS", "2000")       # a cold subprocess on a busy box; the deadline has its own test

        async def run():
            ok, panel, refused = DB(), DB(), DB()
            await list_service.delete_list_record(ok, user_id=OTHER, list_id="list-zqx")
            await list_service.create_item_record(panel, list_id="list-zqx", text=ITEM, user_id="guest-kiosk")
            out = []
            for who in (kid, "member-nobody"):
                with pytest.raises(list_service.ListRefused) as exc:
                    await list_service.delete_list_record(refused, user_id=who, list_id="list-zqx")
                out.append(exc.value.reason)
            return ok.writes, panel.writes, refused.writes, out

        assert asyncio.run(_request(run())) == (["UPDATE"], ["INSERT"], [], ["adults_only", "unknown_person"])
        end = time.monotonic() + 10
        rows: list = []
        while time.monotonic() < end and len(rows) < 2:
            with closing(kernel_db(state)) as con:
                rows = con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchall()
            time.sleep(0.05)
        assert len(rows) == 2                                    # both allowed changes were reported and closed
        with closing(kernel_db(state)) as con:
            assert con.execute("SELECT COUNT(*) FROM intents WHERE receipt_seq IS NULL").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM snapshot_dependencies").fetchone()[0] == 0
        assert holds(state, ITEM) == [] and holds(state, "guest-kiosk") == [] and holds(state, "member-nobody") == []
    finally:
        stop(proc)


# ---- the reminders door (ZOE_OS_REMINDERS=kernel) against the real kernel -----------------------------------------------------------------
def test_the_reminders_door_client_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``reminder_service`` asks the REAL daemon on the area-neutral ops: an adult's edit of a child's reminder is allowed and
    closed ``done``; a child's delete of an adult's household reminder is refused with the kernel's own code and nothing is
    written; someone the roster does not name is refused, as actor and as the person a reminder is for. The kernel's file holds
    ids only: never the title. Control run: with ``reminders`` left out of the kernel's areas (``Kernel.__init__``) every ask is
    ``not_checked reason=protocol``, nothing is refused and this fails at the first ``ReminderRefused``."""
    import reminder_service as rs

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import door as kernel_door_mod, remind_door, wire
    finally:
        sys.path.remove(str(LAB))
    area = os_shadow.AREAS["reminders"]
    assert tuple(area.verbs) == tuple(remind_door.VERBS) and remind_door.AREA.name == "reminders"
    assert (area.ask_op, area.report_op, area.target, area.parts, area.named) == ("door_ask", "door_report", "target", None, True)
    assert {"area", "verb", "person", "via", "target", "parts", "owner", "visibility", "turn", "stamps"} == set(wire.OPS["door_ask"])
    assert {"ask", "outcome", "stamps"} == set(wire.OPS["door_report"])
    assert {kernel_door_mod.UNKNOWN_PERSON, kernel_door_mod.NOT_OWNER, kernel_door_mod.ADULTS_ONLY, kernel_door_mod.NOT_IN_MANIFEST} \
        <= set(os_shadow.DOOR_REFUSALS) and set(rs.ReminderRefused.lines) <= set(os_shadow.DOOR_REFUSALS)
    assert os_shadow.KERNEL_ERASED == kernel_door_mod.ERASED

    kid, rid, word = "member-kid", "rem_bar_0001", "womble"

    class _Cur:
        def __init__(self, row):
            self.row = row

        async def fetchone(self):
            return self.row

    class DB:
        def __init__(self, owner, visibility):
            self.writes = []
            self.row = {"id": rid, "user_id": owner, "title": word, "visibility": visibility, "due_date": "2099-06-15", "due_time": "08:00",
                        "recurring_pattern": None, "is_active": 1, "acknowledged": 0, "deleted": 0, "snoozed_until": None}

        async def execute(self, sql, params=()):
            if sql.lstrip().upper().startswith("SELECT"):
                return _Cur(dict(self.row))
            self.writes.append(sql.split()[0])
            return _Cur(None)

        async def commit(self):
            pass

    async def _noop(*a, **k):
        return None

    for name in ("require_feature_access", "_cancel_reminder_jobs_safe", "_reschedule_reminder_due_safe"):
        monkeypatch.setattr(rs, name, _noop)
    monkeypatch.setattr(rs.broadcaster, "broadcast", _noop)
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"},
                         {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_REMINDERS", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)      # a cold subprocess on a busy box; the deadline has its own test

        def actor(who):
            return {"user_id": who, "role": "user"}

        async def run():
            ok, own, refused = DB(kid, "family"), DB(kid, "personal"), DB(MEMBER, "family")
            await rs.update_reminder_record(ok, actor(OTHER), rid, {"title": word + " two"})       # an adult, for a child
            await rs.acknowledge_reminder_record(own, actor(kid), rid)                              # their own
            out = []
            for who, db in ((kid, refused), ("member-nobody", refused), (OTHER, DB("member-nobody", "family"))):
                with pytest.raises(rs.ReminderRefused) as exc:
                    await rs.delete_reminder_record(db, actor(who), rid)
                out.append((exc.value.reason, db.writes))
            return ok.writes, own.writes, out

        assert asyncio.run(_request(run())) == (["UPDATE"], ["UPDATE", "INSERT"], [("adults_only", []), ("unknown_person", []), ("unknown_person", [])])
        end = time.monotonic() + 10
        rows: list = []
        while time.monotonic() < end and len(rows) < 2:
            with closing(kernel_db(state)) as con:
                rows = con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchall()
            time.sleep(0.05)
        assert len(rows) == 2                                    # both allowed changes were reported and closed
        with closing(kernel_db(state)) as con:
            assert con.execute("SELECT COUNT(*) FROM intents WHERE receipt_seq IS NULL").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM snapshot_dependencies").fetchone()[0] == 0
            kept = [json.loads(p) for (p,) in con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%allowed%'")]
        assert sorted(p["action"] for p in kept) == ["reminder.done", "reminder.edit"] and all(p["reminder"] == rid for p in kept)
        assert holds(state, word) == [] and holds(state, "member-nobody") == []
    finally:
        stop(proc)


# ---- the calendar door (ZOE_OS_CALENDAR=kernel) against the real kernel -------------------------------------------------------------------
def test_the_calendar_door_client_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``calendar_service`` asks the REAL daemon: an adult's change to a child's household event and the panel's delete of the
    house's own are allowed and closed ``done``; a child's delete of an adult's household event, the panel's of a member's, and
    anything by or for someone the roster does not name are refused with the kernel's own code and nothing is written. The
    kernel's file holds ids only: never the title. Control run: with ``calendar_door.AREA`` left out of the kernel's areas
    (``Kernel.__init__``) every ask is ``not_checked reason=protocol``, nothing is refused and this fails at the first
    ``EventRefused``."""
    import calendar_service as cal
    import panel_principal

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import calendar_door, door as kernel_door_mod
    finally:
        sys.path.remove(str(LAB))
    area = os_shadow.AREAS["calendar"]
    assert tuple(area.verbs) == tuple(calendar_door.VERBS) and calendar_door.AREA.name == "calendar"
    assert (area.ask_op, area.report_op, area.target, area.parts, area.named) == ("door_ask", "door_report", "target", None, True)
    assert set(cal.EventRefused.lines) <= {kernel_door_mod.UNKNOWN_PERSON, kernel_door_mod.NOT_OWNER, kernel_door_mod.ADULTS_ONLY}

    kid, eid, word = "member-kid", "ev_bar_0001", "womble"

    class DB:
        def __init__(self):
            self.writes = []

        async def execute(self, sql, params=()):
            self.writes.append(sql.split()[0])

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"},
                         {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_CALENDAR", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)      # a cold subprocess on a busy box; the deadline has its own test
        house, panel = panel_principal.HOUSEHOLD_OWNER_ID, panel_principal.HOUSEHOLD_VIEWER

        async def change(db, verb, who, owner, visibility):
            kw = {"event_id": eid, "actor": who, "owner": owner, "visibility": visibility, "stamps_at": cal.stamps_now()}
            if verb == "edit":
                await cal.update_event_record(db, updates=["title = ?"], params=[word, eid], **kw)
            else:
                await cal.delete_event_record(db, deleted_at="2099-06-01T00:00:00Z", **kw)

        async def run():
            ok, own = DB(), DB()
            await change(ok, "edit", OTHER, kid, "family")                 # an adult, a child's household event
            await change(own, "delete", panel, house, "family")            # the panel, the house's own
            out = []
            for verb, who, owner, visibility in (("delete", kid, MEMBER, "family"), ("delete", panel, MEMBER, "family"),
                                                 ("edit", OTHER, MEMBER, "personal"), ("edit", "member-nobody", MEMBER, "family"),
                                                 ("edit", OTHER, "member-nobody", "family")):
                db = DB()
                with pytest.raises(cal.EventRefused) as exc:
                    await change(db, verb, who, owner, visibility)
                out.append((exc.value.reason, db.writes))
            return ok.writes, own.writes, out

        assert asyncio.run(_request(run())) == (["UPDATE"], ["UPDATE"], [("adults_only", []), ("adults_only", []), ("not_owner", []),
                                                               ("unknown_person", []), ("unknown_person", [])])
        end = time.monotonic() + 10
        rows: list = []
        while time.monotonic() < end and len(rows) < 2:
            with closing(kernel_db(state)) as con:
                rows = con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchall()
            time.sleep(0.05)
        assert len(rows) == 2                                    # both allowed changes were reported and closed
        with closing(kernel_db(state)) as con:
            assert con.execute("SELECT COUNT(*) FROM intents WHERE receipt_seq IS NULL").fetchone()[0] == 0
            kept = [json.loads(p) for (p,) in con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%allowed%'")]
        assert sorted(p["action"] for p in kept) == ["event.delete", "event.edit"] and all(p["event"] == eid for p in kept)
        assert [p.get("owner") for p in sorted(kept, key=lambda p: p["action"])] == [None, kid]      # the house's own names nobody
        assert holds(state, word) == [] and holds(state, "member-nobody") == [] and holds(state, house) == [] and holds(state, panel) == []
    finally:
        stop(proc)


# ---- the notes and journal doors (ZOE_OS_NOTES / ZOE_OS_JOURNAL = kernel) against the real kernel -----------------------------------------
def test_the_notes_and_journal_doors_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``note_service`` and ``journal_service`` ask the REAL daemon: an author's own note and an adult's change to a child's
    household note are allowed and closed ``done``; an adult's change to a child's PRIVATE note and to a child's JOURNAL, a
    child's change to an adult's household note, a guest session and a stranger are refused with the kernel's own code and
    nothing is written. The kernel's file holds ids only. Control run: with the two areas left out of the kernel's areas
    (``Kernel.__init__``) every ask is ``not_checked reason=protocol`` and this fails at the first refusal."""
    import journal_service as js
    import note_service as ns

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import notes_door
    finally:
        sys.path.remove(str(LAB))
    assert tuple(os_shadow.AREAS["notes"].verbs) == tuple(notes_door.NOTE_VERBS) and notes_door.NOTES.name == "notes"
    assert tuple(os_shadow.AREAS["journal"].verbs) == tuple(notes_door.JOURNAL_VERBS) and notes_door.JOURNAL.name == "journal"
    kid, nid, word = "member-kid", "note_bar_0001", "womble"

    class DB:
        def __init__(self):
            self.writes = []

        async def execute(self, sql, params=()):
            self.writes.append(sql.split()[0])

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"},
                         {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_NOTES", "kernel")
        monkeypatch.setenv("ZOE_OS_JOURNAL", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)      # a cold subprocess on a busy box; the deadline has its own test

        async def note(db, who, owner, visibility):
            await ns.update_note_record(db, note_id=nid, updates=["title = ?"], params=[word, nid], actor=who, owner=owner,
                                        visibility=visibility, stamps_at=ns.stamps_now())

        async def entry(db, who, owner):
            await js.delete_entry_record(db, entry_id=nid, actor=who, owner=owner, stamps_at=js.stamps_now())

        async def run():
            ok = DB()
            await note(ok, kid, kid, "personal")                           # the author
            await note(ok, OTHER, kid, "family")                           # an adult, a child's household note
            await entry(ok, kid, kid)                                      # the writer
            out = []
            for call, kind in ((lambda db: note(db, OTHER, kid, "personal"), ns.NoteRefused),
                               (lambda db: note(db, kid, MEMBER, "family"), ns.NoteRefused),
                               (lambda db: note(db, "guest", "guest", "personal"), ns.NoteRefused),
                               (lambda db: note(db, "member-nobody", "member-nobody", "personal"), ns.NoteRefused),
                               (lambda db: entry(db, MEMBER, kid), js.JournalRefused),
                               (lambda db: entry(db, "member-nobody", "member-nobody"), js.JournalRefused)):
                db = DB()
                with pytest.raises(kind) as exc:
                    await call(db)
                out.append((exc.value.reason, db.writes))
            return ok.writes, out

        assert asyncio.run(_request(run())) == (["UPDATE"] * 3, [("not_owner", []), ("adults_only", []), ("not_owner", []), ("unknown_person", []),
                                                       ("not_owner", []), ("unknown_person", [])])
        end = time.monotonic() + 10
        rows: list = []
        while time.monotonic() < end and len(rows) < 3:
            with closing(kernel_db(state)) as con:
                rows = con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchall()
            time.sleep(0.05)
        assert len(rows) == 3                                    # the three allowed changes were reported and closed
        with closing(kernel_db(state)) as con:
            kept = [json.loads(p) for (p,) in con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%allowed%'")]
        assert sorted(p["action"] for p in kept) == ["journal.delete", "note.edit", "note.edit"]
        assert all((p.get("note") or p.get("entry")) == nid for p in kept)
        assert holds(state, word) == [] and holds(state, "member-nobody") == [] and holds(state, "guest") == []
    finally:
        stop(proc)


# ---- the contacts door (ZOE_OS_PEOPLE=kernel) against the real kernel ---------------------------------------------------------------------
def test_the_contacts_door_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``people_service`` asks the REAL daemon. Today's rule: a child changes a household contact in an adult's book (allowed,
    closed ``done``) and the panel adds one; an adult's change to a child's PRIVATE contact, the panel's delete of a household
    one and a stranger are refused with the kernel's own code and nothing is written. The kernel's file holds ids only.
    Control run: with ``people_door.AREA`` left out of the kernel's areas every ask is ``not_checked`` and this fails at the
    first refusal."""
    import people_service as ps

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import people_door
    finally:
        sys.path.remove(str(LAB))
    assert tuple(os_shadow.AREAS["people"].verbs) == tuple(people_door.VERBS) and people_door.AREA.name == "people"
    assert people_door.HOUSEHOLD_CHANGE_ADULTS_ONLY is False
    kid, pid, word = "member-kid", "pp_bar_0001", "womble"

    class DB:
        def __init__(self):
            self.writes = []

        async def execute(self, sql, params=()):
            self.writes.append(sql.split()[0])

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"},
                         {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_PEOPLE", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)      # a cold subprocess on a busy box; the deadline has its own test

        async def change(db, entry, who, owner, visibility):
            await ps.write_contact(db, entry, (word, pid, owner), actor=who, person_id=pid, owner=owner, visibility=visibility,
                                   stamps_at=ps.stamps_now())

        async def run():
            ok = DB()
            await change(ok, "corrected_name", kid, MEMBER, "family")              # a child, a household contact
            await change(ok, "introduced", "guest", "guest", "family")             # the panel adds a household contact
            out = []
            for entry, who, owner, visibility in (("corrected_name", OTHER, kid, "personal"), ("tool_delete", "guest", MEMBER, "family"),
                                                  ("corrected_name", "member-nobody", MEMBER, "family")):
                db = DB()
                with pytest.raises(ps.ContactRefused) as exc:
                    await change(db, entry, who, owner, visibility)
                out.append((exc.value.reason, db.writes))
            return ok.writes, out

        assert asyncio.run(_request(run())) == (["UPDATE", "INSERT"], [("not_owner", []), ("not_owner", []), ("unknown_person", [])])
        end = time.monotonic() + 10
        rows: list = []
        while time.monotonic() < end and len(rows) < 2:
            with closing(kernel_db(state)) as con:
                rows = con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchall()
            time.sleep(0.05)
        assert len(rows) == 2                                    # both allowed changes were reported and closed
        with closing(kernel_db(state)) as con:
            kept = [json.loads(p) for (p,) in con.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload LIKE '%allowed%'")]
        assert sorted(p["action"] for p in kept) == ["contact.create", "contact.edit"] and all(p["contact"] == pid for p in kept)
        assert holds(state, word) == [] and holds(state, "member-nobody") == [] and holds(state, "guest") == []
    finally:
        stop(proc)


# ---- the music and home-control doors (ZOE_OS_MUSIC / ZOE_OS_HOME = kernel) against the real kernel ---------------------------------------
def test_the_action_doors_and_the_real_kernel_agree_on_verbs_the_two_levels_and_the_decision(state, monkeypatch):
    """``action_doors`` asks the REAL daemon. Home control has TWO LEVELS and ONE rule: production's copy
    (``action_doors.RESTRICTED_MAY`` / ``WHO_FREE`` / ``restricted_may``, used only while the kernel cannot be asked) is the
    kernel's own (``home_door``), compared VERB BY VERB over every home verb, so the two cannot disagree on anything. A device's
    kind and who cross as closed codes in the verb: a child turns on a light that is for everyone, not one that is for adults,
    turns a speaker down, and is refused a plug, the heating, an unproved scene and a lock; an adult does all of them and sets
    what a device is; nobody else sets it; ``everyone`` on a lock or a cover is not a verb (a protocol fault, nothing recorded).
    Controls run: ``restricted_copy_drifts`` (``plug.on`` added to production's copy only: the verb-by-verb comparison fails);
    ``restricted_table_widened`` (``heating.set`` added to the kernel's table: the comparison fails, and the child's heating is
    allowed here); ``who_not_checked_by_the_kernel`` (the who test dropped from ``home_door.restricted_may``: the child's
    adults-only light is allowed); ``secure_everyone_is_a_verb`` (``lock.open.everyone`` added to the kernel's verbs: the
    kernel answers it instead of rejecting it)."""
    import action_doors
    import home_devices
    import kernel_door

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import home_door, music_door
    finally:
        sys.path.remove(str(LAB))
    assert tuple(os_shadow.AREAS["music"].verbs) == tuple(music_door.VERBS) and tuple(os_shadow.AREAS["home"].verbs) == tuple(home_door.VERBS)
    assert action_doors.RESTRICTED_MAY == home_door.RESTRICTED_MAY and action_doors.QUIET_FREE == home_door.QUIET_FREE
    assert action_doors.CLOSE_FREE == home_door.CLOSE_FREE == {"lock.close", "cover.close"}
    assert tuple(action_doors.WHOS) == tuple(home_door.WHOS) and (action_doors.HOUSEHOLD, action_doors.GUEST_LEVEL) == (home_door.HOUSEHOLD, home_door.GUEST_LEVEL)
    assert tuple(home_devices.KINDS) == tuple(home_door.KINDS) and tuple(home_devices.WHOS) == tuple(home_door.WHOS)
    assert set(home_devices.SECURE_KINDS) == set(action_doors.SECURE_KINDS) == set(home_door.SECURE_KINDS)
    kid_person, guest_person = type("P", (), {"role": "child"})(), type("P", (), {"role": "guest"})()
    assert action_doors.DOMAIN_KIND == home_door.DOMAIN_KIND and tuple(action_doors.ASSIGNABLE_DOMAINS) == tuple(home_door.ASSIGNABLE_DOMAINS)
    aimed = {"light": "light.demo_lamp", "fan": "fan.demo", "plug": "switch.demo_plug", "heating": "climate.demo", "media": "media_player.demo",
             "cover": "cover.demo", "lock": "lock.demo", "other": "switch.demo_pump", "scene": "scene.any", "unseen": "vacuum.demo",
             "mixed": "light.demo_lamp", "device": "switch.demo_plug"}
    for verb in home_door.VERBS:
        for target in {aimed[verb.partition(".")[0]], "lock.demo", "switch.demo_wall", None}:
            assert action_doors.restricted_may(verb, None, target) == home_door.restricted_may(verb, None, target) == \
                home_door.decide({"g": guest_person}, verb, "g", target=target).allowed == \
                home_door.decide({}, verb, "", via="panel", target=target).allowed, (verb, target)
            assert action_doors.restricted_may(verb, None, target, "household") == home_door.restricted_may(verb, None, target, "household") \
                == home_door.decide({"k": kid_person}, verb, "k", target=target).allowed, (verb, target)
            assert not action_doors.home_quiet(verb, target) or home_door.restricted_may(verb, None, target), (verb, target)
        assert action_doors.home_secure(verb) == home_door.opens(verb) or verb.startswith("device.set."), verb
    assert {action_doors.UNSEEN, action_doors.MIXED, action_doors.SCENE_OPENS,
            *(f"{action_doors.SCENE_LIGHTS}.{w}" for w in action_doors.WHOS)} <= set(home_door.VERBS)
    assert not any(v.split(".")[-2] in home_door.SECURE_KINDS and not v.endswith(".adults") for v in home_door.VERBS)
    kid = "member-kid"
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_MUSIC", "kernel")
        monkeypatch.setenv("ZOE_OS_HOME", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)

        async def may(who, area, verb, target, secure=False):
            kernel_door.note_actor(who)
            try:
                asked = await action_doors.before(area, verb, target, quiet=False, secure=secure,
                                                  refused=action_doors.HomeRefused if area == "home" else action_doors.MusicRefused)
            except kernel_door.Refused as exc:
                return exc.reason
            action_doors.after(asked, True)
            return asked.decision

        async def run():
            cases = [  # (who, verb, target, secure, the kernel's answer)
                (kid, "light.on.everyone", "light.kitchen_lamp", False, "allow"),
                (kid, "light.set.everyone", "switch.bedroom_wall", False, "allow"),
                (kid, "media.quieter.adults", "media_player.lounge", False, "allow"),
                (kid, "scene.lights.everyone", "scene.movie_time", False, "allow"),
                (kid, "scene.lights.household", "scene.movie_time", False, "allow"),
                (kid, "scene.lights.adults", "scene.movie_time", False, "adults_only"),      # a scene with an adults-only lamp
                ("guest", "scene.lights.household", "scene.movie_time", False, "adults_only"),
                (kid, "heating.set.household", "climate.hall", False, "allow"),       # the household may change the heating
                (kid, "media.on.everyone", "media_player.lounge", False, "allow"),
                (kid, "light.on.adults", "light.study_lamp", False, "adults_only"),
                (kid, "plug.on.adults", "switch.kettle_plug", False, "adults_only"),
                (kid, "heating.set.adults", "climate.hall", False, "adults_only"),     # the heating's default: adults
                (kid, "scene.on", "scene.movie_time", False, "adults_only"),
                (kid, "unseen.open", None, False, "adults_only"),
                (kid, "device.set.heating.everyone", "climate.hall", False, "adults_only"),
                (kid, "lock.open.adults", "lock.front_door", True, "adults_only"),
                (kid, "lock.close.adults", "lock.front_door", False, "allow"),         # securing the house: anyone's
                ("guest", "cover.close.adults", "cover.garage_door", False, "allow"),
                ("guest", "cover.open.adults", "cover.garage_door", True, "adults_only"),
                ("guest", "other.on.adults", "switch.kettle_plug", False, "adults_only"),
                ("guest", "heating.set.household", "climate.hall", False, "adults_only"),   # the household is not a guest
                ("guest", "device.set.light.adults", "light.kitchen_lamp", False, "adults_only"),
                ("guest", "light.on.everyone", "light.kitchen_lamp", False, "allow"),
                ("guest", "heating.set.everyone", "climate.hall", False, "allow"),         # everyone: guests too
                (MEMBER, "lock.open.adults", "lock.front_door", True, "allow"),
                (MEMBER, "heating.set.adults", "climate.hall", True, "allow"),
                (MEMBER, "scene.open", "scene.movie_time", True, "allow"),
                (MEMBER, "unseen.open", None, True, "allow"),
                (MEMBER, "device.set.heating.everyone", "climate.hall", True, "allow")]
            out = [await may(who, "home", verb, target, secure) for who, verb, target, secure, _ in cases]
            # a secure kind for anyone but adults is not a verb: the kernel rejects the ask (so does this client, before the wire)
            faults = [await may(MEMBER, "home", verb, "lock.front_door", True) for verb in (
                "lock.open.everyone", "cover.on.everyone", "device.set.lock.everyone", "lock.open.household", "device.set.cover.household")]
            music = [await may(kid, "music", "music.play", "ply0001"), await may("member-nobody", "music", "music.play", "ply0001")]
            return out, [c[-1] for c in cases], music, faults

        got, want, music, faults = asyncio.run(_request(run()))
        assert got == want and music == ["allow", "unknown_person"]
        assert all(f not in ("allow", "not_checked") for f in faults), faults
        assert holds(state, "kettle", kernel=False) == [] and holds(state, "member-nobody") == []
    finally:
        kernel_door._ACTOR.set(None)
        stop(proc)


# ---- the memory door (ZOE_OS_MEMORY = kernel) against the real kernel -------------------------------------------------------------------
def test_the_memory_door_and_the_real_kernel_agree_on_verbs_codes_and_the_decision(state, monkeypatch):
    """``MemoryService`` on a recording collection asks the REAL daemon: a child remembers and corrects their own fact; the
    child's correction of the adult's private fact is refused and the fact is unchanged; the adult corrects the child's (today's
    rule: an adult may); a stranger's own remember is refused; a forget by the child is made and recorded. Nothing the kernel
    holds carries a word of any fact. Control run: with the memory verbs left out of the daemon's manifest every ask is
    refused (``not_in_manifest``) and the first remember raises."""
    import memory_actor
    import memory_door
    import memory_scenarios as scenarios

    sys.path.insert(0, str(LAB))
    try:
        from zoe_os import memory_door as lab_door
    finally:
        sys.path.remove(str(LAB))
    assert tuple(os_shadow.AREAS["memory"].verbs) == tuple(lab_door.VERBS)
    assert (memory_door.REMEMBER, memory_door.CORRECT, memory_door.APPROVE, memory_door.FORGET) == tuple(lab_door.VERBS)
    assert set(memory_door.MemoryRefused.lines) <= {"not_owner", "adults_only", "unknown_person"} and lab_door.STRICT is False
    kid, old, new = "member-kid", "User's dog is named Teddy.", "User's dog is named Rex."
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": kid, "role": "child", "guardians": [MEMBER]}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)

        async def run():
            scenarios._fresh()
            w = scenarios.World()
            out = []

            async def tried(awaitable):
                try:
                    return "made" if await awaitable is not None else "dropped"
                except memory_door.MemoryRefused as exc:
                    return exc.reason

            mine = await w.svc.ingest(old, user_id=kid, source="voice_fact", acting=memory_actor.member(kid))
            theirs = await w.svc.ingest("User likes quiet mornings.", user_id=MEMBER, source="voice_fact", acting=memory_actor.member(MEMBER))
            out.append(await tried(w.svc.review(theirs.id, decision="edit", edits="User likes loud mornings.", actor=kid,
                                                acting=memory_actor.member(kid))))
            out.append(w.col.rows[theirs.id][1]["status"])
            out.append(await tried(w.svc.review(mine.id, decision="edit", edits=new, actor=MEMBER, origin="admin",
                                                acting=memory_actor.member(MEMBER))))
            out.append(await tried(w.svc.ingest(old, user_id="member-nobody", source="voice_fact",
                                                acting=memory_actor.member("member-nobody"))))
            out.append(await tried(w.svc.review(mine.id, decision="reject", actor=kid, acting=memory_actor.member(kid))))
            await asyncio.sleep(0.5)                       # the told-afterwards forget reaches the kernel
            return out

        try:
            assert asyncio.run(_request(run())) == ["not_owner", "approved", "made", "unknown_person", "made"]
        finally:
            scenarios._restore()
            scenarios._fresh(done=True)
        for word in ("Teddy", "Rex", "quiet", "mornings", "dog"):
            assert holds(state, word) == [], word
        assert holds(state, "member-nobody") == []
    finally:
        stop(proc)


@needs_forget
def test_the_real_kernel_orders_the_clients_asks_and_reports_against_its_forget(state, monkeypatch):
    """The three races of a door that has its own connection, against the REAL daemon, with the client's own stamps and forget:
    (1) an ask stamped before the member's forget reaches the kernel after it; (2) the report of an ask allowed before the forget
    arrives after it; (3) nothing on this side has to compensate (no parked forget exists to fail). Each ends with NOTHING in the
    kernel's record naming the member, and the member acting again is recorded afresh. Control run: with ``stamp`` left off the
    client's forget (``_forget_call``) the late ask is allowed and recorded and this fails at "erased"."""
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_LISTS", "kernel")
        monkeypatch.setenv("ZOE_OS_LISTS_ASK_MS", "2000")

        async def ask(who):
            return await os_shadow.ask_list("item.add", who, list_id="list-zqx", item_ids=("item-zq1",), owner=MEMBER, household=True)

        def late(stamps):               # the same ask as the door thread sends it, stamped earlier, arriving now
            return os_shadow._door_call(os_shadow._Kernel(), "item.add", OTHER, {"list": "list-zqx", "owner": MEMBER,
                                        "visibility": "household", "stamps": stamps}, time.monotonic() + 2)

        decision, _, first, stamps = asyncio.run(_request(ask(OTHER)))        # another adult, on MEMBER's household list
        assert decision == "allow" and set(stamps) == {MEMBER, OTHER}
        assert "action_receipt" in what_still_names(state, MEMBER)["event_payload_kinds"]       # the control: the owner is named
        assert forget(MEMBER) >= 1                                  # the owner is forgotten, on the forget worker's connection
        assert what_still_names(state, MEMBER) == NOTHING_NAMES
        assert late(stamps) == ("not_checked", "erased", None)      # race 1
        os_shadow.report_list(first, "done", stamps)                # race 2: the queued report of the earlier ask
        again = asyncio.run(_request(ask(OTHER)))                             # same door thread, after the report: it has been answered
        assert what_still_names(state, MEMBER)["intents"] == 0
        with closing(kernel_db(state)) as con:
            assert con.execute("SELECT COUNT(*) FROM events WHERE kind = 'action_receipt' AND payload LIKE '%\"done\"%'").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM intents WHERE receipt_seq IS NULL").fetchone()[0] == 1      # only the new ask
        assert again[0] == "allow" and again[3][MEMBER] > stamps[MEMBER]            # acting again: recorded afresh
        assert what_still_names(state, MEMBER)["event_payload_kinds"] == ["action_receipt"]     # the new ask's, and only that
        assert not (state / "pending-forgets.json").exists()        # race 3: nothing was parked, nothing had to be
    finally:
        stop(proc)


@needs_forget
@pytest.mark.parametrize("path", ["correct_row", "fix"])
def test_a_forget_confirmed_during_a_corrections_lookups_leaves_the_real_kernel_nothing_of_the_member(state, monkeypatch, path):
    """Round 8 (#2708), against the REAL daemon. A member corrects a stored row (``memory_space.correct_row`` / the spoken
    ``provenance_answers.fix``): the entry point takes the member's erase stamps first, then looks up the row's twins (awaited).
    The member's forget is CONFIRMED by the real kernel during that lookup, before ``correction_apply.apply_row_correction`` asks.
    The correction's ``memory.correct`` ask must carry the ENTRY POINT's stamp, so the real kernel answers ``erased`` (the change
    proceeds ``not_checked``, nothing recorded): afterwards the kernel's record names nothing of the member. With a stamp taken
    inside ``apply_row_correction`` (after the forget) the kernel allows and records ``memory.correct`` and the member's id.
    Control run: put ``acting = memory_actor.member(user_id)`` back inside ``apply_row_correction`` (and drop its ``acting``
    parameter and the callers' ``acting=acting``): the ask carries the moved-on stamp, the ask is ``allow`` not ``erased``,
    and the kernel still names the member (both parametrisations fail)."""
    import memory_scenarios as scenarios
    import memory_space
    import provenance_answers as pa

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)
        asked: list = []
        real_ask = os_shadow.ask_door

        async def spy(area, verb, *args, **kw):
            out = await real_ask(area, verb, *args, **kw)
            asked.append((verb, kw.get("stamps_at"), out[:2]))
            return out

        async def run():
            scenarios._fresh()
            scenarios._setenv("ZOE_CORRECTION_APPLY", "1")
            scenarios._set(os_shadow, "ask_door", spy)
            w = scenarios.World()
            row = await w.said("User's dog is named Teddy.", user=MEMBER, excerpt="my dog is named Teddy", user_turn_id="turn0001")
            await asyncio.sleep(0.5)                    # the seed's own ask and report are over before the forget below
            real_twins = pa.twins_of

            async def forget_meanwhile(*a, **k):
                out = await real_twins(*a, **k)
                assert await os_shadow.forget_user(MEMBER) >= 1             # the member's forget, confirmed by the real kernel
                return out

            scenarios._set(pa, "twins_of", forget_meanwhile)
            asked.clear()
            at_entry = os_shadow.erase_stamp(MEMBER)
            if path == "correct_row":
                done = await memory_space.correct_row(MEMBER, row.id, "User's dog is named Rex.", utterance="no, my dog is named Rex",
                                                      svc=w.svc)
                changed = done == "corrected"
            else:
                exp = pa.mp.Explained(seq=1, row_id=row.id, ts=0.0, text=row.text, session_id="sess0001")
                reply = await pa.fix(MEMBER, "sess0001", "that's wrong, it's Rex", "Rex", exp, svc=w.svc)
                changed = reply.startswith("Fixed")
            await asyncio.sleep(0.5)
            return at_entry, changed

        try:
            at_entry, changed = asyncio.run(_request(run()))
        finally:
            scenarios._restore()
            scenarios._fresh(done=True)
        corrected = [a for a in asked if a[0] == "memory.correct"]
        assert changed and len(corrected) == 1
        _verb, stamps, (decision, reason) = corrected[0]
        assert os_shadow.erase_stamp(MEMBER) != at_entry                     # their forget did land in between
        assert os_shadow.erase_stamp(MEMBER, stamps) == at_entry             # ... and the ask carried the stamp from the entry point
        assert (decision, reason) == ("not_checked", "erased")               # the real kernel's own answer
        assert what_still_names(state, MEMBER) == NOTHING_NAMES              # and it recorded nothing for the correction
    finally:
        stop(proc)


def test_a_member_added_after_the_kernel_started_is_decided_by_the_real_kernel_in_the_same_ask(state, monkeypatch):
    """Both halves of the roster sync together, this client against the REAL daemon, no restart: the kernel was started knowing
    one adult; a child is added to Zoe's accounts afterwards. Their first list change has the roster rewritten from the accounts
    by the service (``os_shadow._roster_sync``), the kernel reads the new file at that very ask and allows it, and it decides by
    the role the ACCOUNT states (a child may change a household list's items, not delete the list). Before this the answer was
    ``unknown_person`` until the roster was rewritten by hand and the kernel restarted.

    Control run: with ``self.sync_roster()`` removed from the daemon's ``_op_list_ask`` the file is rewritten but the first
    answer is ("refuse", "unknown_person"); with the ``_roster_wanted`` call removed from ``ask_list`` it is the same answer and
    the file is never rewritten."""
    import db_compat
    import test_os_shadow_account_roster as accounts_fake

    proc = start(state, [{"id": MEMBER, "role": "adult"}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_LISTS", "kernel")
        monkeypatch.setenv("ZOE_OS_LISTS_ASK_MS", "2000")
        monkeypatch.setattr(accounts_fake, "ACCOUNTS", {MEMBER: ("admin", None), OTHER: ("child", None)})
        monkeypatch.setattr(accounts_fake, "MIRROR", [MEMBER, OTHER])
        monkeypatch.setattr(db_compat, "get_compat_db", accounts_fake._DB)

        async def run():
            add = await os_shadow.ask_list("item.add", OTHER, list_id="list-zqx", item_ids=("item-zq1",), owner=MEMBER, household=True)
            delete = await os_shadow.ask_list("list.delete", OTHER, list_id="list-zqx", owner=MEMBER, household=True)
            own = await os_shadow.ask_list("list.create", OTHER, list_id="list-zqy", owner=OTHER, household=False)
            theirs = await os_shadow.ask_list("item.add", MEMBER, list_id="list-zqy", owner=OTHER, household=True)
            return add[:2], delete[:2], own[:2], theirs[:2]

        assert asyncio.run(_request(run())) == (("allow", ""), ("refuse", "adults_only"), ("allow", ""), ("allow", ""))
        assert json.loads((state / "people.json").read_text()) == {"people": [{"id": OTHER, "role": "child"},
                                                                              {"id": MEMBER, "role": "adult"}]}
        assert os_shadow.roster_counters() == {"written": 1} and proc.poll() is None
        assert json.loads((state / "known-people.json").read_text())["people"] == sorted([MEMBER, OTHER])
    finally:
        stop(proc)
