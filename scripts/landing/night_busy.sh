#!/bin/bash
# night_busy.sh voice|voice-deadline|deploy|test|deadline -> exit 0 when that kind of work must PAUSE now, 1 when it may run.
# Replaces the fixed 01:50-04:55 blackout (owner, 2026-10-19: "doesn't the night brain only take like 15 minutes").
# The window is ONE orchestrator since 2026-11-09: it starts 02:00 (+<=2 min jitter; 02:30 until the router-train stage, 2026-12-01), runs the backup and the memory export, sleeps Zoe ~02:20,
# re-passes the pendant audio, runs the 12B jobs, trains the router on the GPU if time allows, and is over by 03:55. (Measured 10-12..10-18, before the fold: started 02:50 and FINISHED 02:52-03:10.)
#   voice : a voice landing holds the brain-window lock up to ~45 min, and the window REFUSES (a lost night) if it is
#           held when it sleeps Zoe -> no voice landing STARTS from 01:55 until tonight's window has finished; the unit-active check pauses the WHOLE flow (start to last stage,
#           the replay is a stage inside it since 2026-12-01) and releases the moment the unit goes inactive; the fixed 04:00-04:55 slot (the replay owns the single voice-gate
#           artifact) is held only on a night the unit did not finish.
#   deploy: a deploy restarts zoe-data, which collides with the backup/export it runs first and the window's stops -> pause 01:55 until it has finished.
#   test  : RAM -> pause while the night window or the backup is running.
# `night_busy.sh deadline` prints the epoch second a voice lander must be GONE by (see below).
# Test hook: ZOE_LANDING_NOW_EPOCH pretends "now" (the clock is otherwise `date`); ZOE_LANDING_HOME/voice-day-ok is the day gate (today's date, or `always`).
# One-night override (2026-11-28): $LANDING_HOME/night-skip holding a date lifts the "never ran tonight" fall-backs for ONE night - see skip_night.
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
kind=${1:-deploy}
now=$(landing_now); hm=$(date -d "@$now" +%H%M); today=$(date -d "@$now" +%F)
# FAIL CLOSED: a unit is idle ONLY when systemd says so (`inactive` / `failed`). An empty answer, a bus error or any other word (activating, deactivating,
# reloading, ...) counts as BUSY - an unreadable night unit must never release a lander or a deploy into a running flow.
active(){ s=$(systemctl --user is-active "$1" 2>/dev/null); [ "$s" != inactive ] && [ "$s" != failed ]; }
# Has tonight's window finished SUCCESSFULLY? (its last exit is after 01:55 today and it exited 0). 2026-10-26: a REFUSED
# window (exit 2, e.g. "a voice-PR landing is running") used to count as finished and released every lander - so the night
# stays paused until the 03:30 fallback, leaving room for a re-run.
# skip_night: 0 only when $LANDING_HOME/night-skip, ends trimmed, is exactly YYYY-MM-DD and equals TODAY, AND
# zoe-night-window.timer reads `inactive` (the window really is cancelled tonight). The file is written after midnight for that
# same night (`date +%F > .../night-skip`), so it holds that day's date; yesterday's, tomorrow's or junk does nothing, and an
# armed (or unreadable) timer makes the file ignored everywhere - the normal fall-backs and deadline apply, so a lander can
# never be released into a window that is still going to run. For the owner when tonight's window is CANCELLED: landers/deploys
# then run through 01:55-03:30, so the night costs its 12B jobs and backup. Deliberately NO `always` token: a standing skip
# would silently lose every 12B night.
# It never lifts: an ACTIVE zoe-night-window.service, an active zoe-voice-regression.service, the backup pause for `test`,
# the daytime voice gate (voice-day-ok), the lander's household-quiet gate, or the 04:00-04:55 slot held for the nightly replay when the night unit did not run it.
skip_night(){
  local f; f=$(sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$LANDING_HOME/night-skip" 2>/dev/null)
  [[ $f =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && [ "$f" = "$today" ] || return 1
  [ "$(systemctl --user is-active zoe-night-window.timer 2>/dev/null)" = inactive ]
}
finished_tonight(){
  t=$(systemctl --user show zoe-night-window.service -p ExecMainExitTimestamp --value 2>/dev/null)
  rc=$(systemctl --user show zoe-night-window.service -p ExecMainStatus --value 2>/dev/null)
  [ -n "$t" ] && [ "${rc:-1}" = 0 ] && [ "$(date -d "$t" +%s 2>/dev/null || echo 0)" -ge "$(date -d "$today 01:55" +%s)" ]
}
# 2026-10-27 (moved 2026-11-09 and again 2026-12-01 with the window's start): the next 01:50 - ten minutes before the window's 02:00 start (+<=2 min jitter; the backup and export it runs first, then the stops ~02:20) - never later than tomorrow's.
# A lander that started at 01:20, or sat 30 min on CI with the probe lock held, used to straddle the window's stops and made the window refuse
# (2026-10-26, a lost 12B night). The window's busy check pgreps `land_voice_pr.sh` and probes /tmp/zoe-brain-window.lock,
# so BOTH must be gone by this instant.
# `night_busy.sh voice-deadline` (review on #2778): the voice answer AND the deadline from ONE clock reading. Exit code as `voice`; when voice may run (exit 1) it also
# prints the deadline. A lander that asked `voice` and then `deadline` in two calls could be told "may run" at 01:54:59 and get TOMORROW's 01:50 a second later (the roll at
# 01:55), i.e. ~24 hours of budget across tonight's window. One reading cannot disagree with itself: "may run" before 01:55 always comes with today's 01:50.
deadline_of_now(){
  local d
  d=$(date -d "$today 01:50" +%s); [ "$now" -ge "$(date -d "$today 01:55" +%s)" ] && d=$(date -d "$(date -d "$today +1 day" +%F) 01:50" +%s)
  skip_night && d=$(date -d "$(date -d "$today +1 day" +%F) 01:50" +%s)
  echo "$d"
}
if [ "$kind" = voice-deadline ]; then
  kind=voice
  trap 'rc=$?; [ "$rc" = 1 ] && deadline_of_now; exit $rc' EXIT
fi
if [ "$kind" = deadline ]; then
  # The deadline rolls to tomorrow only when the voice PAUSE (01:55) has begun: between 01:50 and 01:55 `voice` still says "may run", and a lander asking then must get
  # today's (already past) 01:50, i.e. no budget, never ~24 hours.
  # a night lifted by night-skip (today's date, timer inactive) has no 01:50 deadline: the next real one, tomorrow's (one hop)
  deadline_of_now; exit 0
fi
active zoe-night-window.service && exit 0
case "$kind" in
  voice)
    # 2026-10-28: the nightly replay (zoe-voice-regression.service, a night-flow stage after the restore) owns the single voice-gate artifact; its quiet-box wait can push it past 04:55 when landings
    # resume, and an overwrite between a lander's probe and the deploy's read gets that deploy refused. Busy while it is activating or active.
    active zoe-voice-regression.service && exit 0
    # 2026-10-20: a voice landing STOPS Kokoro for ~15 min (the probe) - Zoe goes silent. Never while the household is awake.
    # Owner may lift the daytime pause: $LANDING_HOME/voice-day-ok containing today's date (YYYY-MM-DD) lifts it for one day, or the
    # exact token `always` (whitespace-trimmed; owner 2026-11-07) lifts it as a standing mode. Neither touches the night window,
    # the 01:55 pre-window pause, the 04:00-04:55 replay slot, or the lander's own household-quiet gate.
    dayok=$(tr -d '[:space:]' < "$LANDING_HOME/voice-day-ok" 2>/dev/null)
    if [ "$hm" -ge 0700 ] && [ "$hm" -lt 2200 ] && [ "$dayok" != "$today" ] && [ "$dayok" != always ]; then exit 0; fi
    if [ "$hm" -ge 0155 ] && [ "$hm" -lt 0400 ]; then
      finished_tonight && exit 1
      skip_night && exit 1
      # never ran tonight (box was busy/refused?) - stay paused until 03:30 at the latest, then let work resume
      [ "$hm" -lt 0330 ] && exit 0 || exit 1
    fi
    # The 04:00-04:55 replay slot is held ONLY when the night unit did not run tonight's replay (it is a stage INSIDE the unit now, and the unit-active check above
    # already pauses for the whole flow, start to last stage, then releases the moment the unit goes inactive). A unit that finished tonight (exit 0, after 01:55) ran
    # it, so the clock holds nothing; a night that never ran, was skipped or failed keeps the old slot for the old regression-service path.
    if [ "$hm" -ge 0400 ] && [ "$hm" -le 0455 ]; then finished_tonight && exit 1; exit 0; fi
    exit 1 ;;
  deploy)
    if [ "$hm" -ge 0155 ] && [ "$hm" -lt 0400 ]; then
      finished_tonight && exit 1
      skip_night && exit 1
      [ "$hm" -lt 0330 ] && exit 0 || exit 1
    fi
    exit 1 ;;
  test)
    active zoe-backup.service && exit 0
    exit 1 ;;
esac
exit 1
