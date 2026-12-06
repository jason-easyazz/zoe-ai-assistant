"""A spoken move never drops the day, never picks a differently titled event, keeps the event's length and absolute instants, and
leaves every other row alone. Synthetic calendar (the scenarios' migrated SQLite store); invented words only."""
from __future__ import annotations

import asyncio
from datetime import date

import pytest

import calendar_scenarios as sc

pytestmark = pytest.mark.ci_safe

ANN = sc.ANN
WED, THU, FRI = "2099-06-10", "2099-06-11", "2099-06-12"     # TODAY is Wed (the scenarios' frozen day)


@pytest.fixture()
def world():
    log: list = []
    w = sc.World(sc.Path(__file__).resolve().parents[1], log)
    w.con.execute("DELETE FROM events")
    w.log = log
    yield w
    w.con.close()
    sc._restore()


def ev(w, eid, title, day, start, end=None, *, tz=None, all_day=0, user=ANN, source=None, ro=0, rrule=None):
    w.con.execute(
        "INSERT INTO events (id, user_id, title, start_date, start_time, end_date, end_time, all_day, visibility, timezone,"
        " source, read_only, rrule) VALUES (?,?,?,?,?,?,?,?,'family',?,?,?,?)",
        (eid, user, title, day, start, day if end else None, end, all_day, tz, source or "local", ro, rrule))
    if tz and start:
        s, e = w.cal.derive_instants({"start_date": day, "start_time": start, "end_time": end, "timezone": tz, "all_day": all_day})
        w.con.execute("UPDATE events SET start_at=?, end_at=? WHERE id=?", (s, e, eid))
    w.con.commit()


def snapshot(w):
    return {r["id"]: dict(r) for r in w.con.execute("SELECT * FROM events")}


def say(w, text, ctx=None):
    sky = w.sky
    intent = sky.classify_skybridge_intent(text, ctx or {"domain": "calendar"})
    assert intent is not None and intent.action == "update_time", (text, intent)
    return intent, asyncio.run(sky._resolve_calendar_update_time(intent, ANN, w.pg, ctx))


def row(w, eid):
    return dict(w.con.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone())


# ---- the destination parser ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, day, clock", [
    ("move the dentist appointment to 3 pm on Friday", FRI, "15:00"),
    ("move the dentist appointment to Friday at 3 pm", FRI, "15:00"),
    ("move the dentist appointment to tomorrow at 10", THU, "10:00"),
    ("move the dentist appointment to tomorrow", THU, ""),
    ("reschedule the dentist appointment to 3pm", None, "15:00"),
])
def test_destination_phrasings_keep_the_day(world, text, day, clock):
    intent = world.sky.classify_skybridge_intent(text, {"domain": "calendar"})
    assert intent.action == "update_time" and intent.query == ""
    assert (intent.start_date.isoformat() if intent.start_date else None) == day and intent.target_time == clock


@pytest.mark.parametrize("text", [
    "move the dentist appointment to next week",
    "move the dentist appointment to Friday or Saturday",
    "move the dentist appointment to Friday evening",
    "move the dentist appointment to this weekend at 3 pm",
    "move the dentist appointment to 3 pm on the 40th",
])
def test_a_destination_it_cannot_apply_writes_nothing_and_asks(world, text):
    ev(world, "e1", "dentist", THU, "09:00", "10:00")
    before = snapshot(world)
    intent = world.sky.classify_skybridge_intent(text, {"domain": "calendar"})
    assert intent.action == "update_time" and intent.query == world.sky.MOVE_DESTINATION_UNCLEAR
    _, out = say(world, text)
    assert out["spoken_summary"] == "Which day and time should I move it to?"
    assert snapshot(world) == before            # zero rows changed
    assert not [e for e in world.log if e[0] in ("receipt", "broadcast")]


# ---- the writer ---------------------------------------------------------------------------------------------------------------------
def test_move_to_a_day_and_time_keeps_id_and_length_and_recomputes_instants(world):
    ev(world, "dent", "dentist", WED, "09:00", "10:30", tz="Australia/Perth")
    ev(world, "other", "gym", WED, "09:00", "10:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist appointment to 3 pm on Friday")
    assert out["spoken_summary"] == "Moved dentist to Friday 12 June at 15:00."
    r = row(world, "dent")
    assert (r["start_date"], r["start_time"], r["end_date"], r["end_time"]) == (FRI, "15:00", FRI, "16:30")
    assert (r["start_at"], r["end_at"]) == ("2099-06-12T07:00:00Z", "2099-06-12T08:30:00Z")       # Perth is UTC+8
    assert row(world, "other") == before["other"]
    assert ["receipt", ANN, "calendar_changed", "dent", "skybridge:move_event"] in world.log


def test_same_day_move_moves_the_end_and_instants_too(world):
    ev(world, "dent", "dentist", WED, "09:00", "10:00", tz="Australia/Perth")
    say(world, "move the dentist appointment to 2 pm")
    r = row(world, "dent")
    assert (r["start_time"], r["end_time"], r["end_date"]) == ("14:00", "15:00", WED)
    assert (r["start_at"], r["end_at"]) == ("2099-06-10T06:00:00Z", "2099-06-10T07:00:00Z")


def test_a_move_across_midnight_carries_the_end_date(world):
    ev(world, "late", "movie", WED, "22:00", "23:30")
    intent = world.sky.SkybridgeIntent("calendar", "update_time", target_text="movie", target_time="23:00", start_date=date(2099, 6, 11))
    asyncio.run(world.sky._resolve_calendar_update_time(intent, ANN, world.pg, {"domain": "calendar"}))
    r = row(world, "late")
    assert (r["start_time"], r["end_time"]) == ("23:00", "00:30") and r["end_date"] == "2099-06-12"


def test_day_only_move_keeps_the_time_and_an_all_day_event_stays_all_day(world):
    ev(world, "dent", "dentist", WED, "09:00", "10:00")
    ev(world, "fair", "fair", WED, None, None, all_day=1)
    say(world, "move the dentist appointment to Friday")
    r = row(world, "dent")
    assert (r["start_date"], r["start_time"], r["end_date"], r["end_time"]) == (FRI, "09:00", FRI, "10:00")
    say(world, "move the fair to Friday")
    r = row(world, "fair")
    assert (r["start_date"], r["all_day"], r["start_time"]) == (FRI, 1, None)


# ---- which event --------------------------------------------------------------------------------------------------------------------
def test_the_named_title_and_day_pick_the_right_one(world):
    ev(world, "dent-thu", "dentist", THU, "09:00", "10:00")
    ev(world, "dent-fri", "dentist", FRI, "09:00", "10:00")
    ev(world, "other-fri", "gym", FRI, "08:00", "09:00")
    say(world, "move the Friday dentist appointment to 3 pm")
    assert row(world, "dent-fri")["start_time"] == "15:00"
    assert row(world, "dent-thu")["start_time"] == "09:00" and row(world, "other-fri")["start_time"] == "08:00"


def test_a_different_title_on_the_named_day_is_not_the_dentist(world):
    ev(world, "dent-thu", "dentist", THU, "09:00", "10:00")
    ev(world, "gym-fri", "gym", FRI, "08:00", "09:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist appointment on Friday to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_two_events_that_both_agree_ask(world):
    ev(world, "a", "dentist", FRI, "09:00", "10:00")
    ev(world, "b", "dentist checkup", FRI, "11:00", "12:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist on Friday to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


# ---- refusals that stay ------------------------------------------------------------------------------------------------------------
def test_repeating_events_still_refuse(world):
    ev(world, "weekly", "standup", FRI, "09:00", "09:30", rrule="FREQ=WEEKLY")
    ev(world, "legacy", "yoga", FRI, "10:00", "11:00")
    world.con.execute("UPDATE events SET recurring='weekly' WHERE id='legacy'")
    ev(world, "ok", "dentist", FRI, "12:00", "13:00")
    world.con.commit()
    before = snapshot(world)
    for text in ("move the standup on Friday to 3 pm", "move the yoga on Friday to 3 pm"):
        _, out = say(world, text)
        assert out["spoken_summary"] == __import__("calendar_read").REPEATING_MOVE_LINE
        assert snapshot(world) == before
    assert not [e for e in world.log if e[0] == "receipt"]


@pytest.mark.parametrize("source", ["subscription", "google", "caldav", "microsoft", "ha"])
def test_a_provider_or_feed_event_refuses_even_when_not_flagged_read_only(world, source):
    ev(world, "p", "holiday", FRI, "10:00", "11:00", source=source)
    before = snapshot(world)
    _, out = say(world, "move the holiday on Friday to 3 pm")
    assert "change it there" in out["spoken_summary"]
    assert snapshot(world) == before and not [e for e in world.log if e[0] == "receipt"]


def test_a_read_only_import_refuses_but_an_ordinary_ics_file_import_stays_editable(world):
    """On main a file imported once (``source = 'ics'``, not read-only) is the member's own copy and stays editable
    (``calendar_read.PROVIDER_SOURCES`` leaves ``ics`` out on purpose); a read-only row, or one in a read-only calendar, refuses."""
    ev(world, "ro", "holiday", FRI, "10:00", "11:00", source="ics", ro=1)
    world.con.execute("INSERT INTO calendars (id, user_id, name, source, writable, created_at, updated_at) VALUES"
                      " ('cal-ro', ?, 'School feed', 'ics', 0, '2099-01-01', '2099-01-01')", (ANN,))
    ev(world, "incal", "concert", FRI, "14:00", "15:00", source="ics")
    world.con.execute("UPDATE events SET calendar_id='cal-ro' WHERE id='incal'")
    ev(world, "file", "picnic", FRI, "16:00", "17:00", source="ics")
    world.con.commit()
    before = snapshot(world)
    for text in ("move the holiday on Friday to 3 pm", "move the concert on Friday to 3 pm"):
        _, out = say(world, text)
        assert "can't change it" in out["spoken_summary"] or "change it there" in out["spoken_summary"]
    assert snapshot(world) == before
    say(world, "move the picnic on Friday to 3 pm")
    assert row(world, "file")["start_time"] == "15:00" and row(world, "file")["source"] == "ics"


@pytest.mark.parametrize("change", ["read_only = 1", "source = 'google'", "visibility = 'personal'", "timezone = 'Asia/Tokyo'",
                                    "duration = 90", "rrule = 'FREQ=DAILY'", "start_time = '08:00'"])
def test_a_row_that_changes_between_the_check_and_the_write_is_not_moved(world, monkeypatch, change):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    real = world.cal.spoken_move_event_record

    async def changed_first(*a, **k):
        world.con.execute(f"UPDATE events SET {change} WHERE id='e'")      # a concurrent edit after the check, before the write
        world.con.commit()
        return await real(*a, **k)

    monkeypatch.setattr(world.cal, "spoken_move_event_record", changed_first)
    _, out = say(world, "move the dentist to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert row(world, "e")["end_time"] == "10:00" and row(world, "e")["start_time"] in ("09:00", "08:00")
    assert not [e for e in world.log if e[0] == "receipt"]


def test_a_calendar_that_became_read_only_between_the_check_and_the_write_is_not_moved(world, monkeypatch):
    world.con.execute("INSERT INTO calendars (id, user_id, name, source, writable, created_at, updated_at) VALUES"
                      " ('cal-1', ?, 'Mine', 'local', 1, '2099-01-01', '2099-01-01')", (ANN,))
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    world.con.execute("UPDATE events SET calendar_id='cal-1' WHERE id='e'")
    world.con.commit()
    real = world.cal.spoken_move_event_record

    async def locked_first(*a, **k):
        world.con.execute("UPDATE calendars SET writable=0 WHERE id='cal-1'")
        world.con.commit()
        return await real(*a, **k)

    monkeypatch.setattr(world.cal, "spoken_move_event_record", locked_first)
    _, out = say(world, "move the dentist to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert row(world, "e")["start_time"] == "09:00"


def test_a_stale_card_cannot_hide_a_second_agreeing_event_in_the_store(world):
    ev(world, "a", "dentist", WED, "09:00", "10:00")
    card = dict(row(world, "a"))
    ev(world, "b", "dentist", WED, "13:00", "14:00")           # made after the card was built
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": WED, "events": [card]}}]}
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm", ctx)
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_a_time_match_on_a_differently_titled_event_does_not_beat_the_named_title(world):
    ev(world, "dent", "dentist", WED, "09:00", "10:00")
    ev(world, "gym", "gym", WED, "15:00", "16:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist at 3 pm to 4 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_two_agreeing_events_ask_even_when_one_scores_higher(world):
    ev(world, "a", "dentist", FRI, "09:00", "10:00")
    ev(world, "b", "dentist friday", FRI, "11:00", "12:00")      # the extra word would win a score tie-break
    before = snapshot(world)
    _, out = say(world, "move the dentist on Friday to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


@pytest.mark.parametrize("said", ["at 3", "at three", "3 o'clock", "at 3:00"])
def test_a_source_time_without_am_pm_picks_the_event_at_that_time(world, said):
    ev(world, "morning", "dentist", WED, "09:00", "10:00")
    ev(world, "afternoon", "dentist", WED, "15:00", "16:00")
    say(world, f"move the dentist {said} to 4 pm")
    assert row(world, "afternoon")["start_time"] == "16:00" and row(world, "morning")["start_time"] == "09:00"


@pytest.mark.parametrize("said", ["at 3", "at three", "3 o'clock", "at 25", "at noonish"])
def test_a_named_source_time_that_matches_nothing_or_cannot_be_read_asks(world, said):
    ev(world, "morning", "dentist", WED, "09:00", "10:00")
    before = snapshot(world)
    _, out = say(world, f"move the dentist {said} to 4 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_a_title_word_in_the_location_is_not_the_title(world):
    ev(world, "gym", "gym", WED, "09:00", "10:00")
    world.con.execute("UPDATE events SET location='dentist street' WHERE id='gym'")
    world.con.commit()
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


@pytest.mark.parametrize("title, moves", [("dentist", True), ("Dentists", True), ("dentist's check", True),
                                          ("dentistry open day", False), ("antidentist club", False)])
def test_a_title_word_matches_whole_words_with_a_plural_or_possessive(world, title, moves):
    ev(world, "e", title, WED, "09:00", "10:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm")
    if moves:
        assert row(world, "e")["start_time"] == "15:00"
    else:
        assert out["spoken_summary"] == "I need to know which event to move."
        assert snapshot(world) == before


def test_a_stale_card_whose_row_changed_since_writes_nothing(world):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    card = dict(row(world, "e"))
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": WED, "events": [card]}}]}
    world.con.execute("UPDATE events SET title='gym' WHERE id='e'")      # renamed after the card was built
    world.con.commit()
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm", ctx)
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_a_card_event_whose_owner_changed_since_is_asked_about_before_any_write(world, monkeypatch):
    """The card lists the event on ANOTHER day than the one the store is read for, so the card's copy is the candidate; its owner (Ann) is
    no longer the stored owner (Bob, household-visible). The owner re-check must answer with the ask, never reach the writer: without
    it the writer's own ``user_id`` guard would still write nothing but say "cannot move it from this account"."""
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    card = dict(row(world, "e"))
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": THU, "events": [card]}}]}
    world.con.execute("UPDATE events SET user_id=? WHERE id='e'", (sc.BOB,))
    world.con.commit()
    reached = []
    real = world.cal.spoken_move_event_record

    async def spy(*a, **k):
        reached.append(1)
        return await real(*a, **k)

    monkeypatch.setattr(world.cal, "spoken_move_event_record", spy)
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm", ctx)
    assert out["spoken_summary"] == "I need to know which event to move."
    assert not reached and snapshot(world) == before


@pytest.mark.parametrize("text", ["move the dentist appointment to next Friday at 3 pm", "move the dentist appointment to next Friday"])
def test_next_weekday_destination_asks_instead_of_picking(world, text):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    before = snapshot(world)
    intent, out = say(world, text)
    assert intent.query == world.sky.MOVE_DESTINATION_UNCLEAR
    assert out["spoken_summary"] == "Which day and time should I move it to?"
    assert snapshot(world) == before


def test_next_weekday_in_the_target_asks(world):
    ev(world, "e", "dentist", FRI, "09:00", "10:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist next Friday to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_a_one_letter_title_word_is_a_real_constraint(world):
    ev(world, "xr", "X ray", WED, "09:00", "10:00")
    ev(world, "ym", "Y meeting", WED, "11:00", "12:00")
    say(world, "move the X appointment to 3 pm")
    assert row(world, "xr")["start_time"] == "15:00" and row(world, "ym")["start_time"] == "11:00"


def test_a_one_letter_title_word_excludes_the_other_events(world):
    ev(world, "ym", "Y meeting", WED, "11:00", "12:00")
    before = snapshot(world)
    _, out = say(world, "move the X appointment to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


@pytest.mark.parametrize("said, title, day", [
    ("on 40 June", "dentist", WED),
    ("on the 40th", "dentist 40th", WED),                  # without the unclear handling the leftover word would match this title
    ("on 2099-13-45", "dentist", WED),
    ("this week", "dentist this week", WED),
    ("on Friday and Saturday", "dentist and saturday", FRI),
])
def test_a_source_date_that_cannot_be_read_asks(world, said, title, day):
    ev(world, "e", title, day, "09:00", "10:00")
    before = snapshot(world)
    _, out = say(world, f"move the dentist {said} to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_an_unreadable_source_time_cannot_match_a_title_that_holds_the_leftover_word(world):
    ev(world, "e", "dentist ish", WED, "12:00", "13:00")
    before = snapshot(world)
    _, out = say(world, "move the dentist at noonish to 4 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_an_event_renamed_between_the_check_and_the_write_is_not_moved(world, monkeypatch):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    real = world.cal.spoken_move_event_record

    async def renamed_first(*a, **k):
        world.con.execute("UPDATE events SET title='gym' WHERE id='e'")      # a concurrent edit after the check, before the write
        world.con.commit()
        return await real(*a, **k)

    monkeypatch.setattr(world.cal, "spoken_move_event_record", renamed_first)
    _, out = say(world, "move the dentist to 3 pm")
    assert out["spoken_summary"] == "I need to know which event to move."
    r = row(world, "e")
    assert (r["title"], r["start_time"], r["end_time"]) == ("gym", "09:00", "10:00")
    assert not [e for e in world.log if e[0] == "receipt"]


def test_a_title_with_a_number_word_prefix_is_not_read_as_a_time(world):
    ev(world, "e", "lunch at Tennessee grill", WED, "12:00", "13:00")
    say(world, "move lunch at Tennessee grill to 3 pm")
    assert row(world, "e")["start_time"] == "15:00"


def _last_sunday_of_march(year=2099):
    from datetime import timedelta
    d = date(year, 3, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def test_a_zoned_event_keeps_its_elapsed_length_across_a_dst_change(world):
    sun = _last_sunday_of_march()          # Europe/London springs forward at 01:00 UTC that day
    mon = date.fromordinal(sun.toordinal() + 1)
    ev(world, "m", "movie", sun.isoformat(), "00:30", "03:00", tz="Europe/London")      # 00:30 GMT -> 03:00 BST = 1.5 h elapsed
    assert row(world, "m")["end_at"] == f"{sun.isoformat()}T02:00:00Z"
    intent = world.sky.SkybridgeIntent("calendar", "update_time", target_text=f"movie on {sun.isoformat()}", start_date=mon)
    asyncio.run(world.sky._resolve_calendar_update_time(intent, ANN, world.pg, {"domain": "calendar"}))
    r = row(world, "m")
    assert (r["start_date"], r["start_time"], r["end_date"], r["end_time"]) == (mon.isoformat(), "00:30", mon.isoformat(), "02:00")
    assert (r["start_at"], r["end_at"]) == (f"{sun.isoformat()}T23:30:00Z", f"{mon.isoformat()}T01:00:00Z")      # still 1.5 h


def test_an_all_day_event_given_a_clock_time_asks(world):
    ev(world, "fair", "fair", WED, None, None, all_day=1)
    before = snapshot(world)
    _, out = say(world, "move the fair to 3 pm")
    assert out["spoken_summary"] == "Do you want it at a set time? For how long?"
    assert snapshot(world) == before and not [e for e in world.log if e[0] == "receipt"]


@pytest.mark.parametrize("text", ["move the dentist appointment to 25", "move the dentist appointment to 99:99"])
def test_an_unreadable_time_only_destination_asks(world, text):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    before = snapshot(world)
    intent, out = say(world, text)
    assert out["spoken_summary"] == "Which day and time should I move it to?"
    assert snapshot(world) == before


def test_an_event_that_moved_to_another_day_since_the_card_asks(world):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    card = dict(row(world, "e"))
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": WED, "events": [card]}}]}
    world.con.execute("UPDATE events SET start_date=?, end_date=? WHERE id='e'", (FRI, FRI))      # moved to Friday after the card was built
    world.con.commit()
    before = snapshot(world)
    _, out = say(world, "move the dentist to 3 pm", ctx)
    assert out["spoken_summary"] == "I need to know which event to move."
    assert snapshot(world) == before


def test_a_generic_meeting_word_is_not_a_title_constraint(world):
    ev(world, "e", "Project sync", WED, "15:00", "16:00")
    say(world, "move my 3pm meeting to 4pm")
    assert row(world, "e")["start_time"] == "16:00"


@pytest.mark.parametrize("target, title, moves", [("café catchup", "Café catchup", True), ("午餐", "午餐", True),
                                                  ("午餐", "dentist", False), ("café catchup", "dentist", False)])
def test_non_latin_and_accented_title_words_are_matched(world, target, title, moves):
    ev(world, "e", title, WED, "09:00", "10:00")
    before = snapshot(world)
    intent = world.sky.SkybridgeIntent("calendar", "update_time", target_text=target, target_time="15:00")
    out = asyncio.run(world.sky._resolve_calendar_update_time(intent, ANN, world.pg, {"domain": "calendar"}))
    if moves:
        assert row(world, "e")["start_time"] == "15:00"
    else:
        assert out["spoken_summary"] == "I need to know which event to move." and snapshot(world) == before


def test_a_symbol_only_target_asks_instead_of_matching_everything(world):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    before = snapshot(world)
    intent = world.sky.SkybridgeIntent("calendar", "update_time", target_text="🍽", target_time="15:00")
    out = asyncio.run(world.sky._resolve_calendar_update_time(intent, ANN, world.pg, {"domain": "calendar"}))
    assert out["spoken_summary"] == "I need to know which event to move." and snapshot(world) == before


def test_this_todays_weekday_means_today_not_next_week(world):
    ev(world, "e", "dentist", WED, "09:00", "10:00")
    intent, _out = say(world, "move the dentist appointment to 3 pm this Wednesday")
    assert intent.start_date == date(2099, 6, 10)
    r = row(world, "e")
    assert (r["start_date"], r["start_time"], r["end_time"]) == (WED, "15:00", "16:00")


def test_this_other_weekday_still_means_the_coming_one(world):
    intent = world.sky.classify_skybridge_intent("move the dentist appointment to 3 pm this Friday", {"domain": "calendar"})
    assert intent.start_date == date(2099, 6, 12)


def test_a_displayed_events_full_title_beats_the_weekday_reading(world):
    ev(world, "fl", "Friday lunch", THU, "12:00", "13:00")
    ev(world, "l", "lunch", FRI, "12:00", "13:00")
    card = dict(row(world, "fl"))
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": THU, "events": [card]}}]}
    say(world, "move Friday lunch to 3 pm", ctx)
    assert row(world, "fl")["start_time"] == "15:00" and row(world, "l")["start_time"] == "12:00"


def test_a_weekday_still_selects_the_day_when_no_displayed_event_is_titled_that_way(world):
    ev(world, "thu", "lunch", THU, "12:00", "13:00")
    ev(world, "fri", "lunch", FRI, "12:00", "13:00")
    say(world, "move Friday lunch to 3 pm")
    assert row(world, "fri")["start_time"] == "15:00" and row(world, "thu")["start_time"] == "12:00"


def test_a_displayed_events_full_title_with_a_clock_phrase_beats_the_time_reading(world):
    ev(world, "d8", "Dinner at 8", WED, "19:00", "20:00")
    ev(world, "morning", "Dinner", WED, "08:00", "09:00")
    card = dict(row(world, "d8"))
    ctx = {"intent": {"domain": "calendar"}, "cards": [{"content": {"source": "calendar_show", "start_date": WED, "events": [card]}}]}
    say(world, "move Dinner at 8 to 3 pm", ctx)
    assert row(world, "d8")["start_time"] == "15:00" and row(world, "morning")["start_time"] == "08:00"


def test_a_clock_phrase_still_selects_by_time_when_no_displayed_event_is_titled_that_way(world):
    ev(world, "eve", "Dinner", WED, "20:00", "21:00")
    ev(world, "morning", "Dinner", WED, "08:00", "09:00")
    say(world, "move Dinner at 8 to 3 pm")
    # 8 is 08:00 or 20:00: both Dinners agree, so Zoe asks and moves neither
    assert row(world, "eve")["start_time"] == "20:00" and row(world, "morning")["start_time"] == "08:00"
