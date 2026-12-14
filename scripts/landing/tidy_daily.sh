#!/bin/bash
# tidy_daily.sh: once a day (called from every autoland pass; a no-op after the first run of the day). Owner 2026-12-05.
#   1. Back up, then delete (only if the backup holds the remote's CURRENT tip, and only while the remote is still there), remote branches with no open PR (and not the base of one, not main, not the branch of a PR
#      closed in the last 30 days) whose tip this tidy has seen unchanged for 14+ days. Backups accumulate in $LANDING_TIDY_BACKUP
#      (default ~/.zoe/backups/branch-tidy: repo.git + a dated bundle + deleted-<date>.txt + RESTORE.md). Nothing is
#      deleted unless the day's bundle verifies.
#   2. Write drafts untouched for 14+ days to $LANDING_HOME/tidy-report.txt ("land, close or keep?"; never closes).
# "Replaces #N" closing is the close-replaced workflow (.github/workflows/close-replaced.yml), on every merge.
# Best-effort: never fails its caller; logs to $LANDING_HOME/tidy.log.
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
set -u
cd "$LANDING_REPO" || exit 0
LOG=$LANDING_HOME/tidy.log
B=${LANDING_TIDY_BACKUP:-$HOME/.zoe/backups/branch-tidy}
log() { echo "[$(date '+%F %T')] tidy $*" >> "$LOG"; }
# Destructive maintenance defaults to a DRY RUN (scripts/AGENTS.md): without --apply it lists what it WOULD delete in
# tidy.log and deletes nothing. autoland.sh passes --apply.
APPLY=0; [ "${1:-}" = "--apply" ] && APPLY=1
exec 8>"$LANDING_HOME/.tidy.lock"; flock -n 8 || exit 0      # one run at a time
STAMP=$LANDING_HOME/.tidy-daily-$(date +%F)
[ "$APPLY" -eq 1 ] && [ -e "$STAMP" ] && exit 0                 # the day's stamp: written only after a completed --apply run
R=$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null) || exit 0
W=$(mktemp -d); trap 'rm -rf -- "${W:?}"' EXIT
CUT=$(date -d '14 days ago' +%F); CUT_EPOCH=$(date -d '14 days ago' +%s); NOW=$(date +%s)
skip() { log "$1; skipped (nothing deleted)"; exit 0; }

# Protected names: every open PR's head and base, main, and the heads of PRs closed in the last 30 days. A failed or
# possibly truncated listing aborts the run: a missing name must never make a protected branch deletable (review on #2801).
gh pr list --state open --limit 400 --json headRefName,baseRefName > "$W/open.json" 2>/dev/null || skip "open-PR listing failed"
[ "$(jq length "$W/open.json")" -lt 400 ] || skip "400+ open PRs: the listing may be incomplete"
jq -r '.[]|.headRefName,.baseRefName' "$W/open.json" > "$W/keep"
gh pr list --state closed --limit 400 --search "closed:>=$(date -d '30 days ago' +%F)" --json headRefName > "$W/closed.json" 2>/dev/null \
  || skip "closed-PR listing failed"
[ "$(jq length "$W/closed.json")" -lt 400 ] || skip "400+ recently closed PRs: the listing may be incomplete"
jq -r '.[].headRefName' "$W/closed.json" >> "$W/keep"
echo main >> "$W/keep"
sort -u -o "$W/keep" "$W/keep"
gh api --paginate "repos/$R/branches?per_page=100" --jq '.[].name' > "$W/all" 2>/dev/null || skip "branch listing failed"
sort -u -o "$W/all" "$W/all"
comm -23 "$W/all" "$W/keep" > "$W/cand"
U=$(git -C "$LANDING_REPO" remote get-url origin)
git ls-remote --heads "$U" > "$W/tips" 2>>"$LOG" || skip "could not read remote tips"

# "Idle" = the SAME tip for 14+ days of this tidy's own observation (tidy-seen.tsv: branch, tip, first seen), not the tip
# commit's date: a branch pushed today can point at an old commit (review on #2801). A first sighting or a moved tip
# (re)starts the clock; branches no longer candidates drop out of the record.
SEEN=$LANDING_HOME/tidy-seen.tsv; touch "$SEEN"
: > "$W/del"; : > "$W/seen.new"
while read -r br; do
  tip=$(awk -v r="refs/heads/$br" '$2==r{print $1}' "$W/tips")
  [ -n "$tip" ] || continue
  read -r ptip pfirst < <(awk -F'\t' -v b="$br" '$1==b{print $2" "$3}' "$SEEN"; echo)
  if [ "${ptip:-}" = "$tip" ]; then first=$pfirst; else first=$NOW; fi
  printf '%s\t%s\t%s\n' "$br" "$tip" "$first" >> "$W/seen.new"
  [ "$first" -le "$CUT_EPOCH" ] && echo "$br" >> "$W/del"
done < "$W/cand"
mv "$W/seen.new" "$SEEN"
if [ -s "$W/del" ] && [ "$APPLY" -ne 1 ]; then
  log "dry run (no --apply): would back up and delete $(wc -l < "$W/del") branch(es): $(tr '\n' ' ' < "$W/del")"
  : > "$W/del"
fi
if [ -s "$W/del" ]; then
  mkdir -p "$B"; [ -d "$B/repo.git" ] || git init -q --bare "$B/repo.git"
  # A branch is deleted only if the backup holds exactly the remote tip read above, and only while the remote still points
  # at it (a failed fetch must never let an OLDER backed-up copy stand in for newer commits; review on #2801).
  awk '{print "+refs/heads/"$0":refs/heads/"$0}' "$W/del" | xargs -n 40 git -C "$B/repo.git" fetch -q "$U" 2>>"$LOG"
  : > "$W/safe"
  while read -r br; do
    tip=$(awk -v r="refs/heads/$br" '$2==r{print $1}' "$W/tips")
    have=$(git -C "$B/repo.git" rev-parse -q --verify "refs/heads/$br" 2>/dev/null)
    [ -n "$tip" ] && [ "$tip" = "$have" ] && printf '%s %s\n' "$br" "$tip" >> "$W/safe"
  done < "$W/del"
  BUNDLE="$B/branches-$(date +%F).bundle"
  if git -C "$B/repo.git" bundle create "$BUNDLE" --branches >/dev/null 2>&1 && git -C "$B/repo.git" bundle verify "$BUNDLE" >/dev/null 2>&1; then
    n=0
    while read -r br tip; do
      # delete only if the remote branch is STILL at the backed-up commit
      if git -C "$B/repo.git" push -q "$U" --force-with-lease="refs/heads/$br:$tip" ":refs/heads/$br" >/dev/null 2>&1; then
        echo "$br $tip" >> "$B/deleted-$(date +%F).txt"; n=$((n+1))
      fi
    done < "$W/safe"
    log "backed up and deleted $n branch(es): no open PR, idle 14+ days, remote still at the backed-up commit"
    [ -e "$B/RESTORE.md" ] || printf '%s\n' "# Branch tidy backups" \
      "Every branch tidy_daily.sh deleted is in repo.git and the dated bundles; deleted-<date>.txt lists them." \
      "Restore one:  git -C repo.git push <origin-url> refs/heads/NAME:refs/heads/NAME" > "$B/RESTORE.md"
  else
    log "bundle did not verify; deleted nothing"
  fi
fi

LISTED=1
# the same truncation guard as the protection lists: 400+ open drafts means the listing may be incomplete, so the report is not
# refreshed and the day is not stamped complete (review on #2801)
gh pr list --state open --draft --limit 400 --json number,title,updatedAt > "$W/drafts.json" 2>>"$LOG" || LISTED=0
if [ "$LISTED" -eq 1 ] && [ "$(jq length "$W/drafts.json")" -ge 400 ]; then
  log "400+ open drafts: the stale-draft listing may be incomplete"; LISTED=0
fi
[ "$LISTED" -eq 1 ] && { jq -r ".[]|select(.updatedAt < \"${CUT}\")|\"#\(.number) \(.updatedAt[0:10]) \(.title[0:80])\"" "$W/drafts.json" > "$W/stale" || LISTED=0; }
if [ "$LISTED" -eq 1 ]; then
  { echo "Drafts untouched since before $CUT ($(wc -l < "$W/stale")), $(date +%F): land, close or keep?"; cat "$W/stale"; } > "$LANDING_HOME/tidy-report.txt"
  log "$(wc -l < "$W/stale") stale draft(s) listed in tidy-report.txt"
else
  log "draft listing failed: the stale-draft report is not refreshed and today is NOT stamped complete (the next run retries)"
fi
# a dry run never stamps the day, so a preview never suppresses the real (--apply) run (review on #2801); neither does a failed listing
[ "$APPLY" -eq 1 ] && [ "$LISTED" -eq 1 ] && { touch "$STAMP"; find "$LANDING_HOME" -maxdepth 1 -name '.tidy-daily-*' ! -name ".tidy-daily-$(date +%F)" -delete 2>/dev/null; }
exit 0
