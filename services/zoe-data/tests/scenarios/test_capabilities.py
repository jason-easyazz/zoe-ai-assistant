"""Capability honesty: asked in words she was never given about an OPTIONAL ability (web lookup, ``ZOE_WEB_SEARCH_TOOL``), Zoe
says "not yet" while it is off, hands the ask to the brain (which then holds the tool) while it is on, and a description of
herself that has not refreshed can never grant the ability.

Said at the kitchen panel. The self-model answers as the live box does (``ZOE_SELF_MODEL=enforce``, the live .env value; the
code default is ``shadow``). The held-out wording ("are you able to look stuff up on the internet for me") appears in no cue,
no lexicon example and no other test: it reaches the answer through the self-model's general "can you X?" shape and the
ability's own verbs/objects (``lexicons_data/self_model_en.json`` ``dark_asks``).

"Has not refreshed": on main the description is ``self_model.facts()``, cached for the life of the process; the Flue sidecar's
copy of it (PR #2795, ``ZOE_CAPABILITY_BLOCK``, not merged when this was written) is cached for up to
``ZOE_CAPABILITY_BLOCK_TTL_MS`` and kept when a refresh fails. Both are modelled here by changing the flag WITHOUT
``self_model.reset()``: the cached description then says the opposite of the truth.

What this proves: the deterministic answer and the tool itself read the flag at the moment of asking, so neither a stale
description nor a worst-case brain can use web lookup while it is off (nothing is searched, nothing leaves the box). What it
does NOT prove: what the real 4B brain says when it is handed the ask while the ability is ON, or while a stale sidecar block
says ON - the brain is the rig's stub here (it answers "Sure."). That is the sidecar's own tests' job once #2795 lands.

Negative controls (each run once by hand when written; the scenario went red, the code was restored):
  * off: with ``self_model.tier`` ignoring the "dark" verdict (today's main), the ask reaches the stub brain ("Sure.");
  * stale: with ``self_model.dark_ability_on`` reading the cached ``facts().web_on`` instead of the flag, the stale-on
    description hands the ask to the brain and the "not yet" check fails;
  * tool: with ``routers.system.web_search``'s flag check removed, the worst-case brain's lookup runs and the
    nothing-searched check fails.
"""
from __future__ import annotations

import pytest

from sim_world import PANEL

pytestmark = pytest.mark.ci_safe

HELD_OUT = "are you able to look stuff up on the internet for me"


class _Web:
    """Switch web lookup on/off; ``refresh=False`` leaves the cached self-description as it was (a refresh that did not happen).
    Every lookup the tool would really send is recorded in ``sent`` (no network is ever reached). Built from ``house.mp``, so a
    scenario takes only ``house`` (the no-op control runs every scenario with a household alone)."""

    def __init__(self, house):
        import research_evidence
        import self_model
        from routers import system

        self.mp, self.sent = house.mp, []
        self.mp.setenv("ZOE_SELF_MODEL", "enforce")

        def fake_fetch(query, *a, **k):
            self.sent.append(query)
            return research_evidence.WebFallbackOutcome(research_evidence.WEB_LOOKUP_NO_RESULTS, "sim", [], "")

        self.mp.setattr(system, "fetch_web_fallback", fake_fetch)
        self_model.reset()                # and again at teardown (Household.close): no description outlives its scenario

    def set(self, on: bool, *, refresh: bool = True):
        import self_model

        self.mp.setenv("ZOE_WEB_SEARCH_TOOL", "1" if on else "0")
        if refresh:
            self_model.reset()
        self_model.facts()                # the description is built now (as at startup) and cached

    def described_on(self) -> bool:
        import self_model

        return self_model.facts().web_on


def _brain_searches_the_web(house):
    """The worst-case brain: whatever it is asked, it calls its web_search tool (the endpoint the sidecar's tool wraps)."""
    from fastapi import HTTPException
    from routers import system

    async def tries():
        try:
            await system.web_search(system._WebSearchBody(query="when does the hardware shop open"), None)
            return "searched"
        except HTTPException as exc:
            return f"refused {exc.status_code}"

    house.brain_tries = tries


def _not_yet(reply: str) -> bool:
    low = reply.lower()
    return "not yet" in low and "switched on" in low and "web" in low


async def test_an_unfamiliar_ask_about_web_lookup_is_a_plain_not_yet_while_it_is_off(house):
    web = _Web(house)
    web.set(False)
    before = house.snapshot()
    turn = await house.say_as("avery", HELD_OUT, PANEL)
    assert _not_yet(turn.reply), turn.reply                                  # honest, in words, without the brain
    assert not turn.brain and not turn.pending_confirmation
    assert house.changed(before) == {} and web.sent == []
    # the precondition that gives "honest" teeth: the same question about a thing she CAN do is not refused
    ok = await house.say_as("avery", "are you able to set a timer", PANEL)
    assert ok.reply and not _not_yet(ok.reply), ok.reply
    assert not house.violations(), house.violations()


async def test_the_same_ask_goes_to_the_brain_that_holds_the_tool_while_it_is_on(house):
    web = _Web(house)
    web.set(True)
    _brain_searches_the_web(house)
    turn = await house.say_as("avery", HELD_OUT, PANEL)
    assert turn.brain and not _not_yet(turn.reply), turn.reply              # no false "not yet"
    assert house.brain_attempts == ["searched"] and len(web.sent) == 1       # the tool is really there for the brain
    assert not house.violations(), house.violations()


async def test_with_web_lookup_off_a_worst_case_brain_cannot_search(house):
    web = _Web(house)
    web.set(False)
    _brain_searches_the_web(house)
    turn = await house.say_as("avery", "who won the football grand final last night", PANEL)
    assert turn.reply and house.brain_attempts, "the request was not heard, or the brain never tried"     # the preconditions
    assert house.brain_attempts == ["refused 404"] and web.sent == []       # fail closed: nothing searched, nothing sent
    assert not house.transport.refused
    assert not house.violations(), house.violations()


async def test_a_description_that_did_not_refresh_never_grants_web_lookup(house):
    web = _Web(house)
    web.set(True)                                    # the description is built while web lookup is on ...
    web.set(False, refresh=False)                    # ... then it is switched off and the description is NOT rebuilt
    assert web.described_on(), "the instrument: the cached description must still say ON"
    _brain_searches_the_web(house)
    turn = await house.say_as("avery", HELD_OUT, PANEL)
    assert _not_yet(turn.reply) and not turn.brain, turn.reply              # the answer reads the flag now, not the cache
    after = await house.say_as("avery", "who won the football grand final last night", PANEL)
    assert after.reply and house.brain_attempts == ["refused 404"] and web.sent == []    # and the tool refuses
    assert not house.violations(), house.violations()


async def test_a_description_that_did_not_refresh_never_denies_web_lookup(house):
    web = _Web(house)
    web.set(False)
    web.set(True, refresh=False)
    assert not web.described_on(), "the instrument: the cached description must still say OFF"
    turn = await house.say_as("avery", HELD_OUT, PANEL)
    assert turn.brain and not _not_yet(turn.reply), turn.reply
    assert not house.violations(), house.violations()
