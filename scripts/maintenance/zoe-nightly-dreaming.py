#!/usr/bin/env python3
"""Run Zoe's nightly memory maintenance independently of model training."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

ZOE_DATA = pathlib.Path("/home/zoe/assistant/services/zoe-data")
sys.path.insert(0, str(ZOE_DATA))


def memory_quality_snapshot() -> dict:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
    from palace_client import open_palace_client  # refuses a client/format mismatch (B0.8)

    client = open_palace_client(str(pathlib.Path.home() / ".mempalace"))
    col = client.get_collection("mempalace_drawers")
    results = col.get(include=["metadatas"])
    statuses: dict[str, int] = {}
    for meta in results["metadatas"]:
        status = meta.get("status", "unknown")
        statuses[status] = statuses.get(status, 0) + 1

    entry = {"ts": time.time(), "date": time.strftime("%Y-%m-%d"), **statuses}
    import night_dry_run
    if night_dry_run.skip("file.memory_quality_log"):        # a practice run reads the store, appends nothing
        return entry
    log = pathlib.Path.home() / "training" / "data" / "memory-quality-log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
    return entry


async def run_dreaming(db) -> list:
    """The dreaming cycle for every chat-turn owner minus synthetic ids - with the user lookup done HERE, so an empty set is a POSITIVE signal.

    ``memory_digest.run_dreaming_for_all`` swallows a failed lookup (logs ``could not list users`` and returns ``[]``), which the CLI printed as "0 users processed", the same as a
    household with nobody to dream for. Here a failed lookup RAISES (``main`` prints ``Dreaming cycle failed`` and exits 1) and a successful one prints
    ``DREAMING_USERS lookup=ok users=N``, which the night window requires before it will call a zero-user night idle. Same set and same per-user cycle as the service's function."""
    import memory_digest as md

    user_ids = await md._list_user_ids(md._message_owner_users_sql(today_only=False), db=db)
    user_ids = md.drop_synthetic_users(user_ids, pass_name="dreaming", log=md.logger)
    print(f"DREAMING_USERS lookup=ok users={len(user_ids)}")
    results = []
    for idx, uid in enumerate(user_ids):
        results.append(await md.run_dreaming_cycle(uid, db=db, run_agent_sync_phase=(idx == 0)))
    return results


async def run_music_digest(db) -> list:
    from memory_digest import run_music_taste_digest_for_all

    return await run_music_taste_digest_for_all(db=db)


def surface_count_logs() -> None:
    """Print the counts-only ``OPEN_LOOPS user=… extracted=… inserted=…`` and ``ANTICIPATION mode=… events=… stored=…`` lines.

    This runner configures no logging, so Python's last-resort handler shows
    WARNING+ only. Attach a handler to the counts-only loggers rather than raising the
    root level: memory_digest's other INFO lines carry fact text.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    for name in ("memory_digest.open_loops", "anticipation"):      # both log counts and ids only, never a title or a fact
        counts = logging.getLogger(name)
        counts.setLevel(logging.INFO)
        counts.addHandler(handler)
        counts.propagate = False


# ── Weekly drawers-index compaction trigger (flag-dark on the service side) ──────────
# chroma 1.x never compacts the HNSW index; demo-user churn leaves tombstones (1,591
# elements for 258 rows on 2026-10-04 → empty owner-filtered queries). On the configured
# weekday this job asks zoe-data for the index health and, when a compaction is advised,
# asks zoe-data to compact IN-PROCESS. The rebuild is never done from here: a second
# chroma client must not delete the live collection under the running service.
_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4,
             "saturday": 5, "sunday": 6}
_DEFAULT_COMPACT_DAY = 6  # Sunday, Zoe-local


def compaction_day_index(raw: str | None) -> int:
    """``ZOE_MEMORY_INDEX_COMPACT_DAY`` → weekday index (Mon=0). Accepts a name, a
    3-letter prefix or 0-6; anything else is the default (Sunday)."""
    text = (raw or "").strip().lower()
    if text.isdigit() and 0 <= int(text) <= 6:
        return int(text)
    for name, ix in _WEEKDAYS.items():
        if text and name.startswith(text[:3]) and len(text) >= 3:
            return ix
    return _DEFAULT_COMPACT_DAY


def index_compaction_decision(now_local: datetime.datetime, health: dict | None, *,
                              day: int = _DEFAULT_COMPACT_DAY) -> tuple[bool, str]:
    """(run?, reason). Pure: the clock and the health payload are injected."""
    if now_local.weekday() != day:
        return False, f"not compaction day (today={now_local.strftime('%a')}, day={day})"
    if not isinstance(health, dict):
        return False, "index health unavailable"
    if health.get("maintenance_blocked") is True:
        return False, f"maintenance gate CLOSED — operator recovery needed: {health.get('maintenance_reason')}"
    ratio = health.get("tombstone_ratio")
    advised = health.get("compaction_advised")
    if advised is True:
        return True, f"advised: ratio={ratio} >= {health.get('threshold')}"
    if advised is False:
        return False, f"not advised: ratio={ratio}"
    # Unknown ratio (no persisted index metadata AND no write-ahead log to count from, or an
    # unreadable pickle): never skip indefinitely — compact at most once per period (this
    # runs once on the compaction day), but only when there is something to rebuild.
    if int(health.get("live_rows") or 0) > 0:
        return True, f"ratio unknown ({health.get('note') or 'no index metadata'}) — compacting once this period"
    return False, "ratio unknown and no live rows — nothing to compact"


def _api(method: str, path: str, timeout: float) -> tuple[int, dict]:
    base = os.environ.get("ZOE_DATA_URL", "http://127.0.0.1:8000").rstrip("/")
    headers = {"Accept": "application/json"}
    token = os.environ.get("ZOE_INTERNAL_TOKEN", "")
    if token:
        headers["X-Internal-Token"] = token   # never printed
    req = urllib.request.Request(base + path, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — loopback API
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"{}")
        except Exception:  # noqa: BLE001
            body = {}
        return exc.code, body if isinstance(body, dict) else {"detail": body}


def weekly_index_compaction(now_local: datetime.datetime | None = None) -> int:
    """0 = nothing to do / done; 1 = the compaction itself failed (operator attention)."""
    if now_local is None:
        from time_utils import zoe_timezone  # services/zoe-data is on sys.path (see top)

        now_local = datetime.datetime.now(zoe_timezone())
    day = compaction_day_index(os.environ.get("ZOE_MEMORY_INDEX_COMPACT_DAY"))
    if now_local.weekday() != day:
        print(index_compaction_decision(now_local, None, day=day)[1])
        return 0
    try:
        status, health = _api("GET", "/api/memories/maintenance/index-health", timeout=30)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"index health unavailable: {exc}", file=sys.stderr)
        return 0
    if status != 200:
        print(f"index health unavailable: HTTP {status} {health.get('detail', '')}", file=sys.stderr)
        return 0
    print(json.dumps({k: health.get(k) for k in ("live_rows", "elements_added", "tombstone_ratio",
                                                   "ratio_known", "compaction_advised", "fresh", "note",
                                                   "maintenance_blocked", "maintenance_reason")}))
    run, reason = index_compaction_decision(now_local, health, day=day)
    blocked = health.get("maintenance_blocked") is True
    print(reason, file=(sys.stderr if blocked else sys.stdout))
    if not run:
        return 1 if blocked else 0
    import night_dry_run
    if night_dry_run.skip("api.compact_index"):        # a practice run: the health GET and the decision ran; the POST is counted, never sent
        print("practice run: the compaction request is NOT sent")
        return 0
    try:
        status, result = _api("POST", "/api/memories/maintenance/compact-index", timeout=900)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"compaction request failed: {exc}", file=sys.stderr)
        return 1
    if status == 404:
        print("compaction disabled on the service (ZOE_MEMORY_INDEX_COMPACT off) — manual fallback: "
              "scripts/maintenance/compact_drawers_index.py --compact")
        return 0
    print(json.dumps(result, indent=2, default=str))
    if status == 409:
        print("compaction busy (in-flight memory work did not drain, or one is already running) — "
              "skipped this period, not a failure")
        return 0
    if result.get("status") == "blocked" or result.get("maintenance_blocked") is True:
        print("compaction FAILED CLOSED — the drawers collection is unavailable until an operator restores "
              f"the backup (runbook §22): backup_tar={result.get('backup_tar')}", file=sys.stderr)
    return 0 if status == 200 and result.get("ok") else 1


def parse_args(argv: list[str] | None = None):
    """``--skip-compaction`` / ``--only-compaction``: the 12B night window (scripts/night/) runs this script
    while zoe-data is DOWN. The weekly index-compaction trigger asks zoe-data over HTTP, so in that run it is
    skipped (``--skip-compaction``) and run again after zoe-data is back (``--only-compaction``); without
    this a Sunday's compaction would be silently lost ("index health unavailable" returns 0)."""
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--skip-compaction", action="store_true",
                       help="memory snapshot + dreaming + music digest only (zoe-data is down)")
    group.add_argument("--only-compaction", action="store_true",
                       help="only the weekly drawers-index compaction trigger (needs zoe-data up)")
    ap.add_argument("--dry-run", action="store_true",
                    help="practice run (night_dry_run): NO write, the same model calls, reads approximate; the compaction trigger reads the index health "
                         "and decides, and its POST is counted, never sent; output is counts only")
    return ap.parse_args(argv)


def run_compaction_trigger() -> int:
    print("\n=== Weekly drawers index compaction ===")
    try:
        rc = weekly_index_compaction()
    except Exception as exc:  # noqa: BLE001 — never let the trigger fail the night's run
        print(f"Index compaction trigger failed: {exc}", file=sys.stderr)
        rc = 0
    if rc:
        print("Index compaction FAILED — see MEMORY_INDEX_COMPACT in the zoe-data log", file=sys.stderr)
        return 1
    return 0


async def main(skip_compaction: bool = False, only_compaction: bool = False, dry_run: bool = False) -> int:
    """``dry_run``: stdout is exactly ONE counts-only line (``NIGHT_DRY_RUN job=dreaming ...``); everything else this run prints
    (headings, the snapshot, progress, the trigger's lines, the counts loggers) goes to stderr, at this one choke point."""
    if not dry_run:
        return await _main(skip_compaction, only_compaction, False)
    import contextlib
    import night_dry_run

    out = sys.stdout
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return await _main(skip_compaction, only_compaction, True)
    finally:                                          # also when the job raises: the counts so far, still one line
        print(night_dry_run.line("dreaming"), file=out, flush=True)


async def _main(skip_compaction: bool, only_compaction: bool, dry_run: bool) -> int:
    import night_dry_run
    if dry_run:
        night_dry_run.enable()                  # BEFORE the pool opens: the pool is then read only at the server too
    if only_compaction:
        rc = run_compaction_trigger()
        if not rc:
            print("\nzoe-nightly-dreaming: compaction trigger complete")
        return rc

    from db_pool import close_pool, get_db_ctx, init_pool

    surface_count_logs()

    try:
        await init_pool()
    except Exception as exc:
        print(f"Database pool initialisation failed: {exc}", file=sys.stderr)
        return 1

    try:
        print("=== Memory quality snapshot ===")
        try:
            snapshot = memory_quality_snapshot()
            print(json.dumps(snapshot, indent=2))
        except Exception as exc:
            print(f"Memory quality check failed: {exc}", file=sys.stderr)
            return 1

        async with get_db_ctx() as db:
            print("\n=== Dreaming memory cycle ===")
            try:
                dreaming_results = await run_dreaming(db)
                print(f"Dreaming cycle complete: {len(dreaming_results)} users processed")
                for row in ([] if dry_run else dreaming_results):     # a row can carry memory text (the lint report): a practice run prints counts only
                    print(json.dumps(row, indent=2))
            except Exception as exc:
                print(f"Dreaming cycle failed: {exc}", file=sys.stderr)
                return 1

            print("\n=== Music taste digest ===")
            try:
                music_results = await run_music_digest(db)
                print(f"Music taste digest complete: {len(music_results)} users processed")
                for row in ([] if dry_run else music_results):
                    print(json.dumps(row, indent=2))
            except Exception as exc:
                print(f"Music taste digest failed: {exc}", file=sys.stderr)
                return 1

        if skip_compaction:
            print("\n=== Weekly drawers index compaction === skipped (--skip-compaction: zoe-data is down; "
                  "the night window runs --only-compaction once it is back)")
        elif run_compaction_trigger():
            return 1

        print("\nzoe-nightly-dreaming: complete")
        return 0
    finally:
        await close_pool()


if __name__ == "__main__":
    _args = parse_args()
    raise SystemExit(asyncio.run(main(skip_compaction=_args.skip_compaction,
                                      only_compaction=_args.only_compaction, dry_run=_args.dry_run)))
