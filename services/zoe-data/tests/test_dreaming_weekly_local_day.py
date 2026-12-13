"""The dreaming cycle's weekly phase runs on the night that STARTS on the household's local Sunday evening (the small hours of local Monday).

It used to test the UTC weekday, which gave that night only by the accident of an eastern zone. A fixed clock is pinned on both sides of the UTC/local day
boundary in two synthetic zones: one east of UTC (where the old code happened to agree) and one west (where it was plainly wrong).
"""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest

import memory_digest
import time_utils
import user_model_card as umc

pytestmark = pytest.mark.ci_safe

UID = "member-a"


def _pin_clock(monkeypatch, utc_instant: dt.datetime) -> None:
    real = dt.datetime

    class _Fixed(real):
        @classmethod
        def now(cls, tz=None):
            return utc_instant.astimezone(tz) if tz is not None else utc_instant.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return utc_instant.replace(tzinfo=None)

    monkeypatch.setattr(dt, "datetime", _Fixed)           # run_dreaming_cycle / old code read the module attribute
    monkeypatch.setattr(time_utils, "datetime", _Fixed)   # time_utils bound the class at import


def _run_cycle(monkeypatch, utc_instant: dt.datetime, zone: "str | None") -> dict:
    if zone is not None:
        monkeypatch.setenv("ZOE_TIMEZONE", zone)
    calls: list[str] = []

    async def nop(*a, **k):
        return {}

    async def weekly(name):
        calls.append(name)
        return {}

    async def deep(uid):
        return await weekly("deep_sleep")

    async def synth(uid):
        return await weekly("synthesis")

    async def card(uid, db=None):
        return {"status": "disabled"}

    for name in ("_rem_reinforce_pass", "_resolve_pending_person_links", "_extract_open_loops", "_implicit_conflict_pass"):
        monkeypatch.setattr(memory_digest, name, nop)
    monkeypatch.setattr(memory_digest, "_deep_sleep_pass", deep)
    monkeypatch.setattr(memory_digest, "_synthesis_pass", synth)
    monkeypatch.setattr(umc, "rebuild_user_model_card", card)

    import user_portrait

    async def portrait(uid, db=None):
        calls.append("portrait")
        return {}

    monkeypatch.setattr(user_portrait, "run_portrait_synthesis", portrait)
    _pin_clock(monkeypatch, utc_instant)
    asyncio.run(memory_digest.run_dreaming_cycle(UID, run_agent_sync_phase=False))
    return {"weekly": calls}


UTC = dt.timezone.utc
WEEKLY = ["deep_sleep", "synthesis", "portrait"]
EAST, WEST = "Etc/GMT-8", "Etc/GMT+8"      # UTC+8 and UTC-8, no DST


@pytest.mark.parametrize("zone,instant,expected", [
    # east: Sun 18:30 UTC is Mon 02:30 local (the night that began Sunday evening); Sat 18:30 UTC is Sun 02:30 local (Saturday night)
    (EAST, dt.datetime(2026, 12, 13, 18, 30, tzinfo=UTC), WEEKLY),
    (EAST, dt.datetime(2026, 12, 12, 18, 30, tzinfo=UTC), []),
    # west: Mon 10:30 UTC is Mon 02:30 local (Sunday night, UTC already Monday); Sun 10:30 UTC is Sun 02:30 local (Saturday night, UTC already Sunday)
    (WEST, dt.datetime(2026, 12, 14, 10, 30, tzinfo=UTC), WEEKLY),
    (WEST, dt.datetime(2026, 12, 13, 10, 30, tzinfo=UTC), []),
])
def test_weekly_phase_follows_the_local_sunday_night(monkeypatch, zone, instant, expected):
    assert _run_cycle(monkeypatch, instant, zone)["weekly"] == expected


def _run_cycle_default(monkeypatch, utc_instant):
    return _run_cycle(monkeypatch, utc_instant, None)


def test_unset_zone_follows_the_zone_time_utils_defaults_to(monkeypatch):
    """With ZOE_TIMEZONE unset the decision follows time_utils' own default zone (read from it, not restated here)."""
    monkeypatch.delenv("ZOE_TIMEZONE", raising=False)
    default = time_utils.zoe_timezone()
    sunday_evening = dt.datetime(2026, 12, 13, 20, 30, tzinfo=default)      # a Sunday 20:30 in the default zone: six hours back is still Sunday
    saturday_night = dt.datetime(2026, 12, 12, 20, 30, tzinfo=default)
    assert _run_cycle_default(monkeypatch, sunday_evening.astimezone(UTC))["weekly"] == WEEKLY
    assert _run_cycle_default(monkeypatch, saturday_night.astimezone(UTC))["weekly"] == []
