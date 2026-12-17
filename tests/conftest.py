"""
Pytest Configuration
====================

Shared fixtures and configuration for all tests.
"""

import pytest
import asyncio
import sys
import os

# Add active source paths. services/zoe-core (the dormant Pi brain lane) is
# TypeScript and is not on the Python path; docs/archive no longer exists.
#
# zoe-data ONLY. services/zoe-auth used to be inserted here too (4b8a944b, for
# "auth contract tests" that live under services/zoe-auth/tests and never load
# this conftest), and because it was inserted LAST it sat at sys.path[0]: its
# `models/` package and `main.py` shadowed zoe-data's `models.py` and `main.py`
# for every test under tests/. Alone, tests/unit still passed because nothing
# there imports `models` by that name; any run that collects tests/unit together
# with a services/zoe-data test whose router does `from models import ...`
# (one pytest invocation, as a developer does) failed those tests with
# `ImportError: cannot import name 'PersonCreate' from 'models'` (2026-10-04,
# PR #1827). The zoe-auth lane sets its own PYTHONPATH (validate.yml) and does
# not need this file. Pinned by tests/unit/test_conftest_path_isolation.py.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'services/zoe-data'))

# Never the live Home Assistant bridge, for every test under tests/ (unit, integration, e2e): a test whose fake misses the
# sender must hit a dead port, not post a real device command to the house. UNCONDITIONAL (never setdefault), before any
# zoe-data import: several modules read the address at import. The zoe-data suite has the same line in its own conftest.
os.environ["ZOE_HA_BRIDGE_URL"] = "http://127.0.0.1:9"

# Pin the household palace off the live directory for every test under tests/ too (the
# zoe-data suite has its own pin in services/zoe-data/tests/conftest.py). Without it a tests/
# module that imports memory_service opens ~/.mempalace; live_store_guard now refuses that
# from a pytest session, and the pin is what makes the integration lane run against a scratch
# store instead. Reuse the zoe-data pin's directory when both conftests load in one session.
import atexit
import shutil
import tempfile

if "memory_service" not in sys.modules:
    _stores = os.environ.get("ZOE_TEST_STORES_DIR") or tempfile.mkdtemp(prefix="zoe-test-stores-")
    if "ZOE_TEST_STORES_DIR" not in os.environ:
        os.environ["ZOE_TEST_STORES_DIR"] = _stores
        atexit.register(shutil.rmtree, _stores, ignore_errors=True)
    os.environ["MEMPALACE_DATA_DIR"] = os.path.join(_stores, "mempalace")
    os.environ["ZOE_MEMORY_REJECT_LEDGER"] = os.path.join(_stores, "memory-reject-ledger.json")
    # ... and the app log: a test that enters the zoe-data lifespan attaches a handler writing to $ZOE_LOG_DIR (the live
    # server's ~/.zoe-logs/zoe-data.app.log by default). See services/zoe-data/tests/conftest.py.
    os.environ["ZOE_LOG_DIR"] = os.path.join(_stores, "logs")
    # ... and the router retrain ledger: every forget / user delete reaches it (struggle_proposals.forget_events / forget_user).
    # Unpinned, a tests/unit delete_user test tombstoned a synthetic user in the live ~/.zoe/router_retrain (2026-10-19).
    os.environ["ZOE_ROUTER_RETRAIN_DIR"] = os.path.join(_stores, "router_retrain")

# The local utterance-text logs + one-off backup dir (local_text_logs): MemoryService.delete_user / the forget cascade REWRITE them
# household-wide. UNCONDITIONAL (not inside the memory_service guard above): unpinned, a tests/unit delete_user test strips the
# household's real router text and empties its real intent-miss log. Guarded by tests/unit/test_text_log_isolation.py.
_text_dir = os.environ.get("ZOE_TEST_STORES_DIR") or tempfile.mkdtemp(prefix="zoe-test-stores-")
if "ZOE_TEST_STORES_DIR" not in os.environ:
    os.environ["ZOE_TEST_STORES_DIR"] = _text_dir
    atexit.register(shutil.rmtree, _text_dir, ignore_errors=True)
os.environ["ZOE_ROUTER_HEAD_LOG"] = os.path.join(_text_dir, "router_head_shadow.jsonl")
os.environ["ZOE_INTENT_MISS_LOG"] = os.path.join(_text_dir, "intent-misses.jsonl")
os.environ["ZOE_ADHOC_BACKUP_DIR"] = os.path.join(_text_dir, "adhoc-backups")

_ERASE_PATHS = {
    "ZOE_ROUTER_HEAD_LOG": "router_head_shadow.jsonl",
    "ZOE_INTENT_MISS_LOG": "intent-misses.jsonl",
    "ZOE_VOICE_STT_LOG": "voice_stt.jsonl",
    "ZOE_TELEGRAM_STT_CAPTURE_DIR": "telegram-capture",
    "ZOE_RECALL_GATE_TRACE_DIR": "recall-gate-trace",
    "ZOE_ADHOC_BACKUP_DIR": "adhoc-backups",
}
_erase_dir = tempfile.mkdtemp(prefix="zoe-test-stores-erase-")
atexit.register(shutil.rmtree, _erase_dir, ignore_errors=True)
for _var, _leaf in _ERASE_PATHS.items():
    os.environ[_var] = os.path.join(_erase_dir, _leaf)


@pytest.fixture(autouse=True)
def _local_erase_paths_are_per_test(monkeypatch, tmp_path):
    for name, leaf in _ERASE_PATHS.items():
        monkeypatch.setenv(name, str(tmp_path / "zoe-test-stores-local" / leaf))


@pytest.fixture(scope="session")
def event_loop():
    """Create event loop for async tests."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def mock_db():
    """Create a mock database connection."""
    import tempfile
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    yield path
    os.unlink(path)


@pytest.fixture
def mock_user():
    """Return a mock user for testing."""
    return {
        "id": "test_user_123",
        "username": "testuser",
        "email": "test@example.com"
    }


@pytest.fixture
def mock_track():
    """Return a mock track for testing."""
    return {
        "track_id": "test_track_123",
        "provider": "youtube_music",
        "title": "Test Song",
        "artist": "Test Artist",
        "album": "Test Album",
        "duration_ms": 180000,
        "album_art_url": "https://example.com/art.jpg"
    }


@pytest.fixture
def mock_playlist():
    """Return a mock playlist for testing."""
    return {
        "id": "test_playlist_123",
        "name": "Test Playlist",
        "track_count": 10,
        "user_id": "test_user_123"
    }


@pytest.fixture
def mock_device():
    """Return a mock device for testing."""
    return {
        "id": "test_device_123",
        "name": "Test Speaker",
        "type": "speaker",
        "room": "Living Room",
        "is_online": True,
        "capabilities": ["audio"]
    }


@pytest.fixture
def mock_household():
    """Return a mock household for testing."""
    return {
        "id": "test_household_123",
        "name": "Test Family",
        "owner_id": "test_user_123",
        "members": [
            {"user_id": "test_user_123", "role": "owner"},
            {"user_id": "test_user_456", "role": "member"}
        ]
    }


def _load_home_write_guard():
    """tools/ci/home_write_guard.py, loaded by path (one module however many lanes' conftests load it)."""
    import importlib.util
    name = "zoe_home_write_guard"
    src = os.path.join(PROJECT_ROOT, "tools", "ci", "home_write_guard.py")
    if name not in sys.modules:
        if not os.path.isfile(src):
            return None          # a copy of this conftest outside the repo (the isolation tests copy it into a bare tree): no guard
        spec = importlib.util.spec_from_file_location(name, src)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


_home_write_guard = _load_home_write_guard()
if _home_write_guard is not None:
    _home_write_guard.install(checkout=PROJECT_ROOT)
# test_sys_modules_stub_guard.py builds two throwaway suites INSIDE tests/unit on purpose (they must run under this lane's
# conftest.py) and removes them: the one deliberate writer into the checkout.
if _home_write_guard is not None:
    _home_write_guard.allow(os.path.join(PROJECT_ROOT, "tests", "unit", "stubguard_"))


@pytest.fixture(autouse=True)
def _no_writes_under_the_real_home_or_the_checkout(request):
    """A ``ci_safe`` test that writes under the real home directory or into the checkout fails, naming the path
    (tools/ci/home_write_guard.py). Unmarked tests are not enforced: they run only on the device, where their writes were never measured."""
    if _home_write_guard is None:
        yield
        return
    yield from _home_write_guard.fixture_body(enforce=request.node.get_closest_marker("ci_safe") is not None, request=request)


@pytest.fixture(autouse=True)
def _night_and_self_review_dirs_are_per_test(monkeypatch, tmp_path):
    """``MemoryService.delete_user`` and the forget cascade reach the night pre-pass's proposals and the self-review records, which
    default under ``~/.zoe``. The zoe-data suite pins them per test; this lane did not, and ``test_memory_service_fixes.py`` wrote
    ``~/.zoe/night-extract/.erased.json`` on every run (found 2026-11-14 by the home-write guard)."""
    monkeypatch.setenv("ZOE_NIGHT_EXTRACT_DIR", str(tmp_path / "night-extract"))
    monkeypatch.setenv("ZOE_SELF_REVIEW_DIR", str(tmp_path / "self-review"))
    monkeypatch.setenv("ZOE_SELF_REVIEW_IMPROVER_DIR", str(tmp_path / "self-improver"))
    # ... and the two stores the same erasers REWRITE or DELETE in (recall_gate_trace.erase_*, the pendant re-pass work files).
    # Nothing was written there in a clean home, which is why no write showed: on a box that has them, a delete_user test edits them.
    monkeypatch.setenv("ZOE_RECALL_GATE_TRACE_DIR", str(tmp_path / "recall-gate-trace"))
    monkeypatch.setenv("ZOE_OMI_REPASS_DIR", str(tmp_path / "omi-repass"))
    yield


@pytest.fixture(autouse=True)
def _forget_session_epochs_are_per_test(tmp_path, monkeypatch):
    """``forget_session`` keeps member -> forget-epoch in a file under the home directory that the live service reads. Any
    test reaching a real forget path used to write that REAL file (found 2026-11-14: five entries, one for a real member id),
    and a later test then saw ``sess~f<epoch>`` instead of ``sess`` depending on run order. Every test gets its own empty
    store; the module itself also refuses the real path under pytest."""
    try:
        import forget_session
    except Exception:  # noqa: BLE001 - not importable in this lane: nothing to isolate
        yield
        return
    monkeypatch.setattr(forget_session, "_PATH", tmp_path / "forget_session_epochs.json")
    monkeypatch.setattr(forget_session, "_EPOCH", {})
    monkeypatch.setattr(forget_session, "_LOADED", False)
    yield
