#!/bin/bash
# night_window.sh - the 12B night window, and its last safety net.
#
#   scripts/night/night_window.sh --dry-run        the arithmetic for every lever combination, which fits TODAY, the plan; changes nothing
#   scripts/night/night_window.sh                  the window (the timer runs it at 02:00, the pre-sleep phase first, Zoe sleeps ~02:20; hard cap 95 min; over by 03:55)
#   scripts/night/night_window.sh --trial          12B-only measurement: K1-K5 on the 12B and on the 4B at 32k, then restore
#   scripts/night/night_window.sh --rehearse-after the stages after the wake, awake, by hand (stops no household service)
#   scripts/night/night_window.sh --restore-only   put everything back (idempotent)
#
# It stops zoe-data, the router, Kokoro and the 4B brain for the length of the window and ALWAYS wakes them again, brain first. Read
# docs/knowledge/night-window.md first. The work is in night_window.py (tested with every service command shimmed); this wrapper adds the
# last net: if the driver is killed hard, the marker file it leaves behind makes this script run --restore-only on the way out.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
NIGHT=${NIGHT_DIR:-$HOME/.zoe/night-window}
PY=${NIGHT_PY:-$HOME/.zoe/venvs/zoe-data-py312/bin/python}
MARKER="$NIGHT/WINDOW_OPEN"

export PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 ANONYMIZED_TELEMETRY=False DO_NOT_TRACK=1 ORT_DISABLE_TELEMETRY=1

restore() {
  if [ -e "$MARKER" ]; then
    echo "[night_window] the window marker is still present: waking everything" >&2
    "$PY" "$HERE/night_window.py" --restore-only
  fi
}
case " $* " in
  *" --restore-only "*|*" --dry-run "*|*" --summary "*|*" --stop-own-stages "*|*" --rehearse-after "*) ;;          # these never need the net (an after-wake rehearsal stops nothing, so it must never run a restore either; a dry run, a summary and the stage stop net stop/start no household service; restore-only IS the net)
  *) trap restore EXIT; trap 'exit 130' INT; trap 'exit 143' TERM ;;
esac

# A deploy holds this lock across "is the night idle?" and its zoe-data restart (.github/workflows/deploy.yml, "Restart zoe-data"). Taking it here for an instant, before the
# driver does anything, means a night that starts in that gap waits for the restart to finish (seconds) instead of having zoe-data restarted inside its first stage. Only the
# invocations that START night work wait; the restore, the summary, a dry run and the stage stop net never do. FAIL CLOSED (review on #2778): night work never starts while the
# lock is held. It waits up to 15 minutes (the deploy holds it for one check and one restart; a dead holder frees it, flock is released with the process), then REFUSES: nothing
# is started. For the pre-sleep phase that is a skipped backup slot (exit 75, ExecStartPre=-); for the night itself the driver writes a refused report (exit 2) and the
# timer's 03:05 / 03:15 retry slots try again.
START_LOCK="$NIGHT/start.lock"
case " $* " in
  *" --restore-only "*|*" --dry-run "*|*" --summary "*|*" --stop-own-stages "*) ;;
  *) mkdir -p "$NIGHT" 2>/dev/null
     if ! flock -w "${NIGHT_START_LOCK_WAIT_S:-900}" "$START_LOCK" true 2>/dev/null; then
       why="the start lock ($START_LOCK) was not free after ${NIGHT_START_LOCK_WAIT_S:-900}s (a deploy is restarting zoe-data, or the lock file cannot be opened)"
       echo "[night_window] REFUSED: $why; nothing was started" >&2
       trap - EXIT
       # The driver is called ONLY to write the refusal down (an ordinary refused night report, so the 03:05 / 03:15 retry slots see a refused night and try again; without
       # it the retries would find no report and the night would be lost). --refuse-start starts nothing: no stage, no fallback, no pre-sleep unit.
       "$PY" "$HERE/night_window.py" "$@" --refuse-start "$why"
       rc=$?
       [ "$rc" = 0 ] && rc=75
       exit "$rc"
     fi ;;
esac

"$PY" "$HERE/night_window.py" "$@"
exit $?
