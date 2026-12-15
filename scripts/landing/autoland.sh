#!/bin/bash
# autoland.sh: overnight auto-lander. Every ~10 min, for every OPEN, non-draft PR not on the hold list:
#   - voice-path diff (voice_gate_check --scope-only) -> make sure it is in the voice queue (4-field format)
#   - otherwise -> one docs_merge_chain pass (which holds on threads/checks and merges when green)
# Pauses only while night_busy.sh deploy says so (02:45 until the 12B window has finished). Stops at STOP_AT (default 12:00 next day).
# Starts no chain pass while a voice lander holds the voice hold (landing_lib.sh), so nothing overtakes a probed voice PR.
# Hold lists: $ZOE_LANDING_HOME/coord/hold.txt and chain-hold.txt (landing_is_held). ZOE_LANDING_ONCE=1 = a single pass.
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
C=$LANDING_HOME/coord
P=$LANDING_HOME
STOP_AT=${STOP_AT:-$(date -d 'tomorrow 12:00' +%s)}
quiet(){ bash "$LANDING_DIR/night_busy.sh" deploy; }   # 2026-10-19: measured night window, not a fixed blackout
log(){ echo "[$(date '+%F %T')] autoland $*" >> "$LANDING_LOG"; }
cd "$LANDING_REPO" || exit 1   # gh needs a repo cwd (cutover starts this from anywhere)
mkdir -p "$C" "$P/logs"; touch "$C/hold.txt"
while [ "$(date +%s)" -lt "$STOP_AT" ]; do
  while quiet; do sleep 300; done
  bash "$LANDING_DIR/tidy_daily.sh" --apply </dev/null >/dev/null 2>&1 &   # once a day: stray branches backed up then deleted, stale drafts listed (owner 2026-12-05)
  for row in $(gh pr list --state open --limit 40 --json number,isDraft,headRefName --jq '.[] | select(.isDraft==false) | "\(.number):\(.headRefName)"'); do
    pr=${row%%:*}; br=${row#*:}
    landing_is_held "$pr" && continue
    landing_head_parked "$pr" && continue   # parked by the voice loop for THIS head: a push is the only way back in
    quiet && break
    gh pr view "$pr" --json files --jq '.files[].path' > "$C/files-$pr.txt" 2>/dev/null || continue
    scope=$(cd "$LANDING_REPO" && python3 scripts/maintenance/voice_gate_check.py --scope-only --changed-files-from "$C/files-$pr.txt" 2>&1 | grep -o 'scope: [A-Z]*' | awk '{print $2}')
    if [ "$scope" = VOICE ]; then
      # open or unreadable review threads: not queued (the lander would only exit 6 and be dropped); next pass re-checks.
      # One log line per waiting episode so watchd sees it ("unresolved review thread") without a line every pass. The key is
      # (pr, head, state): unreadable -> a real count, or a count change, logs again; a clear check (0) ends the episode, so a
      # thread opened later on the same head logs again too.
      n=$(landing_unresolved_count "$pr") || n=unreadable
      if [ "$n" != 0 ]; then
        key="$pr:$(gh pr view "$pr" --json headRefOid --jq '.headRefOid[0:12]' 2>/dev/null):$n"
        grep -qxF "$key" "$P/thread-skip-logged.txt" 2>/dev/null || { echo "$key" >> "$P/thread-skip-logged.txt"
          log "#$pr voice-path has $n unresolved review thread(s) - not queued until answered"; }
        continue
      fi
      sed -i "/^$pr:/d" "$P/thread-skip-logged.txt" 2>/dev/null || true
      grep -qE "^$pr " "$P/voice-pending.txt" 2>/dev/null || { echo "$pr $LANDING_WORKTREES/land-$pr $br pr$pr" >> "$P/voice-pending.txt"; log "#$pr voice-path -> queued for the voice loop"; }
      continue
    fi
    exec 9>"$C/docs-chain.lock"; flock 9
    while landing_running land_voice_pr.sh land_queue.sh docs_merge_chain.sh; do sleep 5; done
    while landing_voice_hold_active >/dev/null; do sleep 30; done   # a probed voice PR is landing (bounded: a stale hold clears itself)
    quiet || bash "$LANDING_DIR/docs_merge_chain.sh" "$pr" >> "$LANDING_LOG" 2>&1
    flock -u 9
    grep -qE '^[0-9]+ ' "$P/voice-pending.txt" 2>/dev/null && sleep 240
  done
  [ -n "${ZOE_LANDING_ONCE:-}" ] && break
  sleep 600
done
log "stopped (STOP_AT reached or single pass done)"
