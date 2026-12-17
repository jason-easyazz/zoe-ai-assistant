#!/bin/bash
# rolling voice landings: whenever nothing else is landing/chaining, land the lines in voice-pending.txt (one batch), then loop.
# After each batch a still-open PR goes back in the queue (landing_requeue_decision, landing_lib.sh), except:
#   - CONFLICTING -> needs-hand-merge.txt (parked, not retried)
#   - probe NOT PASS (rc 4): a speed-only fail is re-queued ONCE per (pr, head); anything else -> probe-failed.txt (parked)
#   - probe PASSED but not merged (rc 12: went BEHIND/DIRTY, or the CI wait ended) -> back at the FRONT of voice-pending.txt
#   - on a hold list (rc 10) -> dropped with one log line (autoland re-queues it once released)
#   - draft or unresolved/unreadable review threads (rc 6) -> moved to voice-waiting.txt with one log line; each cycle re-checks
#     the waiting PRs in the background and folds one back into the next batch once it is out of draft with zero unresolved threads
# ZOE_LANDING_ONCE=1 runs a single cycle (tests / dry runs).
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
cd "$LANDING_REPO" || exit 1
P=$LANDING_HOME; mkdir -p "$P/logs"
while true; do
  sleep "${ZOE_LANDING_LOOP_SLEEP:-90}"; while landing_others_busy || grep -qE '^[0-9]+$' "$P/chain-pending.txt" 2>/dev/null; do sleep 60; done
  # background: never delays this batch (ZOE_LANDING_ONCE - tests - runs it in line so a single cycle is deterministic)
  if [ -n "${ZOE_LANDING_ONCE:-}" ]; then landing_promote_waiting "$P/voice-waiting.txt" "$P/voice-promoted.txt"
  else landing_promote_waiting "$P/voice-waiting.txt" "$P/voice-promoted.txt" & fi
  # the batch, under the waiting lock (held only for these file moves): pending + PRs the promoter re-queued. A PR in the batch leaves
  # voice-waiting.txt: autoland skips waiting PRs, so a pending line for one is an explicit re-queue (relpr checks the threads first) -
  # it runs now, and if its threads are still open the lander's rc 6 puts it back in waiting. The pending file is not rewritten here.
  # the batch lock is held from the batch build until every batch PR has its next place (pending, waiting, parked or dropped):
  # autoland skips a PR of a running batch, so it cannot re-append one between the pending truncate and its rc 6 move to waiting.
  # queue-voice-batch.live marks "the batch file IS the running batch": made with the batch (under the pending lock), removed before
  # every unlock, so while the next batch is being built autoland never reads the previous batch as the running one.
  exec 6>"$P/voice-batch.lock"; flock 6; rm -f "$P/queue-voice-batch.live"
  ( flock -w 60 8 || exit 1
    # read AND empty voice-pending under its lock, so an autoland append lands either in this batch or in the next one, never lost
    ( flock -w 60 9 || exit 1
      cat "$P/queue-voice-front.txt" "$P/voice-pending.txt" "$P/voice-promoted.txt" 2>/dev/null | grep -E '^[0-9]+ ' | awk '!seen[$1]++' > "$P/queue-voice-batch.txt"
      : > "$P/voice-pending.txt"; : > "$P/queue-voice-front.txt"; : > "$P/queue-voice-batch.live" ) 9>"$P/voice-pending.txt.lock" || exit 1
    : > "$P/voice-promoted.txt"
    b=$(awk 'NF{printf "%s%s",(n++?"|":""),$1}' "$P/queue-voice-batch.txt")
    if [ -n "$b" ] && [ -s "$P/voice-waiting.txt" ]; then grep -vE "^($b) " "$P/voice-waiting.txt" > "$P/voice-waiting.txt.new"; mv -f "$P/voice-waiting.txt.new" "$P/voice-waiting.txt"; landing_waiting_bump "$P/voice-waiting.txt"; fi
  ) 8>"$P/voice-waiting.txt.lock" || { rm -f "$P/queue-voice-batch.live"; flock -u 6; continue; }   # lock not had in 60 s: skip this cycle rather than race the promoter
  [ -s "$P/queue-voice-batch.txt" ] || { rm -f "$P/queue-voice-batch.live"; flock -u 6; [ -n "${ZOE_LANDING_ONCE:-}" ] && exit 0; sleep 300; continue; }
  bash "$LANDING_DIR/land_queue.sh" "$P/queue-voice-batch.txt"   # voice-pending (and any front left over) were emptied with the batch read
  while read -r pr rest; do [ -z "$pr" ] && continue; case "$(gh pr view "$pr" --json state --jq .state 2>/dev/null)" in MERGED|CLOSED) continue;; esac
    if [ "$(gh pr view "$pr" --json mergeable --jq .mergeable 2>/dev/null)" = CONFLICTING ]; then echo "$pr $rest" >> "$P/needs-hand-merge.txt"; echo "[$(date '+%F %T')] voice-loop #$pr PARKED: conflicting, needs a hand merge (needs-hand-merge.txt) - not retried" >> "$LANDING_LOG"; continue; fi
    rc=$(awk -v p="$pr" '$1==p{r=$2} END{print r}' "$P/last-results.txt" 2>/dev/null)
    case "$(landing_requeue_decision "$pr" "$rc")" in
      park-probe-failed) echo "$pr $rest" >> "$P/probe-failed.txt"; echo "[$(date '+%F %T')] voice-loop #$pr PARKED: probe NOT PASS and not retryable (probe-failed.txt) - not retried" >> "$LANDING_LOG";;
      retry-once) echo "[$(date '+%F %T')] voice-loop #$pr speed-only probe fail - ONE automatic re-queue" >> "$LANDING_LOG"; echo "$pr $rest" >> "$P/voice-pending.txt";;
      requeue-front) echo "[$(date '+%F %T')] voice-loop #$pr probe passed but not merged - re-queued at the FRONT" >> "$LANDING_LOG"; echo "$pr $rest" >> "$P/queue-voice-front.txt";;
      drop) :;;
      drop-waiting) if landing_waiting_add "$P/voice-waiting.txt" "$pr $rest"; then
          echo "[$(date '+%F %T')] voice-loop #$pr draft or unresolved review thread(s) - dropped from the voice queue to voice-waiting.txt (re-queued once answered)" >> "$LANDING_LOG"
        else   # waiting lock not had: it must still have a next place - back in the queue (one more lander run beats a stranded PR)
          echo "$pr $rest" >> "$P/voice-pending.txt"; echo "[$(date '+%F %T')] voice-loop #$pr rc 6 but voice-waiting.txt was locked - re-queued instead" >> "$LANDING_LOG"
        fi;;
      drop-held) echo "[$(date '+%F %T')] voice-loop #$pr on a hold list - dropped from the voice queue (autoland re-queues it once released)" >> "$LANDING_LOG";;
      *) echo "$pr $rest" >> "$P/voice-pending.txt";;
    esac
  done < "$P/queue-voice-batch.txt"
  rm -f "$P/queue-voice-batch.live"; flock -u 6   # every batch PR now has its next place
  # the front re-queues go ahead of everything (in batch order); lines autoland appended meanwhile follow. The batch dedupes on the PR number
  # (first line wins). The rewrite holds voice-pending's lock, which autoland's append also takes, so no append is lost.
  if [ -s "$P/queue-voice-front.txt" ]; then
    # lock not had: the front file is LEFT in place; the next batch build reads it first (never an unlocked write to pending)
    ( flock -w "${LANDING_PENDING_LOCK_S:-60}" 9 || exit 1
      cat "$P/queue-voice-front.txt" "$P/voice-pending.txt" > "$P/voice-pending.txt.new" && mv -f "$P/voice-pending.txt.new" "$P/voice-pending.txt" \
        && : > "$P/queue-voice-front.txt"
    ) 9>"$P/voice-pending.txt.lock"
  fi
  [ -n "${ZOE_LANDING_ONCE:-}" ] && exit 0
done
