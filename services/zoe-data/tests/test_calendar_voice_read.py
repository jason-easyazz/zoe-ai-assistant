"""A member's calendar read is HEARD and SEEN, not counted (live 2026-10-14, a member signed in by a fresh PIN).

"what's on my calendar?" answered only "You have 1 event today."; "what is it?" (twice) went to the brain with no context,
"what's the one event on my calendar?" got the count again, and "schedule a meeting for 10 o'clock tonight" was recognised
as a calendar create but VETOED by a router verdict of chat @ 0.65 ``low_conf`` (9.4 s on the brain). Owner standing intent:
"if I ask what is on my calendar, I want to see the results as well as hear them" - for an identified member; a guest hears
and sees nothing private. Pinned here, each with a negative control (the opposite input turns the assertion over):

* the Skybridge read-back names the events for a member (<= 3 with time + title, the rest as "and N more on screen") and
  the card still carries ALL of them; a guest gets neither the titles nor the count;
* a short follow-up inside the window ("what is it", "what are they", "which one", "what's the one event") re-runs the
  SAME member-scoped read; outside the window, after another answer, as a guest, or as chat ("what is it about you",
  "what time is it") it does not;
* a calendar create with a parsed time is not vetoed by a ``low_conf`` chat verdict (and "10 o'clock tonight" is 22:00),
  while a confident chat verdict, a time-less create, a read and a verdict under the unsure floor all still are.

Invented names only; no DB, no network, no models.
"""
from __future__ import annotations

import time

import pytest

import conversation_cues
import lexicons
import skybridge_service as sky
import voice_cards
from test_skybridge_router_veto import _two_stage
from test_skybridge_service import FakeDb, _freeze_today

pytestmark = pytest.mark.ci_safe

TODAY = "2026-06-11"


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    _freeze_today(monkeypatch)


def _event(title, start="09:00", *, day=TODAY, all_day=False, eid=None):
    return {"id": eid or f"ev-{title}", "user_id": "casey", "title": title, "start_date": day, "start_time": start,
            "end_time": None, "category": "personal", "visibility": "family", "deleted": False, "all_day": all_day}


async def _read(text, user="casey", events=(), context=None):
    return await sky.resolve_skybridge_request(text, user, context=context, db=FakeDb(events=list(events)))


# -- 1. the read-back names the events for a member ------------------------------------------------------------------

async def test_a_member_hears_the_one_event_by_name_and_its_time():
    result = await _read("what's on my calendar?", events=[_event("Team meeting", "22:00")])
    assert result["spoken_summary"] == "Just one today: Team meeting at 10 PM."
    assert result["cards"][0]["content"]["events"][0]["title"] == "Team meeting"      # and the card carries it


async def test_a_member_hears_up_to_three_and_the_rest_are_on_screen():
    rows = [_event(t, s) for t, s in (("Dentist", "09:00"), ("Lunch", "12:30"), ("Piano", "15:00"),
                                      ("Dinner", "18:30"), ("Film", "20:00"))]
    result = await _read("what's on my calendar today", events=rows)
    assert result["spoken_summary"] == ("You have 5 events today: Dentist at 9 AM, Lunch at 12:30 PM, Piano at 3 PM "
                                        "and 2 more on screen.")
    assert [e["title"] for e in result["cards"][0]["content"]["events"]] == ["Dentist", "Lunch", "Piano", "Dinner", "Film"]
    assert "Dinner" not in result["spoken_summary"] and "Film" not in result["spoken_summary"]


async def test_exactly_three_events_are_all_named_with_no_more_clause():
    rows = [_event("Dentist", "09:00"), _event("Lunch", "12:30"), _event("Piano", "15:00")]
    spoken = (await _read("what's on my calendar", events=rows))["spoken_summary"]
    assert spoken == "You have 3 events today: Dentist at 9 AM, Lunch at 12:30 PM and Piano at 3 PM."


async def test_an_empty_day_and_an_all_day_event_read_naturally():
    assert (await _read("what's on my calendar"))["spoken_summary"] == "You have nothing today."
    spoken = (await _read("what's on my calendar", events=[_event("Sports day", all_day=True)]))["spoken_summary"]
    assert spoken == "Just one today: Sports day."


async def test_a_week_read_names_the_day_of_each_event():
    rows = [_event("Dentist", "09:00", day="2026-06-12")]
    spoken = (await _read("what's on my calendar this week", events=rows))["spoken_summary"]
    assert spoken == "Just one this week: Dentist on Friday at 9 AM."


async def test_a_guest_hears_no_title_and_no_count():
    """Negative control of the member reads above: the same rows, no identity."""
    rows = [_event("Therapist")]
    for sentinel in ("guest", "voice-guest", "", None):          # every shape of "nobody", not just the two named ones
        out = await sky._resolve_calendar(sky.SkybridgeIntent("calendar", "show", "today", None, None), sentinel, FakeDb(events=rows))
        spoken = out["spoken_summary"]
        assert "Therapist" not in spoken and "1" not in spoken and "event" not in spoken.lower(), sentinel
        assert "private" in spoken.lower() and out["cards"][0]["content"]["events"] == [], sentinel
    # and through the public entry point a guest is challenged before any row is read
    result = await _read("what's on my calendar?", user="guest", events=rows)
    assert result.get("auth_required") is True and "Therapist" not in str(result)


def test_the_count_is_the_floor_when_the_lexicon_has_no_templates(monkeypatch):
    monkeypatch.setattr(voice_cards.voice_session, "text_for", lambda *a, **k: k.get("default"))
    assert voice_cards.spoken_events([_event("X")], "today") is None


# -- 2. follow-ups inside the window ---------------------------------------------------------------------------------

FOLLOWUPS = ["what is it", "What is it?", "what are they", "what's that", "which one",
             "what's the one event on my calendar", "I was wondering what the one event for today is",
             "can you tell me what it is", "read them out"]


@pytest.mark.parametrize("utterance", FOLLOWUPS)
async def test_a_followup_after_the_count_names_the_events(utterance):
    rows = [_event("Team meeting", "22:00")]
    first = await _read("what's on my calendar?", events=rows)
    assert sky._CALENDAR_READ_KEY in first["skybridge_context"]
    second = await _read(utterance, events=rows, context=first["skybridge_context"])
    assert second["handled"] is True and second["intent"]["domain"] == "calendar"
    assert second["spoken_summary"] == "Just one today: Team meeting at 10 PM."


async def test_the_followup_reads_the_range_just_answered_not_today():
    rows = [_event("Dentist", "09:00", day="2026-06-12")]
    first = await _read("what's on my calendar tomorrow", events=rows)
    second = await _read("what is it", events=rows, context=first["skybridge_context"])
    assert second["intent"]["range"] == "tomorrow"
    assert second["spoken_summary"] == "Just one tomorrow: Dentist at 9 AM."


async def test_the_followup_window_is_bounded(monkeypatch):
    rows = [_event("Team meeting", "22:00")]
    first = await _read("what's on my calendar?", events=rows)
    ctx = first["skybridge_context"]
    assert sky.classify_skybridge_intent("what is it", ctx) is not None                      # control: inside
    monkeypatch.setenv("ZOE_CALENDAR_FOLLOWUP_TTL_S", "90")
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 91
    assert sky.classify_skybridge_intent("what is it", ctx) is None                          # outside
    monkeypatch.setenv("ZOE_CALENDAR_FOLLOWUP_TTL_S", "600")
    assert sky.classify_skybridge_intent("what is it", ctx) is not None                      # the window is the knob


async def test_no_followup_without_a_calendar_answer_before_it():
    assert sky.classify_skybridge_intent("what is it", None) is None
    assert sky.classify_skybridge_intent("what are they", {"intent": {"domain": "lists", "action": "show"}, "cards": []}) is None


async def test_another_answer_clears_the_calendar_memory():
    rows = [_event("Team meeting", "22:00")]
    first = await _read("what's on my calendar?", events=rows)
    clock = await _read("what time is it", events=rows, context=first["skybridge_context"])
    assert clock["intent"]["domain"] == "clock" and sky._CALENDAR_READ_KEY not in clock["skybridge_context"]
    assert sky.classify_skybridge_intent("what is it", clock["skybridge_context"]) is None


async def test_a_guest_followup_is_the_challenge_never_the_events():
    rows = [_event("Therapist", "09:00")]
    first = await _read("what's on my calendar?", events=rows)                       # a member read ...
    second = await _read("what is it", user="guest", events=rows, context=first["skybridge_context"])   # ... a guest asks
    assert second.get("auth_required") is True and "Therapist" not in str(second)


@pytest.mark.parametrize("utterance", [
    "what is it about you", "what time is it", "what is the weather", "what is the capital of france",
    "what is it like on mars", "which one is better", "what is the one thing you like about music", "play it",
    "turn it off", "what is it you do"])
async def test_chat_inside_the_window_is_not_a_calendar_followup(utterance):
    first = await _read("what's on my calendar?", events=[_event("Team meeting", "22:00")])
    got = sky.classify_skybridge_intent(utterance, first["skybridge_context"])
    assert got is None or (got.domain, got.action) != ("calendar", "show"), utterance


def test_the_lexicons_calendar_examples_resolve_and_non_examples_do_not():
    sec = lexicons.load("en")["calendar_followup"]
    assert all(conversation_cues.calendar_followup(x) for x in sec["examples"])
    assert not any(conversation_cues.calendar_followup(x) for x in sec["not_followups"])
    assert lexicons.load("fr").get("calendar_followup") is None and not conversation_cues.calendar_followup("")


# -- 2b. a correction naming another day ("No, Friday" spoken over / after the answer) --------------------------------
# The panel lab of 2026-12-05: "what's on Thursday?" answered from this read, "No, Friday" said over it, the seed turn reached
# the brain with no history of the fast-tier answer and it said "nothing on Friday" with no tool call. Frozen today = Thursday
# 2026-06-11, so "Friday" is 2026-06-12 and "Saturday" 2026-06-13.

REASKS = ["No, Friday.", "No friday", "what about Friday?", "Friday then", "I meant Friday", "sorry, on Friday"]


@pytest.mark.parametrize("utterance", REASKS)
async def test_a_correction_naming_another_day_reads_that_day(utterance):
    rows = [_event("Book club", "19:00", day="2026-06-12"), _event("Swim", "08:00", day="2026-06-13")]
    first = await _read("what's on my calendar on Saturday", events=rows)
    assert "Swim" in first["spoken_summary"] and "Book club" not in first["spoken_summary"]
    second = await _read(utterance, events=rows, context=first["skybridge_context"])
    assert second["handled"] is True and (second["intent"]["domain"], second["intent"]["action"]) == ("calendar", "show")
    assert "Book club" in second["spoken_summary"] and "Swim" not in second["spoken_summary"], second["spoken_summary"]


async def test_a_correction_with_no_calendar_answer_before_it_is_not_claimed():
    for utterance in REASKS:
        assert sky.classify_skybridge_intent(utterance, None) is None, utterance
        assert sky.classify_skybridge_intent(utterance, {"intent": {"domain": "lists", "action": "show"}, "cards": []}) is None


async def test_the_correction_window_is_the_followup_window(monkeypatch):
    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    assert sky.classify_skybridge_intent("No, Friday.", ctx) is not None                     # control: inside
    monkeypatch.setenv("ZOE_CALENDAR_FOLLOWUP_TTL_S", "90")
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 91
    assert sky.classify_skybridge_intent("No, Friday.", ctx) is None                         # outside


@pytest.mark.parametrize("utterance", ["I work on Friday", "add Friday to my calendar", "remind me on Friday",
                                       "Friday is my favourite day", "no thanks", "no, Friday and Saturday"])
async def test_other_sentences_with_a_day_are_not_a_correction(utterance):
    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    got = sky.classify_skybridge_intent(utterance, first["skybridge_context"])
    assert got is None or got.action != "show" or got.start_date.isoformat() != "2026-06-12", utterance


async def test_a_guest_correction_is_the_challenge_never_the_events():
    rows = [_event("Therapist", "09:00", day="2026-06-12")]
    first = await _read("what's on my calendar on Saturday", events=rows)
    second = await _read("No, Friday.", user="guest", events=rows, context=first["skybridge_context"])
    assert second.get("auth_required") is True and "Therapist" not in str(second)


def test_the_lexicons_reask_examples_resolve_and_non_examples_do_not():
    sec = lexicons.load("en")["calendar_reask"]
    assert all(conversation_cues.calendar_reask_day(x) for x in sec["examples"])
    assert not any(conversation_cues.calendar_reask_day(x) for x in sec["not_reasks"])
    assert conversation_cues.calendar_reask_day("") is None


# -- 2c. which follow-up window is the newer: the calendar answer just spoken, or a list add ---------------------------------
# "No, Friday" / "I meant tomorrow" also fit the list-correction shape. The MOST RECENT window wins; with no fresh calendar
# answer the older list precedence is untouched.

def _list_add_aged(age_s):
    import list_service

    list_service.clear_recent_adds()
    list_service.note_recent_add("casey", "list-1", "item-1")
    key = next(iter(list_service._RECENT_ADDS))
    lid, iid, _ = list_service._RECENT_ADDS[key]
    list_service._RECENT_ADDS[key] = (lid, iid, time.monotonic() - age_s)


@pytest.mark.parametrize("utterance", ["No, Friday.", "I meant Friday"])
async def test_a_calendar_answer_newer_than_the_list_add_wins(utterance):
    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 5
    _list_add_aged(60)
    got = sky.classify_skybridge_intent(utterance, ctx)
    assert (got.domain, got.action) == ("calendar", "show") and got.start_date.isoformat() == "2026-06-12"


@pytest.mark.parametrize("utterance", ["No, Friday.", "I meant Friday"])
async def test_a_list_add_newer_than_the_calendar_answer_keeps_the_list_correction(utterance):
    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 60
    _list_add_aged(5)
    got = sky.classify_skybridge_intent(utterance, ctx)
    assert (got.domain, got.action) == ("lists", "correct_last_item")


async def test_with_no_calendar_answer_a_list_add_still_owns_the_words():
    _list_add_aged(5)
    got = sky.classify_skybridge_intent("No, Friday.", None)
    assert (got.domain, got.action) == ("lists", "correct_last_item")


async def test_another_members_newer_list_add_does_not_turn_my_re_ask_into_a_list_write():
    """Member A adds, A hears a calendar answer, member B adds, then A says "No, Friday": A's own add is the older window."""
    import list_service

    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 20
    _list_add_aged(60)                                     # A (casey) adds 60 s ago
    list_service.note_recent_add("robin", "list-2", "item-2")   # B adds just now (newer than the calendar answer)
    got = sky.classify_skybridge_intent("No, Friday.", ctx, speaker="casey")
    assert (got.domain, got.action) == ("calendar", "show") and got.start_date.isoformat() == "2026-06-12"
    # control: B's own correction right after B's add is still B's list correction (B's add is newer than the calendar answer)
    got_b = sky.classify_skybridge_intent("No, Friday.", ctx, speaker="robin")
    assert (got_b.domain, got_b.action) == ("lists", "correct_last_item")


async def test_a_speaker_with_no_add_of_their_own_gets_the_calendar_not_a_declined_list_correction():
    import list_service

    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    list_service.clear_recent_adds()
    list_service.note_recent_add("robin", "list-2", "item-2")
    got = sky.classify_skybridge_intent("No, Friday.", ctx, speaker="casey")
    assert (got.domain, got.action) == ("calendar", "show")


@pytest.mark.parametrize("add_surface, expected", [
    ("phone", ("calendar", "show")),            # the speaker's newer add was made ELSEWHERE: the panel's re-ask answers the calendar
    ("panel-a", ("lists", "correct_last_item")),  # control: the same add made at THIS panel keeps the list correction
    (None, ("lists", "correct_last_item")),       # control: an add of unknown surface still counts (the old behaviour)
])
async def test_an_add_on_another_surface_does_not_pre_empt_this_panels_re_ask(add_surface, expected):
    import list_service

    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = dict(first["skybridge_context"], panel_id="panel-a")
    ctx[sky._CALENDAR_READ_KEY] = dict(ctx[sky._CALENDAR_READ_KEY], ts=time.time() - 60)
    list_service.clear_recent_adds()
    token = list_service.current_surface.set(add_surface)
    try:
        list_service.note_recent_add("casey", "list-1", "item-1")        # newer than the calendar answer
    finally:
        list_service.current_surface.reset(token)
    got = sky.classify_skybridge_intent("No, Friday.", ctx, speaker="casey")
    assert (got.domain, got.action) == expected


async def test_the_resolver_binds_the_turns_panel_as_the_surface_and_unbinds_it():
    import list_service

    await _read("what's on my calendar?", context={"panel_id": "panel-a"})
    assert list_service.current_surface.get() is None            # nothing leaks out of the request
    seen = []
    orig = sky.classify_skybridge_intent
    sky.classify_skybridge_intent = lambda *a, **k: (seen.append(list_service.current_surface.get()), orig(*a, **k))[1]
    try:
        await _read("what's on my calendar?", context={"panel_id": "panel-a"})
    finally:
        sky.classify_skybridge_intent = orig
    assert seen and seen[0] == "panel-a"


# -- 3. the router veto does not eat a create it fully understood -----------------------------------------------------

CREATE = "schedule a meeting for 10 o'clock tonight"
LIVE_VERDICT = _two_stage("chat", conf=0.65, gated=True, head_top="calendar", reason="low_conf")


def test_the_live_create_parses_to_ten_at_night():
    intent = sky.classify_skybridge_intent(CREATE, None)
    assert (intent.domain, intent.action, intent.target_time, intent.start_date.isoformat()) == (
        "calendar", "create_event", "22:00", TODAY)
    assert sky.classify_skybridge_intent("schedule a meeting at 7 tonight", None).target_time == "19:00"
    assert sky.classify_skybridge_intent("schedule a meeting for 10 o'clock tomorrow", None).target_time == "10:00"   # control
    assert sky.classify_skybridge_intent("schedule a meeting at 9 am tonight", None).target_time == "09:00"          # explicit wins
    assert sky.classify_skybridge_intent("schedule a meeting for 11 o'clock tonight", None).target_time == "23:00"


NEXT = "2026-06-12"


def _create(text):
    got = sky.classify_skybridge_intent(text, None)
    return (got.action, got.target_time, got.start_date.isoformat()) if got else None


@pytest.mark.parametrize("hour,hhmm", [("12", "00:00"), ("1", "01:00"), ("2", "02:00"), ("3", "03:00"), ("4", "04:00"),
                                       ("5", "05:00")])
@pytest.mark.parametrize("form", ["schedule a meeting at {h} tonight", "schedule a meeting for {h} o'clock tonight",
                                  "schedule a meeting for {h} o'clock at night"])
def test_the_small_hours_of_tonight_are_the_next_dates_not_the_afternoon_today(form, hour, hhmm):
    """Codex P1: "2 o'clock tonight" became 14:00 TODAY. 12..5 + tonight / at night = the NEXT date's 00:00..05:00."""
    assert _create(form.format(h=hour)) == ("create_event", hhmm, NEXT)


@pytest.mark.parametrize("hour,hhmm", [("6", "18:00"), ("7", "19:00"), ("10", "22:00"), ("11", "23:00")])
def test_the_evening_hours_of_tonight_stay_today(hour, hhmm):
    assert _create(f"schedule a meeting at {hour} tonight") == ("create_event", hhmm, TODAY)
    assert _create(f"schedule a meeting for {hour} o'clock at night") == ("create_event", hhmm, TODAY)


def test_the_small_hours_carry_minutes_and_a_named_day():
    assert _create("schedule a meeting at 12:30 tonight") == ("create_event", "00:30", NEXT)
    assert _create("schedule a meeting tomorrow night at 8") == ("create_event", "20:00", NEXT)
    assert _create("schedule a meeting tomorrow night at 2") == ("create_event", "02:00", "2026-06-13")


def test_the_nlu_slots_agree_on_the_rolled_date():
    import intent_router
    slots = intent_router._extract_simple_calendar_slots("schedule a meeting at 2 tonight")
    assert (slots["time"], slots["date"]) == ("02:00", NEXT)
    assert intent_router._extract_simple_calendar_slots("schedule a meeting at 10 tonight")["time"] == "22:00"


@pytest.mark.parametrize("text,want", [
    ("schedule a meeting at 5 this evening", ("create_event", "17:00", TODAY)),
    ("schedule a meeting at 3 o'clock in the morning", ("create_event", "03:00", TODAY)),   # not the bare-o'clock afternoon
    ("schedule a meeting at 7 in the morning", ("create_event", "07:00", TODAY)),
    ("schedule a meeting at ten o'clock this morning", ("create_event", "10:00", TODAY)),
    ("schedule a meeting at 7:30 tonight", ("create_event", "19:30", TODAY)),
    ("schedule a meeting at 6 pm tonight", ("create_event", "18:00", TODAY)),                # explicit pm wins
    ("schedule a meeting at 9 am tonight", ("create_event", "09:00", TODAY)),                # explicit am wins
    ("schedule a meeting at 18:30 tonight", ("create_event", "18:30", TODAY)),               # 24-hour is left alone
    ("schedule a meeting at noon", ("create_event", "12:00", TODAY)),
    ("schedule a meeting at midday", ("create_event", "12:00", TODAY)),
    ("schedule a lunch at 12 o'clock", ("create_event", "12:00", TODAY)),
])
def test_day_part_words_place_the_time_the_audit_set(text, want):
    assert _create(text) == want


@pytest.mark.parametrize("text", [
    "schedule a meeting at midnight", "schedule a meeting at half past ten tonight", "schedule a meeting at 12 this evening",
    "schedule a meeting at 12 in the morning",
])
def test_a_time_that_cannot_be_placed_is_not_claimed_at_all(text):
    """Unclaimed means the brain (which can ask) - not a create, and not a calendar READ answering a write."""
    assert sky.classify_skybridge_intent(text, None) is None, text


@pytest.mark.parametrize("text", [
    "schedule a timer for 10 o'clock tonight", "schedule a reminder for 10 o'clock tonight", "schedule an alarm at 7 am",
    "book a timer at 5 tonight", "schedule a reminder to call mum at 4 pm",
])
def test_a_timer_alarm_or_reminder_never_takes_the_calendar_create_path(text):
    got = sky.classify_skybridge_intent(text, None)
    assert got is None or (got.domain, got.action) not in {("calendar", "create_event"), ("calendar", "show")}, text


def test_a_low_conf_chat_verdict_does_not_veto_a_parsed_create():
    intent = sky.classify_skybridge_intent(CREATE, None)
    assert sky.skybridge_router_gate(CREATE, intent, LIVE_VERDICT)[:2] == ("allow", "write_parsed_time")


@pytest.mark.parametrize("verdict,why", [
    (_two_stage("chat", conf=0.8, gated=True, head_top="chat", reason="chat_top"), "a confident chat verdict"),
    (_two_stage("chat", conf=0.8), "stage 1 said chat, not gated"),
    (_two_stage("lists"), "a confident OTHER domain"),
    (_two_stage("chat", conf=0.30, gated=True, head_top="calendar", reason="low_conf"), "under the unsure floor"),
    # Codex P1: a low_conf verdict whose head is some OTHER domain is not "unsure about the calendar"
    (_two_stage("chat", conf=0.65, gated=True, head_top="timers", reason="low_conf"), "head says timers"),
    (_two_stage("chat", conf=0.65, gated=True, head_top="music", reason="low_conf"), "head says music"),
])
def test_everything_else_still_vetoes_the_create(verdict, why):
    intent = sky.classify_skybridge_intent(CREATE, None)
    assert sky.skybridge_router_gate(CREATE, intent, verdict)[0] == "veto", why


def test_the_head_may_name_calendar_by_its_shortlist():
    verdict = _two_stage("chat", conf=0.65, gated=True, head_top="reminders", reason="low_conf")
    intent = sky.classify_skybridge_intent(CREATE, None)
    assert sky.skybridge_router_gate(CREATE, intent, verdict)[0] == "veto"                       # control: no calendar anywhere
    verdict["two_stage"]["shortlist"] = ["reminders", "calendar", "timers"]
    assert sky.skybridge_router_gate(CREATE, intent, verdict)[:2] == ("allow", "write_parsed_time")


@pytest.mark.parametrize("message,allowed", [
    ("schedule a meeting for 10 o'clock tonight", True),
    ("book an appointment at 4 tonight", True),
    ("schedule lunch with Sam at 1 pm", True),
    ("put an event in my calendar at 8 tonight", True),
    ("schedule dentist at 10 o'clock tonight", False),          # the verb "schedule" alone is not a calendar noun
    ("schedule a thing for 10 o'clock tonight", False),
])
def test_the_bypass_needs_a_calendar_noun_not_just_the_verb(message, allowed):
    intent = sky.classify_skybridge_intent(message, None)
    assert intent is not None and intent.action == "create_event", message
    decision = sky.skybridge_router_gate(message, intent, LIVE_VERDICT)[0]
    assert decision == ("allow" if allowed else "veto"), message


def test_a_timeless_create_and_a_read_keep_the_low_conf_veto():
    notime = sky.classify_skybridge_intent("add dentist to my calendar", None)
    assert notime.action == "create_event" and notime.all_day is True
    assert sky.skybridge_router_gate("add dentist to my calendar", notime, LIVE_VERDICT)[0] == "veto"
    read = sky.classify_skybridge_intent("what's on my calendar", None)
    assert sky.skybridge_router_gate("what's on my calendar", read, LIVE_VERDICT)[0] == "veto"
    assert sky.skybridge_router_gate("x", sky.SkybridgeIntent(domain="calendar", action="delete_event"), LIVE_VERDICT)[0] == "veto"


async def test_the_live_create_is_handled_on_the_fast_path_with_a_receipt():
    db = FakeDb(events=[])
    result = await sky.resolve_skybridge_request(CREATE, "casey", db=db, router_decision=LIVE_VERDICT)
    assert result["handled"] is True and not result.get("vetoed")
    assert result["intent"]["action"] == "create_event"
    assert [(e["title"], e["start_time"], e["start_date"]) for e in db.events] == [("Meeting", "22:00", TODAY)]
    assert "10" in result["spoken_summary"]
    # control: with the router's verdict a confident chat, the same words go to the brain and nothing is written
    db2 = FakeDb(events=[])
    vetoed = await sky.resolve_skybridge_request(
        CREATE, "casey", db=db2, router_decision=_two_stage("chat", conf=0.8, gated=True, head_top="chat", reason="chat_top"))
    assert vetoed["handled"] is False and vetoed["vetoed"] is True and db2.events == []


async def test_a_guest_at_the_panel_corrects_the_household_add_newer_than_the_calendar_answer():
    """#2813 cross-review: the precedence key for a guest at the panel is the row the list correction touches (the household
    viewer's add). ``list_service._recent_key`` folds "guest", "voice-guest" and the household viewer into ONE panel actor, so a
    household add newer than the calendar answer keeps the list correction for a guest speaker; an older one lets the calendar win."""
    import list_service
    import panel_principal

    first = await _read("what's on my calendar on Saturday", events=[_event("Swim", "08:00", day="2026-06-13")])
    ctx = first["skybridge_context"]
    ctx[sky._CALENDAR_READ_KEY]["ts"] = time.time() - 30
    list_service.clear_recent_adds()
    list_service.note_recent_add(panel_principal.HOUSEHOLD_VIEWER, "list-h", "item-h")      # newer than the calendar answer
    for guest in ("guest", "voice-guest"):
        got = sky.classify_skybridge_intent("No, Friday.", ctx, speaker=guest)
        assert (got.domain, got.action) == ("lists", "correct_last_item"), guest
    key = next(iter(list_service._RECENT_ADDS))
    lid, iid, _ = list_service._RECENT_ADDS[key]
    list_service._RECENT_ADDS[key] = (lid, iid, time.monotonic() - 90)                       # control: now OLDER than it
    got = sky.classify_skybridge_intent("No, Friday.", ctx, speaker="guest")
    assert (got.domain, got.action) == ("calendar", "show")
    list_service.clear_recent_adds()
