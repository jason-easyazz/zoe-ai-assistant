"""scripts/landing/night_busy.sh - the pause windows, the voice-day-ok date gate and the lander deadline.

The script's contract is its EXIT CODE: 0 = this kind of work must PAUSE now, 1 = it may run. Clock injected via
ZOE_LANDING_NOW_EPOCH, systemd faked on PATH, TZ pinned UTC (GitHub runners are UTC; the Jetson is not).
"""
import pytest

from tests.unit.landing_fakes import NEEDS_TOOLS, Rig, epoch

pytestmark = [pytest.mark.ci_safe, NEEDS_TOOLS]

DAY = "2026-10-29"
PAUSE, RUN = 0, 1


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def busy(rig, kind, hhmm, day=DAY, **extra):
    return rig.run("night_busy.sh", kind, ZOE_LANDING_NOW_EPOCH=str(epoch(day, hhmm)), **extra).returncode


def day_ok(rig, value):
    (rig.home / "voice-day-ok").write_text(value + "\n")


# ---- voice: the daytime pause and the owner's one-day lift ------------------------------------------------------

@pytest.mark.parametrize("hhmm", ["07:00", "12:00", "21:59"])
def test_voice_paused_by_day_without_ok(rig, hhmm):
    assert busy(rig, "voice", hhmm) == PAUSE


@pytest.mark.parametrize("hhmm", ["07:00", "12:00", "21:59"])
def test_voice_day_ok_for_today_lifts_the_daytime_pause(rig, hhmm):
    day_ok(rig, DAY)
    assert busy(rig, "voice", hhmm) == RUN


def test_voice_day_ok_for_another_date_does_not_lift_it(rig):
    day_ok(rig, "2026-10-28")
    assert busy(rig, "voice", "12:00") == PAUSE


def test_voice_day_ok_is_exact_date_not_prefix(rig):
    day_ok(rig, "2026-10-2")
    assert busy(rig, "voice", "12:00") == PAUSE


@pytest.mark.parametrize("hhmm", ["06:59", "22:00", "23:30", "00:30", "01:54"])
def test_voice_runs_in_the_evening_and_early_morning_slots(rig, hhmm):
    assert busy(rig, "voice", hhmm) == RUN


def test_voice_day_ok_does_not_open_the_night_window(rig):
    day_ok(rig, DAY)
    assert busy(rig, "voice", "02:30") == PAUSE


@pytest.mark.parametrize("hhmm", ["07:00", "12:00", "21:59"])
@pytest.mark.parametrize("value", ["always", "  always \t"])
def test_voice_day_ok_always_lifts_the_daytime_pause_standing(rig, hhmm, value):
    day_ok(rig, value)
    assert busy(rig, "voice", hhmm) == RUN


@pytest.mark.parametrize("value", ["", "Always", "always-not", "alway", "never"])
def test_voice_day_ok_not_exactly_always_stays_paused(rig, value):
    day_ok(rig, value)
    assert busy(rig, "voice", "12:00") == PAUSE


def test_voice_day_ok_always_still_pauses_while_the_window_is_active(rig):
    day_ok(rig, "always")
    assert busy(rig, "voice", "12:00", FAKE_ACTIVE="zoe-night-window.service") == PAUSE


@pytest.mark.parametrize("hhmm", ["01:55", "02:30", "04:00", "04:30"])
def test_voice_day_ok_always_does_not_open_night_slots(rig, hhmm):
    day_ok(rig, "always")
    assert busy(rig, "voice", hhmm) == PAUSE


def test_voice_day_ok_always_still_pauses_for_the_regression_service(rig):
    day_ok(rig, "always")
    assert busy(rig, "voice", "12:00", FAKE_ACTIVE="zoe-voice-regression.service") == PAUSE


# ---- voice: the night window ------------------------------------------------------------------------------------

@pytest.mark.parametrize("hhmm", ["01:55", "02:30", "02:50", "03:29"])
def test_voice_paused_from_0155_until_the_fallback_when_window_never_ran(rig, hhmm):
    assert busy(rig, "voice", hhmm) == PAUSE


def test_voice_fallback_releases_at_0330_if_window_never_finished(rig):
    assert busy(rig, "voice", "03:30") == RUN
    assert busy(rig, "voice", "03:59") == RUN


def test_voice_released_early_when_tonights_window_finished_ok(rig):
    kw = dict(FAKE_NW_EXIT_TS=f"Thu {DAY} 02:58:00 UTC", FAKE_NW_STATUS="0")
    assert busy(rig, "voice", "03:10", **kw) == RUN


def test_voice_stays_paused_when_the_window_was_REFUSED(rig):
    # 2026-10-26: a refused window (exit 2) used to count as finished and released every lander
    kw = dict(FAKE_NW_EXIT_TS=f"Thu {DAY} 02:51:00 UTC", FAKE_NW_STATUS="2")
    assert busy(rig, "voice", "03:10", **kw) == PAUSE


def test_voice_stays_paused_when_the_last_exit_was_yesterday(rig):
    kw = dict(FAKE_NW_EXIT_TS="Wed 2026-10-28 02:58:00 UTC", FAKE_NW_STATUS="0")
    assert busy(rig, "voice", "03:10", **kw) == PAUSE


def test_voice_paused_while_the_window_is_running(rig):
    assert busy(rig, "voice", "23:00", FAKE_ACTIVE="zoe-night-window.service") == PAUSE


@pytest.mark.parametrize("hhmm", ["04:00", "04:30", "04:55"])
def test_voice_paused_while_the_nightly_regression_owns_the_artifact_slot(rig, hhmm):
    assert busy(rig, "voice", hhmm) == PAUSE


# ---- the pause follows the night FLOW, not the clock (2026-12-01: the replay is a stage inside the unit) ---------------
# Negative controls run while writing these (each failed, then the code was restored): the `active zoe-night-window.service`
# check removed (the active-at-05:20 and the replay-stage tests fail); the finished-tonight release removed from the
# 04:00-04:55 slot (the released-at-04:20 test fails).

@pytest.mark.parametrize("kind", ["voice", "deploy", "test"])
def test_a_lander_or_deploy_is_paused_while_the_unit_runs_to_its_last_stage_at_0520(rig, kind):
    assert busy(rig, kind, "05:20", FAKE_ACTIVE="zoe-night-window.service") == PAUSE


@pytest.mark.parametrize("kind", ["voice", "deploy"])
def test_unit_inactive_after_a_finished_flow_releases_at_once_not_at_a_clock_time(rig, kind):
    kw = dict(FAKE_NW_EXIT_TS=f"Thu {DAY} 04:10:00 UTC", FAKE_NW_STATUS="0")
    assert busy(rig, kind, "04:20", **kw) == RUN
    assert busy(rig, kind, "04:20", FAKE_ACTIVE="zoe-night-window.service", **kw) == PAUSE


def test_the_slot_is_still_held_when_the_unit_did_not_finish_tonight(rig):
    # the old regression-service path: no flow ran the replay, so the clock keeps the slot
    assert busy(rig, "voice", "04:20") == PAUSE
    assert busy(rig, "voice", "04:20", FAKE_NW_EXIT_TS=f"Thu {DAY} 03:00:00 UTC", FAKE_NW_STATUS="1") == PAUSE
    assert busy(rig, "voice", "04:20", FAKE_NW_EXIT_TS="Wed 2026-10-28 04:10:00 UTC", FAKE_NW_STATUS="0") == PAUSE


@pytest.mark.parametrize("kind", ["voice", "deploy"])
def test_a_lander_asking_during_the_replay_stage_is_refused(rig, kind):
    # the replay stage runs INSIDE the unit: only the unit-active check stands between it and a lander (the deploy kind
    # has no regression-service check at all), and the stage's own service is active beside it
    assert busy(rig, kind, "04:20", FAKE_ACTIVE="zoe-night-window.service") == PAUSE
    assert busy(rig, kind, "04:20", FAKE_ACTIVE="zoe-night-window.service zoe-voice-regression.service") == PAUSE


def test_night_skip_lifts_nothing_of_the_flow_pauses(rig):
    night_skip(rig, NIGHT)
    for kind in ("voice", "deploy"):
        assert busy(rig, kind, "05:20", day=NIGHT, FAKE_ACTIVE="zoe-night-window.service") == PAUSE
    assert busy(rig, "voice", "04:20", day=NIGHT, FAKE_ACTIVE="zoe-voice-regression.service") == PAUSE
    assert busy(rig, "voice", "04:20", day=NIGHT) == PAUSE            # no finished unit: the slot, as before


def test_voice_resumes_after_0455(rig):
    assert busy(rig, "voice", "04:56") == RUN


def test_voice_paused_while_the_regression_service_is_active(rig):
    assert busy(rig, "voice", "05:30", FAKE_ACTIVE="zoe-voice-regression.service") == PAUSE


# ---- deploy / test ----------------------------------------------------------------------------------------------

def test_deploy_windows(rig):
    assert busy(rig, "deploy", "01:54") == RUN
    assert busy(rig, "deploy", "01:55") == PAUSE
    assert busy(rig, "deploy", "03:29") == PAUSE
    assert busy(rig, "deploy", "03:30") == RUN
    assert busy(rig, "deploy", "12:00") == RUN


def test_deploy_released_when_window_finished_ok(rig):
    kw = dict(FAKE_NW_EXIT_TS=f"Thu {DAY} 02:55:00 UTC", FAKE_NW_STATUS="0")
    assert busy(rig, "deploy", "03:00", **kw) == RUN
    assert busy(rig, "deploy", "03:00", FAKE_NW_EXIT_TS=f"Thu {DAY} 02:55:00 UTC", FAKE_NW_STATUS="2") == PAUSE


def test_test_kind_pauses_for_backup_and_window_only(rig):
    assert busy(rig, "test", "12:00") == RUN
    assert busy(rig, "test", "12:00", FAKE_ACTIVE="zoe-backup.service") == PAUSE
    assert busy(rig, "test", "12:00", FAKE_ACTIVE="zoe-night-window.service") == PAUSE


# ---- deadline ---------------------------------------------------------------------------------------------------

def deadline(rig, hhmm, day=DAY):
    r = rig.run("night_busy.sh", "deadline", ZOE_LANDING_NOW_EPOCH=str(epoch(day, hhmm)))
    assert r.returncode == 0, r.stderr
    return int(r.stdout.strip())


def test_deadline_is_the_next_0150(rig):
    # ten minutes before the window's 02:00 start (it was 02:20 while the window started at 02:30)
    assert deadline(rig, "12:00") == epoch("2026-10-30", "01:50")
    assert deadline(rig, "23:59") == epoch("2026-10-30", "01:50")
    assert deadline(rig, "00:05") == epoch(DAY, "01:50")
    assert deadline(rig, "01:20") == epoch(DAY, "01:50")


def test_deadline_rolls_to_tomorrow_only_when_the_voice_pause_begins_at_0155(rig):
    assert deadline(rig, "01:49") == epoch(DAY, "01:50")
    assert deadline(rig, "01:54") == epoch(DAY, "01:50")
    assert deadline(rig, "01:55") == epoch("2026-10-30", "01:50")


def test_a_lander_asking_between_0150_and_0155_gets_no_budget_not_24_hours(rig):
    # `voice` still says "may run" until 01:55, so the deadline must not already be tomorrow's: it stays today's 01:50 (already past)
    assert busy(rig, "voice", "01:52") == RUN
    now = epoch(DAY, "01:52")
    assert deadline(rig, "01:52") - now < 0


def test_deadline_crosses_month_end(rig):
    assert deadline(rig, "12:00", day="2026-10-31") == epoch("2026-11-01", "01:50")


def test_deadline_ignores_an_active_night_window(rig):
    # `deadline` answers before the busy checks - a lander computing its deadline must always get a number
    r = rig.run("night_busy.sh", "deadline", ZOE_LANDING_NOW_EPOCH=str(epoch(DAY, "02:55")),
                FAKE_ACTIVE="zoe-night-window.service")
    assert r.returncode == 0 and r.stdout.strip() == str(epoch("2026-10-30", "01:50"))


# ---- night-skip: the owner's one-night lift of the "never ran tonight" fall-backs (2026-11-28) -------------------
# Honoured only when the file is exactly today's date AND zoe-night-window.timer reads `inactive` (the fake answers
# `inactive` for any unit not in FAKE_ACTIVE). Negative controls run while writing these (each failed, then the code was
# restored): `skip_night` made always-false (the lift tests fail), the timer check removed (the armed-timer tests fail),
# the date compared with tomorrow instead of today (the today/future tests fail), the deadline hop removed (the deadline
# test fails), the date regex removed (the inner-space test fails), and the active-window check removed (the
# window-active test fails).

NIGHT = "2026-10-29"
ARMED = {"FAKE_ACTIVE": "zoe-night-window.timer"}


def night_skip(rig, value):
    (rig.home / "night-skip").write_text(value)


@pytest.mark.parametrize("value", [NIGHT, NIGHT + "\n", f"  {NIGHT} \t\n"])
@pytest.mark.parametrize("kind,hhmm", [("voice", "02:00"), ("voice", "02:30"), ("voice", "03:00"),
                                       ("deploy", "01:55"), ("deploy", "02:30"), ("deploy", "03:00")])
def test_night_skip_for_today_lifts_the_fallback_pause(rig, kind, hhmm, value):
    night_skip(rig, value)
    assert busy(rig, kind, hhmm, day=NIGHT) == RUN


@pytest.mark.parametrize("value", ["2026-10-28", "2026-10-30", "2026-10-2", "2026 -10-29", "2026-10- 29",
                                   f"\n{NIGHT}\n{NIGHT}", "always", "yes", ""])
@pytest.mark.parametrize("kind,hhmm", [("voice", "02:00"), ("voice", "03:00"), ("deploy", "02:30")])
def test_night_skip_other_dates_or_junk_keep_the_pause(rig, kind, hhmm, value):
    night_skip(rig, value)
    assert busy(rig, kind, hhmm, day=NIGHT) == PAUSE


@pytest.mark.parametrize("kind,hhmm", [("voice", "02:00"), ("voice", "03:00"), ("deploy", "02:30")])
def test_night_skip_is_ignored_while_the_window_timer_is_armed(rig, kind, hhmm):
    night_skip(rig, NIGHT)
    assert busy(rig, kind, hhmm, day=NIGHT, **ARMED) == PAUSE


@pytest.mark.parametrize("kind", ["voice", "deploy", "test"])
def test_night_skip_never_overrides_a_running_window(rig, kind):
    night_skip(rig, NIGHT)
    assert busy(rig, kind, "02:40", day=NIGHT, FAKE_ACTIVE="zoe-night-window.service") == PAUSE


def test_night_skip_does_not_lift_the_backup_pause_for_tests(rig):
    night_skip(rig, NIGHT)
    assert busy(rig, "test", "02:40", day=NIGHT, FAKE_ACTIVE="zoe-backup.service") == PAUSE


@pytest.mark.parametrize("hhmm", ["07:00", "12:00", "21:59"])
def test_night_skip_never_affects_daytime_voice(rig, hhmm):
    night_skip(rig, NIGHT)
    assert busy(rig, "voice", hhmm, day=NIGHT) == PAUSE
    day_ok(rig, NIGHT)
    assert busy(rig, "voice", hhmm, day=NIGHT) == RUN


@pytest.mark.parametrize("hhmm", ["04:00", "04:30", "04:55"])
def test_night_skip_never_lifts_the_replay_slot(rig, hhmm):
    night_skip(rig, NIGHT)
    assert busy(rig, "voice", hhmm, day=NIGHT) == PAUSE


def test_night_skip_for_today_hops_the_deadline_once(rig):
    night_skip(rig, NIGHT)
    assert deadline(rig, "01:00", day=NIGHT) == epoch("2026-10-30", "01:50")
    assert deadline(rig, "12:00", day=NIGHT) == epoch("2026-10-30", "01:50")   # already tomorrow's: no second hop


def test_night_skip_deadline_unchanged_when_timer_armed(rig):
    night_skip(rig, NIGHT)
    r = rig.run("night_busy.sh", "deadline", ZOE_LANDING_NOW_EPOCH=str(epoch(NIGHT, "01:00")), **ARMED)
    assert int(r.stdout.strip()) == epoch(NIGHT, "01:50")


@pytest.mark.parametrize("value", ["2026-10-28", "2026-10-30"])
def test_night_skip_yesterday_or_future_leaves_the_deadline_alone(rig, value):
    night_skip(rig, value)
    assert deadline(rig, "01:00", day=NIGHT) == epoch(NIGHT, "01:50")
    assert deadline(rig, "22:00", day="2026-10-28") == epoch(NIGHT, "01:50")   # a file for tomorrow skips nothing tonight


# ---- fail closed: an unreadable night unit is BUSY (2026-12-01 review) ------------------------------------------
# Negative control run while writing: `active()` made fail-open again (idle unless active/activating/deactivating) - the
# unreadable-state tests fail; restored.

@pytest.mark.parametrize("kind,hhmm", [("voice", "12:00"), ("deploy", "12:00"), ("test", "12:00"), ("voice", "04:20"), ("deploy", "05:20")])
@pytest.mark.parametrize("text", ["", "reloading", "garbage"])
def test_an_unreadable_or_odd_night_unit_state_is_busy_never_idle(rig, kind, hhmm, text):
    day_ok(rig, "always")
    kw = dict(FAKE_STATE_UNIT="zoe-night-window.service", FAKE_STATE_TEXT=text)
    assert busy(rig, kind, hhmm, **kw) == PAUSE


@pytest.mark.parametrize("text", ["inactive", "failed"])
def test_only_inactive_or_failed_counts_as_idle(rig, text):
    day_ok(rig, "always")
    assert busy(rig, "deploy", "12:00", FAKE_STATE_UNIT="zoe-night-window.service", FAKE_STATE_TEXT=text) == RUN


# ---- voice-deadline: the voice answer and the deadline from ONE clock reading (review on #2778) ------------------

def voice_deadline(rig, hhmm, day=DAY, sec=0, **extra):
    r = rig.run("night_busy.sh", "voice-deadline", ZOE_LANDING_NOW_EPOCH=str(epoch(day, hhmm, sec)), **extra)
    return r.returncode, r.stdout.strip()


def test_voice_deadline_answers_like_voice_and_adds_the_deadline_only_when_voice_may_run(rig):
    assert voice_deadline(rig, "23:30") == (RUN, str(epoch("2026-10-30", "01:50")))
    assert voice_deadline(rig, "00:30") == (RUN, str(epoch(DAY, "01:50")))
    assert voice_deadline(rig, "01:55") == (PAUSE, "")                       # paused: no number, the lander does not start
    assert voice_deadline(rig, "12:00") == (PAUSE, "")                       # the daytime pause, no lift
    for hhmm in ("06:59", "12:00", "01:54", "01:55", "02:30", "04:30"):      # same exit code as `voice`, every slot
        assert voice_deadline(rig, hhmm)[0] == busy(rig, "voice", hhmm), hhmm


def test_a_may_run_before_0155_never_comes_with_tomorrows_deadline(rig):
    """The last second before the pause: voice still says "may run", and the deadline from the SAME reading is today's 01:50 (already past = no budget), never ~24 hours."""
    rc, out = voice_deadline(rig, "01:54", sec=59)
    assert rc == RUN and int(out) == epoch(DAY, "01:50") and int(out) < epoch(DAY, "01:54", 59)
    rc, out = voice_deadline(rig, "01:49", sec=59)
    assert rc == RUN and int(out) == epoch(DAY, "01:50")


def _ticking_date(rig, start: int, step: int):
    """A `date` first on PATH whose bare `+%s` (the landing clock) starts at `start` and jumps `step` seconds on every read; every other use is the real date."""
    real = __import__("shutil").which("date")
    counter = rig.tmp / "clock-reads"
    counter.write_text("0")
    shim = rig.bin / "date"
    shim.write_text(f'#!/bin/bash\nif [ "$#" = 1 ] && [ "$1" = "+%s" ]; then n=$(cat "{counter}"); echo $(( {start} + n * {step} )); echo $(( n + 1 )) > "{counter}"; exit 0; fi\n'
                    f'exec {real} "$@"\n')
    shim.chmod(0o755)
    return counter


def test_the_0149_59_to_0155_crossing_one_call_reads_the_clock_once_and_two_calls_disagree(rig):
    """The crossing itself, with a clock that moves between reads (01:49:59, then 01:55:00). ONE `voice-deadline` call: may run, today's 01:50, the clock read once.
    Control - the old two calls on the same moving clock: `voice` says may run, then `deadline` answers TOMORROW's 01:50 (the ~24 h budget this fix removes)."""
    start = epoch(DAY, "01:49", 59)
    counter = _ticking_date(rig, start, 301)
    r = rig.run("night_busy.sh", "voice-deadline")
    assert (r.returncode, r.stdout.strip()) == (RUN, str(epoch(DAY, "01:50"))) and counter.read_text().strip() == "1"
    counter.write_text("0")
    assert rig.run("night_busy.sh", "voice").returncode == RUN
    assert int(rig.run("night_busy.sh", "deadline").stdout) == epoch("2026-10-30", "01:50")
    (rig.bin / "date").unlink()


def test_the_voice_lander_takes_its_gate_and_its_deadline_from_one_call_and_fails_closed():
    import re
    from tests.unit.landing_fakes import LANDING
    src = (LANDING / "land_voice_pr.sh").read_text()
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert code.count('DEADLINE=$(bash "$LANDING_DIR/night_busy.sh" voice-deadline)') == 1
    assert not re.search(r'night_busy\.sh"? deadline', code) and code.count("DEADLINE=") == 1, "the deadline is never computed by a second call"
    first = next(ln for ln in code.splitlines() if "night_busy.sh" in ln)
    assert "voice-deadline" in first and "exit 9" in first, "the one call is still the first night gate"
    assert '[[ $DEADLINE =~ ^[0-9]+$ ]] ||' in code
