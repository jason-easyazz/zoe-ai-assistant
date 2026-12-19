#!/usr/bin/env bash
# Verified model download: pinned sha256 + size, free-space check, resume, .part -> rename, .ready marker.
# Source it (needs common.sh for ok/warn/err). Pins come from the ONE manifest, models.lock (repo root), by file name.
# Every failure is a single plain sentence on stderr and a non-zero return; an existing good file is never deleted.

# lock_pin <lock> <file-name>  -> prints "<sha256|UNSET> <bytes|->" ; return 2 = lock missing/unreadable, 3 = no entry, 4 = bad pin, 5 = python3 missing
lock_pin() {
  command -v python3 >/dev/null 2>&1 || return 5   # a missing python3 is the caller's one sentence, never bash's "command not found"
  python3 -I - "$1" "$2" 2>/dev/null <<'PY'
import json, re, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        models = json.load(fh)["models"]
    assert isinstance(models, list)
except Exception:
    sys.exit(2)
hits = [m for m in models if isinstance(m, dict) and str(m.get("path", "")).rsplit("/", 1)[-1] == sys.argv[2]]
if not hits:
    sys.exit(3)
m = hits[0]; sha = m.get("sha256"); n = m.get("bytes")
if not (sha == "UNSET" or (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha))):
    sys.exit(4)
if n is not None and not (isinstance(n, int) and not isinstance(n, bool) and n > 0):
    sys.exit(4)
print(sha, "-" if n is None else n)
PY
}

# Free bytes as a plain integer. No awk integer formatting: mawk's printf %d saturates at 2^31 (a ~4.2 GB need would be refused).
# df's status is read apart from its output (a pipeline would hide it): a failed df, or an answer that is not a plain integer,
# gives an empty answer = UNKNOWN, and the download is not authorised.
_vd_free_bytes() {
  local o
  o="$(df --output=avail -B1 -- "$1" 2>/dev/null)" || return 0
  o="${o##*$'\n'}"; o="${o//[[:space:]]/}"
  [[ "$o" =~ ^[0-9]+$ ]] && printf '%s\n' "$o"
  return 0
}
# A tool that exits non-zero answers NOTHING, even if it printed something first: the status is checked apart from the output, and
# a failed run gives an empty answer (UNKNOWN to every caller). Both always return 0, so set -e does not end the run.
_vd_size() { local o; o="$(stat -L -c %s -- "$1" 2>/dev/null)" || return 0; printf '%s\n' "$o"; }
_vd_hash() { local o; o="$(sha256sum -- "$1" 2>/dev/null)" || return 0; printf '%s\n' "${o%% *}"; }
# A failed or empty hash/size/free-space result means UNKNOWN, never "different": only a tool that ran and returned a value that
# differs from the pin is a mismatch. Callers keep the file and stop with this one sentence.
# $2 (optional) rides before the full stop: what is true of an earlier file that was left alone.
_vd_unknown() { err "I could not check $1 because a checking tool failed, so I left it untouched and you can run this again once the tools work${2:-}."; }
# _vd_rm <file> <what> [suffix]: remove a leftover; if it is still there afterwards say so in one sentence and return 1.
_vd_rm() {
  local rc=0
  rm -f -- "$1" 2>/dev/null || rc=$?   # set -e must not end the run before the sentence below
  # a non-zero status is a failure even when the file is gone: rm's own word is not overruled by what the folder looks like
  if (( rc != 0 )) || [[ -e "$1" || -L "$1" ]]; then
    err "I could not remove $2 ($1), so remove it yourself and run this again${3:-}."
    return 1
  fi
}
_vd_human() { awk -v b="$1" 'BEGIN { printf "%.1f GB", b / 1073741824 }'; }

# _vd_mark_ready <ready> <sha> <final> <name> [suffix]: write the marker; a failed write is a loud failure, never a silent success.
_vd_mark_ready() {
  local msz; msz="$(_vd_size "$3")"
  [[ -n "$msz" ]] && printf '%s  %s\n' "$2" "$msz" 2>/dev/null > "$1" || {
    err "$4 is in place and verified but I could not write its marker file ($1), so remove whatever is at that path and run this again${5:-}."
    return 1
  }
}

# verified_download <dir> <file-name> <url> <lock>   (returns 0 = file present and good, 1 = refused/failed)
verified_download() {
  local dir="$1" name="$2" url="$3" lock="$4"
  local final="$dir/$name" part="$dir/$name.part" ready="$dir/$name.ready"
  local sha bytes got need have
  local pin rc=0 replaced=0 bad_file=file bad_copy=copy bad_art=a
  pin="$(lock_pin "$lock" "$name")" || rc=$?
  case "$rc" in
    0) ;;
    2) err "I cannot read the model checksum list ($lock), so I will not install $name without proof it is the right file."; return 1 ;;
    5) err "I need python3 to read the model checksum list and it is not installed, so I will not install $name without proof it is the right file."; return 1 ;;
    3) err "The model checksum list has no entry for $name, so I will not install it without proof it is the right file."; return 1 ;;
    *) err "The model checksum list has a damaged entry for $name, so I will not install it without proof it is the right file."; return 1 ;;
  esac
  sha="${pin%% *}"; bytes="${pin##* }"
  # Both pins are required to install anything. Without them an existing file is left alone and nothing is fetched.
  if [[ "$sha" == "UNSET" || "$bytes" == "-" ]]; then
    local missing="checksum"; [[ "$sha" != "UNSET" ]] && missing="size"
    [[ "$sha" == "UNSET" && "$bytes" == "-" ]] && missing="checksum and size"
    if [[ -s "$final" ]]; then
      # stdout, not stderr: stderr carries only the one failure sentence, so this note cannot double up with a later refusal.
      log "$name has no pinned $missing yet, so I kept the file already in place untouched and downloaded nothing."
      return 0
    fi
    err "$name has no pinned $missing in the model checksum list, so I will not install it without proof it is the right file."
    return 1
  fi
  mkdir -p "$dir" 2>/dev/null || { err "I could not create the folder $dir, so $name was not downloaded."; return 1; }

  if [[ -s "$final" ]]; then
    # A .ready marker is only a note of a past check: it does not prove the bytes still match, so always re-hash.
    local fsz fhs
    fsz="$(_vd_size "$final")"; fhs="$(_vd_hash "$final")"
    if [[ -z "$fsz" || -z "$fhs" ]]; then _vd_unknown "$name"; return 1; fi
    if [[ -z "$bytes" || "$fsz" == "$bytes" ]] && [[ "$fhs" == "$sha" ]]; then
      _vd_mark_ready "$ready" "$sha" "$final" "$name" || return 1
      ok "$name already verified, skipping"; return 0
    fi
    # Never a separate early line: the fact rides on the success line or on the one failure sentence.
    replaced=1
  elif [[ -e "$final" || -L "$final" ]]; then
    # An EMPTY file in place is a bad file exactly like a mismatched one: it is replaced only by a verified download, and the
    # fact rides on the success line or the failure sentence the same way. (Nothing to hash, so nothing can match.)
    replaced=1; bad_file="empty file"; bad_copy="empty copy"; bad_art=an
  fi
  local rn=""
  (( replaced )) && rn=", and the $bad_file already there did not match its checksum so I left it untouched"

  # A stale marker must never outlive a replacement: if it cannot be removed, the download fails before anything is fetched.
  local rmrc=0
  if [[ -e "$ready" || -L "$ready" ]] && { rm -f -- "$ready" 2>/dev/null || rmrc=$?; (( rmrc != 0 )) || [[ -e "$ready" || -L "$ready" ]]; }; then
    if (( replaced )); then
      err "The $bad_file already there for $name did not match its checksum so I left it untouched, and I could not remove the old marker file ($ready), so remove it yourself and run this again."
    else
      err "I could not remove the old marker file ($ready) for $name, so remove it yourself and run this again."
    fi
    return 1
  fi
  if [[ -n "$bytes" ]]; then
    got=0
    if [[ -f "$part" ]]; then
      got="$(_vd_size "$part")"
      [[ -n "$got" ]] || { _vd_unknown "$name.part" "$rn"; return 1; }
    fi
    if (( got > bytes )); then _vd_rm "$part" "$name.part" "$rn" || return 1; got=0; fi
    need=$(( bytes - got )); have="$(_vd_free_bytes "$dir")"
    [[ -n "$have" ]] || { _vd_unknown "the free space in $dir" "$rn"; return 1; }
    if (( have < need )); then
      err "Not enough disk space for $name: it needs $(_vd_human "$need") more and only $(_vd_human "$have") is free in $dir, so free up space and run this again$rn."
      return 1
    fi
  fi

  local psz=""
  if [[ -f "$part" ]]; then
    psz="$(_vd_size "$part")"
    [[ -n "$psz" ]] || { _vd_unknown "$name.part" "$rn"; return 1; }
  fi
  if [[ -z "$bytes" || ! -f "$part" || "$psz" != "$bytes" ]]; then
    # Silent always: progress output on a terminal would print ahead of the one-sentence failure message.
    if ! curl -fL -s --retry 3 -C - -o "$part" "$url"; then
      # A shorter .part can only be judged once it is whole, so it is kept to resume. One that is already too long, or
      # full length with the wrong checksum, can never become the file: discard it now rather than cost a wasted run.
      if [[ -f "$part" ]]; then
        got="$(_vd_size "$part")"
        phs=""; [[ -n "$got" ]] && (( got == bytes )) && phs="$(_vd_hash "$part")"
        # Discard only on a real answer: a tool that failed (empty size or hash) leaves the file for a later, checkable run.
        if [[ -n "$got" ]] && { (( got > bytes )) || { (( got == bytes )) && [[ -n "$phs" && "$phs" != "$sha" ]]; }; }; then
          _vd_rm "$part" "$name.part" "$rn" || return 1
          err "The download of $name stopped and left a damaged partial file, so I discarded it and you can run this again$rn."
          return 1
        fi
      fi
      err "The download of $name stopped before it finished (network or server problem), so run this again and it will carry on from where it stopped$rn."
      return 1
    fi
  fi

  if [[ -n "$sha" ]]; then
    local qsz qhs
    qsz="$(_vd_size "$part")"; qhs="$(_vd_hash "$part")"
    if [[ -z "$qsz" || -z "$qhs" ]]; then _vd_unknown "$name.part" "$rn"; return 1; fi
    if [[ -n "$bytes" && "$qsz" != "$bytes" ]] || [[ "$qhs" != "$sha" ]]; then
      _vd_rm "$part" "$name.part" "$rn" || return 1
      err "The downloaded $name is damaged or is not the expected file, so I discarded it and kept any earlier copy, so run this again and if it repeats check the network$rn."
      return 1
    fi
  fi
  mv -f "$part" "$final" 2>/dev/null || { err "I could not move the finished $name into place in $dir$rn."; return 1; }
  # the file already there was replaced by now (mv succeeded): the marker sentence says that instead of "untouched"
  local rp=""; (( replaced )) && rp=", and it replaced the $bad_copy that did not match its checksum"
  if [[ -n "$sha" ]]; then _vd_mark_ready "$ready" "$sha" "$final" "$name" "$rp" || return 1; fi
  ok "$name downloaded and verified$( (( replaced )) && printf " (replaced %s %s that did not match its checksum)" "$bad_art" "$bad_copy")"
  return 0
}
