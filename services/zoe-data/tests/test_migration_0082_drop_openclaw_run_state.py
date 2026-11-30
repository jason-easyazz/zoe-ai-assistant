"""Migration 0082: ``openclaw_run_state`` (a forget-gap copy of each chat request's words) is dropped.

SQLite scratch database through the same module-loading helper as the other migration tests (``ci_safe``); invented rows
only. Offline render runs the REAL chain with a dummy URL; no database is touched.

Negative controls run by hand: making ``upgrade()`` a no-op fails ``test_upgrade_drops_the_table_and_its_words`` and the
offline render; re-parenting 0082 onto 0080 fails ``test_chains_onto_0081_with_one_head``.
"""
from __future__ import annotations

import importlib.util
import io

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from test_feed_plumbing_stage0 import SVC, _DUMMY_URL, _migrate

pytestmark = pytest.mark.ci_safe

MIG = "0082_drop_openclaw_run_state.py"

_SHAPE_0001 = """CREATE TABLE openclaw_run_state (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, user_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'chat', status TEXT NOT NULL DEFAULT 'running',
    request_text TEXT, response_text TEXT, metadata TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)"""


def _tables(engine):
    return set(sa.inspect(engine).get_table_names())


@pytest.fixture
def engine(tmp_path):
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'zoe.db'}")
    with eng.begin() as c:
        c.exec_driver_sql(_SHAPE_0001)
        c.exec_driver_sql("CREATE INDEX idx_openclaw_run_state_session ON openclaw_run_state(session_id)")
        c.exec_driver_sql(
            "INSERT INTO openclaw_run_state (id, session_id, user_id, request_text, response_text) "
            "VALUES ('run-1', 'sess-1', 'member-quill', 'plink the zorbet lamp', 'Done, the zorbet lamp is plinked.')"
        )
    return eng


def test_upgrade_drops_the_table_and_its_words(engine):
    assert "openclaw_run_state" in _tables(engine)
    _migrate(engine, MIG)
    assert "openclaw_run_state" not in _tables(engine)
    with engine.begin() as c:
        idx = c.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    assert ("idx_openclaw_run_state_session",) not in idx
    _migrate(engine, MIG)                                    # rerun: a no-op, not an error


def test_downgrade_recreates_an_empty_table_and_upgrade_drops_it_again(engine):
    _migrate(engine, MIG)
    _migrate(engine, MIG, down=True)
    with engine.begin() as c:
        assert c.exec_driver_sql("SELECT count(*) FROM openclaw_run_state").scalar() == 0   # the words do not come back
        cols = {r[1] for r in c.exec_driver_sql("PRAGMA table_info(openclaw_run_state)").fetchall()}
    assert {"id", "session_id", "user_id", "request_text", "response_text", "started_at"} <= cols
    _migrate(engine, MIG)
    assert "openclaw_run_state" not in _tables(engine)


def test_chains_onto_0081_with_one_head():
    cfg = Config()
    cfg.set_main_option("script_location", str(SVC / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1, script.get_heads()
    me = script.get_revision("0082")
    assert me.down_revision == "0081" and script.get_revision("0081") is not None
    spec = importlib.util.spec_from_file_location("mig_0082", SVC / "alembic/versions" / MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "NO backup" in mod.__doc__ and "DELETES THE STORED REQUEST" in mod.__doc__


def test_upgrade_and_downgrade_render_offline(monkeypatch):
    monkeypatch.setenv("POSTGRES_URL", _DUMMY_URL)

    def render(fn, *args):
        buf = io.StringIO()
        cfg = Config(output_buffer=buf, stdout=buf)
        cfg.set_main_option("script_location", str(SVC / "alembic"))
        cfg.set_main_option("sqlalchemy.url", _DUMMY_URL)
        fn(cfg, *args, sql=True)
        return buf.getvalue()

    up = render(command.upgrade, "0081:0082")
    assert "DROP TABLE IF EXISTS openclaw_run_state" in up
    down = render(command.downgrade, "0082:0081")
    assert "CREATE TABLE IF NOT EXISTS openclaw_run_state" in down and "NOW()::TEXT" in down
