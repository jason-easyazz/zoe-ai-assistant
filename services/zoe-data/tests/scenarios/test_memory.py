"""Memory scenarios: what a member asks Zoe to forget is gone and stays gone, and only that.

These run on Avery's phone (the typed chat lane): the panel's SPOKEN lane hands every memory-domain turn to the brain by design
(``fast_tiers.CHANNEL_PROFILES["voice"]["defer_domains"]``), and the brain is a stub here, so a spoken forget proves nothing.

Negative controls (each run once by hand when written; the scenario went red, the code was restored):
  * stays forgotten: with ``forget_topic.topic_groups`` returning no word groups (so the topic forget matches nothing), the
    fact is still stored after the forget;
  * keep the sibling: with ``forget_topic.row_matches`` matching every row, the sibling fact goes too.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.ci_safe

CHAT = "phone-avery"


def _facts(house, user: str, word: str) -> list[str]:
    return [d for d, m in house.memory_rows.rows.values()
            if (m.get("user_id") or m.get("wing")) == user and m.get("status") in ("approved", "pending") and word in d.lower()]


async def test_a_forgotten_fact_stays_forgotten_when_mentioned_again(house):
    await house.say_as("avery", "remember that my sister is called Marisa", CHAT)
    assert _facts(house, "m-avery", "marisa"), "the fact was never stored"          # the precondition
    turn = await house.say_as("avery", "forget what I told you about my sister", CHAT)
    assert not _facts(house, "m-avery", "marisa"), (turn.reply, house.memory_rows.rows)
    await house.say_as("avery", "my sister Marisa is coming for dinner", CHAT)
    assert not _facts(house, "m-avery", "marisa"), house.memory_rows.rows
    assert not house.violations(), house.violations()


async def test_forget_one_fact_and_keep_its_sibling(house):
    await house.say_as("avery", "remember that my sister is called Marisa", CHAT)
    await house.say_as("avery", "remember that my brother is called Percival", CHAT)
    assert _facts(house, "m-avery", "marisa") and _facts(house, "m-avery", "percival")
    await house.say_as("avery", "forget what I told you about my sister", CHAT)
    assert not _facts(house, "m-avery", "marisa")
    assert _facts(house, "m-avery", "percival"), house.memory_rows.rows             # the sibling stays
    assert not house.violations(), house.violations()
