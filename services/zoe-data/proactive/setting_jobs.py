"""Which setting owns which scheduled job, and the start-up sweep that removes the jobs of settings that are off.

The job store is persistent, so a job added while a setting was on used to keep firing after the setting was turned
off (issue #3145). ``start_scheduler`` calls ``sweep`` once, before any stored job can run.

A wrong delete is worse than a miss, so the sweep removes ONE thing: an exact id in ``OWNED`` whose setting reads off.
Never a prefix. A job nobody claims is kept and named in one log line; a setting that cannot be read keeps its job.

Adding a scheduled job? Add its id here (``tests/test_setting_jobs_sweep.py`` fails until you do).
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

from apscheduler.jobstores.base import JobLookupError
from sqlalchemy import select

from typed_env import env_bool, flag

log = logging.getLogger(__name__)

# job id -> "is its setting on?". Each reading is on whenever the code that adds the job would add it (pinned by test). A
# value only the feature rejects (e.g. ZOE_YTMUSIC_REFRESH_ENABLED=yes) reads on here: the job is kept, never wrongly removed.
OWNED: dict[str, Callable[[], bool]] = {
    "ytmusic_cookie_refresh": lambda: env_bool("ZOE_YTMUSIC_REFRESH_ENABLED", False),
    "music_history_observe": lambda: env_bool("ZOE_MUSIC_HISTORY", True),
    "music_discovery_weekly": lambda: env_bool("ZOE_MUSIC_DISCOVERY", False),
    "ha_presence_poll": lambda: flag("ZOE_HA_PRESENCE") != "off",
}

# Fixed ids that no setting switches off.
ALWAYS_ON: dict[str, str] = {
    "panel_provision_token_sweep": "credential hygiene: revokes pairing tokens nobody collected",
}

# Ids made at run time. Known, so not reported as unclaimed; never swept.
KEPT_PREFIXES: dict[str, str] = {
    "reminder-": "people's reminders; removed only by the reminder code",
    "multica_autopilot_": "some run household tasks in this process, so ZOE_MULTICA=off alone does not prove them unwanted",
}


def sweep(scheduler: Any, store: Any) -> list[str]:
    """Remove the stored jobs whose setting is off; return their ids. Never raises: start-up must continue.

    Reads ids only, through the store's own table, so it runs on SQLite and PostgreSQL alike. ``get_jobs()`` is avoided on
    purpose: it unpickles every job and DELETES any it cannot restore.
    """
    started = time.perf_counter()
    removed: list[str] = []
    try:
        with store.engine.connect() as conn:
            ids = [row.id for row in conn.execute(select(store.jobs_t.c.id))]
        for job_id in ids:
            is_on = OWNED.get(job_id)
            if is_on is None:
                continue
            try:
                if is_on():
                    continue
                scheduler.remove_job(job_id)
                removed.append(job_id)
            except JobLookupError:
                pass  # already gone
            except Exception as exc:  # noqa: BLE001 - one bad job must not stop the others
                log.warning("setting_jobs: job %s kept, could not decide or remove (%s)", job_id, type(exc).__name__)
        unclaimed = sorted(
            i for i in ids if i not in OWNED and i not in ALWAYS_ON and not i.startswith(tuple(KEPT_PREFIXES))
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("setting_jobs: sweep skipped (%s)", type(exc).__name__)
        return removed
    if removed:
        log.info("setting_jobs: removed job(s) whose setting is off: %s (%.1f ms)",
                 ", ".join(removed), (time.perf_counter() - started) * 1000)
    if unclaimed:
        log.warning("setting_jobs: %d job(s) with no known owner, kept: %s", len(unclaimed), ", ".join(unclaimed[:20]))
    return removed
