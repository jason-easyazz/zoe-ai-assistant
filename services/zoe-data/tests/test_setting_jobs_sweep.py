"""Switching a feature off removes the scheduled job it added (#3145).

The store is persistent, so every case is a real restart: a real SQLite file, ``start_scheduler()``, ``stop_scheduler()``.
Control (by hand, on a copy): without the ``setting_jobs.sweep`` call in ``start_scheduler`` the restart, survivor-set and
"does not fire" cases fail, because the job is still in the store.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import proactive.scheduler as scheduler
from proactive import setting_jobs

pytestmark = pytest.mark.ci_safe

_ROOT = Path(__file__).resolve().parents[1]

# job id -> (setting, a value that is on, a value that is off)
SETTINGS = {
    "ytmusic_cookie_refresh": ("ZOE_YTMUSIC_REFRESH_ENABLED", "true", "false"),
    "music_history_observe": ("ZOE_MUSIC_HISTORY", "on", "off"),
    "music_discovery_weekly": ("ZOE_MUSIC_DISCOVERY", "on", "off"),
    "ha_presence_poll": ("ZOE_HA_PRESENCE", "on", "off"),
}
FIRED: list[str] = []


def _job(name: str = "") -> None:
    FIRED.append(name)


@pytest.fixture
def store_url(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'jobs.sqlite'}"
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("POSTGRES_APSCHEDULER_URL", url)
    for name, on, _off in SETTINGS.values():
        monkeypatch.setenv(name, on)
    FIRED.clear()
    yield url
    scheduler.stop_scheduler()


def _lines(caplog) -> list[str]:
    """The sweep's own log lines (stopping a scheduler logs unrelated asyncio noise)."""
    return [r.getMessage() for r in caplog.records if r.name == setting_jobs.__name__]


def _start(add: tuple[str, ...] = (), *, due: bool = False, settle: float = 0.0) -> set[str]:
    """One life of the service: start, add jobs, stop. Returns the ids left in the store."""
    async def main():
        sched = scheduler.start_scheduler()
        try:
            if settle:
                await asyncio.sleep(settle)
            when = datetime.now(timezone.utc) + (timedelta(seconds=0.3) if due else timedelta(days=1))
            for job_id in add:
                sched.add_job(_job, "date", run_date=when, id=job_id, kwargs={"name": job_id}, replace_existing=True)
            store = sched._lookup_jobstore("default")
            with store.engine.connect() as conn:
                return {row.id for row in conn.execute(select(store.jobs_t.c.id))}
        finally:
            scheduler.stop_scheduler()
            await asyncio.sleep(0)

    return asyncio.run(main())


def test_the_table_and_this_file_cover_the_same_jobs():
    assert set(SETTINGS) == set(setting_jobs.OWNED)


@pytest.mark.parametrize("job_id", sorted(SETTINGS))
def test_on_restart_off_restart_removes_only_that_job(store_url, monkeypatch, caplog, job_id):
    others = {"reminder-made-up-1", "panel_provision_token_sweep", "multica_autopilot_made-up", *SETTINGS} - {job_id}
    everything = others | {job_id}
    _start(tuple(everything))
    assert _start() == everything, "a setting that stays on keeps its job across a restart"

    name, _on, off = SETTINGS[job_id]
    monkeypatch.setenv(name, off)
    caplog.set_level(logging.INFO, logger=setting_jobs.__name__)
    assert _start() == others
    assert [line.split(" (")[0] for line in _lines(caplog)] == [
        f"setting_jobs: removed job(s) whose setting is off: {job_id}"]

    caplog.clear()
    assert _start() == others and not _lines(caplog), "nothing left to remove: silent"


@pytest.mark.parametrize("setting,fires", [("on", True), ("off", False)])
def test_a_job_already_due_does_not_fire_once_more_after_its_setting_went_off(store_url, monkeypatch, setting, fires):
    _start(("music_history_observe",), due=True)
    time.sleep(0.5)  # due while the service was down, inside the 300 s misfire grace
    monkeypatch.setenv("ZOE_MUSIC_HISTORY", setting)
    _start(settle=0.5)
    assert FIRED == (["music_history_observe"] if fires else [])


def test_an_unclaimed_job_is_kept_and_named_in_one_line(store_url, caplog):
    _start(("retired_feature_job", "ytmusic_cookie_refresh_2"))
    assert _start() == {"retired_feature_job", "ytmusic_cookie_refresh_2"}
    assert _lines(caplog) == ["setting_jobs: 2 job(s) with no known owner, kept: retired_feature_job, ytmusic_cookie_refresh_2"]


def test_a_setting_that_cannot_be_read_keeps_its_job_and_the_rest_are_still_swept(store_url, monkeypatch, caplog):
    def unreadable():
        raise RuntimeError("no")

    _start(tuple(SETTINGS))
    monkeypatch.setitem(setting_jobs.OWNED, "ha_presence_poll", unreadable)
    monkeypatch.setenv("ZOE_MUSIC_DISCOVERY", "off")
    assert _start() == set(SETTINGS) - {"music_discovery_weekly"}
    assert "ha_presence_poll kept" in caplog.text


def test_a_store_error_is_one_line_and_startup_continues(store_url, monkeypatch, caplog):
    def broken(*_a):
        raise RuntimeError("store down")

    monkeypatch.setattr(setting_jobs, "select", broken)
    monkeypatch.setenv("ZOE_MUSIC_HISTORY", "off")
    assert _start(("music_history_observe",)) == {"music_history_observe"}
    assert _lines(caplog) == [
        "setting_jobs: sweep skipped (RuntimeError)"]


def test_the_id_query_is_plain_sql_on_postgres():
    store = SQLAlchemyJobStore(url="sqlite://")
    sql = str(select(store.jobs_t.c.id).compile(dialect=postgresql.dialect()))
    assert " ".join(sql.split()) == "SELECT apscheduler_jobs.id FROM apscheduler_jobs"


# ---- every scheduled job has an owner entry -------------------------------------------------------------------------

def _scheduled(source: str) -> list[tuple[str | None, list[ast.expr]]]:
    """(fixed job id or None, the ``if`` tests around it that read the environment) for each ``add_job`` call."""
    tree = ast.parse(source)
    consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
              for t in n.targets if isinstance(t, ast.Name)}
    out = []

    def visit(node, gates):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_job":
            value = next((k.value for k in node.keywords if k.arg == "id"), None)
            fixed = value.value if isinstance(value, ast.Constant) else consts.get(getattr(value, "id", ""))
            out.append((fixed, gates))
        if isinstance(node, ast.If):
            reads = any(w in ast.unparse(node.test) for w in ("environ", "getenv", "env_", "flag("))
            for child in node.body:
                visit(child, gates + [node.test] if reads else gates)
            for child in node.orelse:
                visit(child, gates)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, gates)

    visit(tree, [])
    return out


def _problems(files: dict[str, str]) -> list[str]:
    bad = []
    for rel, source in files.items():
        for job_id, gates in _scheduled(source):
            if job_id is None:
                bad.append(f"{rel}: run-time id")
            elif job_id not in setting_jobs.OWNED and (gates or job_id not in setting_jobs.ALWAYS_ON):
                bad.append(f"{rel}: {job_id}")
    return sorted(bad)


def _sources() -> dict[str, str]:
    return {p.relative_to(_ROOT).as_posix(): p.read_text(encoding="utf-8") for p in _ROOT.rglob("*.py")
            if not {"tests", "alembic", "__pycache__"} & set(p.relative_to(_ROOT).parts)}


def test_every_scheduled_job_has_an_owner_entry():
    files = {rel: s for rel, s in _sources().items() if "add_job(" in s}
    assert _problems(files) == [
        "multica_autopilot_sync.py: run-time id",  # KEPT_PREFIXES: multica_autopilot_
        "proactive/scheduler.py: run-time id",     # register_job; its callers are pinned below
    ], "a new scheduled job: add its id to proactive/setting_jobs.py (OWNED if a setting gates it, else ALWAYS_ON)"
    found = {job_id for s in files.values() for job_id, _ in _scheduled(s) if job_id}
    assert found == set(setting_jobs.OWNED) | set(setting_jobs.ALWAYS_ON), "an entry names a job no code adds"


def test_register_job_is_only_used_for_reminders():
    users = {rel for rel, s in _sources().items() if "register_job" in s and rel != "proactive/scheduler.py" and any(
        isinstance(n, ast.Name) and n.id == "register_job" for n in ast.walk(ast.parse(s)))}
    assert users == {"proactive/engine.py", "proactive/triggers/reminders.py"}, "a new register_job user needs an owner entry"


def test_control_the_guard_sees_an_unlisted_and_a_mislabelled_job():
    gated = 'if os.environ.get("ZOE_X") == "on":\n    s.add_job(f, id="{}")\n'
    assert _problems({"a.py": gated.format("new_job")}) == ["a.py: new_job"]
    assert _problems({"a.py": gated.format("panel_provision_token_sweep")}) == ["a.py: panel_provision_token_sweep"]
    assert _problems({"a.py": 's.add_job(f, id="new_job")'}) == ["a.py: new_job"]
    assert _problems({"a.py": gated.format("music_history_observe")}) == []


_VALUES = (None, "", " ", "on", "ON", "true", "True", "1", "yes", "off", "OFF", "false", "0", "no", "shadow", "banana")
_PLAIN_OFF = ("off", "OFF", "false", "0", "no")


def test_the_owner_reading_agrees_with_the_code_that_adds_the_job(monkeypatch):
    import os

    from presence import ha_presence

    adds = {"ha_presence_poll": lambda: ha_presence.mode() != "off"}
    for job_id, gates in _scheduled((_ROOT / "main.py").read_text(encoding="utf-8")):
        if gates:
            code = compile(ast.Expression(gates[-1]), "main.py", "eval")
            adds[job_id] = lambda code=code: eval(code, {"os": os})  # noqa: S307 - our own source
    assert set(adds) == set(setting_jobs.OWNED)
    for job_id, would_add in adds.items():
        name = SETTINGS[job_id][0]
        for value in _VALUES:
            monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
            owner_on = setting_jobs.OWNED[job_id]()
            if would_add():
                assert owner_on, f"{name}={value!r}: a wanted job would be removed"
            if value is None or value in _PLAIN_OFF:
                assert owner_on == would_add(), f"{name}={value!r}: the job would be left behind"
