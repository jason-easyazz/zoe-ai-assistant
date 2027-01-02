"""The member roster (``ZOE_PREFIX_PREWARM_MEMBERS``) against llama-server's OWN prompt-cache rules, not a fake that always says yes.

``Server`` mirrors llama.cpp b13004 (commit a105b19, the build ``scripts/setup/systemd/llama-server.service`` names), ``tools/server/``:
  * which slot state is saved first            ``server-slot-sched.cpp`` 371-426 (similarity > 0.1, f_keep < 0.5), 431-441 (LRU), 448-456 (``has_better``)
  * what is saved, and what leaves for it      ``alloc`` 90-166 (contained = skipped, contained in it = dropped, oldest first under the cap)
  * which entry wins                           ``find_better`` 168-213 (skip f_keep < 0.25; must beat the slot on f_keep AND f_sim, strictly)
  * a winning entry LEAVES the cache           ``load`` 220-270 (``prompt = std::move``, ``states.erase``)
  * save, then load, then trim                 ``server-context.cpp`` 1864-1889 (``update_prompt_cache``)
  * how much of it is reused                   ``get_reuse`` 13-48 with ``n_swa = 0`` (``--swa-full``) and no checkpoints
  * every slot action without a save path      ``server-context.cpp`` 5856-5861 -> 501 (``server-common.cpp`` 125-128); erase = slot only, 3336-3362
WHERE IT MAY DIFFER FROM THE REAL SERVER: entry sizes are computed (q8_0 K/V, 30,464 B/token, sliding layers cut to 512 positions), with no
draft-model state; a saved state is taken to start exactly 512 positions before its end; words, not the real tokenizer, make the tokens (the
real one was checked by hand for ``SPILL_PROMPT``, the marks and the fillers); the cache's token limit and failed allocations are left out.
No server, model or database is used. The box check is the day run sheet in the PR.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path

import pytest

import brain_prefix_keeper as k
import brain_scheduler
import brain_slot_guard as g
import warm_speaker
import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe
MIB = 1024 * 1024
ADULTS = ["adult_a", "adult_b", "adult_c", "adult_d"]


def lcp(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def tokenize(text):
    return ["<bos>"] + re.findall(r"<\|turn>|\n| ?[A-Za-z]{3,}| ?[a-z]+(?= )|[0-9a-f]| |.", text)


class Entry:
    def __init__(self, tokens, pos_min=0):
        self.tokens, self.pos_min = list(tokens), pos_min


class Server:
    """One slot + the ``--cache-ram`` host cache. ``full_state``: the lab patch that saves every sliding-window cell (PR 2811)."""

    def __init__(self, cap_mib=512, save_path=False, full_state=False):
        self.cap, self.save_path, self.full_state = cap_mib * MIB, save_path, full_state
        self.slot, self.states, self.evicted, self.task, self.posts = Entry([]), [], 0, 0, []

    def size(self, e):
        return len(e.tokens) * 8704 + (len(e.tokens) - e.pos_min) * 21760

    def used(self):
        return sum(map(self.size, self.states))

    def _find_better(self, new):
        cur = self.slot.tokens
        n = lcp(cur, new)
        keep, sim, best = (n / len(cur) if cur else -1.0), n / len(new), None
        for e in self.states:
            m = lcp(e.tokens, new)
            if m / len(e.tokens) >= 0.25 and m / len(e.tokens) > keep and m / len(new) > sim:
                keep, sim, best = m / len(e.tokens), m / len(new), e
        return best

    def _save(self):
        cur = self.slot
        if not cur.tokens or any(e.tokens[:len(cur.tokens)] == cur.tokens for e in self.states):
            return
        saved = Entry(cur.tokens, cur.pos_min if self.full_state else max(cur.pos_min, len(cur.tokens) - 512))
        if self.size(saved) > self.cap:
            return
        self.states = [e for e in self.states if cur.tokens[:len(e.tokens)] != e.tokens]
        while self.states and self.used() + self.size(saved) > self.cap:
            self.states.pop(0)
            self.evicted += 1
        self.states.append(saved)

    def run(self, new, generated=()):
        """One completion. Returns (prompt_n, cache_n)."""
        self.task += 1
        cur = self.slot.tokens
        n = lcp(cur, new)
        by_lcp = bool(cur) and n / len(new) > 0.1
        if (not by_lcp) or n / len(cur) < 0.5 or self._find_better(new):
            self._save()
            best = self._find_better(new)
            if best is not None:
                self.slot = best
                self.states.remove(best)
        past = lcp(self.slot.tokens, new)
        if self.slot.pos_min >= max(0, past - (0 if past < len(new) else 1)) and self.slot.pos_min > 0:
            past = 0
        past = min(past, len(new) - 1)
        self.slot = Entry(list(new) + list(generated), self.slot.pos_min if past else 0)
        return len(new) - past, past

    def holds(self, token):
        return token in self.slot.tokens or any(token in e.tokens for e in self.states)

    async def http(self, verb, path, timeout_s, **kw):
        if verb == "get":
            return _Resp(200, [{"is_processing": False, "n_prompt_tokens": len(self.slot.tokens), "id_task": self.task}])
        self.posts.append(path)
        if path == "/slots/0":
            if not self.save_path:
                return _Resp(501, {"error": {"type": "not_supported_error"}})
            self.slot = Entry([])
            return _Resp(200, {})
        prompt_n, cache_n = self.run(tokenize(kw["json"]["prompt"]))
        return _Resp(200, {"timings": {"prompt_n": prompt_n, "cache_n": cache_n}})


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body


class House:
    """What the sidecar renders. ``shared`` tokens are the same for everybody, then the member's blocks, then the tool block, then the message.
    Two measured shapes: 75% shared of ~4.6k (2026-12-05) and 66% of ~3.2k (2026-10-27: 2152 shared, guest 2671, member 3244)."""

    def __init__(self, server, shared=3450, member=600, tools=504):
        self.server, self.shared, self.member, self.tools, self.version, self.warms = server, shared, member, tools, {}, []

    def prompt(self, who, said):
        head = tokenize("<|turn>system\nYou are Zoe")
        head += [f"soul{i}" for i in range(self.shared - len(head))]
        card = [f"{who}.{self.version.get(who, 1)}.{i}" for i in range(self.member)] if who else []
        return head + card + [f"tool{i}" for i in range(self.tools)] + [f"{said}.{i}" for i in range(15)]

    async def warm(self, member="", **_kw):
        self.warms.append(member)
        self.server.run(self.prompt(member, "warm"), ["ready"])
        return "warmed"

    def first_turn(self, who):
        """Tokens re-read when ``who`` speaks first, on a copy of the server as it stands."""
        return copy.deepcopy(self.server).run(self.prompt(who, "hello"))[0]


SHAPES = [pytest.param({}, id="75pct-shared"), pytest.param({"shared": 2152, "member": 573}, id="66pct-shared")]


@pytest.fixture
def house(monkeypatch, tmp_path):
    clk = {"t": 5000.0}
    monkeypatch.setattr(k, "_clock", lambda: clk["t"])
    monkeypatch.setattr(k, "WINDOW_LOCK", str(tmp_path / "window.lock"))
    monkeypatch.setenv("ZOE_BRAIN_BACKEND", "flue")
    monkeypatch.setenv(k.ROSTER_ENV, "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    monkeypatch.delenv(k.ENV, raising=False)
    monkeypatch.delenv("ZOE_BRAIN_KV_WARM_ON_WAKE", raising=False)
    k.reset(), g.reset(), brain_scheduler.reset()

    async def _members():
        return list(ADULTS)

    async def _yes(_m):
        return True

    monkeypatch.setattr(k, "roster_members", _members)
    monkeypatch.setattr(k, "_eligible", _yes)
    monkeypatch.setattr(zfc, "_LAST_TURN", {})
    monkeypatch.setattr(warm_speaker, "latest", lambda *a, **kw: "")

    def build(server=None, **shape):
        h = House(server or Server(), **shape)
        h.clk = clk
        h.server.run(h.prompt("", "earlier"))

        async def _outbound(m):
            return "msg", f"{m}-{h.version.get(m, 1)}"

        monkeypatch.setattr(k, "_brain_http", h.server.http)
        monkeypatch.setattr(zfc, "warm_kv_prefix", h.warm)
        monkeypatch.setattr(zfc, "_kv_warm_outbound", _outbound)
        return h

    yield build
    k.reset(), g.reset()


def tick():
    return asyncio.run(k.tick())


# -- A: a warm must not use up another member's entry ------------------------------------------------------------------------------

@pytest.mark.parametrize("shape", SHAPES)
def test_control_the_old_one_space_spill_keeps_no_member_entry(house, monkeypatch, shape):
    """Fault A, proven on the rules: with the spill main sends, nobody's first turn resumes."""
    monkeypatch.setattr(k, "SPILL_PROMPT", " ")
    h = house(**shape)
    tick()
    assert h.warms == ADULTS + [""]
    assert [who for who in ADULTS if h.first_turn(who) < 1000] == []


@pytest.mark.parametrize("shape", SHAPES)
def test_every_member_and_the_resident_guest_resume_after_a_pass(house, shape):
    h = house(**shape)
    assert tick().startswith("roster:")
    assert {who: h.first_turn(who) for who in ADULTS + [""]} == {who: 15 for who in ADULTS + [""]}   # only what they said
    assert h.server.evicted == 0 and h.server.used() < 300 * MIB < h.server.cap


def test_a_second_pass_after_a_helper_batch_keeps_them_all_and_is_cheap(house):
    h = house()
    tick()
    for i in range(6):
        h.server.run(["<bos>"] + [f"helper{i}.{n}" for n in range(300)])
    brain_scheduler.STATS["idle_runs"] += 1
    h.clk["t"] += 5
    tick()
    h.clk["t"] += k.ROSTER_JOB_SETTLE_S + 1
    assert tick() == "roster:after_job"
    assert all(h.first_turn(who) == 15 for who in ADULTS + [""])


@pytest.mark.parametrize("shielded", [True, False])
def test_one_changed_member_does_not_cost_another_their_entry(house, monkeypatch, shielded):
    """A helper's prompt is in the slot, adult_d's card changed and their old entry was used up: with no spill first (the control) their warm takes somebody else's."""
    if not shielded:
        async def _none():
            return True
        monkeypatch.setattr(k, "_shield", _none)
    h = house()
    tick()
    h.server.states = [e for e in h.server.states if "adult_d.1.0" not in e.tokens]
    h.version["adult_d"] = 2
    h.server.run(["<bos>"] + [f"helper.{n}" for n in range(300)])
    h.clk["t"] += k.ROSTER_CHECK_S + k.ROSTER_MEMBER_GAP_S
    assert tick() == "roster:member_changed"
    cold = [who for who in ADULTS if h.first_turn(who) != 15]
    assert cold == [] if shielded else len(cold) == 1


@pytest.mark.parametrize("spill,reread", [(k.SPILL_PROMPT, 15), ("<|turn>system\nYou are Zoe", 4562)])
def test_someone_who_speaks_right_after_a_spill_still_resumes(house, monkeypatch, spill, reread):
    """Why one token of the spill is foreign: a pure head (f_keep 1.0, the control) cannot be beaten by their own entry, so that turn is cold."""
    monkeypatch.setattr(k, "SPILL_PROMPT", spill)
    h = house()
    tick()
    asyncio.run(k._spill())
    assert h.first_turn("adult_b") == reread


@pytest.mark.parametrize("cap,kept", [(512, 2), (768, 4)])
def test_the_patched_full_state_build_needs_a_bigger_cache(house, cap, kept):
    """PR 2811's states are ~2.7x larger (~133 MiB). At 512 three are left after a pass, and saving the resident guest at the next turn
    evicts the oldest of them just before it is wanted (upstream issue 34872): two resume."""
    h = house(Server(cap_mib=cap, full_state=True))
    tick()
    assert sum(h.first_turn(who) == 15 for who in ADULTS) == kept


def test_the_spill_opens_exactly_as_every_brain_prompt_does():
    src = Path(__file__).resolve().parents[3] / "labs" / "flue-zoe-brain-2x" / "src"
    opening, foreign = k.SPILL_PROMPT.removeprefix("<|turn>system\n").rsplit(" ", 1)
    assert f"PERSONA_ANCHOR = '{opening}'" in (src / "persona.ts").read_text()
    lead = re.search(r'const LEAD =\s*"([^"]*)"', (src / "soul.ts").read_text()).group(1)
    assert lead.startswith(opening + ".") and not lead.startswith(f"{opening} {foreign}")
    shared = len(tokenize("<|turn>system\n" + opening))
    assert (shared, len(tokenize(k.SPILL_PROMPT))) == (7, 8)


# -- B: a forget on a server that refuses the erase ---------------------------------------------------------------------------------

def forget(who="adult_b"):
    async def go():
        k.request_purge(who)
        await asyncio.gather(*list(k._erase_tasks))
        await asyncio.to_thread(k._persist_tombs)
    asyncio.run(go())


def test_control_an_erase_that_counts_the_refusal_as_a_failure_stops_the_keeper(house, monkeypatch):
    """Fault B, proven: main's ``_erase_slot`` reads the 501 as 'try again', so nothing is ever warmed again."""
    async def _main_erase():
        return (await k._brain_http("post", "/slots/0", 5.0, params={"action": "erase"})).status_code < 300

    h = house()
    tick()
    monkeypatch.setattr(k, "_erase_slot", _main_erase)
    monkeypatch.setattr(k, "ERASE_RETRY_S", (0.0,))
    forget()
    h.warms.clear()
    for _ in range(20):
        h.clk["t"] += 60
        assert tick() == "purge_pending"
    assert h.warms == [] and h.server.holds("adult_b.1.0")


@pytest.mark.parametrize("save_path", [False, True])
@pytest.mark.parametrize("cap", [512, 1024])
def test_after_a_forget_nothing_of_that_member_is_left_and_the_keeper_goes_on(house, save_path, cap):
    """With a save path the server erases its slot, but the host cache keeps the entry: both servers need the flush."""
    h = house(Server(cap_mib=cap, save_path=save_path))
    tick()
    if not save_path:
        h.server.run(h.prompt("adult_b", "talking"))    # their entry has moved into the slot, where a refused erase leaves it
    forget()
    assert h.server.holds("adult_b.1.0")            # the erase alone is not enough
    h.warms.clear()
    h.clk["t"] += 15
    assert tick() == "roster:after_forget"
    assert not h.server.holds("adult_b.1.0")
    assert h.warms == ["adult_a", "adult_c", "adult_d", ""]
    assert all(h.first_turn(who) == 15 for who in ("adult_a", "adult_c", "adult_d", ""))
    assert not k._roster["flush"] and k._marker_path().read_text() == ""


def test_a_person_stops_the_flush_and_it_finishes_later(house, monkeypatch):
    h = house()
    tick()
    forget()
    http, n = h.server.http, {"left": 25}

    async def _someone_speaks(*a, **kw):
        n["left"] -= 1
        if n["left"] == 0:
            g.turn_started()
        return await http(*a, **kw)

    monkeypatch.setattr(k, "_brain_http", _someone_speaks)
    posts = len(h.server.posts)
    assert tick() == "flush:yield" and len(h.server.posts) - posts <= 25
    assert k._roster["flush"] is True
    g.reset()
    h.clk["t"] += 15
    assert tick() == "roster:after_forget" and not h.server.holds("adult_b.1.0")


def test_a_flush_still_owed_survives_a_zoe_data_restart(house):
    h = house()
    tick()
    forget()
    k.reset()                      # a fresh process: only the files are left
    assert k._roster["flush"] is False
    tick()
    assert not h.server.holds("adult_b.1.0") and k._roster["flush"] is False
    assert list(json.loads(k._tomb_path().read_text())) == ["adult_b"]


def test_a_flush_that_cannot_be_proven_stays_owed_and_does_not_stop_the_keeper(house):
    """A cache bigger than every filler together: say 'failed', never 'done'; the other members are warmed meanwhile, the forgotten one is not."""
    h = house(Server(cap_mib=64 * 1024))
    tick()
    forget()
    h.warms.clear()
    assert tick() == "flush:failed" and k._roster["flush"] is True
    h.clk["t"] += 15
    assert tick() == "roster:after_forget" and h.warms == ["adult_a", "adult_c", "adult_d", ""]
    assert k._marker_path().read_text() == k.FLUSH_OWED


@pytest.mark.parametrize("mark_bytes", [None, 8])
def test_the_flush_never_claims_a_proof_it_does_not_have(house, monkeypatch, mark_bytes):
    """60 seeded flushes of a 1 GiB cache. Control: with short marks a chance overlap takes a mark out early and 'done' is false."""
    import random

    if mark_bytes:
        monkeypatch.setattr(k, "MARK_BYTES", mark_bytes)
    false_done = 0
    for seed in range(60):
        rng = random.Random(seed)
        monkeypatch.setattr(k.os, "urandom", rng.randbytes)
        h = house(Server(cap_mib=1024))
        outcome = asyncio.run(k._flush_cache())
        assert outcome in ("done", "failed")
        false_done += outcome == "done" and h.server.holds("soul9")
    assert false_done == 0 if not mark_bytes else false_done > 0


def test_a_server_whose_cache_never_answers_is_not_called_flushed(house, monkeypatch):
    """No host cache: a missing mark proves nothing there, so the first mark must be seen to come back before 'gone' counts."""
    h = house(Server(cap_mib=0))
    forget()
    assert tick() == "flush:failed"
    assert len(h.server.posts) < 20


@pytest.mark.parametrize("preemptible", [True, False])
def test_a_turn_that_starts_under_a_running_flush_request_is_not_delayed(house, monkeypatch, preemptible):
    """The request is STILL RUNNING on the one slot when the turn starts. Control: not preemptible = the turn waits behind it."""
    if not preemptible:
        async def _plain(call):
            return await call()
        monkeypatch.setattr(g, "run_until_turn", _plain)
    h = house()
    tick()
    forget()

    async def go():
        slot, running, finish = asyncio.Lock(), asyncio.Event(), asyncio.Event()
        quick = h.server.http

        async def _http(verb, path, timeout_s, **kw):
            if path == "/completion" and len(h.server.posts) > 40:
                async with slot:
                    running.set()
                    await finish.wait()
            return await quick(verb, path, timeout_s, **kw)

        monkeypatch.setattr(k, "_brain_http", _http)
        flush = asyncio.create_task(k.tick())
        await asyncio.wait_for(running.wait(), 30)
        token = g.turn_started()
        try:
            await asyncio.wait_for(slot.acquire(), 0.5)
            waited = False
        except asyncio.TimeoutError:
            waited = True
        finish.set()
        label = await flush
        g.turn_finished(token=token)
        return waited, label

    waited, label = asyncio.run(go())
    assert waited is (not preemptible) and label == "flush:yield"
    assert k._roster["flush"] is True and k._roster["flush_at"] == 0.0   # owed, and no backoff: a person stopped it


def test_a_flush_is_bounded_in_time_and_requests_and_backs_off_when_it_hits_the_bound(house, monkeypatch):
    h = house(Server(cap_mib=64 * 1024))
    tick()
    forget()
    before = len(h.server.posts)
    assert tick() == "flush:failed"
    assert len(h.server.posts) - before == k.FLUSH_MARKS + 1 + (k.FLUSH_MARKS - 1) * (k.FLUSH_STEP + 1) == 236
    assert k._roster["flush_at"] == h.clk["t"] + 600
    http = h.server.http

    async def _slow(*a, **kw):
        h.clk["t"] += 1.0
        return await http(*a, **kw)

    monkeypatch.setattr(k, "_brain_http", _slow)
    h.clk["t"] += 601
    before, t0 = len(h.server.posts), h.clk["t"]
    assert tick() == "flush:failed"
    assert len(h.server.posts) - before <= k.FLUSH_MAX_S and h.clk["t"] - t0 <= k.FLUSH_MAX_S + 1
    assert k._roster["flush"] is True and k._roster["flush_at"] == h.clk["t"] + 1200   # never counted as done; twice as long


@pytest.mark.parametrize("flag_on", [False, True])
def test_warm_then_flag_off_then_forget_sends_no_flush(house, monkeypatch, flag_on):
    """Rolled back after a warm: a forget sends the one slot erase main sends and nothing else; the flush waits for the flag. Control: flag on."""
    h = house()
    tick()
    if not flag_on:
        monkeypatch.delenv(k.ROSTER_ENV)
    h.server.posts.clear()
    forget()
    for _ in range(5):
        h.clk["t"] += 700
        tick()
    assert h.server.posts.count("/slots/0") == 1
    assert ("/completion" in h.server.posts) is flag_on
    assert k._roster["flush"] is (not flag_on)
    monkeypatch.setenv(k.ROSTER_ENV, "1")
    tick()
    assert not h.server.holds("adult_b.1.0")


def test_with_the_flag_off_no_entry_point_of_the_new_code_reaches_the_brain(house, monkeypatch):
    """Tick, forget (direct and through the forget hook), a turn across it, start-up and the resume of a flush a flag-on run still owed."""
    import forget_redact

    monkeypatch.delenv(k.ROSTER_ENV)
    h = house()
    k.reset()

    async def every_entry_point():
        await k.tick()
        token = g.turn_started()
        k.request_purge("adult_a")
        await forget_redact.on_forget("adult_a", "x")
        g.turn_finished(token=token)
        await asyncio.gather(*list(k._erase_tasks))
        await k.tick()

    asyncio.run(every_entry_point())
    assert h.server.posts == []
    k._write_marker(k.FLUSH_OWED)          # left by a flag-on run ...
    k.reset(), g.reset()                   # ... and zoe-data restarted
    k.load_tombs_if_state()
    assert k._roster["flush"] is True      # known, and still:
    for _ in range(5):
        h.clk["t"] += 700
        tick()
    assert h.server.posts == [] and h.warms == []


def test_with_the_flag_off_neither_the_keeper_nor_a_forget_sends_anything(house, monkeypatch):
    monkeypatch.delenv(k.ROSTER_ENV)
    h = house()
    assert tick() == "no_speaker"
    forget()
    assert tick() == "no_speaker"
    assert h.server.posts == [] and h.warms == []
