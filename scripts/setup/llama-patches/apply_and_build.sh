#!/usr/bin/env bash
# Build llama.cpp b13004 + the swa-full state patch into a NEW directory.
# Never builds in, or modifies, the live tree (~/llama.cpp-b13004).
#
#   apply_and_build.sh [--cuda] [--src DIR] [--dest DIR] [--jobs N]
#
# Default is a CPU-only build (lab).  --cuda is the Jetson build (same flags as the live brain).
# The compile is heavy: it refuses to start (and pauses mid-build) while a voice landing is
# pending/running or MemAvailable is under 1.5 GB.
set -euo pipefail

LIVE="$HOME/llama.cpp-b13004"
SRC="$LIVE"           # read-only source of truth, copied (never built in)
DEST="$HOME/llama.cpp-b13004-swafix"
CUDA=0
JOBS=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH="$HERE/b13004-swa-full-state.patch"

while [ $# -gt 0 ]; do
  case "$1" in
    --cuda) CUDA=1 ;;
    --src) SRC="$2"; shift ;;
    --dest) DEST="$2"; shift ;;
    --jobs) JOBS="$2"; shift ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac
  shift
done

# realpath -m resolves symlinks and ".." even for a path that does not exist yet. Refuse a destination that IS the live tree,
# lies INSIDE it (the script would create files, apply the patch and build there) or CONTAINS it (rsync would write over it).
real() { realpath -m -- "$1" 2>/dev/null || echo "$1"; }
LIVE_REAL="$(real "$LIVE")"; DEST_REAL="$(real "$DEST")"
case "$DEST_REAL/" in
  "$LIVE_REAL"/*) echo "refusing: dest $DEST is, or is inside, the live tree $LIVE" >&2; exit 2 ;;
esac
case "$LIVE_REAL/" in
  "$DEST_REAL"/*) echo "refusing: dest $DEST contains the live tree $LIVE" >&2; exit 2 ;;
esac

clear_to_build() {
  [ -s "$HOME/.zoe/agent-tools/voice-pending.txt" ] && { echo "voice landing pending"; return 1; }
  if pgrep -af 'land_voice_pr.sh' | grep -v 'pgrep' | grep -vq 'bash -c'; then echo "voice landing running"; return 1; fi
  local m; m=$(awk '/MemAvailable/{print $2}' /proc/meminfo)
  [ "$m" -ge 1572864 ] || { echo "MemAvailable $m kB < 1.5 GB"; return 1; }
  return 0
}
until why=$(clear_to_build); do echo "waiting: $why"; sleep 60; done

mkdir -p "$DEST"
# copy the source, not the build products of the live tree
rsync -a --ignore-existing --exclude 'build-*' --exclude 'build.log' --exclude 'build.cfg.log' "$SRC"/ "$DEST"/
cd "$DEST"
if git apply --check "$PATCH" 2>/dev/null; then
  git apply "$PATCH"
elif git apply --check -R "$PATCH" 2>/dev/null; then
  echo "patch already applied"
else
  echo "patch does not apply to $DEST" >&2; exit 1
fi

if [ "$CUDA" = 1 ]; then
  BDIR=build-jetson
  CMAKE_ARGS=(-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=87 -DGGML_CUDA_FA=ON -DGGML_CUDA_GRAPHS=ON -DGGML_NATIVE=ON -DCMAKE_BUILD_TYPE=Release -DLLAMA_CURL=OFF)
else
  BDIR=build-cpu
  CMAKE_ARGS=(-DGGML_CUDA=OFF -DGGML_NATIVE=ON -DCMAKE_BUILD_TYPE=Release -DLLAMA_CURL=OFF)
fi
nice -n 19 cmake -B "$BDIR" "${CMAKE_ARGS[@]}"

# build in the background-able foreground; abort the compile if the box needs the memory back
# setsid: the build leads its own process group, so a pause signals cmake AND every compiler it spawned
setsid nice -n 19 cmake --build "$BDIR" --target llama-server -j"$JOBS" &
bp=$!
while kill -0 "$bp" 2>/dev/null; do
  sleep 20
  if ! why=$(clear_to_build); then
    echo "pausing build: $why"; kill -TERM -- "-$bp" 2>/dev/null || kill "$bp" 2>/dev/null || true; wait "$bp" || true
    until why=$(clear_to_build); do sleep 60; done
    echo "resuming"; setsid nice -n 19 cmake --build "$BDIR" --target llama-server -j"$JOBS" & bp=$!
  fi
done
wait "$bp"
echo "built: $DEST/$BDIR/bin/llama-server"
