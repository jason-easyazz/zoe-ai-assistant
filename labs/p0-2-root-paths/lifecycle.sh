# Sourced by run.sh (and by test_lifecycle.py, with a fake `docker`). POSIX sh. Lab-only.
# Every run names its own container and image uniquely, and teardown removes ONLY what this run recorded creating:
# never a fixed, shared name (a second run, or somebody else's container/image of that name, is never touched).

lab_init_names() {
  RUN_ID="$$-$(date +%s)-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
  NAME="p0-2-root-paths-lab-$RUN_ID"
  IMAGE="p0-2-root-paths-lab:run-$RUN_ID"
  MADE_CID=""     # the container id `docker create` returned for THIS run
  MADE_IMAGE=0    # 1 only after `docker build` of THIS run's tag succeeded
}

# lab_teardown <keep-image-flag> <ctx-dir>
lab_teardown() {
  if [ -n "$MADE_CID" ]; then
    docker rm -f "$MADE_CID" >/dev/null 2>&1 || true   # by the id this run created, never by a shared name
    MADE_CID=""
  fi
  if [ "$MADE_IMAGE" = 1 ] && [ "${1:-}" != "--keep-image" ]; then
    docker rmi "$IMAGE" >/dev/null 2>&1 || true        # this run's unique tag only; no -f
    MADE_IMAGE=0
  fi
  [ -z "${2:-}" ] || rm -rf "$2"
}
