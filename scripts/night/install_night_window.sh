#!/bin/bash
# install_night_window.sh - the OPERATOR installs (and removes) the night window. Nothing else does.
#
#   scripts/night/install_night_window.sh --dry-run     print every step; change nothing
#   scripts/night/install_night_window.sh               snapshot every replaced timer's state, copy the units, daemon-reload, disable the replaced timers, enable the window timers
#   scripts/night/install_night_window.sh --check       what is installed / enabled right now (read-only)
#   scripts/night/install_night_window.sh --uninstall   disable + remove the units, put every replaced timer back to its snapshot state (verified; INCOMPLETE + exit 1 otherwise)
#   scripts/night/install_night_window.sh --with-router-recover [--dry-run]   the ROUTER SELF-TRAINING SWITCH-ON step: add the drop-in
#                                                       zoe-night-window.service.d/50-router-recover.conf (the router stop net) to the installed night unit, daemon-reload
#
# The router stop net is NOT part of a plain install: the base unit carries nothing router-related. --with-router-recover adds it when self-training is switched on, and
# NOTHING removes it when the flag is later switched off (an operator turns the flag off after a bad night, and an interrupted swap must still heal); --uninstall of the whole
# night window removes it with the unit it belongs to.
#
# It also switches OFF zoe-backup.timer, zoe-memory-export.timer and the four timers the post stages replaced (voice regression, Serena pre-gate restart, off-box
# backup, backup verify): the flow starts those services itself - one orchestrator for the night; their .service units stay. --uninstall restores each to its snapshot.
# It only ADDS zoe-night-window.service / .timer to ~/.config/systemd/user and flips zoe-dreaming.timer; it edits no existing unit file and no drop-in.
# Why dreaming is disabled: the window runs zoe-nightly-dreaming itself (on the 12B, and on the 4B afterwards if the 12B could not), so a second run at 02:32
# would double the work and race the window for the model. --keep-dreaming-timer installs the window beside it anyway (not recommended).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
SRC="$HERE/systemd"
DST="${NIGHT_UNIT_DIR:-$HOME/.config/systemd/user}"
STATE_DIR="${NIGHT_DIR:-$HOME/.zoe/night-window}"
STATE="$STATE_DIR/INSTALLED"
SYSTEMCTL="${NIGHT_SYSTEMCTL:-systemctl}"
DRY=0; MODE=install; KEEP_DREAMING=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --uninstall) MODE=uninstall ;;
    --check) MODE=check ;;
    --keep-dreaming-timer) KEEP_DREAMING=1 ;;
    --with-router-recover) MODE=router-recover ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown argument: $a" >&2; exit 2 ;;
  esac
done
ROUTER_DROPIN_DIR=zoe-night-window.service.d
ROUTER_DROPIN=50-router-recover.conf
UNITS=(zoe-night-window.service zoe-night-window.timer zoe-night-window-restore-retry.service zoe-night-window-restore-retry.timer zoe-night-presleep-catchup.service zoe-night-presleep-catchup.timer)

do_it() { if [ "$DRY" = 1 ]; then echo "DRY-RUN: $*"; else "$@"; fi; }
ctl() { if [ "$DRY" = 1 ]; then echo "DRY-RUN: systemctl --user $*"; else "$SYSTEMCTL" --user "$@"; fi; }
say() { echo "[install_night_window] $*"; }

check() {
  local f u
  say "units in $DST:"
  for u in "${UNITS[@]}"; do [ -e "$DST/$u" ] && echo "  installed  $u" || echo "  missing    $u"; done
  [ -e "$DST/$ROUTER_DROPIN_DIR/$ROUTER_DROPIN" ] && echo "  installed  $ROUTER_DROPIN_DIR/$ROUTER_DROPIN (router stop net)" || echo "  absent     $ROUTER_DROPIN_DIR/$ROUTER_DROPIN (router stop net: added by --with-router-recover at self-training switch-on)"
  for u in zoe-night-window.timer zoe-night-presleep-catchup.timer zoe-dreaming.timer zoe-backup.timer zoe-memory-export.timer; do
    printf '  %-28s enabled=%s active=%s\n' "$u" "$("$SYSTEMCTL" --user is-enabled "$u" 2>/dev/null || true)" "$("$SYSTEMCTL" --user is-active "$u" 2>/dev/null || true)"
  done
  [ -e "$STATE" ] && { say "install record ($STATE):"; sed 's/^/  /' "$STATE"; } || say "no install record ($STATE)"
  "$SYSTEMCTL" --user list-timers --no-pager 2>/dev/null | grep -E 'night-window|dreaming|NEXT' || true
}

# THE SNAPSHOT ($STATE) is the rollback truth. Every timer the night flow replaces is recorded (enabled/disabled AND active/inactive) BEFORE anything is disabled,
# written atomically (temp file, rename). An existing snapshot is NEVER overwritten - the first one is the truth (a re-run after a failed install, or a reinstall, sees
# timers this tool already switched off); a timer it does not list yet is appended, read live, still before any disable. A failed install keeps the snapshot, puts back
# what THIS run switched off, prints INCOMPLETE and exits 1; re-running it is safe. --uninstall restores each timer to ITS OWN recorded state, verifies it, and removes
# the snapshot only when every timer is verified back; otherwise it keeps the snapshot, prints INCOMPLETE and exits 1, and a retry works.
REPLACED_TIMERS=(zoe-backup.timer zoe-memory-export.timer zoe-dreaming.timer zoe-voice-regression.timer zoe-serena-pregate-restart.timer zoe-offbox-backup.timer zoe-backup-verify.timer)
snap_get() { if [ -e "$STATE" ]; then sed -n "s/^$1=//p" "$STATE" | head -1; fi; }
# the recorded enablement of a timer; a snapshot from an older installer named the dreaming timer's record dreaming_timer_was
rec_was() { local v; v=$(snap_get "${1}_was"); if [ -z "$v" ] && [ "$1" = zoe-dreaming.timer ]; then v=$(snap_get dreaming_timer_was); fi; printf '%s' "$v"; }
timer_enabled() { "$SYSTEMCTL" --user is-enabled "$1" 2>/dev/null || true; }
timer_active() { "$SYSTEMCTL" --user is-active "$1" 2>/dev/null || true; }
incomplete() { say "INCOMPLETE: $* - the snapshot $STATE is kept; fix the cause and re-run this command"; exit 1; }

# Take (or complete) the snapshot. Never rewrites a recorded value.
snapshot() {
  local t add="" was act
  for t in "${REPLACED_TIMERS[@]}"; do
    [ -n "$(snap_get "${t}_was")" ] && continue
    was=""
    [ "$t" = zoe-dreaming.timer ] && was=$(snap_get dreaming_timer_was)      # a snapshot from an older installer named it so
    [ -n "$was" ] || was=$(timer_enabled "$t")
    act=$(timer_active "$t")
    add+="${t}_was=${was:-unknown}"$'\n'"${t}_active=${act:-unknown}"$'\n'
    if [ "$t" = zoe-dreaming.timer ] && [ -z "$(snap_get dreaming_timer_was)" ]; then add+="dreaming_timer_was=${was:-unknown}"$'\n'; fi
  done
  if [ "$DRY" = 1 ]; then
    if [ -e "$STATE" ]; then echo "DRY-RUN: would keep the snapshot $STATE${add:+ and append: $(printf '%s' "$add" | tr '\n' ' ')}"
    else echo "DRY-RUN: would write the snapshot $STATE: $(printf '%s' "$add" | tr '\n' ' ')"; fi
    return 0
  fi
  mkdir -p "$STATE_DIR" || { say "INCOMPLETE: could not create $STATE_DIR - nothing was disabled"; exit 1; }
  [ -e "$STATE" ] || add="installed=$(date -Iseconds)"$'\n'"dreaming_timer_left_enabled=$KEEP_DREAMING"$'\n'"$add"
  [ -n "$add" ] || return 0
  local tmp="$STATE.tmp.$$"
  if { if [ -e "$STATE" ]; then cat "$STATE"; fi; printf '%s' "$add"; } > "$tmp" && mv -f "$tmp" "$STATE"; then return 0; fi
  rm -f "${tmp:?}"
  say "INCOMPLETE: could not write the snapshot $STATE - nothing was disabled"; exit 1
}

DISABLED_TIMERS=""      # the timers THIS run switched off: a failed install puts them back, so the box keeps its old nightly schedule until a re-run succeeds
STOPPED_TIMERS=""       # the running-but-not-enabled timers THIS run stopped: a failed install starts them again
rollback_failed() {
  local t
  for t in $STOPPED_TIMERS; do
    ctl start "$t" || say "WARNING: could not start $t again: run  systemctl --user start $t"
  done
  for t in $DISABLED_TIMERS; do
    ctl enable --now "$t" || say "WARNING: could not re-enable $t: run  systemctl --user enable --now $t  (it is in the snapshot; --uninstall also restores it)"
  done
}
# The NEW timers THIS run switched on (review on #2778): a failed install switches them off again BEFORE it puts the old ones back, so a half-finished install never
# leaves the new night timers running beside the old nightly schedule. A timer that was already enabled before this run (a re-install over a working one) is not
# in the list and is left as it was. A timer is listed BEFORE its enable is tried: `enable --now` can enable it and then fail to start it.
ENABLED_TIMERS=""
enable_new() {
  local t=$1
  [ "$(timer_enabled "$t")" = enabled ] || ENABLED_TIMERS="$ENABLED_TIMERS $t"
  ctl enable --now "$t"
}
rollback_enabled() {
  local t
  for t in $ENABLED_TIMERS; do
    ctl disable --now "$t" || say "WARNING: could not switch $t off again: run  systemctl --user disable --now $t  (it would run beside the old nightly timers)"
  done
}
fail_install() { say "$*: switching off what this run switched on, putting back what it switched off"; rollback_enabled; rollback_failed; incomplete "install did not finish ($*)"; }

install() {
  local missing=0 f
  for f in "$HERE/night_window.sh" "$HERE/night_window.py" "$HERE/jobs/night_digest.py" "${UNITS[@]/#/$SRC/}"; do
    [ -e "$f" ] || { echo "MISSING $f" >&2; missing=1; }
  done
  [ "$missing" = 0 ] || exit 1
  [ -x "$HERE/night_window.sh" ] || { echo "$HERE/night_window.sh is not executable" >&2; exit 1; }
  local parked="$HOME/.config/systemd/user/llama-server-12b-deepbrain.service.disabled"
  [ -e "$parked" ] || echo "WARNING: the parked 12B unit $parked is missing: every window will refuse (it generates the 12B command from that file)" >&2
  [ -e "$HOME/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf" ] || echo "WARNING: the 12B QAT model file is missing" >&2
  [ -x "${NIGHT_PY:-$HOME/.zoe/venvs/zoe-data-py312/bin/python}" ] || echo "WARNING: the zoe-data py312 venv is missing: night_window.sh will not start" >&2
  sudo -n true 2>/dev/null || echo "WARNING: passwordless sudo is not available: the window cannot compact RAM and will refuse whenever RAM is fragmented (docs/knowledge/night-window.md)" >&2
  snapshot                                                  # FIRST: before any copy, reload or disable
  do_it mkdir -p "$DST" || fail_install "could not create $DST"
  for u in "${UNITS[@]}"; do do_it cp "$SRC/$u" "$DST/$u" || fail_install "could not copy $u"; done
  ctl daemon-reload || fail_install "daemon-reload failed"
  # the window now runs the backup, the memory export and dreaming itself, and the post stages start the replaced services: their own timers would run them twice
  local t was_t
  for t in "${REPLACED_TIMERS[@]}"; do
    if [ "$t" = zoe-dreaming.timer ] && [ "$KEEP_DREAMING" = 1 ]; then continue; fi
    was_t=$(snap_get "${t}_was")
    if [ "$DRY" = 1 ] && [ -z "$was_t" ]; then was_t=$(timer_enabled "$t"); fi
    if [ "$was_t" != enabled ]; then
      # Not enabled but RUNNING (started by hand, or enabled only for this boot): it would still fire beside the night flow (review on #2778). Stop it; the snapshot
      # recorded it as active, so --uninstall starts it again. A failed install starts it again too.
      if [ "$(timer_active "$t")" = active ]; then
        say "stopping $t: it is running without being enabled, and the night flow runs its job itself (run --uninstall to undo)"
        STOPPED_TIMERS="$STOPPED_TIMERS $t"
        ctl stop "$t" || fail_install "could not stop $t (it would run beside the night flow)"
      fi
      continue
    fi
    say "disabling $t: the night flow runs its job itself (run --uninstall to undo)"
    # listed (before the try: a disable can stop the timer and then fail) only when it is enabled NOW: on a re-install it is already off, this run changes nothing about
    # it, and a failure later in this run must not switch it back on beside night timers that an earlier install left running
    if [ "$DRY" = 1 ] || [ "$(timer_enabled "$t")" = enabled ]; then DISABLED_TIMERS="$DISABLED_TIMERS $t"; fi
    ctl disable --now "$t" || fail_install "could not disable $t (it would run beside the night flow)"
  done
  enable_new zoe-night-presleep-catchup.timer || fail_install "could not enable zoe-night-presleep-catchup.timer"
  enable_new zoe-night-window-restore-retry.timer || fail_install "could not enable zoe-night-window-restore-retry.timer"
  enable_new zoe-night-window.timer || fail_install "could not enable zoe-night-window.timer"
  say "done. Next: $HERE/night_window.sh --dry-run   (the arithmetic for tonight), then  systemctl --user list-timers | grep night"
}

# The self-training switch-on step: the router stop net, as a drop-in on the INSTALLED night unit. Never removed by a flag-off (see the header); only --uninstall removes it.
router_recover() {
  [ -e "$SRC/$ROUTER_DROPIN_DIR/$ROUTER_DROPIN" ] || { echo "MISSING $SRC/$ROUTER_DROPIN_DIR/$ROUTER_DROPIN" >&2; exit 1; }
  [ -e "$DST/zoe-night-window.service" ] || { echo "zoe-night-window.service is not installed in $DST: install the night window first ($0)" >&2; exit 1; }
  say "adding the router stop net $ROUTER_DROPIN_DIR/$ROUTER_DROPIN (it stays when ZOE_ROUTER_SELFTRAIN is later switched off: an interrupted swap must still heal)"
  do_it mkdir -p "$DST/$ROUTER_DROPIN_DIR"
  do_it cp "$SRC/$ROUTER_DROPIN_DIR/$ROUTER_DROPIN" "$DST/$ROUTER_DROPIN_DIR/$ROUTER_DROPIN"
  ctl daemon-reload
  say "done. Check:  systemctl --user cat zoe-night-window.service | grep recover-if-marked"
}

# Put one timer back to its recorded state and verify it. Prints nothing on success; prints the reason on failure.
restore_timer() {
  local t=$1 want act now_e now_a next
  want=$(rec_was "$t"); act=$(snap_get "${t}_active")
  case "$want" in
    enabled)
      if [ "$act" = inactive ]; then ctl enable "$t" >/dev/null 2>&1 || { echo "enable failed"; return 0; }       # recorded enabled but not running: enable only
      else ctl enable --now "$t" >/dev/null 2>&1 || { echo "enable --now failed"; return 0; }; fi ;;              # an enabled timer normally runs (active, or not recorded)
    disabled)
      now_e=$(timer_enabled "$t"); now_a=$(timer_active "$t")
      if [ "$now_e" = enabled ] || { [ "$act" = inactive ] && [ "$now_a" = active ]; }; then ctl disable --now "$t" >/dev/null 2>&1 || { echo "disable failed"; return 0; }; fi
      # recorded running without being enabled (the install stopped it): start it again
      if [ "$act" = active ] && [ "$(timer_active "$t")" != active ]; then ctl start "$t" >/dev/null 2>&1 || { echo "start failed"; return 0; }; fi ;;
    *) return 0 ;;                                          # static / masked / not-found / unknown: this tool never changed it, nothing to restore
  esac
  [ "$DRY" = 1 ] && return 0
  now_e=$(timer_enabled "$t")
  [ "$now_e" = "$want" ] || { echo "is-enabled says '${now_e}', recorded '$want'"; return 0; }
  if [ "$act" = active ] || [ "$act" = inactive ]; then
    now_a=$(timer_active "$t")
    [ "$now_a" = "$act" ] || { echo "is-active says '${now_a}', recorded '$act'"; return 0; }
  fi
  if [ "$want" = enabled ] && [ "$act" = active ]; then                     # an enabled timer that was running before must have a next run again
    next=$("$SYSTEMCTL" --user show -p NextElapseUSecRealtime --value "$t" 2>/dev/null || true)
    case "$next" in ""|n/a|0) echo "no next run (NextElapseUSecRealtime '${next}')"; return 0 ;; esac
  fi
  return 0
}

uninstall() {
  ctl disable --now zoe-night-window.timer || true
  ctl disable --now zoe-night-window-restore-retry.timer || true
  ctl disable --now zoe-night-presleep-catchup.timer || true
  for u in "${UNITS[@]}"; do do_it rm -f "${DST:?}/$u"; done
  # the router stop net goes with the unit it belongs to (a flag-off never removes it; removing the whole night window does)
  do_it rm -f "${DST:?}/${ROUTER_DROPIN_DIR:?}/${ROUTER_DROPIN:?}"
  if [ "$DRY" = 1 ]; then echo "DRY-RUN: rmdir $DST/$ROUTER_DROPIN_DIR (if empty)"; else rmdir "${DST:?}/${ROUTER_DROPIN_DIR:?}" 2>/dev/null || true; fi
  ctl daemon-reload || true
  if [ ! -e "$STATE" ]; then
    say "no snapshot ($STATE): no timer was changed by this tool's install, none restored"
    say "done. If a window was running, '$HERE/night_window.sh --restore-only' wakes whatever it stopped."
    return 0
  fi
  local t why bad=""
  for t in "${REPLACED_TIMERS[@]}"; do
    [ -n "$(rec_was "$t")" ] || continue
    why=$(restore_timer "$t")
    if [ -n "$why" ]; then say "NOT restored: $t ($why)"; bad="$bad $t"
    else say "$t back to its recorded state ($(rec_was "$t"), $(snap_get "${t}_active"))"; fi
  done
  [ -z "$bad" ] || incomplete "uninstall could not restore or verify:$bad"
  do_it rm -f "${STATE:?}"
  say "done. If a window was running, '$HERE/night_window.sh --restore-only' wakes whatever it stopped."
}

case "$MODE" in check) check ;; install) install ;; uninstall) uninstall ;; router-recover) router_recover ;; esac
