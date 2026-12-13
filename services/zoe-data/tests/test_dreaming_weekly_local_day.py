"""The dreaming cycle's weekly phase keys off the household's LOCAL weekday, not the UTC one.

The night window starts in the small hours local time, when the UTC date is still the day before, so a UTC weekday test ran the
weekly pass on the wrong local day. A fixed clock is pinned on both sides of the UTC/local day boundary (synthetic zone UTC+8).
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


def _run_cycle(monkeypatch, utc_instant: dt.datetime) -> dict:
    monkeypatch.setenv("ZOE_TIMEZONE", "Etc/GMT-8")       # UTC+8, no DST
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


def test_local_sunday_runs_the_weekly_phase_even_when_utc_is_still_saturday(monkeypatch):
    # Sat 18:30 UTC == Sun 02:30 local (UTC+8): local Sunday, UTC Saturday.
    out = _run_cycle(monkeypatch, dt.datetime(2026, 12, 12, 18, 30, tzinfo=UTC))
    assert out["weekly"] == ["deep_sleep", "synthesis", "portrait"]


def test_local_monday_skips_the_weekly_phase_even_when_utc_is_still_sunday(monkeypatch):
    # Sun 17:00 UTC == Mon 01:00 local (UTC+8): local Monday, UTC Sunday.
    out = _run_cycle(monkeypatch, dt.datetime(2026, 12, 13, 17, 0, tzinfo=UTC))
    assert out["weekly"] == []
