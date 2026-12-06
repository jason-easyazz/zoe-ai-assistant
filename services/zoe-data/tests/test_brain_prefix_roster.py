"""``brain_prefix_keeper`` member roster (``ZOE_PREFIX_PREWARM_MEMBERS``): one host-cache prefix per enrolled adult + the guest.

2026-12-05 deep dive: 11 of 26 voice conversations began with a guest-envelope wake warm because the likely-speaker memo had expired
(12 h cap), so the member's first turn re-prefilled 1.1-5.8k tokens. The roster warms every enrolled adult independently of that memo,
with a spill after each member so llama-server saves it, and leaves the likely speaker (or the guest) in the slot.
Fake clock, fake slot, fake warm: nothing talks to a real llama-server or database.
"""
from __future__ import annotations

import asyncio

import pytest

import brain_prefix_keeper as k
import brain_scheduler
import brain_slot_guard as g
import warm_speaker
import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe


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
    assert _warms(st) == ["adult_b", ""]       # the rest of the pass, then the final occupant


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


def test_clear_turn_caches_reaches_the_roster(env):
    import forget_redact

    forget_redact.clear_turn_caches("adult_a")
    assert k._roster["purge"] is True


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
