import sys
import time
import types
from datetime import datetime

import pytest

pytestmark = pytest.mark.ci_safe


@pytest.mark.asyncio
async def test_simple_reminder_slots_skip_llm_extractor(monkeypatch):
    module = types.ModuleType("nlu_extractor")

    calls = []

    async def fail_extract(_intent_name, _raw):
        calls.append(_intent_name)                           # recorded, not only raised: a broad except in the router must not hide a call
        raise AssertionError("simple reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    # The speed this test protects is "no LLM call" (the extractor stub records any call). A wall-clock budget (< 100 ms) failed on a loaded box
    # (113.6 ms on clean main, 2026-12-13) without any extractor call, so the call itself is the assertion.
    intent = await detect_and_extract_intent("remind me to call mum tomorrow at 10am", user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["title"] == "call mum"
    assert intent.slots["time"] == "10:00"
    assert intent.slots["date"]
    assert calls == []


@pytest.mark.asyncio
async def test_bare_simple_reminder_defaults_to_today_without_llm(monkeypatch):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("bare simple reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent("remind me to check the oven", user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["title"] == "check the oven"
    assert intent.slots["date"]
    assert "time" not in intent.slots


@pytest.mark.asyncio
async def test_leading_relative_reminder_skips_llm_extractor(monkeypatch):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("safe relative reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    import intent_router
    from intent_router import detect_and_extract_intent

    monkeypatch.setattr(intent_router, "_relative_reminder_now", lambda: datetime(2026, 6, 15, 20, 5))
    intent = await detect_and_extract_intent("remind me in 5 minutes to check the oven", user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "check the oven", "date": "2026-06-15", "time": "20:10"}


@pytest.mark.asyncio
async def test_trailing_relative_reminder_skips_llm_extractor(monkeypatch):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("safe trailing relative reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    import intent_router
    from intent_router import detect_and_extract_intent

    monkeypatch.setattr(intent_router, "_relative_reminder_now", lambda: datetime(2026, 6, 15, 20, 0))
    text = "remind me to check the oven in 30 minutes"
    intent = await detect_and_extract_intent(text, user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "check the oven", "date": "2026-06-15", "time": "20:30"}


@pytest.mark.parametrize(
    ("text", "expected_date", "expected_time"),
    [
        ("remind me to call mum in a few days", "2026-06-18", "20:00"),
        ("remind me to call mum in two hours", "2026-06-15", "22:00"),
        ("remind me to check the filter in a couple of weeks", "2026-06-29", "20:00"),
        ("remind me to check the oven in an hour", "2026-06-15", "21:00"),
        ("remind me to check the oven in half an hour", "2026-06-15", "20:30"),
        ("remind me to call mum in a day", "2026-06-16", "20:00"),
    ],
)
@pytest.mark.asyncio
async def test_word_relative_reminder_skips_llm_extractor(monkeypatch, text, expected_date, expected_time):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("safe word-relative reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    import intent_router
    from intent_router import detect_and_extract_intent

    monkeypatch.setattr(intent_router, "_relative_reminder_now", lambda: datetime(2026, 6, 15, 20, 0))
    intent = await detect_and_extract_intent(text, user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["date"] == expected_date
    assert intent.slots["time"] == expected_time
    assert intent.slots["title"]


@pytest.mark.parametrize(
    "text",
    [
        "remind me in 1000 weeks to rotate credentials",
        "remind me to rotate credentials in 99999 days",
    ],
)
@pytest.mark.asyncio
async def test_absurd_relative_reminder_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "rotate credentials", "date": "2026-06-22"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "rotate credentials", "date": "2026-06-22"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "remind me to call mum next Tuesday",
        "remind me to pick up kids this Saturday",
        "remind me to submit the form coming Monday",
    ],
)
async def test_modifier_day_reminder_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "modifier day reminder", "date": "2026-06-23"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "modifier day reminder", "date": "2026-06-23"}


@pytest.mark.parametrize(
    "text, title, rrule",
    [
        ("remind me to call mum every Monday", "call mum", "FREQ=WEEKLY;BYDAY=MO"),
        ("remind me to water the garden every week", "water the garden", "FREQ=WEEKLY"),
    ],
)
@pytest.mark.asyncio
async def test_recurring_reminder_is_parsed_deterministically(monkeypatch, text, title, rrule):
    """Recurrence used to be deferred to the LLM extractor, whose schema had no
    recurrence field — so it was dropped. It is now parsed in code (RRULE slot)
    and a plain title needs no LLM call at all."""
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("recurring reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["title"] == title
    assert intent.slots["recurrence"] == rrule


@pytest.mark.parametrize(
    "text",
    [
        "remind me to call mum at noon",
        "remind me to stretch in the morning",
        "remind me to lock the door at bedtime",
    ],
)
@pytest.mark.asyncio
async def test_named_time_reminder_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "named time reminder", "date": "2026-06-15", "time": "12:00"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "named time reminder", "date": "2026-06-15", "time": "12:00"}


@pytest.mark.parametrize(
    "text",
    [
        "remind me about tomorrow",
        "remind me about Monday",
        "remind me about tomorrow at 10am",
        "remind me about Monday at 5pm",
    ],
)
@pytest.mark.asyncio
async def test_standalone_day_reminder_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "standalone day reminder", "date": "2026-06-16"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "standalone day reminder", "date": "2026-06-16"}


@pytest.mark.parametrize(
    "text",
    [
        # ("on the 15th" is read deterministically since 2026-12-07: tests/test_typed_chat_writes.py)
        "remind me to pick up the package on 15",
        "remind me to call mum on her birthday",
    ],
)
@pytest.mark.asyncio
async def test_unsupported_on_date_phrase_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "unsupported on date reminder", "date": "2026-07-15"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "unsupported on date reminder", "date": "2026-07-15"}


@pytest.mark.parametrize(
    "text",
    [
        "remind me to prepare for Black Friday",
        "remind me to shop Cyber Monday",
        "remind me to call mum Tuesday",
        "remind me to call mum Tuesday at 5pm",
        "remind me to call mum Friday 9am",
    ],
)
def test_bare_trailing_weekday_reminder_is_not_fast_path(text):
    from intent_router import _extract_simple_reminder_slots

    assert _extract_simple_reminder_slots(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "remind me to call mum at 5",
        "remind me to call mum at 5:30",
    ],
)
@pytest.mark.asyncio
async def test_bare_numeric_time_reminder_still_uses_existing_extractor(monkeypatch, text):
    calls = []
    module = types.ModuleType("nlu_extractor")

    async def fake_extract(intent_name, raw):
        calls.append((intent_name, raw))
        return {"title": "bare numeric time reminder", "date": "2026-06-15", "time": "17:00"}

    module.extract_slots_for_intent = fake_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert calls == [("reminder_create", text)]
    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots == {"title": "bare numeric time reminder", "date": "2026-06-15", "time": "17:00"}


@pytest.mark.asyncio
async def test_time_before_day_reminder_skips_llm_extractor(monkeypatch):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("time-before-day simple reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent("remind me to call mum at 10am tomorrow", user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["title"] == "call mum"
    assert intent.slots["time"] == "10:00"
    assert intent.slots["date"]


@pytest.mark.parametrize(
    ("text", "expected_time"),
    [
        ("remind me to call mum on Tuesday", None),
        ("remind me to call mum at 10am on Tuesday", "10:00"),
    ],
)
@pytest.mark.asyncio
async def test_on_day_reminder_skips_llm_extractor_without_stray_on(monkeypatch, text, expected_time):
    module = types.ModuleType("nlu_extractor")

    async def fail_extract(_intent_name, _raw):
        raise AssertionError("on-day simple reminder should not call the LLM slot extractor")

    module.extract_slots_for_intent = fail_extract
    monkeypatch.setitem(sys.modules, "nlu_extractor", module)

    from intent_router import detect_and_extract_intent

    intent = await detect_and_extract_intent(text, user_id="guest")

    assert intent is not None
    assert intent.name == "reminder_create"
    assert intent.slots["title"] == "call mum"
    assert intent.slots["date"]
    if expected_time:
        assert intent.slots["time"] == expected_time
    else:
        assert "time" not in intent.slots


@pytest.mark.parametrize(
    "text,date,time_",
    [
        ("remind me to call mum on Thursday night", "2026-12-17", "20:00"),
        ("remind me to call mum Thursday night", "2026-12-17", "20:00"),      # the owner's own words: a bare weekday
        ("remind me to take the bins out Friday morning", "2026-12-18", "08:00"),
        ("remind me to bring the bins tomorrow morning", "2026-12-14", "08:00"),
        ("remind me to lock the door tonight", "2026-12-13", "20:00"),
        ("remind me to water the plants this afternoon", "2026-12-13", "15:00"),
        ("remind me to phone the vet on Friday evening", "2026-12-18", "18:00"),
    ],
)
def test_part_of_day_reminder_is_read_deterministically(text, date, time_):
    from datetime import date as _date

    from intent_router import _extract_simple_reminder_slots

    slots = _extract_simple_reminder_slots(text, today=_date(2026, 12, 13))

    assert slots is not None and slots["date"] == date and slots["time"] == time_


def test_part_of_day_never_overrides_a_clock_time_or_a_date_only_default():
    from datetime import date as _date

    from intent_router import _extract_simple_reminder_slots

    today = _date(2026, 12, 13)
    assert _extract_simple_reminder_slots("remind me to call mum on Thursday night at 9pm", today=today) is None  # NLU, as before
    # only "<title> [on] <day> <part of day>" with a title that says nothing else about WHEN is read here; the rest is main's path
    for said in ("remind me to call mum next Thursday night", "remind me to call mum this Thursday night",
                 "remind me to call mum every Thursday night", "remind me to call mum the following Thursday night",
                 "remind me to call mum 21:00 tomorrow night", "remind me to call mum 9 o'clock tomorrow morning",
                 "remind me to call mum 9 oclock tomorrow morning", "remind me to call mum at nine tomorrow morning",
                 "remind me to call mum Wednesday or Thursday night", "remind me to call mum in two days tonight",
                 "remind me to call mum at twenty thirty tomorrow morning", "remind me to call mum at eighteen hundred tomorrow night",
                 "remind me to call mum at half seven tomorrow morning", "remind me to call mum at quarter to forty tonight"):
        assert _extract_simple_reminder_slots(said, today=today) is None, said
    # a clock time ANYWHERE keeps the whole sentence with the NLU filler: the closing part of day is never mapped over it
    assert _extract_simple_reminder_slots("remind me to call mum at 9pm tomorrow morning", today=today) is None
    assert _extract_simple_reminder_slots("remind me to call mum at 9 tonight", today=today) is None
    assert "time" not in _extract_simple_reminder_slots("remind me to call mum on Thursday", today=today)
