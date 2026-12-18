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
      # a PR the voice loop dropped on rc 6 (draft / open review threads) waits in voice-waiting.txt; the voice loop re-queues it
      # once answered, so autoland must not put it straight back (that was the 2026-12-15 spin). Anything else: queued as on main.
      # While a voice batch runs (the loop holds voice-batch.lock until every batch PR has its next place), that batch's PRs are left
      # for the next autoland pass; any other voice PR is queued as on main (only a batch PR can be moved to waiting by this batch).
      # The waiting check and the append hold voice-pending's lock, which the loop also takes to read+empty and to rewrite pending,
      # so an append is never lost; lock not had in 10 s: left for the next pass.
      # Order: voice-pending's lock FIRST. The loop writes queue-voice-batch.txt and empties pending under that same lock, so the
      # batch file read here is never a stale one from before a build (if the build is waiting on this lock, an append here is
      # simply read into that batch).
      ( flock -w 10 9 || exit 0
        # lock held AND the live marker: the batch file is the running batch (during a build it is the previous one - not used)
        if ! flock -n 6 && [ -e "$P/queue-voice-batch.live" ]; then grep -qE "^$pr " "$P/queue-voice-batch.txt" 2>/dev/null && exit 0; fi
        grep -qE "^$pr " "$P/voice-waiting.txt" 2>/dev/null && exit 0
        grep -qE "^$pr " "$P/voice-pending.txt" 2>/dev/null || { echo "$pr $LANDING_WORKTREES/land-$pr $br pr$pr" >> "$P/voice-pending.txt"; log "#$pr voice-path -> queued for the voice loop"; }
      ) 6>"$P/voice-batch.lock" 9>"$P/voice-pending.txt.lock"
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
