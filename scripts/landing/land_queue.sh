#!/bin/bash
# land_queue.sh <queue-file>: sequential voice landings (one probe at a time); each line "pr worktree branch title".
# Records each lander's real exit code in $ZOE_LANDING_HOME/last-results.txt ("<pr> <rc>", rewritten per run) so the voice loop
# (after_voice_more.sh) can tell a speed-only probe fail from everything else. A held PR (hold lists) is skipped without a lander.
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
cd "$LANDING_REPO" || exit 1   # gh needs a repo cwd (sig: "failed to run git: not a git repository")
log(){ echo "[$(date '+%F %T')] queue $*"; }
RESULTS="$LANDING_HOME/last-results.txt"; : > "$RESULTS"
# 2026-12-06 batched voice check (landing_batch.sh): with 2+ eligible PRs ONE combined probe covers them all (bisecting on a fail); the per-PR landers below
# then bind that evidence to each PR's own head and merge as always. ZOE_LANDING_BATCH_PROBE=0 or a queue of one = exactly the loop below, no batch code runs.
BATCHED=0; landing_batch_prepare "$1" && BATCHED=1
# 2026-10-26: check the night pause HERE, before spawning a lander. The night window refuses if a land_voice_pr.sh process is
# alive at the instant it looks - even the few-second invocation that would itself exit 9 on the pause cost a whole 12B night.
while read -r pr wt br title; do
  [ -z "$pr" ] && continue
  if landing_is_held "$pr"; then log "#$pr on a hold list - not spawning a lander"; echo "$pr 10" >> "$RESULTS"; continue; fi
  if landing_head_parked "$pr"; then log "#$pr head is parked (probe-failed-heads.txt) - not spawning a lander"; echo "$pr 11" >> "$RESULTS"; continue; fi
  if bash "$LANDING_DIR/night_busy.sh" voice; then log "#$pr night pause - not spawning a lander"; echo "$pr 9" >> "$RESULTS"; continue; fi
  if [ -n "${BATCH_RC[$pr]:-}" ]; then log "#$pr batch verdict rc=${BATCH_RC[$pr]} (no lander run)"; echo "$pr ${BATCH_RC[$pr]}" >> "$RESULTS"; continue; fi
  log "=== #$pr"
  out=$(ZOE_LANDING_BATCH_EVIDENCE="${BATCH_EVID[$pr]:-}" bash "$LANDING_DIR/land_voice_pr.sh" "$pr" "$wt" "$br" "$title" </dev/null 2>&1); rc=$?
  printf '%s\n' "$out" | tail -6 | cut -c1-170
  echo "$pr $rc" >> "$RESULTS"
  log "#$pr rc=$rc -> $(gh pr view "$pr" --json state --jq .state)"
done < "$1"
[ "$BATCHED" = 1 ] && landing_batch_cleanup
log "QUEUE DONE"
