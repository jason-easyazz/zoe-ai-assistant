#!/bin/bash
# tidy_daily.sh: once a day (called from every autoland pass; a no-op after the first run of the day). Owner 2026-12-05.
#   1. Back up, then delete, remote branches with no open PR (and not the base of one, not main, not the branch of a PR
#      closed in the last 30 days) that nobody has pushed for 14 days. Backups accumulate in $ZOE_TIDY_BACKUP
#      (default ~/.zoe/backups/branch-tidy: repo.git + a dated bundle + deleted-<date>.txt + RESTORE.md). Nothing is
#      deleted unless the day's bundle verifies.
#   2. Write drafts untouched for 14+ days to $LANDING_HOME/tidy-report.txt ("land, close or keep?"; never closes).
# "Replaces #N" closing is the close-replaced workflow (.github/workflows/close-replaced.yml), on every merge.
# Best-effort: never fails its caller; logs to $LANDING_HOME/tidy.log.
. "$(dirname "${BASH_SOURCE[0]}")/landing_lib.sh"
set -u
cd "$LANDING_REPO" || exit 0
LOG=$LANDING_HOME/tidy.log
B=${ZOE_TIDY_BACKUP:-$HOME/.zoe/backups/branch-tidy}
log() { echo "[$(date '+%F %T')] tidy $*" >> "$LOG"; }
STAMP=$LANDING_HOME/.tidy-daily-$(date +%F)
[ -e "$STAMP" ] && exit 0
touch "$STAMP"; find "$LANDING_HOME" -maxdepth 1 -name '.tidy-daily-*' ! -name ".tidy-daily-$(date +%F)" -delete 2>/dev/null
R=$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null) || exit 0
W=$(mktemp -d); trap 'rm -rf -- "${W:?}"' EXIT
CUT=$(date -d '14 days ago' +%F)

gh pr list --state open --limit 400 --json headRefName,baseRefName --jq '.[]|.headRefName,.baseRefName' > "$W/keep" 2>/dev/null
[ -s "$W/keep" ] || { log "could not list open PRs; skipped"; exit 0; }
echo main >> "$W/keep"
gh pr list --state closed --limit 400 --search "closed:>=$(date -d '30 days ago' +%F)" --json headRefName --jq '.[].headRefName' >> "$W/keep" 2>/dev/null
sort -u -o "$W/keep" "$W/keep"
gh api --paginate "repos/$R/branches?per_page=100" --jq '.[].name' 2>/dev/null | sort -u > "$W/all"
comm -23 "$W/all" "$W/keep" > "$W/cand"
: > "$W/del"
while read -r br; do
  enc=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$br")
  d=$(gh api "repos/$R/commits/$enc" --jq .commit.committer.date 2>/dev/null | cut -c1-10)
  [ -n "$d" ] && [ "$d" \< "$CUT" ] && echo "$br" >> "$W/del"
done < "$W/cand"
if [ -s "$W/del" ]; then
  mkdir -p "$B"; [ -d "$B/repo.git" ] || git init -q --bare "$B/repo.git"
  U=$(git -C "$LANDING_REPO" remote get-url origin)
  awk '{print "+refs/heads/"$0":refs/heads/"$0}' "$W/del" | xargs -n 40 git -C "$B/repo.git" fetch -q "$U" 2>>"$LOG"
  : > "$W/safe"
  while read -r br; do git -C "$B/repo.git" rev-parse -q --verify "refs/heads/$br" >/dev/null && echo "$br" >> "$W/safe"; done < "$W/del"
  BUNDLE="$B/branches-$(date +%F).bundle"
  if git -C "$B/repo.git" bundle create "$BUNDLE" --branches >/dev/null 2>&1 && git -C "$B/repo.git" bundle verify "$BUNDLE" >/dev/null 2>&1; then
    cat "$W/safe" >> "$B/deleted-$(date +%F).txt"
    xargs -n 40 git -C "$B/repo.git" push -q "$U" --delete < "$W/safe" >/dev/null 2>&1
    log "backed up and deleted $(wc -l < "$W/safe") branch(es): no open PR, idle 14+ days"
    [ -e "$B/RESTORE.md" ] || printf '%s\n' "# Branch tidy backups" \
      "Every branch tidy_daily.sh deleted is in repo.git and the dated bundles; deleted-<date>.txt lists them." \
      "Restore one:  git -C repo.git push <origin-url> refs/heads/NAME:refs/heads/NAME" > "$B/RESTORE.md"
  else
    log "bundle did not verify; deleted nothing"
  fi
fi

gh pr list --state open --draft --limit 400 --json number,title,updatedAt \
  --jq ".[]|select(.updatedAt < \"${CUT}\")|\"#\(.number) \(.updatedAt[0:10]) \(.title[0:80])\"" > "$W/stale" 2>/dev/null
{ echo "Drafts untouched since before $CUT ($(wc -l < "$W/stale")), $(date +%F): land, close or keep?"; cat "$W/stale"; } > "$LANDING_HOME/tidy-report.txt"
log "$(wc -l < "$W/stale") stale draft(s) listed in tidy-report.txt"
exit 0
