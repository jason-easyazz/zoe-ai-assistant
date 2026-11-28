"""With nobody calling the approval-and-outcome record's ops, the kernel is what it was before the record existed.

``tests/fixtures/record_dark.json`` was captured from the stack's top BEFORE this change (commit 6a5b38351, an export of its
``labs/zoe-os`` running ``tests/record_dark_scenario.py``): every reply to a script of older-caller traffic (asks, reports,
refusals, malformed requests, a restart that finds an open ask, a whole-person forget), then every event, intent and people
row the kernel wrote, and the argument table of every op that existed. Today's kernel must produce the same, byte for byte.
"""
from __future__ import annotations

import json
from pathlib import Path

import record_dark_scenario

FIXTURE = Path(__file__).parent / "fixtures" / "record_dark.json"


def test_an_older_callers_traffic_is_answered_and_recorded_exactly_as_before_the_record():
    """Controls run, each fails this: (a) ``started_by`` recorded as ``"system"`` when a caller gives none; (b) the restart's
    recovery fencing the lamp of a plain open ask; (c) ``sent`` added to ``door_report``'s arguments in ``wire.OPS``."""
    was = json.loads(FIXTURE.read_text())
    now = json.loads(json.dumps(record_dark_scenario.run()))
    assert sorted(now) == sorted(was)
    for part in sorted(was):
        assert now[part] == was[part], part
    assert len(was["events"]) > 20 and len(was["intents"]) >= 6      # the script really wrote something to compare
