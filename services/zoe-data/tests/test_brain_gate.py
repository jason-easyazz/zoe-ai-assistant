"""``brain_gate`` (``ZOE_BRAIN_GATE``): a person's turn goes first on the brain's one model slot.

The brain is FAKED (``brain_gate_sim.FakeBrain``: one slot, first come first served, on a virtual clock); no model is loaded
and nothing really waits. Every request is a REAL ``httpx`` request through the REAL choke point (``brain_scheduler``'s
wrapper), so the label, the class table and the gate are exercised together.

Each test's docstring names the negative control that was run by hand (break the code, see this test fail, restore), and
most carry an in-test control as well (the same script with the flag off must show the old order).
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import httpx
import pytest

import brain_gate as gate
import brain_gate_sim as simlib
import brain_scheduler as bs
import brain_slot_guard as g

pytestmark = pytest.mark.ci_safe

SERVICE = Path(__file__).resolve().parents[1]
RECORDING = Path(__file__).parent / "fixtures" / "brain_gate" / "main_recording.json"
FACTS, NUDGE, CARD, PORTRAIT = ("memory_digest._facts_call", "proactive.composer.compose_message", "ui_compose.compose_card",
                                "user_portrait._call_llm_for_portrait")


@pytest.fixture
def sim(monkeypatch):
    for k in ("GEMMA_SERVER_URL", gate.ENV, g.ENV):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ZOE_BRAIN_SCHEDULER", "log")
    monkeypatch.setenv(g.ENV_QUIET_S, "45")
    monkeypatch.setenv(g.ENV_MAX_DEFER_S, "240")
    s = simlib.Sim()
    bs.uninstall()
    bs.reset()
    g.reset()
    gate.reset()
    simlib.install(s, g, monkeypatch.setattr)
    bs.install()
    s.brain = simlib.make_brain(s)
    yield s
    bs.uninstall()
    bs.reset()
    g.reset()
    gate.reset()


@pytest.fixture
def on(monkeypatch, sim):
    monkeypatch.setenv(gate.ENV, "1")
    return sim


async def call(sim, at, label, who, service, *, timeout=None, out=None):
    await sim.at(at)
    try:
        r = await simlib.post(sim.brain, bs, label, who, service, timeout=timeout)
        sim.ev("done", who)
        return r
    except Exception as exc:  # noqa: BLE001
        sim.ev("failed:" + type(exc).__name__, who)
        if out is not None:
            out.append(exc)


async def flue_turn(sim, at, who, rounds, tool_s=0.0):
    """A person's turn on the Flue lane: the guard's bracket around every model round and the tool time between them."""
    await sim.at(at)
    g.turn_started()
    try:
        for i, service in enumerate(rounds):
            await simlib.post(sim.brain, bs, "turn:" + who, "%s.r%d" % (who, i + 1), service)
            if i + 1 < len(rounds):
                await sim.sleep(tool_s)
    finally:
        g.turn_finished()
    sim.ev("turn_end", who)


def _order_script(sim):
    return (call(sim, 0.0, FACTS, "bg-running", 5.0),
            call(sim, 1.0, NUDGE, "bg-queued", 1.0),
            call(sim, 2.0, "turn:x", "person", 1.0))


# -- rule 1: ordering ---------------------------------------------------------------------------------------------------

async def test_a_foreground_request_overtakes_a_queued_background_one(on):
    """Control run by hand: ``_blocked`` no longer returns "background" for a held gate -> the queued call is sent at once
    and the slot serves it before the person (order bg-running, bg-queued, person). In-test control: the next test."""
    await on.run(*_order_script(on))
    assert on.starts() == ["bg-running", "person", "bg-queued"]
    assert on.when("start", "person") == 5.0          # the running call was NOT interrupted
    assert on.when("start", "bg-queued") >= 6.0       # and the queued one went after the person


async def test_flag_off_keeps_the_old_order(sim):
    """The in-test negative control for the test above: same script, flag off, the queued background call wins."""
    await sim.run(*_order_script(sim))
    assert sim.starts() == ["bg-running", "bg-queued", "person"]


async def test_background_calls_run_one_at_a_time_in_arrival_order(on):
    """Control run by hand: ``_blocked`` no longer returns "background" for a held gate -> every call is sent on arrival
    (arrive, arrive before the first end)."""
    await on.run(*(call(on, 0.1 * i, FACTS, "bg-%d" % i, 2.0) for i in range(4)))
    assert on.starts() == ["bg-0", "bg-1", "bg-2", "bg-3"]
    seq = [(what, who) for _, what, who in on.events if what in ("arrive", "end")]
    for i in range(3):   # the next call is not even SENT until the one before it has ended
        assert seq.index(("end", "bg-%d" % i)) < seq.index(("arrive", "bg-%d" % (i + 1)))


# -- rule 2: a turn keeps the slot across its tool rounds ---------------------------------------------------------------

async def test_a_flue_turn_keeps_the_slot_across_its_tool_rounds(on):
    """Round 1 at 0-1 s, a tool until 4 s (nothing on the model), round 2 at 4-5 s. A queued call waits for the whole turn
    and a card composed in the tool gap is refused. Control run by hand: ``foreground_in_flight`` ignores
    ``brain_slot_guard.household_turns()`` -> the card is sent at 2 s, inside the gap. In-test control: flag off below."""
    refused: list = []
    await on.run(flue_turn(on, 0.0, "turn", [1.0, 1.0], tool_s=3.0), call(on, 0.5, NUDGE, "bg", 1.0),
                 call(on, 2.0, CARD, "card", 1.0, out=refused))
    assert on.starts() == ["turn.r1", "turn.r2", "bg"]
    assert on.when("arrive", "bg") >= on.when("turn_end", "turn")
    assert [type(e) for e in refused] == [gate.BrainGateBusy]


async def test_flag_off_lets_a_background_call_into_the_tool_gap(sim):
    await sim.run(flue_turn(sim, 0.0, "turn", [1.0, 1.0], tool_s=3.0), call(sim, 0.5, NUDGE, "bg", 1.0),
                  call(sim, 2.0, CARD, "card", 1.0))
    assert sim.starts() == ["turn.r1", "bg", "card", "turn.r2"]


async def test_a_core_lane_turn_is_foreground_for_its_whole_bracket(on):
    """Control run by hand: ``foreground()`` yields without ``_fg_enter`` -> the background call starts at 0.5 s inside
    the bracket."""
    async def core_turn():
        with gate.foreground("zoe_core_turn"):
            await on.sleep(4.0)   # the Pi worker generates; nothing passes the httpx choke point
        on.ev("turn_end", "core")

    await on.run(core_turn(), call(on, 0.5, NUDGE, "bg", 1.0))
    assert on.when("arrive", "bg") >= 4.0


def test_the_core_lane_and_the_wake_handler_are_wired():
    """Control run by hand: the ``brain_gate.foreground`` line removed from ``zoe_core_client._produce`` -> fails."""
    core = (SERVICE / "zoe_core_client.py").read_text()
    assert core.index('with brain_gate.foreground("zoe_core_turn"):') < core.index("async with _brain_sem():", core.index("async def _produce"))
    wake = (SERVICE / "routers" / "voice_tts.py").read_text()
    body = wake[wake.index("async def voice_wake("):]
    assert "brain_gate.note_wake()" in body[:body.index("_prewarm_brain_for_panel(panel_id)")]
    assert "brain_gate.must_wait()" in (SERVICE / "brain_prefix_keeper.py").read_text()


# -- rule 3: nothing background starts just after a wake ------------------------------------------------------------------

async def test_background_does_not_start_during_the_wake_grace(on):
    """Control run by hand: ``in_wake_grace`` returns False -> the call starts at 1.0 s. In-test control: the same call
    with no wake starts at once."""
    async def wake():
        await on.at(0.5)
        gate.note_wake()

    await on.run(wake(), call(on, 1.0, FACTS, "bg", 1.0))
    start = on.when("start", "bg")
    assert 0.5 + gate.WAKE_GRACE_S <= start <= 0.5 + gate.WAKE_GRACE_S + 2 * gate._POLL_S
    later = on.t - on.t0 + 100.0   # the wake is long past
    await on.run(call(on, later, FACTS, "no-wake", 1.0))
    assert on.when("start", "no-wake") == later


async def test_a_wake_then_its_turn_hold_background_off_until_the_turn_is_over(on):
    """Control run by hand: ``WAKE_GRACE_S`` set to 0 -> the call starts at 1 s, in front of the command."""
    async def wake():
        await on.at(0.2)
        gate.note_wake()

    await on.run(wake(), call(on, 1.0, FACTS, "bg", 3.0), flue_turn(on, 4.0, "turn", [1.0]))
    assert on.starts()[0] == "turn.r1"
    assert on.when("start", "turn.r1") == 4.0   # the turn found the slot free


async def test_an_unguarded_background_call_waits_out_a_hot_conversation(on):
    """A turn just ended: a follow-up is likely, so a caller outside ``brain_slot_guard`` waits for the same quiet window
    the guarded helpers wait for. Control run by hand: the "quiet" branch removed from ``_blocked`` -> starts at 1.25 s."""
    await on.run(flue_turn(on, 0.0, "turn", [1.0]), call(on, 0.5, PORTRAIT, "portrait", 6.0))
    assert 46.0 <= on.when("start", "portrait") <= 46.5   # turn end 1.0 + quiet 45


# -- rule 4: a background timeout counts from the grant -------------------------------------------------------------------

async def test_a_background_timeout_counts_from_the_grant_not_from_the_queue(on):
    """A 2 s read timeout, a 1 s call, queued 20 s behind a person. Control run by hand: ``send_through`` starts the
    request before ``_bg_acquire`` -> ``failed:ReadTimeout``. In-test control: flag off below."""
    failures: list = []
    await on.run(call(on, 0.0, "turn:x", "person", 20.0),
                 call(on, 0.5, FACTS, "bg", 1.0, timeout=2.0, out=failures))
    assert failures == []
    assert on.when("arrive", "bg") >= 20.0 and on.when("end", "bg") >= 21.0


async def test_flag_off_the_same_call_times_out_in_the_slot_queue(sim):
    failures: list = []
    await sim.run(call(sim, 0.0, "turn:x", "person", 20.0),
                  call(sim, 0.5, FACTS, "bg", 1.0, timeout=2.0, out=failures))
    assert [type(e) for e in failures] == [httpx.ReadTimeout]


# -- flag off = main ------------------------------------------------------------------------------------------------------

async def test_flag_off_replays_the_recording_made_on_main(sim):
    """The scripted day (``brain_gate_sim.scripted_day``) was run against an EXPORT of ``origin/main`` and its event list
    committed (``fixtures/brain_gate/main_recording.json``, which names the commit). With the flag off this tree must
    produce the same events at the same virtual times: same call order, same start and end of every call.

    Control run by hand: ``enabled()`` returns True -> the event lists differ. In-test control: the next test."""
    rec = json.loads(RECORDING.read_text())
    events = await simlib.scripted_day(sim, g, bs, wake=gate.note_wake, foreground=gate.foreground)
    assert events == rec["events"]
    assert gate.STATS == {}   # nothing was routed through the gate at all


async def test_flag_on_the_same_day_is_different_and_better(on):
    """Negative control for the recording test (it can tell the two apart), and the point of the change on one page."""
    rec = json.loads(RECORDING.read_text())
    events = await simlib.scripted_day(on, g, bs, wake=gate.note_wake, foreground=gate.foreground)
    assert events != rec["events"]
    main = {(what, who): t for t, what, who in rec["events"]}
    now = {(what, who): t for t, what, who in events}
    # on main the nudge ran in turn-a's tool gap and the second round queued behind it; now the round starts on time
    assert main[("start", "nudge-1")] < main[("start", "turn-a.r2")]
    assert now[("start", "nudge-1")] > now[("done", "turn-a")]
    # on main the contradiction judge ran between the second wake and its turn; now it waits
    assert main[("start", "judge-1")] < main[("start", "turn-b.r1")]
    assert now[("start", "judge-1")] > now[("done", "turn-b")]
    # every call still ran
    assert {who for (what, who) in now if what == "end"} == {who for (what, who) in main if what == "end"}


def test_the_flag_is_registered_and_off_by_default(monkeypatch):
    """Control run by hand: the registry default flipped to True -> fails."""
    from flag_registry import spec

    monkeypatch.delenv(gate.ENV, raising=False)
    assert spec(gate.ENV).type == "bool" and spec(gate.ENV).default is False
    assert gate.enabled() is False and bs.gate_enabled() is False and gate.must_wait() is False


async def test_flag_off_the_choke_point_never_enters_the_gate(sim, monkeypatch):
    """Control run by hand: ``send`` routes through ``send_through`` whenever a label was found -> raises."""
    async def boom(*a, **k):
        raise AssertionError("the gate was entered with the flag off")

    monkeypatch.setattr(gate, "send_through", boom)
    with gate.foreground("zoe_core_turn"):
        await sim.run(call(sim, 0.0, FACTS, "bg", 1.0))
    assert sim.starts() == ["bg"] and not gate._fg_holds


# -- cancellation and starvation -------------------------------------------------------------------------------------------

async def test_a_cancelled_waiter_leaves_the_queue_and_a_cancelled_holder_frees_the_gate(on):
    """Control run by hand: the ``_queue.remove(me)`` in ``_bg_acquire``'s ``finally`` removed -> a dead entry stays at
    the head and the simulator reports the last call as never finishing (``Deadlock``)."""
    async def cancel(task, at):
        await on.at(at)
        task.cancel()

    waiter = asyncio.ensure_future(call(on, 0.5, NUDGE, "waiter", 1.0))
    holder = asyncio.ensure_future(call(on, 0.0, FACTS, "holder", 50.0))
    await on.run(cancel(waiter, 2.0), cancel(holder, 3.0), call(on, 1.0, PORTRAIT, "last", 1.0))
    assert on.starts() == ["holder", "last"]
    assert 3.0 <= on.when("start", "last") <= 3.5
    assert not gate._queue and gate._holder is None


async def test_background_runs_when_the_house_is_quiet_and_is_not_parked_by_a_leaked_turn(on):
    """Starvation bound. Quiet house: every queued call runs. A turn counter that never comes down (a leak): the call
    starts anyway ``2 * max_defer_s`` after it arrived, and only one per such window.

    Control run by hand: the ceiling test removed from ``_blocked`` -> ``Deadlock`` (still waiting after 5000 s)."""
    await on.run(*(call(on, 0.0, FACTS, "quiet-%d" % i, 1.0) for i in range(3)))
    assert len(on.starts()) == 3
    t = on.t - on.t0
    g.turn_started()   # ...and never finished
    await on.run(call(on, t + 1.0, FACTS, "parked-1", 1.0), call(on, t + 2.0, NUDGE, "parked-2", 1.0))
    first, second = on.when("start", "parked-1"), on.when("start", "parked-2")
    assert t + 480.0 <= first <= t + 482.0
    assert second - first >= 480.0


async def test_a_leaked_background_hold_is_dropped(on):
    """A streamed response that is never closed must not hold the gate for ever. Control run by hand:
    ``_current_holder`` never expires a hold -> ``Deadlock``."""
    async def never_closed():
        with bs.declare(FACTS):
            c = httpx.AsyncClient(transport=on.brain)
            req = c.build_request("POST", simlib.BRAIN_URL, json={"who": "stream", "service": 1.0, "stream": True})
            await c.send(req, stream=True)   # body never read, never closed

    await on.run(never_closed(), call(on, 2.0, NUDGE, "next", 1.0))
    assert on.when("start", "next") >= gate.HOLD_CEILING_S
    assert gate.STATS["leaked_background"] == 1


async def test_a_streamed_call_holds_the_gate_until_its_body_is_closed(on):
    """Control run by hand: ``send_through`` releases a streamed call when its headers arrive -> ``next`` starts at ~1 s."""
    async def streamed():
        with bs.declare(FACTS):
            async with httpx.AsyncClient(transport=on.brain) as c:
                async with c.stream("POST", simlib.BRAIN_URL, json={"who": "stream", "service": 1.0, "stream": True}) as r:
                    await on.sleep(5.0)   # the caller is still reading tokens
                    await r.aread()
        on.ev("closed", "stream")

    await on.run(streamed(), call(on, 0.5, NUDGE, "next", 1.0))
    assert on.when("arrive", "next") >= on.when("closed", "stream") == 6.0


# -- the log line, skip, unclassified, fail-open -------------------------------------------------------------------------

async def test_a_foreground_wait_is_logged_once_with_what_it_waited_behind(on, caplog):
    """Control run by hand: the ``brain_slot_guard`` turn hook records nothing -> the line names ``turn:turn`` with
    ``n=1``. In-test control: a turn that waits behind nothing logs nothing."""
    with caplog.at_level("INFO", logger="brain_gate"):
        await on.run(call(on, 0.0, CARD, "card", 8.0), flue_turn(on, 2.0, "turn", [1.0]))
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("BRAIN_GATE_FG_WAIT")]
    assert lines == ["BRAIN_GATE_FG_WAIT code=behind_background fg=flue_turn behind=ui_compose.compose_card waited_ms=6000 held_ms=8000 n=2"]
    caplog.clear()
    with caplog.at_level("INFO", logger="brain_gate"):
        await on.run(flue_turn(on, on.t - on.t0 + 500.0, "alone", [1.0]))
    assert not [r for r in caplog.records if "BRAIN_GATE_FG_WAIT" in r.getMessage()]


async def test_a_preempted_helper_is_logged_as_cancelled_and_the_turn_goes_first(on, caplog):
    """The existing ``run_background`` preemption is untouched: a household turn cancels the guarded helper, and the gate
    lets go with it. Control run by hand: ``_bg_release`` not called on ``CancelledError`` -> no line, and the retried
    helper waits out a 300 s leak instead of running when the house goes quiet."""
    async def helper():
        await g.run_background("turn_digest", lambda: simlib.post(on.brain, bs, "turn_digest", "digest", 5.0))
        on.ev("done", "digest")

    with caplog.at_level("INFO", logger="brain_gate"):
        await on.run(helper(), flue_turn(on, 2.0, "turn", [1.0]))
    assert any("BRAIN_GATE_FG_WAIT code=background_cancelled fg=flue_turn behind=turn_digest waited_ms=0" in r.getMessage()
               for r in caplog.records)
    assert [w for _, what, w in on.events if what == "end"] == ["turn.r1", "digest"]
    assert 48.0 <= on.when("end", "digest") <= 54.0   # turn end 3.0 + quiet 45, then 5 s of work


async def test_the_card_composer_is_refused_not_queued_and_runs_when_the_slot_is_free(on):
    """``skip`` policy. Control run by hand: ``ui_compose.compose_card`` reclassified ``wait`` -> ``card-busy`` is not
    refused but queued until the turn's quiet window ends."""
    failures: list = []
    await on.run(flue_turn(on, 0.0, "turn", [3.0]), call(on, 1.0, CARD, "card-busy", 4.0, out=failures),
                 call(on, 4.0, CARD, "card-free", 4.0))
    assert [type(e) for e in failures] == [gate.BrainGateBusy] and isinstance(failures[0], httpx.HTTPError)
    assert on.starts() == ["turn.r1", "card-free"]     # refused before it was sent
    assert on.when("start", "card-free") == 4.0        # its own turn just ended: the quiet window does not hold a card


async def test_an_unclassified_caller_passes_through_ungated_and_is_logged_once(on, caplog):
    """Never foreground (it holds nothing back), never queued (it cannot be made to wait on a turn that awaits it).
    Control run by hand: ``classify`` defaults an unknown label to FOREGROUND -> ``bg`` waits behind the stranger."""
    with caplog.at_level("WARNING", logger="brain_gate"):
        await on.run(flue_turn(on, 0.0, "turn", [2.0]), call(on, 0.5, "new_module.new_function", "stranger-1", 30.0),
                     call(on, 60.0, "new_module.new_function", "stranger-2", 30.0), call(on, 61.0, FACTS, "bg", 1.0))
    assert on.when("arrive", "stranger-1") == 0.5      # not queued, even under a turn
    assert on.when("arrive", "bg") < on.when("end", "stranger-2")   # and nothing waits for it as if it were a person
    assert len([r for r in caplog.records if "BRAIN_GATE_UNCLASSIFIED label=new_module.new_function" in r.getMessage()]) == 1


async def test_a_fault_inside_the_gate_fails_open(on, monkeypatch):
    """Control run by hand: the ``except Exception`` around ``_bg_acquire`` re-raises -> ``failed:RuntimeError``."""
    def broken(*a, **k):
        raise RuntimeError("gate bug")

    monkeypatch.setattr(gate, "_blocked", broken)
    await on.run(call(on, 0.0, FACTS, "bg", 1.0))
    assert [what for _, what, _ in on.events] == ["arrive", "start", "end", "done"]


def test_the_prefix_keeper_is_told_to_wait(on):
    """Control run by hand: ``must_wait`` ignores the wake grace -> the second assertion fails."""
    assert gate.must_wait() is False
    gate.note_wake()
    assert gate.must_wait() is True
    on.t += gate.WAKE_GRACE_S
    assert gate.must_wait() is False
    with gate.foreground("zoe_core_turn"):
        assert gate.must_wait() is True


# -- every caller is classified --------------------------------------------------------------------------------------------

_PATHS = ("/v1/chat/completions", "/chat/completions", "/completion", "/v1/completions", "/completions")
# Brain call sites whose URL is built away from the call, so the scan below cannot see them: pinned by name instead.
BY_NAME = {
    "zoe_agent.py": ("_context_enhance", "_llm_call", "run_zoe_agent_streaming"),
    "user_portrait.py": ("_call_llm_for_portrait",),
}


def brain_call_sites(root: Path) -> set:
    """``module.function`` (the label ``brain_scheduler`` derives from the stack) of every ``.post(`` / ``.stream(`` whose
    arguments carry a generation path."""
    found = set()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if rel.parts[0] in ("tests", "scripts", "alembic", ".venv", "node_modules"):
            continue
        src = path.read_text(encoding="utf-8", errors="replace")
        if "completion" not in src:
            continue
        mod = ".".join(rel.with_suffix("").parts)

        def walk(node, fn):
            for ch in ast.iter_child_nodes(node):
                inner = ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
                if isinstance(ch, ast.Call) and isinstance(ch.func, ast.Attribute) and ch.func.attr in ("post", "stream"):
                    consts = [c.value for a in ch.args for c in ast.walk(a) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
                    if any(s.rstrip("/").endswith(_PATHS) for s in consts):
                        found.add("%s.%s" % (mod, inner))
                walk(ch, inner)

        walk(ast.parse(src), "<module>")
    return found


def unclassified(sites: set) -> set:
    return {s for s in sites if gate.SITES.get(s, s) not in gate.CALLERS}


def test_every_brain_call_site_in_the_service_is_classified():
    """No call site is left to a default. Control run by hand: the ``memory_digest._facts_call`` entry deleted from
    ``CALLERS`` -> fails naming it. In-test control: a synthetic unknown site is reported."""
    sites = brain_call_sites(SERVICE)
    assert len(sites) >= 20, sites   # the scan found the service's callers, not nothing
    assert unclassified(sites) == set()
    assert unclassified({"some_new_module.some_new_call"}) == {"some_new_module.some_new_call"}
    for fname, funcs in BY_NAME.items():
        tree = ast.parse((SERVICE / fname).read_text())
        defined = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for fn in funcs:
            assert fn in defined, "%s.%s was renamed: reclassify it in brain_gate.CALLERS" % (fname, fn)
            assert "%s.%s" % (fname[:-3], fn) in gate.CALLERS
    for site, label in gate.SITES.items():
        assert site in sites, "%s is no longer a brain call site" % site
        assert gate.CALLERS[label].guarded, "%s runs through brain_slot_guard.run_background" % label


def test_the_class_table_agrees_with_the_scheduler_and_has_no_silent_foreground():
    """Control run by hand: ``wake_prewarm`` removed from ``BRACKETED`` -> fails."""
    for label in bs.DECLARED:   # every label the scheduler knows by name is classified here too
        assert label in gate.CALLERS or label in gate.BRACKETED, label
    assert gate.classify("anything.else") is None
    assert gate.classify("turn:anything").cls == gate.FOREGROUND
    for label, c in {**gate.CALLERS, **gate.BRACKETED}.items():
        assert c.cls in (gate.FOREGROUND, gate.BACKGROUND) and c.why
    # the post-turn passes and the composers are background, whatever the scheduler's day/night class for them is
    for label in ("person_extractor_llm", "turn_digest", "latent_intent_detector", "structural_reader", "structural_verifier",
                  "quote_retire_judge", "conversation_notes", CARD, NUDGE, PORTRAIT, FACTS):
        assert gate.classify(label).cls == gate.BACKGROUND


# -- round 7: a fault in the gate never breaks a turn; flag off the wake handler never touches the gate ----------------------

async def test_a_fault_in_the_foreground_bookkeeping_lets_the_turn_through(on, monkeypatch, caplog):
    """Control run by hand: put the old unguarded ``_fg_enter`` / ``_fg_exit`` bodies back (no try/except) -> every
    assertion below that expects the turn to complete fails with RuntimeError. Covers the httpx choke point (plain and
    streamed, including a fault while hooking the close) and the core-lane ``foreground()`` bracket."""
    def broken(*a, **k):
        raise RuntimeError("gate bug carrying private words")

    monkeypatch.setattr(gate, "_current_holder", broken)       # inside _fg_enter
    with caplog.at_level("WARNING", logger="brain_gate"):
        await on.run(call(on, 0.0, "turn:x", "person-1", 1.0), call(on, 5.0, "turn:x", "person-2", 1.0))
        done = [who for _, what, who in on.events if what == "done"]
        assert done == ["person-1", "person-2"]                 # both turns answered, neither raised
        ran = []
        with gate.foreground("zoe_core_turn"):                  # the core-lane bracket: enter fault, body still runs
            ran.append(1)
        assert ran == [1]
    assert gate.STATS["gate_fault"] >= 3
    lines = [r.getMessage() for r in caplog.records if "BRAIN_GATE_FAULT where=fg_enter" in r.getMessage()]
    assert len(lines) == 1 and "private words" not in lines[0]  # logged once, never the fault's text


async def test_a_fault_on_foreground_exit_and_stream_close_does_not_break_the_response(on, monkeypatch):
    """Control run by hand: remove the ``try`` in ``_fg_exit`` / the guard in ``_on_close`` -> the close raises."""
    class Resp:
        closed = 0

        async def aclose(self):
            Resp.closed += 1

    tok = gate._fg_enter("turn:x")
    assert tok is not None
    class BadHolds(dict):
        def pop(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.setattr(gate, "_fg_holds", BadHolds())
    gate._fg_exit(tok)                                          # must not raise
    assert gate.STATS["gate_fault"] == 1

    r = Resp()
    gate._on_close(r, lambda: (_ for _ in ()).throw(RuntimeError("done failed")))
    await r.aclose()                                            # the response still closes; the fault is counted
    assert Resp.closed == 1 and gate.STATS["gate_fault"] == 2


def _wake_client(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import voice_tts

    audio = tmp_path / "wake.wav"
    audio.write_bytes(b"RIFF")

    async def noop(*a, **k):
        return None

    monkeypatch.delenv("ZOE_WAKE_ACK_PHRASES", raising=False)
    monkeypatch.setenv("ZOE_WAKE_ACK_PHRASE", "Yes?")
    monkeypatch.setenv("ZOE_WAKE_ACK_AUDIO_PATH", str(audio))
    monkeypatch.setattr(voice_tts, "_prewarm_brain_for_panel", noop)
    monkeypatch.setattr(voice_tts, "_prewarm_stt_on_wake", noop)
    app = FastAPI()
    app.include_router(voice_tts.router)
    app.dependency_overrides[voice_tts._require_voice_auth] = lambda: {"source": "test", "panel_id": "p", "user_id": "u1"}
    return TestClient(app)


def test_flag_off_the_real_wake_endpoint_does_not_touch_the_gate(sim, monkeypatch, tmp_path):
    """Control run by hand: drop the ``if brain_gate.enabled():`` guard in ``voice_wake`` -> ``calls`` is not empty and
    ``_wake_at`` moves. In-test control: with the flag on the same request notes the wake."""
    calls = []
    real = gate.note_wake
    monkeypatch.setattr(gate, "note_wake", lambda: (calls.append(1), real())[1])
    with _wake_client(monkeypatch, tmp_path) as client:
        assert client.post("/api/voice/wake", json={"panel_id": "p"}).status_code == 200
        assert calls == [] and gate._wake_at == 0.0
        monkeypatch.setenv(gate.ENV, "1")
        assert client.post("/api/voice/wake", json={"panel_id": "p"}).status_code == 200
        assert calls == [1] and gate._wake_at > 0.0
