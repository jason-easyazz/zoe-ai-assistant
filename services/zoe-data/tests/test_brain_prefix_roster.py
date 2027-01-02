"""``brain_prefix_keeper`` member roster (``ZOE_PREFIX_PREWARM_MEMBERS``): one host-cache prefix per enrolled adult + the guest.

2026-12-05 deep dive: 11 of 26 voice conversations began with a guest-envelope wake warm because the likely-speaker memo had expired
(12 h cap), so the member's first turn re-prefilled 1.1-5.8k tokens. The roster warms every enrolled adult independently of that memo,
with a spill after each member so llama-server saves it, and leaves the likely speaker (or the guest) in the slot.
Fake clock, fake slot, fake warm: nothing talks to a real llama-server or database.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

import brain_prefix_keeper as k
import brain_scheduler
import brain_slot_guard as g
import memory_service
import warm_speaker
import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe

_REAL_WARM = zfc.warm_kv_prefix   # the real function, before any fixture replaces it


class Clock:
    t = 5000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(monkeypatch, tmp_path):
    clk = Clock()
    clk.t = 5000.0
    monkeypatch.setattr(k, "_clock", clk)
    monkeypatch.setattr(k, "WINDOW_LOCK", str(tmp_path / "no-such.lock"))
    monkeypatch.setenv("ZOE_BRAIN_BACKEND", "flue")
    monkeypatch.setenv(k.ROSTER_ENV, "1")
    monkeypatch.delenv(k.ENV, raising=False)
    monkeypatch.delenv("ZOE_BRAIN_KV_WARM_ON_WAKE", raising=False)
    k.reset()
    g.reset()
    brain_scheduler.reset()
    st = {"slot": {"tokens": 4700, "processing": False, "id_task": 900}, "speaker": "", "calls": [], "keys": {},
          "members": ["adult_a", "adult_b"], "outcome": "warmed", "ineligible": set(), "checked": [], "erase_ok": True}

    async def _slot():
        return dict(st["slot"])

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        return st["outcome"]

    async def _spill():
        st["calls"].append(("spill",))
        return True

    async def _shield():
        return True

    async def _flush():
        st["calls"].append(("flush",))
        return "done"

    async def _outbound(member):
        return "msg", st["keys"].get(member, "k-" + member)

    async def _members():
        return list(st["members"])

    async def _eligible(member):
        st["checked"].append(member)
        return member not in st["ineligible"]

    async def _erase():
        st["calls"].append(("erase",))
        return st["erase_ok"]

    monkeypatch.setattr(k, "_eligible", _eligible)
    monkeypatch.setattr(k, "_erase_slot", _erase)
    monkeypatch.setattr(k, "read_slot", _slot)
    monkeypatch.setattr(k, "_spill", _spill)
    monkeypatch.setattr(k, "_shield", _shield)
    monkeypatch.setattr(k, "_flush_cache", _flush)   # the real ones run against the server's rules in test_prefix_roster_server_rules.py
    monkeypatch.setattr(k, "roster_members", _members)
    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm)
    monkeypatch.setattr(zfc, "_kv_warm_outbound", _outbound)
    monkeypatch.setattr(zfc, "_LAST_TURN", {})
    monkeypatch.setattr(warm_speaker, "latest", lambda *a, **kw: st["speaker"])
    yield st, clk
    k.reset()
    g.reset()


def _tick():
    return asyncio.run(k.tick())


def _flush_then(st):
    """The marker outlives the slot erase: it goes only with the flush of the host cache, which a tick runs with the flag ON only."""
    assert k.roster_enabled() is False and k._roster["flush"] is True
    _tick()
    assert ("flush",) not in st["calls"] and k.roster_marked() is not False
    asyncio.run(k._flush_tick())   # what a tick runs once the flag is on again
    assert ("flush",) in st["calls"] and k._roster["flush"] is False


def _warms(st):
    return [c[1] for c in st["calls"] if c[0] == "warm"]


def test_first_pass_warms_every_adult_with_a_spill_after_each_then_leaves_the_guest_resident(env):
    st, _clk = env
    assert _tick().startswith("roster:")
    assert st["calls"] == [("warm", "adult_a", True, k.ROSTER_WARM_MAX_S), ("spill",),
                           ("warm", "adult_b", True, k.ROSTER_WARM_MAX_S), ("spill",),
                           ("warm", "", True, k.ROSTER_WARM_MAX_S)]   # final occupant = guest: no likely speaker known


def test_the_roster_runs_after_a_brain_restart_with_no_speaker_in_12_hours(env):
    """No ``warm_speaker`` entry (expired memo): the old keeper returned ``no_speaker`` and did nothing; the roster still warms."""
    st, clk = env
    assert warm_speaker.latest() == ""
    _tick()                                    # first pass (keys unknown)
    st["calls"].clear()
    clk.t += 30
    assert _tick() in ("resident", "settling")  # nothing due: no warm
    assert _warms(st) == []
    st["slot"] = {"tokens": 0, "processing": False, "id_task": 3}   # task ids went backwards: llama-server restarted
    clk.t += 30
    assert _tick() == "roster:brain_restart"
    assert _warms(st) == ["adult_a", "adult_b", ""]


def test_control_without_the_flag_the_keeper_is_unchanged(env, monkeypatch):
    st, _clk = env
    monkeypatch.delenv(k.ROSTER_ENV)
    assert _tick() == "no_speaker"
    assert st["calls"] == []


def test_the_final_occupant_is_the_likely_speaker_when_one_is_known(env):
    st, _clk = env
    st["speaker"] = "adult_b"
    _tick()
    assert _warms(st)[-1] == "adult_b"
    assert st["calls"][-1][0] == "warm"        # no spill after the final one: it stays in the slot


def test_a_changed_envelope_re_warms_only_that_member(env):
    st, clk = env
    _tick()
    st["calls"].clear()
    st["keys"]["adult_b"] = "k-adult_b-newcard"
    clk.t += k.ROSTER_CHECK_S + 1
    assert _tick() == "roster:member_changed"
    assert _warms(st) == ["adult_b", ""]       # then the final occupant again: the spill left the slot holding nothing useful


def test_an_idle_brain_job_triggers_one_pass_after_it_settles(env):
    st, clk = env
    _tick()
    st["calls"].clear()
    brain_scheduler.STATS["idle_runs"] += 1    # e.g. the 21:00 composer reached the slot
    clk.t += 5
    _tick()
    assert _warms(st) == []                    # not yet: the job may still be running
    clk.t += k.ROSTER_JOB_SETTLE_S + 1
    assert _tick() == "roster:after_job"
    assert _warms(st) == ["adult_a", "adult_b", ""]
    st["calls"].clear()
    brain_scheduler.STATS["idle_runs"] += 1    # a second job inside the 2 h gap: no second pass
    clk.t += k.ROSTER_JOB_SETTLE_S + 1
    _tick()
    clk.t += k.ROSTER_JOB_SETTLE_S + 1
    _tick()
    assert _warms(st) == []


def test_a_person_arriving_stops_the_pass_and_it_resumes_later(env):
    st, clk = env

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        g.turn_started()                       # a voice turn starts while the first member warms
        return "warmed"

    zfc.warm_kv_prefix = _warm
    _tick()
    assert _warms(st) == ["adult_a"]
    g.turn_finished()
    g.reset()
    st["calls"].clear()

    async def _warm2(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        return "warmed"

    zfc.warm_kv_prefix = _warm2
    clk.t += 60
    _tick()
    assert _warms(st) == ["adult_a", "adult_b", ""]   # adult_a got no spill behind the person, so it is owed again; then the rest and the final occupant


def test_a_members_own_conversation_marks_their_entry_consumed(env):
    st, clk = env
    zfc._LAST_TURN["adult_a"] = {"session": "voice-panel-x-1"}
    _tick()
    st["calls"].clear()
    clk.t += k.ROSTER_MEMBER_GAP_S + 1
    zfc._LAST_TURN["adult_a"] = {"session": "voice-panel-x-2"}   # adult_a talked: their prefix entry moved into the slot
    assert _tick() == "roster:member_changed"
    assert _warms(st) == ["adult_a", ""]


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, sql, params):
        assert "speaker_profiles" in sql and "consent_at IS NOT NULL" in sql
        rows = self.rows

        class _Cur:
            async def fetchall(self_inner):
                return rows

        return _Cur()


def test_roster_members_are_consented_adults_only_never_guests_or_children(monkeypatch):
    import contextlib

    import manner_block
    import persona_layer

    rows = [("adult_b",), ("child_c",), ("guest",), ("adult_a",), ("voice-guest",)]

    @contextlib.asynccontextmanager
    async def _db(db=None):
        yield _Conn(rows)

    async def _adult(uid, db=None, *, quiet=False):
        return uid.startswith("adult")

    monkeypatch.setattr(persona_layer, "_db", _db)
    monkeypatch.setattr(manner_block, "is_adult", _adult)
    assert asyncio.run(k.roster_members()) == ["adult_a", "adult_b"]
    rows[:] = [(f"adult_{i}",) for i in range(9)]
    assert len(asyncio.run(k.roster_members())) == k.ROSTER_MAX     # the cache budget: ~49 MiB per member inside --cache-ram 512


def test_consent_is_rechecked_right_before_each_warm_not_taken_from_the_cached_list(env):
    """The list (10 min cache) still holds adult_b, but their consent was revoked since: they are neither warmed nor spilled."""
    st, _clk = env
    st["ineligible"].add("adult_b")
    assert _tick().startswith("roster:")
    assert _warms(st) == ["adult_a", ""]
    assert "adult_b" in st["checked"]
    assert ("warm", "adult_b", True, k.ROSTER_WARM_MAX_S) not in st["calls"]
    assert k._roster["due_all"] == ""   # the pass still counts as complete for the remaining members


def test_control_an_eligible_member_is_warmed(env):
    st, _clk = env
    _tick()
    assert _warms(st) == ["adult_a", "adult_b", ""]


def test_a_forget_drops_the_member_and_the_next_pass_erases_the_slot_first(env):
    st, clk = env
    _tick()
    st["calls"].clear()
    k.request_purge("adult_a")
    assert k._roster["purge"] is True and "adult_a" not in k._roster["keys"]
    clk.t += 30
    st["members"] = ["adult_b"]   # the re-read list no longer holds the member
    assert _tick() == "roster:after_forget"
    assert st["calls"][0] == ("erase",)
    assert "adult_a" not in _warms(st)
    assert k._roster["purge"] is False


def test_a_failed_slot_erase_is_retried_and_nothing_is_warmed_meanwhile(env):
    st, clk = env
    _tick()
    st["calls"].clear()
    k.request_purge("adult_a")
    st["erase_ok"] = False
    clk.t += 30
    _tick()
    assert _warms(st) == [] and k._roster["purge"] is True
    st["erase_ok"] = True
    clk.t += 30
    _tick()
    assert k._roster["purge"] is False


def test_control_without_a_forget_the_slot_is_never_erased(env):
    st, clk = env
    _tick()
    clk.t += 30
    _tick()
    assert ("erase",) not in st["calls"]


def test_request_purge_is_a_noop_with_the_flag_off(env, monkeypatch):
    monkeypatch.delenv(k.ROSTER_ENV)
    k.request_purge("adult_a")
    assert k._roster["purge"] is False


def test_a_forget_reaches_the_roster(env, monkeypatch, tmp_path):
    import forget_redact

    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    st, _clk = env
    asyncio.run(forget_redact.on_forget("adult_a", "x"))
    assert "adult_a" in k._roster["tomb"] and ("erase",) in st["calls"]   # tombstoned, and slot 0 erased within the forget's own loop


def test_the_likely_speakers_final_warm_is_eligibility_checked_and_falls_back_to_the_guest(env):
    st, _clk = env
    st["speaker"] = "adult_a"
    st["ineligible"].add("adult_a")      # consent revoked since the speaker was noted
    _tick()
    assert _warms(st)[-1] == ""          # the guest, never the revoked speaker's card
    assert _warms(st).count("adult_a") == 0


def test_control_an_eligible_likely_speaker_is_still_the_final_occupant(env):
    st, _clk = env
    st["speaker"] = "adult_a"
    _tick()
    assert _warms(st)[-1] == "adult_a"


def test_a_forget_before_the_render_skips_that_member(env, monkeypatch):
    """Window 1: the member is forgotten after the pass copied its list but before their warm is rendered."""
    st, _clk = env
    orig = k._eligible

    async def _forget_during_check(member):
        if member == "adult_a":
            k.request_purge("adult_a")   # lands while the eligibility read is awaited
        return await orig(member)

    monkeypatch.setattr(k, "_eligible", _forget_during_check)
    _tick()
    assert "adult_a" not in _warms(st)
    assert "adult_b" in _warms(st)


def test_a_forget_while_the_warm_runs_erases_the_slot_and_records_nothing(env, monkeypatch):
    """Window 2: the forget lands while adult_a's warm is in flight. The slot is erased, no key/warmed_at is kept, no spill follows."""
    import zoe_flue_client as zfc

    st, _clk = env
    real = zfc.warm_kv_prefix

    async def _warm_then_forget(member="", **kw):
        out = await real(member, **kw)
        if member == "adult_a":
            k.request_purge("adult_a")
        return out

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm_then_forget)
    _tick()
    assert ("erase",) in st["calls"]
    assert "adult_a" not in k._roster["keys"] and "adult_a" not in k._roster["warmed_at"]
    assert ("spill",) not in st["calls"]
    assert _warms(st) == ["adult_a"]      # the pass stopped: nobody else rendered on top of the forgotten prompt


def test_control_a_forget_of_somebody_else_does_not_disturb_the_pass(env, monkeypatch):
    import zoe_flue_client as zfc

    st, _clk = env
    real = zfc.warm_kv_prefix

    async def _warm_then_forget_other(member="", **kw):
        out = await real(member, **kw)
        if member == "adult_a":
            k.request_purge("someone_else")
        return out

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm_then_forget_other)
    _tick()
    assert "adult_a" in k._roster["keys"] and _warms(st)[:2] == ["adult_a", "adult_b"]


# -- blockers on #2812 (review 4ee3980d): a purge holds, and the slot erase waits behind no idle check ------------------------------

def test_a_forgotten_member_is_not_listed_or_warmed_again_until_active(env):
    """The roster reloads every consented adult: a forget that left the voice profile in place must not bring them back."""
    st, clk = env
    _tick()
    st["calls"].clear()
    k.request_purge("adult_a")
    clk.t += k.ROSTER_LIST_S + 1                 # the list is re-read and still holds adult_a (profile untouched)
    st["members"] = ["adult_a", "adult_b"]
    st["slot"] = {"tokens": 0, "processing": False, "id_task": 1}   # brain restarted: everyone is due
    _tick()
    assert "adult_a" not in _warms(st) and "adult_a" not in k._roster["members"]
    assert "adult_b" in _warms(st)


def test_a_forgotten_member_returns_once_a_new_real_turn_shows_them_active(env):
    st, clk = env
    _tick()
    k.request_purge("adult_a")
    assert k._tombstoned("adult_a") is True
    zfc._LAST_TURN["adult_a"] = {"session": "s-new", "start_epoch": g.forget_epoch()}   # a turn of theirs that began after the forget
    assert k._tombstoned("adult_a") is False and "adult_a" not in k._roster["tomb"]
    st["calls"].clear()
    clk.t += k.ROSTER_LIST_S + 1
    st["slot"] = {"tokens": 0, "processing": False, "id_task": 1}
    _tick()
    assert "adult_a" in _warms(st)


def test_the_old_session_alone_does_not_lift_the_tombstone(env):
    zfc._LAST_TURN["adult_a"] = {"session": "s-old"}
    k.request_purge("adult_a")
    assert k._tombstoned("adult_a") is True        # the turn that existed at the forget is not 'active since'


def test_a_tombstoned_likely_speaker_is_never_the_final_occupant(env):
    st, _clk = env
    st["speaker"] = "adult_a"
    k.request_purge("adult_a")
    _tick()
    assert "adult_a" not in _warms(st)


def test_the_erase_runs_while_the_brain_is_busy_and_the_keeper_is_off(env, monkeypatch):
    """Not behind the hot-turn guard, the gate, the window lock or the keeper's own flag."""
    st, _clk = env
    monkeypatch.setenv(k.ENV, "0")                 # keeper disabled
    g.turn_started()                               # a turn in flight: is_hot()
    monkeypatch.setattr(k, "window_lock_held", lambda *a, **kw: True)
    monkeypatch.setattr(k, "take_window_lock", lambda *a, **kw: None)   # the window lock is held by someone else
    k.request_purge("adult_a")
    assert _tick() != "purge_pending"
    assert ("erase",) in st["calls"] and k._roster["purge"] is False
    g.turn_finished()


def test_request_purge_schedules_the_erase_at_once_on_a_running_loop(env):
    st, _clk = env

    async def go():
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))

    asyncio.run(go())
    assert ("erase",) in st["calls"] and k._roster["purge"] is False


def test_a_failing_erase_is_retried_boundedly_then_left_to_the_keeper(env, monkeypatch):
    st, _clk = env
    st["erase_ok"] = False
    slept = []

    async def _sleep(d):
        slept.append(d)

    monkeypatch.setattr(k.asyncio, "sleep", _sleep)

    async def go():
        k.request_purge("adult_a")
        await asyncio.gather(*list(k._erase_tasks))

    asyncio.run(go())
    assert st["calls"].count(("erase",)) == len(k.ERASE_RETRY_S) and sum(slept) <= 20
    assert k._roster["purge"] is True              # still pending: tick() erases before anything else


def test_nothing_is_warmed_or_called_resident_on_a_slot_whose_erase_is_pending(env):
    st, _clk = env
    k.request_purge("adult_a")
    st["erase_ok"] = False
    st["calls"].clear()
    assert _tick() == "purge_pending"
    assert _warms(st) == []


def test_a_forget_during_the_erase_call_keeps_the_flag_for_the_newer_forget(env, monkeypatch):
    st, _clk = env
    k.request_purge("adult_a")

    async def _erase_then_new_forget():
        k.request_purge("adult_b")
        return True

    monkeypatch.setattr(k, "_erase_slot", _erase_then_new_forget)
    assert asyncio.run(k._erase_pending()) is False and k._roster["purge"] is True


# -- review threads on #2812: the spill rechecks the person, and a failed spill leaves the member pending ---------------------------

def test_a_person_beginning_during_the_warm_gets_no_spill_and_the_member_stays_pending(env, monkeypatch):
    st, _clk = env
    real = zfc.warm_kv_prefix

    async def _warm_then_a_turn_starts(member="", **kw):
        out = await real(member, **kw)
        g.turn_started()           # a household turn begins while the warm ran (gate off)
        return out

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm_then_a_turn_starts)
    _tick()
    assert ("spill",) not in st["calls"]
    assert "adult_a" not in k._roster["keys"] and "adult_a" not in k._roster["warmed_at"]
    assert _warms(st) == ["adult_a"]       # nothing else rendered on top
    g.turn_finished()


def test_a_failed_spill_keeps_the_member_pending_and_stops_the_pass(env, monkeypatch):
    st, clk = env

    async def _bad_spill():
        st["calls"].append(("spill",))
        return False

    monkeypatch.setattr(k, "_spill", _bad_spill)
    _tick()
    assert _warms(st) == ["adult_a"]       # no later warm overwrote the unsaved prefix
    assert "adult_a" not in k._roster["keys"] and "adult_a" in k._roster["due"]   # still owed


# -- round 3 on #2812 (review a1daef65) ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("redact", ["0", "1"])
def test_an_entity_forget_purges_the_roster_whatever_zoe_forget_redact_says(env, monkeypatch, redact):
    import forget_redact

    async def _redact(user_id, name):
        return 0, 0

    monkeypatch.setattr(forget_redact, "redact_transcripts", _redact)
    monkeypatch.setenv("ZOE_FORGET_REDACT", redact)
    st, _clk = env
    asyncio.run(forget_redact.on_forget("adult_a", "somebody"))   # the running loop also runs the immediate erase
    assert k._tombstoned("adult_a") is True and ("erase",) in st["calls"]


def test_a_tombstone_survives_a_restart_and_the_member_is_not_warmed(env, monkeypatch, tmp_path):
    st, clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.request_purge("adult_a")
    for _ in range(100):                                   # the daemon writer
        if (tmp_path / "tomb.json").exists():
            break
        import time as _t
        _t.sleep(0.02)
    k.reset()                                              # zoe-data restarted: fresh module state, profile still consented
    st["members"] = ["adult_a", "adult_b"]
    st["calls"].clear()
    _tick()
    assert "adult_a" not in _warms(st) and "adult_b" in _warms(st)
    zfc._LAST_TURN["adult_a"] = {"session": "s-new", "start_epoch": g.forget_epoch()}       # a real turn lifts it, durably
    assert k._tombstoned("adult_a") is False


def test_control_without_a_saved_tombstone_a_restart_would_warm_the_member(env, monkeypatch, tmp_path):
    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "other.json"))
    k.reset()
    _tick()
    assert "adult_a" in _warms(st)


def test_a_failed_final_warm_leaves_the_pass_owed_and_waits_before_retrying(env, monkeypatch):
    st, clk = env
    real_outcome = {"v": "warmed"}

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        return "failed: boom" if member == "" else "warmed"

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm)
    k._roster["due_all"] = "brain_restart"
    _tick()
    assert k._roster["due_all"] == "brain_restart"
    st["calls"].clear()
    clk.t += 30
    _tick()
    assert _warms(st) == []                       # not one prefill per poll
    clk.t += k.ROSTER_MEMBER_GAP_S
    _tick()
    assert _warms(st) != []


# -- round 4 on #2812 (review a80725d9) ------------------------------------------------------------------------------------------

def _file_tombs(path):
    import json
    return json.loads(path.read_text())


def _hold_writers(monkeypatch):
    started = []

    class _T:
        def __init__(self, target=None, **kw):
            self.target = target

        def start(self):
            started.append(self.target)

    monkeypatch.setattr(k.threading, "Thread", _T)
    return started


def test_two_forgets_whose_writers_run_in_reverse_order_leave_both_tombstones(env, monkeypatch, tmp_path):
    f = tmp_path / "tomb.json"
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(f))
    writers = _hold_writers(monkeypatch)
    k.request_purge("adult_a")
    k.request_purge("adult_b")
    assert len(writers) == 2
    for w in reversed(writers):      # the older forget's writer runs last
        w()
    assert set(_file_tombs(f)) == {"adult_a", "adult_b"}


def test_a_forget_before_the_load_keeps_both_the_saved_and_the_new_tombstones(env, monkeypatch, tmp_path):
    import json
    f = tmp_path / "tomb.json"
    f.write_text(json.dumps({"old_member": "s1"}))
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(f))
    k.reset()
    writers = _hold_writers(monkeypatch)
    k.request_purge("adult_a")         # before anything loaded the file
    writers[0]()
    assert set(_file_tombs(f)) == {"old_member", "adult_a"}
    assert k._tombstoned("old_member") is True


def test_the_first_conversation_after_a_roster_pass_marks_the_member_due(env):
    st, clk = env
    k._roster["due_all"] = "brain_restart"           # a due_all pass returns before the session bookkeeping runs
    _tick()                                          # warms everyone, no session known yet
    assert k._roster["sessions"].get("adult_a") == ""
    zfc._LAST_TURN["adult_a"] = {"session": "s1"}    # their first conversation
    clk.t += k.ROSTER_CHECK_S + k.ROSTER_MEMBER_GAP_S
    st["calls"].clear()
    _tick()
    assert "adult_a" in _warms(st)


def test_the_tombstone_path_override_is_a_registered_flag():
    import flag_registry as fr
    assert "ZOE_PREFIX_TOMBSTONE_STATE" in fr.FLAGS


# -- round 6 on #2812: a forget during a roster warm --------------------------------------------------------------------------------

def _forget_during_warm(st, monkeypatch, who="adult_a"):
    real = zfc.warm_kv_prefix

    async def _warm_then_forget(member="", **kw):
        out = await real(member, **kw)
        if member == who:
            k.request_purge(who)
            await asyncio.sleep(0)       # the immediate erase task runs (and succeeds) BEFORE the warm returns to the pass
            await asyncio.gather(*list(k._erase_tasks))
        return out

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm_then_forget)


def test_a_forget_mid_warm_erases_again_after_the_warm_ended(env, monkeypatch):
    st, _clk = env
    _forget_during_warm(st, monkeypatch)
    _tick()
    kinds = [c[0] for c in st["calls"]]
    wi = kinds.index("warm")
    assert kinds[wi + 1:].count("erase") >= 2 or kinds.count("erase") >= 2   # the immediate one AND one after the warm
    assert st["calls"][-1] != ("spill",)
    assert k._roster["purge"] is False


def test_if_the_post_warm_erase_fails_the_purge_stays_pending_and_is_retried(env, monkeypatch):
    st, _clk = env
    n = {"i": 0}

    async def _erase():
        n["i"] += 1
        st["calls"].append(("erase",))
        return n["i"] == 1 or n.get("ok", False)   # the immediate erase works; the one after the warm fails; later ones when ok

    monkeypatch.setattr(k, "_erase_slot", _erase)
    _forget_during_warm(st, monkeypatch)
    _tick()
    assert k._roster["purge"] is True         # not cleared by the earlier, pre-warm success
    n["ok"] = True
    assert _tick() != "purge_pending" and k._roster["purge"] is False


# -- round 7 on #2812 (review 47e54d0e): fixes at the choke points ---------------------------------------------------------------------

def test_a_wake_naming_a_forgotten_member_as_likely_speaker_gets_no_warm(env, monkeypatch):
    """The choke point is warm_kv_prefix itself: the wake (voice_tts), the keeper, the roster and the final occupant all pass through it."""
    st, _clk = env
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    rendered = []

    async def _outbound(member):
        rendered.append(member)
        return "msg", "k"

    monkeypatch.setattr(zfc, "_kv_warm_outbound", _outbound)
    k.request_purge("adult_a")
    assert asyncio.run(_REAL_WARM("adult_a")) == "skipped:forgotten"
    assert rendered == []
    zfc._LAST_TURN["adult_a"] = {"session": "s-new", "start_epoch": g.forget_epoch()}          # active again: the guard lifts
    assert asyncio.run(_REAL_WARM("adult_a")) != "skipped:forgotten"


def test_a_generation_in_flight_across_a_forget_pends_one_more_erase_when_it_ends(env):
    st, _clk = env

    async def go():
        g.turn_started()                         # an ordinary generation begins
        k.request_purge("adult_a")               # forget lands; the immediate erase completes
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        before = st["calls"].count(("erase",))
        g.turn_finished()                        # the generation ends: it may have refilled slot 0
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        return before, st["calls"].count(("erase",))

    before, after = asyncio.run(go())
    assert before == 1 and after == 2 and k._roster["purge"] is False


def test_control_a_generation_that_began_after_the_forget_adds_no_erase(env):
    st, _clk = env

    async def go():
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        g.turn_finished(token=g.turn_started())
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))

    asyncio.run(go())
    assert st["calls"].count(("erase",)) == 1


def test_flag_off_a_forget_erases_only_when_the_roster_warmed_slot_0(env, monkeypatch, tmp_path):
    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    monkeypatch.delenv(k.ROSTER_ENV)                           # rolled back
    k.reset()

    async def forget():
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))

    asyncio.run(forget())                                       # no marker: nothing happens, identical to main
    assert ("erase",) not in st["calls"] and k._roster["tomb"] == {} and k._roster["purge"] is False
    (tmp_path / "prefix-roster-warmed").touch()                 # the roster had warmed slot 0 before the rollback
    asyncio.run(forget())
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]
    assert (tmp_path / "prefix-roster-warmed").exists()         # the host cache still holds the entry
    _flush_then(st)
    assert not (tmp_path / "prefix-roster-warmed").exists()     # flushed: the marker is gone


def test_a_roster_pass_writes_the_marker_before_it_warms(env, monkeypatch, tmp_path):
    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    _tick()
    assert (tmp_path / "prefix-roster-warmed").exists()


def test_with_everything_off_a_forget_leaves_the_last_turn_memo_alone(env, monkeypatch, tmp_path):
    import forget_redact

    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    monkeypatch.delenv(k.ROSTER_ENV)
    zfc._LAST_TURN["adult_a"] = {"session": "s1"}
    asyncio.run(forget_redact.on_forget("adult_a", "x"))
    assert zfc._LAST_TURN.get("adult_a") == {"session": "s1"} and k._roster["purge"] is False
    monkeypatch.setenv(k.ROSTER_ENV, "1")                       # control: the flag on does drop it
    asyncio.run(forget_redact.on_forget("adult_a", "x"))
    assert "adult_a" not in zfc._LAST_TURN


# -- round 8 on #2812 (review 6a16e979) ------------------------------------------------------------------------------------------

def test_turns_ending_out_of_order_are_judged_by_their_own_start_epoch(env):
    """Old turn starts, a forget lands, a NEW turn starts and finishes, then the old turn finishes: an erase must follow the old one."""
    st, _clk = env

    async def go():
        old = g.turn_started()
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        new = g.turn_started()
        g.turn_finished(token=new)               # started after the forget: no erase of its own
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        mid = st["calls"].count(("erase",))
        g.turn_finished(token=old)               # started before the forget: may have refilled slot 0
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        return mid, st["calls"].count(("erase",))

    assert asyncio.run(go()) == (1, 2)


def test_a_turn_finished_without_its_token_fails_closed(env):
    st, _clk = env

    async def go():
        g.turn_started()
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        g.turn_finished()                        # no token: counts as started before every forget
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))

    asyncio.run(go())
    assert st["calls"].count(("erase",)) == 2


def test_a_wake_before_the_tombstones_are_loaded_gets_no_warm(env, monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.reset()                                                   # a fresh boot: nothing read yet
    assert k.tombs_ready() is False
    assert asyncio.run(_REAL_WARM("adult_a")) == "skipped:tombstones_loading"
    k._ensure_tombs()
    assert k.tombs_ready() is True


def test_a_corrupt_tombstone_file_warms_no_one_until_it_reads_cleanly(env, monkeypatch, tmp_path):
    st, _clk = env
    f = tmp_path / "tomb.json"
    f.write_text("{not json")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(f))
    k.reset()
    _tick()
    assert _warms(st) == [] and k._tombstoned("adult_a") and k._tombstoned("adult_b") and not k.tombs_ready()
    f.write_text("{}")                                          # repaired: the next poll reads it
    st2, clk = env
    clk.t += k.ROSTER_CHECK_S + 1
    _tick()
    assert k.tombs_ready() and "adult_a" in _warms(st)


def test_the_async_forget_returns_only_once_the_tombstone_is_on_disk(env, monkeypatch, tmp_path):
    import forget_redact

    f = tmp_path / "tomb.json"
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(f))
    monkeypatch.setattr(k, "_save_tombs", lambda: None)         # the daemon-thread save never runs
    k.request_purge("adult_a")
    assert not f.exists()
    asyncio.run(forget_redact.persist_roster_forget("adult_a"))
    assert "adult_a" in _file_tombs(f)


def test_a_slow_likely_speaker_clear_does_not_block_the_loop(env, monkeypatch):
    import time as _t

    import forget_redact

    monkeypatch.setattr(warm_speaker, "forget_user", lambda u: _t.sleep(0.4))
    worst = []

    async def go():
        async def ticker():
            for _ in range(8):
                t0 = _t.monotonic()
                await asyncio.sleep(0.02)
                worst.append(_t.monotonic() - t0)
        await asyncio.gather(forget_redact.persist_roster_forget("adult_a"), ticker())

    asyncio.run(go())
    assert max(worst) < 0.2


# -- round 9 on #2812 (review 248b8539) ------------------------------------------------------------------------------------------

def test_flag_off_a_fresh_boot_warms_on_the_first_wake_whatever_files_exist(env, monkeypatch, tmp_path):
    """Flag off is main: no tombstone load gates the wake warm, even when a tombstone file or warmed-marker was left by an earlier run."""
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    monkeypatch.delenv(k.ROSTER_ENV)
    k.reset()                                                   # a normal restart: nothing loaded
    assert asyncio.run(_REAL_WARM("adult_a")) not in ("skipped:tombstones_loading", "skipped:forgotten")
    (tmp_path / "tomb.json").write_text('{"adult_a": null}')    # files left behind by a run with the flag on
    (tmp_path / "prefix-roster-warmed").touch()
    assert asyncio.run(_REAL_WARM("adult_a")) not in ("skipped:tombstones_loading", "skipped:forgotten")


_FS_PATCHED = ("exists", "stat", "read_text", "open")


def _record_fs(monkeypatch, *, fail: bool):
    """Patch the filesystem entry points the tombstone / marker / memo code uses; record the thread each call ran on.
    ``fail``: raise while ``seen.armed`` is set (the test disarms it before pytest's own reporting touches files)."""
    import builtins
    import os
    import pathlib
    import threading

    class _Seen(list):
        armed = fail

    seen = _Seen()

    def _wrap(name, real):
        def f(*a, **kw):
            seen.append((name, threading.get_ident(), str(a[0]) if a else ""))
            if seen.armed:
                raise AssertionError("filesystem touched: " + name)
            return real(*a, **kw)
        return f

    for name in _FS_PATCHED:
        monkeypatch.setattr(pathlib.Path, name, _wrap("Path." + name, getattr(pathlib.Path, name)))
    monkeypatch.setattr(os, "stat", _wrap("os.stat", os.stat))
    monkeypatch.setattr(builtins, "open", _wrap("open", builtins.open))
    return seen


def test_flag_off_the_member_wake_warm_touches_no_file(env, monkeypatch, tmp_path):
    """Review of e8cd02f97: with the roster flag off, every member wake warm stat'ed the warmed-marker and the tombstone file on the
    event loop. Flag off must be main exactly: no filesystem call at all before the warm's own (main) work."""
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    (tmp_path / "tomb.json").write_text("{}")
    (tmp_path / "prefix-roster-warmed").touch()
    monkeypatch.delenv(k.ROSTER_ENV)
    k.reset()
    monkeypatch.setattr(g, "is_hot", lambda *a, **kw: True)    # main's next guard: stop before any network
    seen = _record_fs(monkeypatch, fail=True)
    try:
        out = asyncio.run(_REAL_WARM("adult_a"))
    finally:
        seen.armed = False
    assert seen == []
    assert out == "skipped:hot"


def test_flag_on_the_tombstone_file_is_read_off_the_event_loop(env, monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    (tmp_path / "tomb.json").write_text("{}")
    k.reset()                                                   # fresh boot, flag on: the tombstones are not read yet

    async def go():
        loop_thread = __import__("threading").get_ident()
        out = await _REAL_WARM("adult_a")
        for _ in range(200):
            if k.tombs_ready():
                break
            await asyncio.sleep(0.01)
        return loop_thread, out

    seen = _record_fs(monkeypatch, fail=False)
    loop_thread, out = asyncio.run(go())
    assert out == "skipped:tombstones_loading" and k.tombs_ready()
    reads = [s for s in seen if "tomb.json" in s[2]]
    assert reads, "the tombstone file was read"
    assert all(t != loop_thread for _n, t, _p in seen), seen


def test_an_interrupted_full_pass_resumes_with_only_the_members_not_yet_warmed(env, monkeypatch):
    st, clk = env
    _tick()                                                     # first pass: both members warmed, keys known
    st["calls"].clear()
    busy = {"on": False}
    real_waiting = k._person_waiting
    monkeypatch.setattr(k, "_person_waiting", lambda: busy["on"] or real_waiting())

    async def _spill():
        st["calls"].append(("spill",))
        busy["on"] = True                                       # a person arrives right after adult_a's entry is saved
        return True

    monkeypatch.setattr(k, "_spill", _spill)
    st["slot"] = {"tokens": 0, "processing": False, "id_task": 3}   # llama-server restarted: a full pass is owed
    clk.t += 30
    assert _tick() == "roster:brain_restart"
    assert _warms(st) == ["adult_a"]                           # interrupted after the first member
    busy["on"] = False
    monkeypatch.setattr(k, "_spill", lambda: asyncio.sleep(0, result=True))
    st["calls"].clear()
    clk.t += 30
    assert _tick() == "roster:brain_restart"
    assert _warms(st) == ["adult_b", ""]                       # resumes with adult_b only, then the final occupant
    st["calls"].clear()
    clk.t += 30
    _tick()
    assert _warms(st) == []                                    # the pass is complete


def test_a_pre_forget_turns_late_envelope_does_not_lift_the_tombstone(env):
    """The turn STARTED before the forget (its start epoch was captured then); its envelope is noted afterwards."""
    start_before = g.forget_epoch()
    k.request_purge("adult_a")
    zfc._note_turn_envelope("adult_a", "s-late", " zoe-uid:adult_a\nhi", start_before, None)
    assert k._tombstoned("adult_a") is True
    zfc._note_turn_envelope("adult_a", "s-next", " zoe-uid:adult_a\nhi", g.forget_epoch(), None)   # began after the forget
    assert k._tombstoned("adult_a") is False


def test_the_marker_stays_until_the_pre_forget_generation_ends(env, monkeypatch, tmp_path):
    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.reset()
    marker = tmp_path / "prefix-roster-warmed"
    marker.touch()

    async def go():
        tok = g.turn_started()                                  # a generation in flight when the forget lands
        k.request_purge("adult_a")
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        await k.tick()                                          # a person is talking: no flush yet
        mid = (st["calls"].count(("erase",)), marker.exists())
        assert ("flush",) not in st["calls"]
        g.turn_finished(token=tok)
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))
        return mid, st["calls"].count(("erase",))

    mid, end = asyncio.run(go())
    assert mid == (1, True)          # erased once, the marker kept: the open turn may refill the slot
    assert end == 2 and marker.exists()      # its end erased again
    g.reset()                        # the conversation went quiet
    monkeypatch.delenv(k.ROSTER_ENV)   # (with the flag on the pass that follows the flush marks the slot warmed again)
    _flush_then(st)
    assert not marker.exists()       # and only after the flush is the marker gone


# -- round 2 review of 1284be07e: no file call from this PR's code on the event loop, flags off (forget, member delete, start-up) ----------

def _loop_fs_calls(monkeypatch, tmp_path):
    """Record every Path.exists / Path.stat / os.stat on this test's state files, with the thread it ran on."""
    seen = _record_fs(monkeypatch, fail=False)
    return lambda: [(n, t) for n, t, p in seen if p.startswith(str(tmp_path))]


def _rolled_back(env, monkeypatch, tmp_path):
    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    monkeypatch.delenv(k.ROSTER_ENV)
    monkeypatch.delenv("ZOE_FORGET_REDACT", raising=False)
    k.reset()
    (tmp_path / "prefix-roster-warmed").touch()                # the roster warmed slot 0 before the rollback
    k.load_tombs_if_state()                                    # start-up's ONE off-loop check: the in-process bool a forget reads
    return st


async def _drain():
    for _ in range(3):
        await asyncio.sleep(0)
        await asyncio.gather(*list(k._erase_tasks))


def _import_spy(monkeypatch):
    """Record every ``import`` statement executed from now on (the module names)."""
    import builtins

    real, seen = builtins.__import__, []

    def spy(name, *a, **kw):
        seen.append(name)
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", spy)
    return seen


def _thread_spy(monkeypatch):
    seen = []

    async def spy(fn, *a, **kw):
        seen.append(getattr(fn, "__name__", repr(fn)))
        return fn(*a, **kw)

    monkeypatch.setattr(asyncio, "to_thread", spy)
    return seen


def test_flag_off_after_a_roster_warm_a_forget_still_erases_slot_0(env, monkeypatch, tmp_path):
    """Round 3: the marker was found at start-up (a previous process warmed). The flag-off forget reads only the in-process bool:
    no thread hop and no file call of its own; it then drops the member, tombstones them and erases slot 0, and the bool goes false."""
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)
    assert k.roster_marked() and forget_redact.roster_marked()
    seen = _record_fs(monkeypatch, fail=False)

    async def go():
        loop_thread = threading.get_ident()
        await forget_redact.on_forget("adult_a", "x")
        await _drain()
        return loop_thread

    loop_thread = asyncio.run(go())
    marker_calls = [(n, t) for n, t, p in seen if p.endswith("prefix-roster-warmed")]   # before this test's own exists() below
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]
    assert all(t != loop_thread for _n, t in marker_calls), marker_calls                  # the marker is never checked on the loop
    _flush_then(st)
    assert not (tmp_path / "prefix-roster-warmed").exists() and not k.roster_marked()   # flushed: marker gone, bool false


def test_flag_off_the_bool_is_set_by_a_warm_in_this_process(env, monkeypatch, tmp_path):
    """No start-up check involved: the flag-on roster warms slot 0 (sets the bool), the flag is turned off, the forget still erases."""
    import forget_redact

    st, _clk = env
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.reset()
    _tick()
    assert k.roster_marked()                                                  # the warm set the bool
    st["calls"].clear()
    monkeypatch.delenv(k.ROSTER_ENV)                                          # rolled back
    asyncio.run(forget_redact.on_forget("adult_b", "x"))
    asyncio.run(_drain())
    assert ("erase",) in st["calls"] and "adult_b" in k._roster["tomb"]
    _flush_then(st)
    assert not k.roster_marked()


def test_control_the_old_flag_only_gate_skips_the_erase_with_a_marker_present(env, monkeypatch, tmp_path):
    """Negative control: the pre-fix gate (``if roster_on(): persist_roster_forget``) leaves slot 0 holding the member's prompt."""
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)

    async def old_on_forget():
        if forget_redact.roster_on():
            await forget_redact.persist_roster_forget("adult_a")
        await _drain()

    asyncio.run(old_on_forget())
    assert ("erase",) not in st["calls"] and k._roster["tomb"] == {}


def test_unknown_state_with_a_marker_on_disk_still_purges(env, monkeypatch, tmp_path):
    """The first flag-off forget after boot (state UNKNOWN): ONE marker check on a worker thread, which also loads the tombstones the
    purge needs; the member is purged, the marker cleared, the state cached (False after the erase). Control: a two-valued bool
    (unknown read as false) would have skipped it."""
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)
    k.reset()                                                                  # fresh process, nothing run at start-up
    (tmp_path / "tomb.json").write_text('{"adult_b": null}')                   # a member forgotten by the earlier flag-on run
    assert k.roster_marked() is None and forget_redact.roster_marked() is None  # unknown, NOT false
    seen = _record_fs(monkeypatch, fail=False)

    async def go():
        loop_thread = threading.get_ident()
        await forget_redact.on_forget("adult_a", "x")
        await _drain()
        return loop_thread

    loop_thread = asyncio.run(go())
    marker_calls = [(n, t) for n, t, p in seen if p.endswith("prefix-roster-warmed")]
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]
    assert "adult_b" in k._roster["tomb"]                                      # the lazy check loaded the saved tombstones too
    assert marker_calls and all(t != loop_thread for _n, t in marker_calls), marker_calls   # checked, and never on the loop
    _flush_then(st)
    assert k.roster_marked() is False                                          # cached: the flush cleared the marker


def test_first_forget_without_a_marker_does_one_hop_and_caches_false_then_none_after(env, monkeypatch, tmp_path):
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)
    (tmp_path / "prefix-roster-warmed").unlink()
    k.reset()
    threads = _thread_spy(monkeypatch)

    async def go():
        await forget_redact.on_forget("adult_a", "x")
        await _drain()
        first = list(threads)
        await forget_redact.on_forget("adult_a", "x")                          # the second forget: steady state
        await _drain()
        return first

    first = asyncio.run(go())
    assert first == ["_marker_present_now"] and threads == first, threads     # one hop for the first forget, none for the second
    assert k.roster_marked() is False
    assert ("erase",) not in st["calls"] and k._roster["tomb"] == {} and k._roster["purge"] is False


def test_a_failed_marker_check_stays_unknown_and_the_forget_still_purges(env, monkeypatch, tmp_path):
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)
    k.reset()

    def boom():
        raise OSError("unreadable")

    monkeypatch.setattr(k, "marker_present", boom)
    assert asyncio.run(forget_redact.roster_forget_due()) is True              # purge, never skip
    assert k.roster_marked() is None                                           # and the state is still unknown, not false
    asyncio.run(forget_redact.on_forget("adult_a", "x"))
    asyncio.run(_drain())
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]


def test_flag_off_with_no_marker_the_forget_path_does_no_extra_work(env, monkeypatch, tmp_path):
    """Flag off, the roster never warmed: one flag read, one bool; no thread hop, no file call, no warm-speaker / flue / warm-memo
    import, no erase, no tombstone."""
    import forget_redact

    st = _rolled_back(env, monkeypatch, tmp_path)
    (tmp_path / "prefix-roster-warmed").unlink()
    k.reset()                                                                  # a fresh process ...
    k.load_tombs_if_state()                                                    # ... whose start-up check found no marker: known FALSE
    assert k.roster_marked() is False
    reads = []
    real_on = forget_redact.roster_on
    monkeypatch.setattr(forget_redact, "roster_on", lambda: reads.append(1) or real_on())
    fs = _loop_fs_calls(monkeypatch, tmp_path)
    threads = _thread_spy(monkeypatch)
    imports = _import_spy(monkeypatch)

    async def go():
        await forget_redact.on_forget("adult_a", "x")
        await _drain()

    asyncio.run(go())
    assert reads == [1] and threads == [] and fs() == []
    assert not {"brain_prefix_keeper", "warm_speaker", "zoe_flue_client", "warm_memo"} & set(imports), imports
    assert ("erase",) not in st["calls"] and k._roster["tomb"] == {} and k._roster["purge"] is False


async def _real_delete_user(tmp_path, monkeypatch):
    from test_memory_loss_class import _Col, _svc                                  # palace collections faked, the method is real

    monkeypatch.setattr(memory_service, "_invalidate_agent_user_facts_cache", lambda _u: None)
    await _svc(_Col(["zoe_wren_aa"]), _Col(), tmp_path).delete_user("adult_a", actor="admin", reason="rtbf")
    await _drain()


def test_flag_off_after_a_roster_warm_a_member_delete_still_erases_slot_0(env, monkeypatch, tmp_path):
    """The real ``MemoryService.delete_user``: flag off, marker left by a flag-on run -> the roster is purged and slot 0 erased."""
    st = _rolled_back(env, monkeypatch, tmp_path)
    asyncio.run(_real_delete_user(tmp_path / "svc", monkeypatch))
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]


def test_unknown_state_with_a_marker_a_member_delete_still_erases_slot_0(env, monkeypatch, tmp_path):
    st = _rolled_back(env, monkeypatch, tmp_path)
    k.reset()                                                                  # boot window: unknown
    asyncio.run(_real_delete_user(tmp_path / "svc", monkeypatch))
    assert ("erase",) in st["calls"] and "adult_a" in k._roster["tomb"]


def test_flag_off_with_no_marker_a_member_delete_checks_once_then_reads_the_cache(env, monkeypatch, tmp_path):
    st = _rolled_back(env, monkeypatch, tmp_path)
    (tmp_path / "prefix-roster-warmed").unlink()
    k.reset()                                                                  # fresh process: state unknown
    threads = _thread_spy(monkeypatch)
    asyncio.run(_real_delete_user(tmp_path / "svc", monkeypatch))
    assert ("erase",) not in st["calls"] and k._roster["tomb"] == {} and k._roster["purge"] is False
    assert threads.count("_marker_present_now") == 1 and k.roster_marked() is False   # the first delete paid the one check
    asyncio.run(_real_delete_user(tmp_path / "svc2", monkeypatch))
    assert threads.count("_marker_present_now") == 1                            # the second reads only the cached value
    assert not [t for t in threads if "roster" in t or "tomb" in t], threads    # no hop of the roster's own


def test_flag_off_member_delete_imports_warm_memo_off_the_loop_only(env, monkeypatch, tmp_path):
    """Review (memory_service.py:3174): the warm-memo / warm-speaker imports ran on the event loop with the flag off. They now run
    inside the existing worker-thread hop."""
    import builtins

    _rolled_back(env, monkeypatch, tmp_path)
    (tmp_path / "prefix-roster-warmed").unlink()
    k.reset()
    real, seen = builtins.__import__, []

    def spy(name, *a, **kw):
        seen.append((name, threading.get_ident()))
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", spy)
    loop_ids = []

    async def go():
        loop_ids.append(threading.get_ident())
        await _real_delete_user(tmp_path / "svc", monkeypatch)

    asyncio.run(go())
    hits = [(n, t) for n, t in seen if n in ("warm_memo", "warm_speaker")]
    assert hits and all(t != loop_ids[0] for _n, t in hits), hits


def test_member_delete_asks_forget_redact_once_and_adds_no_hop():
    import inspect

    src = inspect.getsource(memory_service.MemoryService.delete_user)
    assert src.count("forget_redact.roster_forget_due()") == 1 and "roster_on()" not in src
    assert "def _wake_memos() -> None:" in src and src.count("asyncio.to_thread(_wake_memos)") == 1   # the existing hop, unchanged


def test_start_up_reads_the_flag_once_and_loads_tombstones_off_the_loop_only_when_on(env, monkeypatch, tmp_path):
    import inspect
    import threading

    import main

    src = inspect.getsource(main)
    block = src[src.index("_roster_on = brain_prefix_keeper.roster_enabled()"):src.index('name="brain_prefix_keeper")')]
    gated = block[block.index("if _roster_on:"):block.index("if brain_prefix_keeper.enabled() or _roster_on:")]
    assert "asyncio.to_thread(brain_prefix_keeper.load_tombs_if_state)" in gated   # flag on: loaded now; flag off: ONE marker check (else branch)
    assert block.count("brain_prefix_keeper.load_tombs_if_state") == 1 and "prefix_marker_check" not in block   # flag off schedules nothing
    assert block.count("roster_enabled()") == 1 and "has_prefix_state" not in block
    st, _clk = env                                              # flag on (the fixture): the load runs on a worker thread
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.reset()
    (tmp_path / "tomb.json").write_text('{"adult_a": null}')
    calls = _loop_fs_calls(monkeypatch, tmp_path)

    async def go():
        loop_thread = threading.get_ident()
        await asyncio.to_thread(k.load_tombs_if_state)                  # exactly what start-up schedules
        return loop_thread

    loop_thread = asyncio.run(go())
    assert calls() and all(t != loop_thread for _n, t in calls()), calls()
    assert k.tombs_ready() and "adult_a" in k._roster["tomb"]


# -- round 3 review of df7019934: flag off, the keeper's likely-speaker decisions are main's, tombstones or not --------------------------

def _keeper_scenario(env, monkeypatch, tmp_path, *, roster: bool, tomb: bool):
    """A small scripted keeper run: displaced slot -> settle -> warm, then resident, no speaker, processing."""
    st, clk = env
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    if not roster:
        monkeypatch.delenv(k.ROSTER_ENV, raising=False)
    k.reset()
    if tomb:   # left by a run with the flag on: adult_a was forgotten; the roster had warmed slot 0
        (tmp_path / "tomb.json").write_text('{"adult_a": null}')
        (tmp_path / "prefix-roster-warmed").touch()
        k.load_tombs_if_state()                                 # what start-up runs (on a worker thread)
        assert "adult_a" in k._roster["tomb"]
    st["members"] = []
    st["speaker"] = "adult_a"
    st["slot"] = {"tokens": 387, "processing": False, "id_task": 900}
    labels = [_tick()]
    clk.t += k.SETTLE_S + 1
    labels.append(_tick())
    warms = _warms(st)
    st["slot"] = {"tokens": 3300, "processing": False, "id_task": 901}
    labels.append(_tick())
    st["speaker"] = ""
    labels.append(_tick())
    st["speaker"] = "adult_a"
    st["slot"] = {"tokens": 387, "processing": True, "id_task": 902}
    labels.append(_tick())
    return labels, warms


# main's keeper on the same inputs (checked against origin/main's brain_prefix_keeper.py when this test was written)
_MAIN_LABELS = ["settling", "warm:warmed", "resident", "no_speaker", "processing"]


def test_flag_off_a_tombstoned_likely_speaker_is_warmed_exactly_as_on_main(env, monkeypatch, tmp_path):
    labels, warms = _keeper_scenario(env, monkeypatch, tmp_path, roster=False, tomb=True)
    assert labels == _MAIN_LABELS and warms == ["adult_a"]


def test_flag_off_the_keeper_decisions_match_main_with_or_without_leftover_files(env, monkeypatch, tmp_path):
    plain = _keeper_scenario(env, monkeypatch, tmp_path / "a", roster=False, tomb=False)
    k.reset()
    env[1].t = 5000.0
    env[0]["calls"].clear()
    left = _keeper_scenario(env, monkeypatch, tmp_path / "b", roster=False, tomb=True)
    assert plain == left == (_MAIN_LABELS, ["adult_a"])


def test_control_flag_on_a_tombstoned_likely_speaker_is_not_warmed(env, monkeypatch, tmp_path):
    st, _clk = env
    _labels, _w = _keeper_scenario(env, monkeypatch, tmp_path, roster=True, tomb=True)
    assert "adult_a" not in _warms(st)



def test_with_the_flag_off_start_up_schedules_no_roster_work(monkeypatch):
    """Review blocker class (start-up): run the lifespan's keeper block with the flag off: no warm_memo import, no worker-thread task."""
    import inspect

    import main

    src = inspect.getsource(main)
    block = src[src.index("        import brain_prefix_keeper\n\n        _roster_on"):src.index('name="brain_prefix_keeper")') + len('name="brain_prefix_keeper")')]
    code = "async def _boot():\n" + block + "\n"
    monkeypatch.delenv(k.ROSTER_ENV, raising=False)
    monkeypatch.setenv(k.ENV, "0")                              # the keeper itself off too: nothing may be scheduled at all
    tasks = []
    ns = {"asyncio": type("A", (), {"create_task": staticmethod(lambda c, name=None: tasks.append(name) or c.close()),
                                    "to_thread": staticmethod(lambda fn, *a: tasks.append(fn.__name__) or asyncio.sleep(0))})}
    exec(compile(code, "main-lifespan-excerpt", "exec"), ns)
    imports = _import_spy(monkeypatch)
    asyncio.run(ns["_boot"]())
    # flag off: start-up is main's: no task, no thread, no warm_memo import (the marker is checked lazily by the first forget)
    assert tasks == [] and "warm_memo" not in imports, (tasks, imports)
    assert "prefix_marker_check" not in block and block.count("load_tombs_if_state") == 1


# -- Codex thread (roster backoff): a failed member warm or spill backs the roster off, not one 4.6k prefill per poll ----------------

@pytest.mark.parametrize("fail", ["warm", "spill"])
def test_a_failed_member_warm_or_spill_backs_the_roster_off(env, monkeypatch, fail):
    st, clk = env
    if fail == "warm":
        st["outcome"] = "failed:timeout"
    else:
        async def _bad_spill():
            st["calls"].append(("spill",))
            return False
        monkeypatch.setattr(k, "_spill", _bad_spill)
    _tick()
    first = len(_warms(st))
    assert first >= 1 and k._roster["retry_at"] > clk.t
    for _ in range(5):                                         # five keeper polls inside the backoff: no further warm
        clk.t += k.POLL_S
        _tick()
    assert len(_warms(st)) == first
    clk.t = k._roster["retry_at"] + 1                          # control: once the backoff is over, the owed pass runs again
    _tick()
    assert len(_warms(st)) > first


# -- Codex P2 threads on #2812 (head ee00aca74) -------------------------------------------------------------------------------------

def test_a_failed_final_warm_of_a_member_only_pass_is_retried_after_the_delay(env, monkeypatch):
    """Thread brain_prefix_keeper.py:825: a member_changed pass whose final (guest) warm failed kept nothing pending, so the final
    warm was never retried once retry_at expired."""
    st, clk = env
    _tick()                                                    # first pass: everything warmed
    st["calls"].clear()
    fail = {"on": True}

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        return "failed: boom" if member == "" and fail["on"] else "warmed"

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm)
    st["keys"]["adult_b"] = "k-adult_b-newcard"
    clk.t += k.ROSTER_CHECK_S + 1
    assert _tick() == "roster:member_changed"
    assert _warms(st) == ["adult_b", ""]                       # the member warmed, the final one failed
    st["calls"].clear()
    fail["on"] = False
    clk.t += k.ROSTER_MEMBER_GAP_S + 1
    _tick()
    assert _warms(st) == [""]                                  # only the final occupant is retried: members are not re-warmed
    assert k._roster["due_all"] == "" and not k._roster["pass_done"]
    st["calls"].clear()
    clk.t += k.ROSTER_MEMBER_GAP_S + 1
    _tick()
    assert _warms(st) == []                                    # control: once it succeeded, nothing is owed


@pytest.mark.parametrize("skip", ["skipped:hot", "skipped:busy"])
def test_a_skipped_final_warm_of_a_member_only_pass_stays_owed_without_backoff(env, monkeypatch, skip):
    """Thread brain_prefix_keeper.py:843: a member_changed pass whose final (guest) warm was skipped (a person or helper arrived)
    left nothing pending, so the guest prefix was never re-warmed."""
    st, clk = env
    _tick()                                                    # first pass: everything warmed
    st["calls"].clear()
    skipping = {"on": True}

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        return skip if member == "" and skipping["on"] else "warmed"

    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm)
    st["keys"]["adult_b"] = "k-adult_b-newcard"
    clk.t += k.ROSTER_CHECK_S + 1
    assert _tick() == "roster:member_changed"
    assert _warms(st) == ["adult_b", ""]                       # the member warmed, the final one was skipped
    assert k._roster["due_all"] == "final_retry"               # still owed
    assert k._roster["retry_at"] <= clk.t                      # a skip is not a failure: no backoff
    st["calls"].clear()
    skipping["on"] = False
    clk.t += k.POLL_S
    _tick()
    assert _warms(st) == [""]                                  # the very next poll warms only the final occupant
    assert k._roster["due_all"] == ""


def test_a_person_arriving_during_the_last_spill_of_a_member_only_pass_keeps_the_final_warm_owed(env, monkeypatch):
    """Thread brain_prefix_keeper.py:823: someone arriving during the last spill kept the final warm from being tried, and a
    member_changed pass owed nothing after that."""
    st, clk = env
    _tick()                                                    # first pass: everything warmed
    st["calls"].clear()
    busy = {"on": False}
    real_waiting = k._person_waiting
    monkeypatch.setattr(k, "_person_waiting", lambda: busy["on"] or real_waiting())

    async def _spill():
        st["calls"].append(("spill",))
        busy["on"] = True                                      # a person arrives during the last spill
        return True

    monkeypatch.setattr(k, "_spill", _spill)
    st["keys"]["adult_b"] = "k-adult_b-newcard"
    clk.t += k.ROSTER_CHECK_S + 1
    assert _tick() == "roster:member_changed"
    assert _warms(st) == ["adult_b"]                           # the final warm was not tried
    assert k._roster["due_all"] == "final_retry"               # but it is owed
    assert k._roster["retry_at"] <= clk.t                      # no backoff
    busy["on"] = False
    monkeypatch.setattr(k, "_spill", lambda: asyncio.sleep(0, result=True))
    st["calls"].clear()
    clk.t += k.POLL_S
    _tick()
    assert _warms(st) == [""]                                  # the next poll warms only the final occupant
    assert k._roster["due_all"] == ""


def test_a_warm_whose_envelope_changed_during_it_is_not_recorded_under_the_new_key(env, monkeypatch):
    """Thread brain_prefix_keeper.py:794: the key recorded for a member is the one read before the warm, so a card that changed while
    it ran leaves the member due again instead of looking up to date."""
    st, clk = env
    calls = {"n": 0}

    async def _outbound(member):
        calls["n"] += 1
        return "msg", ("old-key" if not st.get("changed") else "new-key")

    async def _warm(member="", *, yield_to_helpers=False, max_s=0.0):
        st["calls"].append(("warm", member, yield_to_helpers, max_s))
        if member == "adult_a":
            st["changed"] = True                               # the card changes while the warm runs
        return "warmed"

    monkeypatch.setattr(zfc, "_kv_warm_outbound", _outbound)
    monkeypatch.setattr(zfc, "warm_kv_prefix", _warm)
    st["members"] = ["adult_a"]
    _tick()
    assert k._roster["keys"]["adult_a"] == "old-key"          # what the warm submitted, not the key read after it
    st["calls"].clear()
    clk.t += k.ROSTER_CHECK_S + 1
    assert _tick() == "roster:member_changed" and _warms(st)[0] == "adult_a"   # the change is noticed and re-warmed


def test_a_pending_slot_erase_is_retried_after_the_roster_flag_is_turned_off(env, monkeypatch):
    """Thread brain_prefix_keeper.py:151: a forget's erase that failed four times was never retried once the flag went off."""
    st, clk = env
    _tick()
    st["calls"].clear()
    st["erase_ok"] = False
    k.request_purge("adult_a")
    asyncio.run(_drain())
    assert k._roster["purge"] is True
    monkeypatch.delenv(k.ROSTER_ENV)                           # rolled back
    monkeypatch.setenv(k.ENV, "1")
    st["erase_ok"] = True
    st["calls"].clear()
    clk.t += 30
    _tick()
    assert ("erase",) in st["calls"] and k._roster["purge"] is False


def test_control_flag_off_with_nothing_pending_the_tick_makes_no_erase_call(env, monkeypatch):
    st, clk = env
    monkeypatch.delenv(k.ROSTER_ENV)
    st["calls"].clear()
    clk.t += 30
    _tick()
    assert ("erase",) not in st["calls"]
