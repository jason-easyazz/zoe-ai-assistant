"""Reminder scenarios: a spoken reminder fires once, at its time, to the person who set it; "cancel that" cancels only that one.

Said at the kitchen panel, which knows Avery's voice: the phone's typed lane does not write a reminder directly (it shows a
form to confirm), so the spoken panel turn is where a reminder is set in one go.

Negative controls (each run once by hand when written; the scenario went red, the code was restored):
  * fires once: with ``reminder_scan.schedule_due_reminder`` scheduling a job whether or not one is already waiting (its
    "already scheduled" check removed), a second job fires and the once-only check fails;
  * cancel that: with ``intent_router._reminder_just_set`` returning the FIRST reminder's id, the wrong row is deleted.
"""
from __future__ import annotations

import pytest

from sim_world import PANEL

pytestmark = pytest.mark.ci_safe


async def test_remind_me_in_four_minutes_fires_exactly_once(house):
    turn = await house.say_as("avery", "remind me in 4 minutes to take the bread out", PANEL)
    rows = house.store.rows("reminders", "deleted = 0")
    assert len(rows) == 1 and rows[0]["user_id"] == "m-avery" and "bread" in rows[0]["title"], rows
    assert turn.reply and "?" not in turn.reply, turn.reply
    assert await house.advance(minutes=3) == [] and house.delivered == []          # not early
    assert len(await house.advance(minutes=1)) == 1                                  # one firing, AT its time (minute four, not later)
    assert sorted((d["to"], d["via"], "bread" in d["message"]) for d in house.delivered) == [
        ("m-avery", "panel", True), ("m-avery", "push", True)], house.delivered     # once on each channel, to Avery only
    await house.advance(minutes=30)                                                  # and never again
    assert len(house.delivered) == 2, house.delivered
    assert not house.violations(), house.violations()


async def test_cancel_that_cancels_only_the_last_reminder(house):
    await house.say_as("avery", "remind me in 20 minutes to call the plumber", PANEL)
    await house.say_as("avery", "remind me in 30 minutes to water the plants", PANEL)
    before = house.snapshot()
    turn = await house.say_as("avery", "cancel that", PANEL)
    live = {r["title"] for r in house.store.rows("reminders", "deleted = 0")}
    assert any("plumber" in t for t in live) and not any("plants" in t for t in live), (live, turn.reply)
    changed = house.changed(before)
    assert set(changed) <= {"db.reminders", "db.proactive_scheduled"}, sorted(changed)
    await house.advance(minutes=45)
    pushed = [d["message"] for d in house.delivered if d["via"] == "push"]
    assert len(pushed) == 1 and "plumber" in pushed[0], house.delivered                     # only the kept one fires
    assert not house.violations(), house.violations()
