#!/bin/bash
# landing_batch.sh - the BATCHED VOICE CHECK (2026-12-06), sourced by landing_lib.sh -> land_queue.sh. docs/knowledge/landing-tooling.md "Batched voice check".
#
# Probing is the slow, single-lane part of a voice landing (a 20-30 min replay with Kokoro silent). When the voice batch holds 2+ PRs this probes ONCE:
#   1. every PR is pre-checked (hold list, parked head, open, non-draft, no unresolved threads, validate not already red, not CONFLICTING);
#   2. a temp worktree is cut from current origin/main and each PR head is merged in queue order; a PR that does not merge cleanly is skipped (rc 5 =
#      re-queued) - the rest go on;
#   3. land_voice_pr.sh runs in PROBE-ONLY mode on the combined commit (so every landing safety is the lander's own: night gate, panel-quiet, brain lock, test
#      lane, household-quiet, Kokoro order, deadline);
#   4. PASS: each member gets batch evidence (batch_evidence.py write) and then lands through the NORMAL per-PR lander, which binds that evidence to the PR's
#      then-current head (own history + voice-free tree diff against the probed prefix tree) and arms `--match-head-commit` exactly as today: a later push
#      cannot merge unprobed. FAIL: bisect - halves are re-probed on their own combined trees, down to single PRs; a single PR that fails is filed under its OWN
#      head as rc 4 (the voice loop then retries a speed-only fail once, or parks it, exactly as for a solo probe).
# A queue of one, ZOE_LANDING_BATCH_PROBE=0, or a lander override that cannot batch = today's path unchanged.
#   ZOE_LANDING_BATCH_PROBE   1 (default) / 0 = off          (plain shell variable, not a ZOE_ flag) LANDING_BATCH_MAX  members per combined probe (default 6; the rest probe in later sets)
#   LANDING_BATCH_LANDER  TEST ONLY: the script run in probe-only mode (default land_voice_pr.sh)
LANDING_BATCH_DIR=$LANDING_HOME/batch-evidence
declare -gA BATCH_RC=() BATCH_EVID=()   # per PR: the exit code to record without running a lander / the batch evidence file to hand the lander

landing_batch_enabled(){ [ "${ZOE_LANDING_BATCH_PROBE:-1}" != 0 ]; }
_blog(){ echo "[$(date '+%F %T')] queue batch $*"; }

# _batch_eligible <pr>: prints "<head>" and returns 0 when the PR may join a batch; otherwise logs why and returns 1 (it then goes through the normal lander,
# which reports its own exit code - the batch never decides a PR's fate except by probing it).
_batch_eligible(){
  local pr=$1 v st draft head mg unres
  landing_is_held "$pr" && { _blog "#$pr on a hold list - not batched" >&2; return 1; }
  landing_head_parked "$pr" && { _blog "#$pr head parked - not batched" >&2; return 1; }
  v=$(gh pr view "$pr" --json state,isDraft,headRefOid,mergeable --jq '"\(.state) \(.isDraft) \(.headRefOid) \(.mergeable)"' 2>/dev/null) || return 1
  set -- $v; st=${1:-}; draft=${2:-}; head=${3:-}; mg=${4:-}
  { [ "$st" = OPEN ] && [ "$draft" = false ]; } || { _blog "#$pr not open/non-draft - not batched" >&2; return 1; }
  [ "${#head}" = 40 ] || return 1
  [ "$mg" = CONFLICTING ] && { _blog "#$pr CONFLICTING - not batched" >&2; return 1; }
  grep -qxF "$head" "$LANDING_HOME/validate-failed-heads.txt" 2>/dev/null && { _blog "#$pr head already failed validate - not batched" >&2; return 1; }
  unres=$(landing_unresolved_count "$pr") || { _blog "#$pr threads unreadable - not batched" >&2; return 1; }
  [ "$unres" = 0 ] || { _blog "#$pr has $unres unresolved thread(s) - not batched" >&2; return 1; }
  echo "$head"
}

# _batch_build <id> <member...> (member = "pr|branch|head"): fresh worktree from origin/main, members merged in order. Sets BUILD_KEPT (members merged),
# BUILD_COMMIT, BUILD_PREFIX[pr] (the commit after that member merged); a member whose branch moved since pre-check, or that conflicts, gets BATCH_RC=5.
_batch_build(){
  local id=$1; shift
  local wt="${LANDING_WORKTREES:?}/batch-${id:?}" m pr br head got cur
  BUILD_KEPT=(); BUILD_COMMIT=; declare -gA BUILD_PREFIX=()
  git -C "$LANDING_REPO" fetch -q --no-write-fetch-head origin "+refs/heads/main:refs/zoe-landing/main" || { _blog "cannot fetch origin/main"; return 1; }
  git -C "$LANDING_REPO" worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$wt"
  git -C "$LANDING_REPO" worktree add -q --detach "$wt" refs/zoe-landing/main || { _blog "cannot create the batch worktree"; return 1; }
  for m in "$@"; do
    IFS='|' read -r pr br head <<<"$m"
    git -C "$LANDING_REPO" fetch -q --no-write-fetch-head origin "+refs/heads/$br:refs/zoe-landing/$br" 2>/dev/null; got=$(git -C "$LANDING_REPO" rev-parse "refs/zoe-landing/$br" 2>/dev/null)
    if [ "$got" != "$head" ]; then _blog "#$pr branch moved since the pre-check - re-queued"; BATCH_RC[$pr]=5; continue; fi
    if git -C "$wt" -c core.hooksPath=/dev/null -c user.name=zoe-landing -c user.email=landing@localhost merge -q --no-ff --no-edit "$head" >/dev/null 2>&1; then
      cur=$(git -C "$wt" rev-parse HEAD); BUILD_PREFIX[$pr]=$cur; BUILD_KEPT+=("$m")
      git -C "$LANDING_REPO" update-ref "refs/zoe-landing/batch/$id/$pr" "$cur"
    else
      git -C "$wt" merge --abort >/dev/null 2>&1; git -C "$wt" reset -q --hard HEAD >/dev/null 2>&1
      _blog "#$pr does not merge cleanly with main + the earlier members - skipped (re-queued)"; BATCH_RC[$pr]=5
    fi
  done
  BUILD_COMMIT=$(git -C "$wt" rev-parse HEAD)
  git -C "$LANDING_REPO" update-ref "refs/zoe-landing/batch/$id/combined" "$BUILD_COMMIT"
  git -C "$LANDING_REPO" worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$wt"
  [ "${#BUILD_KEPT[@]}" -gt 0 ]
}

# _batch_probe_set <member...>: probe the set once; on a FAIL bisect. Fills BATCH_EVID / BATCH_RC. Never returns non-zero (the caller carries on).
BATCH_SEQ=0
_batch_probe_set(){
  local ms=("$@") id out rc lpr lbr lhead m pr br head n half names
  [ "${#ms[@]}" -gt 0 ] || return 0
  BATCH_SEQ=$((BATCH_SEQ+1)); id="$BATCH_ID-$BATCH_SEQ"
  _batch_build "$id" "${ms[@]}" || { for m in "${ms[@]}"; do pr=${m%%|*}; [ -n "${BATCH_RC[$pr]:-}" ] || BATCH_RC[$pr]=9; done; return 0; }
  local kept=("${BUILD_KEPT[@]}") combined=$BUILD_COMMIT; declare -A prefix=(); for pr in "${!BUILD_PREFIX[@]}"; do prefix[$pr]=${BUILD_PREFIX[$pr]}; done
  n=${#kept[@]}; IFS='|' read -r lpr lbr lhead <<<"${kept[0]}"
  names=""; for m in "${kept[@]}"; do names+="${m%%|*},"; done; names=${names%,}
  mkdir -p "$LANDING_BATCH_DIR/$id"; out="$LANDING_BATCH_DIR/$id/probe-artifact.json"; rm -f "$out"
  _blog "probing ONE combined tree ${combined:0:8} for $n PR(s): $names (lead #$lpr)"
  LANDING_PROBE_COMMIT=$combined LANDING_PROBE_LEAD_HEAD=$lhead LANDING_PROBE_OUT=$out \
    bash "${LANDING_BATCH_LANDER:-$LANDING_DIR/land_voice_pr.sh}" "$lpr" "" "$lbr" "batch of $n" </dev/null 2>&1 | tail -4 | cut -c1-170; rc=${PIPESTATUS[0]}
  case "$rc" in
    0)
      [ -s "$out" ] || { _blog "probe passed but wrote no artifact - nothing recorded; re-queued"; for m in "${kept[@]}"; do BATCH_RC[${m%%|*}]=9; done; return 0; }
      for m in "${kept[@]}"; do
        IFS='|' read -r pr br head <<<"$m"
        if [ "$(gh pr view "$pr" --json headRefOid --jq .headRefOid 2>/dev/null)" != "$head" ]; then _blog "#$pr was pushed during the probe - its head is NOT covered; re-queued"; BATCH_RC[$pr]=5; continue; fi
        if python3 "$LANDING_DIR/batch_evidence.py" write --repo "$LANDING_REPO" --artifact "$out" --pr "$pr" --probed-head "$head" \
             --prefix-commit "${prefix[$pr]}" --combined-commit "$combined" --members "$names" --out "$LANDING_BATCH_DIR/$id/$pr.json"; then
          BATCH_EVID[$pr]="$LANDING_BATCH_DIR/$id/$pr.json"; _blog "#$pr covered by the combined probe ${combined:0:8}"
        else BATCH_RC[$pr]=9; fi
      done;;
    4)
      if [ "$n" = 1 ] && [ "$(gh pr view "$lpr" --json headRefOid --jq .headRefOid 2>/dev/null)" != "$lhead" ]; then
        # the head moved during the probe: the failure belongs to the OLD head. Filing it would park the NEW, never-probed head - re-queue instead.
        _blog "#$lpr was pushed during its (failed) probe - the failure is for the old head; re-queued, nothing filed"; BATCH_RC[$lpr]=5
      elif [ "$n" = 1 ]; then
        # a single PR: this IS its probe. File the failure under the PR's OWN head so the voice loop retries (speed-only, once) or parks it as for a solo probe.
        mkdir -p "$LANDING_ARTIFACT_DIR"
        if python3 "$LANDING_DIR/batch_evidence.py" retag --repo "$LANDING_REPO" --artifact "$out" --head "$lhead" --pr "$lpr" --members "$names" --out "$LANDING_ARTIFACT_DIR/$lpr.json" 2>/dev/null; then
          _blog "#$lpr FAILED its probe (isolated by bisection) - rc 4, handled as a solo probe fail"; BATCH_RC[$lpr]=4
        else _blog "#$lpr FAILED its probe but the artifact could not be filed under its head - re-queued (rc 5), not reported as parked"; BATCH_RC[$lpr]=5; fi
        landing_voice_hold_drop_rearm "$lpr"      # an arm the sweep recorded for it must not be re-armed on this failed head when the queue releases the hold
      else
        half=$(( n / 2 )); _blog "combined probe NOT PASS for $n PRs - bisecting ($half + $((n-half)))"
        _batch_probe_set "${kept[@]:0:half}"; _batch_probe_set "${kept[@]:half}"
      fi;;
    5|6|7|8|10)
      # the LEAD itself is not landable right now (draft / threads / validate red / needs a hand merge / held): it takes that code, the rest are probed again without it
      _blog "lead #$lpr cannot land (rc $rc) - probing the others without it"; BATCH_RC[$lpr]=$rc
      _batch_probe_set "${kept[@]:1}";;
    *)
      _blog "combined probe could not run (rc $rc) - every member re-queued (the lander's own gates said not now)"
      for m in "${kept[@]}"; do BATCH_RC[${m%%|*}]=9; done;;
  esac
  return 0
}

# landing_batch_prepare <queue-file>: 0 = a batch was probed (BATCH_RC / BATCH_EVID say what happens to each PR), 1 = not batching (the caller runs the
# ordinary per-PR loop over the whole file).
landing_batch_prepare(){
  local pr wt br title head ms=() max=${LANDING_BATCH_MAX:-6}
  landing_batch_enabled || return 1
  case "$max" in ''|*[!0-9]*) max=6;; esac; [ "$max" -ge 2 ] || return 1
  # a queue of fewer than two PRs cannot form a batch: return BEFORE the night check and before any GitHub / thread call (the solo path is untouched)
  [ "$(grep -c '[^[:space:]]' "$1" 2>/dev/null || echo 0)" -ge 2 ] || return 1
  bash "$LANDING_DIR/night_busy.sh" voice && return 1
  while read -r pr wt br title; do
    [ -z "$pr" ] && continue
    head=$(_batch_eligible "$pr") && ms+=("$pr|$br|$head")
  done < "$1"
  [ "${#ms[@]}" -ge 2 ] || return 1
  BATCH_ID=$(date +%s)-$$; BATCH_SEQ=0
  export LANDING_BATCH_OWNER=$$      # this queue shell owns the voice hold across the whole batch (landing_lib.sh)
  _blog "=== batched voice check: ${#ms[@]} eligible PR(s)"
  while [ "${#ms[@]}" -gt 0 ]; do
    _batch_probe_set "${ms[@]:0:max}"; ms=("${ms[@]:max}")
  done
  return 0
}

# landing_batch_cleanup: drop this run's batch refs + evidence files (the landers are done with them).
landing_batch_cleanup(){
  landing_voice_hold_release        # the batch's single hold (handed to this shell by its landers): released once, re-arming what the sweep disarmed
  [ -n "${BATCH_ID:-}" ] || return 0
  local r
  for r in $(git -C "$LANDING_REPO" for-each-ref --format='%(refname)' "refs/zoe-landing/batch/${BATCH_ID}-*" 2>/dev/null); do git -C "$LANDING_REPO" update-ref -d "$r"; done
  for r in "$LANDING_BATCH_DIR/${BATCH_ID:?}"-*; do [ -d "$r" ] && rm -rf "$r"; done
  return 0
}
