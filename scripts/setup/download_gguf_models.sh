#!/usr/bin/env bash
# Download Zoe's canonical local brain: Gemma 4 E4B-QAT + the MTP drafter.
#
# These are the LOCKED rocks (see docs/CANONICAL.md) that host-native
# llama-server (:11434) loads. Source: unsloth/gemma-4-E4B-it-qat-GGUF.
#   - gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf   (~4.2 GB) — the brain
#   - mtp-gemma-4-E4B-it.gguf              (~60 MB)  — the MTP speculative drafter
# Optionally also fetches the two-stage router decoder (FunctionGemma-270M).
#
# Safe to re-run: a file that already matches its pinned sha256 (models.lock) is not fetched again; a download goes to
# <name>.part (resumable), is renamed only after size + sha256 match, then <name>.ready is written last. A failure is one
# plain sentence and a non-zero exit; an existing good file is never deleted. A file whose sha256 or size is UNSET/missing in the
# lock is never installed: an existing one is kept untouched, a missing one is refused; a router file with an incomplete lock entry is refused too. The router decoder (not pinned) must
# download with exit 0 and a non-empty .gguf, else the partial file is removed so the next run tries again. Overrides: ZOE_MODELS_LOCK, MODEL_DOWNLOAD_BASE_URL.
#
# Usage:
#   scripts/setup/download_gguf_models.sh [--models-dir DIR] [--with-router]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/setup/lib/common.sh
source "${ROOT_DIR}/scripts/setup/lib/common.sh"

MODELS_DIR="${HOME}/models/gemma4-e4b-qat"
ROUTER_DIR="${HOME}/models/functiongemma-270m"
WITH_ROUTER=0

BRAIN_REPO="unsloth/gemma-4-E4B-it-qat-GGUF"
BRAIN_FILE="gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"
MTP_FILE="mtp-gemma-4-E4B-it.gguf"
ROUTER_REPO="unsloth/functiongemma-270m-it"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --models-dir)
      [[ $# -ge 2 && -n "$2" ]] || die "The option --models-dir needs a folder after it, so run this again with a folder or leave the option out."
      MODELS_DIR="$2"; shift 2 ;;
    --with-router) WITH_ROUTER=1; shift ;;
    -h|--help) grep '^#' "$0" | grep -v '^#!' | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "I do not know the option $1, so run this with --help to see the choices." ;;
  esac
done

# Preflight, once, before anything is touched: every external tool both scripts call must exist. A missing one is ONE plain
# sentence naming it, never bash's own "command not found" printed mid-run. (The router download needs the hf CLI, or pip3 to get it.)
_missing_tools=()
for _t in curl sha256sum stat df python3 mv rm mkdir mktemp; do have_cmd "$_t" || _missing_tools+=("$_t"); done
if [[ "$WITH_ROUTER" == "1" ]] && ! have_cmd hf && ! have_cmd huggingface-cli && ! have_cmd pip3; then
  _missing_tools+=("hf (or huggingface-cli, or pip3 to install it)")
fi
if (( ${#_missing_tools[@]} )); then
  die "I need ${_missing_tools[*]} to download and check the models and it is not installed, so install it and run this again."
fi

# Brain + drafter: verified download (pinned sha256 + size from models.lock, resume, free-space check, .ready marker).
# shellcheck source=scripts/setup/lib/verified_download.sh
source "${ROOT_DIR}/scripts/setup/lib/verified_download.sh"
LOCK="${ZOE_MODELS_LOCK:-${ROOT_DIR}/models.lock}"
BASE_URL="${MODEL_DOWNLOAD_BASE_URL:-https://huggingface.co/${BRAIN_REPO}/resolve/main}"

step "Gemma 4 E4B-QAT brain + MTP drafter → ${MODELS_DIR}"
verified_download "$MODELS_DIR" "$BRAIN_FILE" "${BASE_URL}/${BRAIN_FILE}" "$LOCK" || exit 1
verified_download "$MODELS_DIR" "$MTP_FILE" "${BASE_URL}/${MTP_FILE}" "$LOCK" || exit 1

# router_file_ok <file>: 0 = non-empty and (only if models.lock happens to pin it) matching its sha256 + size.
# Only a MISSING lock entry means "unpinned". An entry that exists but is incomplete (sha256 UNSET or no size) or damaged
# (bad sha or size) is refused (return 2, ROUTER_WHY=incomplete|damaged), never treated as unpinned and never filled in from
# the file. Sets ROUTER_WHY (empty|mismatch|incomplete|damaged) on failure and ROUTER_PINNED=1 when the lock verified it.
ROUTER_WHY=""; ROUTER_PINNED=0
# _router_rm <file>: remove a bad router file or stop. If it cannot be removed, empty it first so a later run cannot take the
# leftover for a good unpinned model (an empty file is always refused). If it cannot be emptied either, leave a <file>.unusable
# tombstone that router_file_ok refuses on every later run. Then die with one sentence; if no refusing state could be left at
# all, the sentence says so and tells the owner to remove the file by hand before running this again.
_router_rm() {
  local rmrc=0
  rm -f -- "$1" 2>/dev/null || rmrc=$?   # set -e must not end the run before the sentence below
  if (( rmrc != 0 )) && [[ ! -e "$1" && ! -L "$1" ]]; then
    # rm said it failed but the file is gone: do not recreate it (the empty-file fallback below is for a file that is still there)
    die "The removal of the bad router file ${1##*/} reported a failure although the file is gone, so check the router folder and run this again."
  fi
  if (( rmrc != 0 )) || [[ -e "$1" || -L "$1" ]]; then
    if ! { : > "$1"; } 2>/dev/null || [[ -s "$1" ]]; then
      if ! { printf 'unusable\n' > "$1.unusable"; } 2>/dev/null; then
        die "I could not remove the bad router file ${1##*/} or mark it unusable, so remove it yourself from the router folder before you run this again."
      fi
    fi
    die "I could not remove the bad router file ${1##*/}, so remove it yourself from the router folder and run this again."
  fi
}
router_file_ok() {
  local f="$1" pin want prc=0
  ROUTER_PINNED=0
  # A file marked unusable (it could not be removed or emptied) is never accepted and never counted as good.
  if [[ -e "$f.unusable" || -L "$f.unusable" ]]; then ROUTER_WHY=unusable; return 2; fi
  # The lock entry is read BEFORE the size, so a file with an incomplete or damaged entry is kept and refused whatever its size:
  # an empty one is not "bad", the entry is the problem, and nothing may be deleted or replaced over a lock problem.
  pin="$(lock_pin "$LOCK" "${f##*/}" 2>/dev/null)" || prc=$?
  case "$prc" in
    3) [[ -s "$f" ]] || { ROUTER_WHY=empty; return 1; }; return 0 ;;   # no entry: normally unpinned (replaced by design); empty is bad
    0) ;;
    *) ROUTER_WHY=damaged; return 2 ;;   # 2 = lock unreadable, 4 = damaged entry
  esac
  want="${pin##* }"
  if [[ "${pin%% *}" == "UNSET" || "$want" == "-" ]]; then ROUTER_WHY=incomplete; return 2; fi
  [[ -s "$f" ]] || { ROUTER_WHY=empty; return 1; }
  local fhs fsz
  fhs="$(_vd_hash "$f")"; fsz="$(_vd_size "$f")"
  # A checking tool that failed (empty answer) is UNKNOWN, not a mismatch: 3 = keep the file, never accept it.
  if [[ -z "$fhs" || -z "$fsz" ]]; then ROUTER_WHY=unknown; return 3; fi
  if [[ "$fhs" != "${pin%% *}" || "$fsz" != "$want" ]]; then ROUTER_WHY=mismatch; return 1; fi
  ROUTER_PINNED=1
}
# router_prune: judge each .gguf on its own. Remove only a file that is itself empty or fails its lock check; never touch a
# good one. A file whose lock entry is incomplete or damaged is not the file's fault: it is kept on disk but NEVER accepted
# (no .ready marker, not counted as good), and the others are still judged. Returns 0 if at least one good file remains
# (ROUTER_BLOCKED names an unaccepted one, if any), 1 otherwise (ROUTER_WHY=none|empty|mismatch|incomplete|damaged).
ROUTER_BLOCKED=""; ROUTER_PRUNED=(); ROUTER_UNPINNED=()
router_prune() {
  local f good=0 rc goodpinned=0 why=""
  ROUTER_WHY=none; ROUTER_BLOCKED=""; ROUTER_UNPINNED=()   # ROUTER_PRUNED lives on to the success line of a later download
  # A tombstone whose model file is gone (the owner removed it) is stale: drop it so a fresh download is not refused.
  for f in "$ROUTER_DIR"/*.gguf.unusable; do
    [[ -e "$f" ]] || continue
    [[ -e "${f%.unusable}" || -L "${f%.unusable}" ]] || rm -f -- "$f" 2>/dev/null || true
  done
  compgen -G "${ROUTER_DIR}/*.gguf" >/dev/null 2>&1 || return 1
  for f in "$ROUTER_DIR"/*.gguf; do
    router_file_ok "$f" && rc=0 || rc=$?
    if (( rc == 0 )); then good=1; goodpinned=$ROUTER_PINNED; (( ROUTER_PINNED )) || ROUTER_UNPINNED+=("${f##*/}")
    elif (( rc == 2 || rc == 3 )); then ROUTER_BLOCKED="$f"; why="$ROUTER_WHY"
    else ROUTER_PRUNED+=("${f##*/}"); _router_rm "$f"; fi   # recorded: named on the success line
  done
  ROUTER_PINNED=$goodpinned
  if (( good )); then return 0; fi
  [[ -z "$why" ]] || ROUTER_WHY="$why"
  return 1
}

if [[ "$WITH_ROUTER" == "1" ]]; then
  step "FunctionGemma-270M router decoder → ${ROUTER_DIR}"
  if router_prune; then
    # A file that could not be verified is never waved through, even beside a good one: the run fails and says so.
    [[ -z "$ROUTER_BLOCKED" ]] || die "I could not verify the router file ${ROUTER_BLOCKED##*/} (a checking tool failed, it is marked unusable, or its model checksum list entry is incomplete or damaged), so I left it untouched and did not accept it, and the run stops here: fix that and run this again."
    # A bad file removed beside a good one is named on the success line; the good file stays (a good file is never deleted).
    removed_note=""; (( ${#ROUTER_PRUNED[@]} )) && removed_note=" I removed the bad router file ${ROUTER_PRUNED[*]} (empty or it failed its checksum) and kept the good one."
    if (( ${#ROUTER_UNPINNED[@]} )); then
      ok "router model already present — skipping (not checksum-verified: ${ROUTER_UNPINNED[*]}; the router is replaced by design, so it is not pinned).${removed_note}"
    else ok "router model already present — skipping.${removed_note}"; fi
  else
    case "$ROUTER_WHY" in
      incomplete) die "The model checksum list has an incomplete entry (no checksum or no size) for a router file, so I will not accept it without proof it is the right file." ;;
      damaged) die "The model checksum list has a damaged entry for a router file, so I will not accept it without proof it is the right file." ;;
      unknown) die "I could not check a router file because a checking tool failed, so I left it untouched and will not accept it until it is checked." ;;
      unusable) die "A router file is marked unusable because an earlier run could not remove it, so remove it yourself from the router folder and run this again." ;;
    esac
    # No good router file is left here (bad ones were removed above), so a failed fetch below can only delete what it made.
    # Prefer the modern `hf` CLI; fall back to the (deprecated) huggingface-cli; install it if neither is present.
    if ! have_cmd hf && ! have_cmd huggingface-cli; then
      log "Installing huggingface_hub CLI…"
      piplog="$(mktemp "${TMPDIR:-/tmp}/zoe-hf-install.XXXXXX" 2>/dev/null)" \
        || die "I could not make a temporary file in ${TMPDIR:-/tmp} for the Hugging Face tool install log, so point TMPDIR at a folder you can write to and run this again."
      pip3 install -U "huggingface_hub[cli]" >"$piplog" 2>&1 \
        || die "I could not install the Hugging Face tool the router download needs (details are in $piplog), so run pip3 install -U 'huggingface_hub[cli]' yourself and try again."
    fi
    HF="hf"; have_cmd hf || HF="huggingface-cli"
    have_cmd "$HF" || die "The Hugging Face tool is still not available after installing it, so the router download cannot run."
    mkdir -p "$ROUTER_DIR" 2>/dev/null || die "I could not create the folder $ROUTER_DIR, so the router decoder was not downloaded."
    # Download into a staging folder beside the final one and move a file into place only after its lock check passes (the same
    # .part-then-move rule as verified_download): a failed fetch, an empty file, a mismatch or an incomplete/damaged lock entry
    # leaves nothing at the final path.
    ROUTER_STAGE="$(mktemp -d "${ROUTER_DIR}/.part.XXXXXX" 2>/dev/null)" \
      || die "I could not make a download folder inside $ROUTER_DIR, so the router decoder was not downloaded."
    # Best effort and silent: a cleanup that cannot run must neither print a tool's own text nor end the run early (set -e),
    # and the trap keeps the real exit status.
    # Returns 1 (and the callers say so) if the folder is still there afterwards; the trap's own try is best effort.
    _router_stage_clean() {
      local rmrc=0
      rm -rf -- "$ROUTER_STAGE" 2>/dev/null || rmrc=$?
      (( rmrc == 0 )) && [[ ! -e "$ROUTER_STAGE" && ! -L "$ROUTER_STAGE" ]]
    }
    trap '_router_stage_clean || true' EXIT
    "$HF" download "$ROUTER_REPO" --include "*.gguf" --local-dir "$ROUTER_STAGE" >/dev/null 2>&1 \
      || {
        _router_stage_clean || die "The router decoder download failed part way and I could not remove what it left in $ROUTER_STAGE, so remove that folder yourself and run this again."
        die "The router decoder download failed part way, so I removed what it left and you can run this again or skip --with-router."
      }
    ROUTER_WHY=none; router_good=0; router_mv_failed=0; router_why_last=""; router_moved=(); router_bad=(); router_mv_bad=(); router_unpinned_new=()
    for f in "$ROUTER_STAGE"/*.gguf; do
      [[ -e "$f" ]] || continue
      rc=0; router_file_ok "$f" || rc=$?
      if (( rc == 0 )); then
        if mv -f -- "$f" "$ROUTER_DIR/" >/dev/null 2>&1; then router_good=1; router_moved+=("$ROUTER_DIR/${f##*/}"); (( ROUTER_PINNED )) || router_unpinned_new+=("${f##*/}")
        else router_mv_failed=1; router_mv_bad+=("${f##*/}"); fi
      else
        router_why_last="$ROUTER_WHY"
        router_bad+=("${f##*/}")   # every recorded failure reason counts at the final gate below, whatever else was installed
      fi
    done
    stage_left=0; _router_stage_clean || stage_left=1
    if (( router_mv_failed )); then
      # A file that moved is a good, verified file and stays (a good file is never deleted); only the one that could not move is lost.
      die "I could not move the downloaded router file ${router_mv_bad[*]} into $ROUTER_DIR, so the run stops here and any router file that did move stays: run this again."
    fi
    if (( stage_left )); then
      die "I could not remove the download folder $ROUTER_STAGE, so remove it yourself and run this again."
    fi
    if (( ! router_good )); then
      case "${router_why_last:-$ROUTER_WHY}" in
        none) die "The router decoder download produced no model file and it is built on the box, so skip --with-router." ;;
        incomplete) die "The model checksum list has an incomplete entry (no checksum or no size) for the router file, so I will not accept it without proof it is the right file." ;;
        damaged) die "The model checksum list has a damaged entry for the router file, so I will not accept it without proof it is the right file." ;;
        unknown) die "I could not check the router file because a checking tool failed, so I did not install it and you can run this again." ;;
        unusable) die "A router file is marked unusable because it could not be removed, so remove it yourself from the router folder and run this again." ;;
        empty) die "The router decoder download left an empty model file, so I removed it and you can run this again or skip --with-router." ;;
        *) die "The router decoder file does not match its pinned checksum, so I removed it and you can run this again." ;;
      esac
    fi
    # The final gate: ANY file that was refused (a checking tool failed, a bad or incomplete lock entry, empty, mismatched) fails the
    # run even though another file was good and is now installed (a good file is never deleted).
    if (( ${#router_bad[@]} )); then
      die "I did not install the router file ${router_bad[*]} because it could not be verified (a checking tool failed, its model checksum list entry is incomplete or damaged, it was empty, or it did not match its checksum), so the run stops here: check that and run this again."
    fi
    replaced_note=""; (( ${#ROUTER_PRUNED[@]} )) && replaced_note=" It replaced a bad file (${ROUTER_PRUNED[*]}) that was empty or failed its checksum."
    if (( ${#router_unpinned_new[@]} )); then
      ok "router model downloaded (not checksum-verified: ${router_unpinned_new[*]}; the router is replaced by design, so it is not pinned).${replaced_note}"
    else ok "router model downloaded and verified against the model checksum list.${replaced_note}"; fi
  fi
fi

step "Done"
ok "brain:   ${MODELS_DIR}/${BRAIN_FILE}"
ok "drafter: ${MODELS_DIR}/${MTP_FILE}"
printf '%b\n' "  ${C_DIM}llama-server.service loads these two paths — see scripts/setup/systemd/README.md${C_NC}"
