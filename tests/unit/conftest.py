"""tests/unit guard: a test module must not leave a STUB under a real repo module's name in ``sys.modules``.

Why this exists (2026-10-07): ``test_intent_router.py`` installed stub ``memory_digest`` / ``openclaw_ws`` /
``database`` ... modules at import time and relied on a ``teardown_module`` hook to pop them. Import time is
collection time, so the stubs were live for every other test module collected or run in the same process, and the
hook never ran at all when that module's tests were deselected (``-k``, ``-m``, ``--deselect``). Result: every later
``import memory_digest`` returned the empty stub and ``tests/unit/test_zmb_*`` failed 22-31 tests with
``module 'memory_digest' has no attribute '_load_todays_messages'`` — in an order- and selection-dependent way, so it
looked like flakiness.

The rule this file enforces: stubs belong in a fixture (``monkeypatch.setitem(sys.modules, ...)`` or a
snapshot/restore fixture), never at module scope. After every test module (and before the first), any entry in
``sys.modules`` whose name is one of the repo's own ``services/zoe-data`` modules but which is a stub — a
``MagicMock``/``SimpleNamespace`` or a module object with no ``__file__`` — fails the run with a message that names
the module and the way to fix it. Stubs are also evicted at collection time (``pytest_collectstart``) so a later
module's module-scope ``from x import y`` cannot hit one. Pinned by ``test_sys_modules_stub_guard.py``.
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import types
import unittest.mock as mock
from pathlib import Path

import pytest

# A unit test that imports zoe-data modules (memory_service, the forget paths) reaches the Zoe OS shadow client; its state directory
# defaults to the LIVE ~/.zoe/os-shadow. Pin it to an empty per-session directory and the switch off before anything is imported.
# UNCONDITIONAL (never setdefault): an inherited value - the live dir, or an empty one that falls back to it - must not survive.
# shadow-pin-start
os.environ["ZOE_OS_SHADOW_DIR"] = tempfile.mkdtemp(prefix="zoe-unit-os-shadow-")
os.environ["ZOE_OS_LIST_SHADOW"] = "off"
# shadow-pin-end

_ZOE_DATA = Path(__file__).resolve().parents[2] / "services" / "zoe-data"

# No test may inherit the CALLER's git config. A `git commit` in a test's temp repo otherwise runs whatever the caller configured:
# a signing program (`commit.gpgsign`), a credential helper, `core.hooksPath` hooks, an `init.defaultBranch`. Measured 2026-11-14 with the
# network blocked: 18 `ci_safe` files of this lane failed (279 tests across both lanes) only because the box's commit-signing program could not reach its server. A neutral identity is
# supplied, so a box with no identity (a GitHub runner) and an owner's box see the same git. Pinned by tests/unit/test_git_config_isolation.py.
_GIT_HOME = tempfile.mkdtemp(prefix="zoe-test-git-")
atexit.register(shutil.rmtree, _GIT_HOME, ignore_errors=True)
_GIT_CONFIG = os.path.join(_GIT_HOME, "gitconfig")
with open(_GIT_CONFIG, "w", encoding="utf-8") as _fh:
    _fh.write("[user]\n\tname = Zoe Test\n\temail = zoe-test@example.invalid\n")
os.environ.update(GIT_CONFIG_GLOBAL=_GIT_CONFIG, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")

# ``forget_session`` (stdlib-only) keeps its epochs at a module-level path under ``~/.zoe`` with no env knob. Session-wide pin here, so a
# module-scoped fixture or a thread that outlives its test still cannot reach the live file; the autouse fixture below adds per-test isolation.
_STATE_DIR = tempfile.mkdtemp(prefix="zoe-unit-state-")
atexit.register(shutil.rmtree, _STATE_DIR, ignore_errors=True)
import forget_session as _forget_session  # noqa: E402

_forget_session._PATH = Path(_STATE_DIR) / "forget_session_epochs.json"


def _repo_module_names() -> frozenset[str]:
    names = {p.stem for p in _ZOE_DATA.glob("*.py") if not p.name.startswith(("test_", "__"))}
    names |= {p.name for p in _ZOE_DATA.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    return frozenset(names)


_REPO_MODULES = _repo_module_names()
# Stubs found while COLLECTING (they were installed at import time by an earlier module). They are evicted
# immediately - so the next module's collection-time imports get the real module - and reported by the fixture below.
_PENDING: dict[str, str] = {}


def stubbed_repo_modules(modules=None) -> dict[str, str]:
    """``{name: why}`` for every sys.modules entry under a repo module's name that is a stub, not the real module."""
    modules = sys.modules if modules is None else modules
    found: dict[str, str] = {}
    for name in _REPO_MODULES:
        mod = modules.get(name)
        if mod is None:
            continue
        if isinstance(mod, (mock.NonCallableMock, types.SimpleNamespace)):
            found[name] = f"a {type(mod).__name__} object"
        elif not getattr(mod, "__file__", None) and not getattr(mod, "__path__", None):
            found[name] = "a module object with no __file__"
    return found


def _evict_stubs() -> dict[str, str]:
    """Remove every stub from sys.modules (the next import loads the real module again) and return what was removed."""
    stubs = stubbed_repo_modules()
    for name in stubs:
        sys.modules.pop(name, None)
    return stubs


def pytest_configure(config) -> None:
    """Arm the offline guard for the OFFLINE TIER's files in this lane (tools/ci/offline_guard.py): a tier test that
    reaches for a non-loopback address fails by name. Pinned by tests/unit/test_offline_tier.py."""
    if any(getattr(p, "ZOE_OFFLINE_GUARD_PLUGIN", False) for p in config.pluginmanager.get_plugins()):
        return                                # already loaded with -p (offline_tier.py, --offline-tier)
    import importlib.util
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "ci", "offline_guard.py")
    if not os.path.isfile(src) or config.pluginmanager.has_plugin("offline_guard"):
        return                                # a copy of this conftest outside the repo (isolation tests), or already registered
    spec = importlib.util.spec_from_file_location("offline_guard", src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("offline_guard", mod)
    spec.loader.exec_module(mod)
    config.pluginmanager.register(mod, "offline_guard")


def pytest_collectstart(collector) -> None:
    """Collection-time guard: evict stubs left by an already-imported module BEFORE the next module is imported.

    Import time is collection time, so a module-scoped fixture alone runs too late - a later module doing
    ``from memory_digest import _load_todays_messages`` at module scope would already have died with a collection
    error on the stub. The leak is recorded in ``_PENDING`` and surfaced as a failure by the fixture.
    """
    if isinstance(collector, pytest.Module):
        _PENDING.update(_evict_stubs())


def _fail_on_stubs(when: str, module_name: str) -> None:
    # Evict (not just report): a stub left in sys.modules would make every later module fail the same way, which is
    # the cascade this guard exists to stop.
    found = {**_PENDING, **_evict_stubs()}
    _PENDING.clear()
    if not found:
        return
    lines = "\n".join(f"  - sys.modules[{n!r}] is {why}" for n, why in sorted(found.items()))
    pytest.fail(
        f"sys.modules stub leak ({when} {module_name}; the stubs were evicted so later modules see the real ones):\n{lines}\n"
        "A test module left a stub under a real repo module's name, so every later `import` of it gets the empty "
        "stub (e.g. \"module 'memory_digest' has no attribute '_load_todays_messages'\"). Install stubs in a "
        "fixture - `monkeypatch.setitem(sys.modules, name, stub)` or a module-scoped fixture that restores the "
        "original entries in a finally - never at import/module scope; `teardown_module` does not run when the "
        "module's tests are deselected.",
        pytrace=False,
    )


@pytest.fixture(autouse=True, scope="module")
def _no_sys_modules_stub_leaks(request):
    name = request.module.__name__
    _fail_on_stubs("present before", name)
    yield
    _fail_on_stubs("left behind by", name)


@pytest.fixture(autouse=True)
def _verbatim_and_night_stores_in_process():
    """``MemoryService.delete_user`` erases the owner's verbatim turns (``exact_words``) AND the night mind's rows
    (``night_store``) and FAILS CLOSED when either erase fails (or when its erase watermark, ``erase_watermark``, cannot be recorded). Both are Postgres tables in production and no unit test has
    that pool, so every unit test gets the in-process stores (the same rule as ``services/zoe-data/tests/conftest.py``);
    a test that wants the SQL backend sets it itself. A real erase failure is NOT hidden by this: it only supplies a
    working store where the test has no pool (pinned by the two test_delete_user_*night* tests in test_memory_service_fixes.py)."""
    try:
        import erase_watermark
        import exact_words
        import night_store
        import struggle_detector
    except Exception:  # noqa: BLE001 - a lane without the service modules on its path has no delete_user to protect
        yield
        return
    # Only where nothing is installed: the bench arm (``zmb.arms.z0``) installs - and owns - its own in-process stores for as
    # long as it is open (module-scoped), and a per-test swap here would pull them out from under it.
    installed = []
    for mod, make in ((exact_words, exact_words.MemoryBackend), (night_store, night_store.MemoryBackend),
                      (struggle_detector, struggle_detector.MemoryBackend), (erase_watermark, erase_watermark.MemoryBackend)):
        if getattr(mod, "_backend", None) is None:
            be = make()
            mod.set_backend(be)
            installed.append((mod, be))
    try:
        yield
    finally:
        for mod, be in installed:
            if getattr(mod, "_backend", None) is be:
                mod.set_backend(None)


@pytest.fixture(autouse=True)
def _db_pool_never_initialised(monkeypatch):
    """``db_pool.pool_ever_initialised()`` is process-global and sticky: a unit test that really builds a pool must not leave it True,
    or every later forget test (the alarm / pendant erase fails CLOSED on a lost pool) reads as a fault. Each test starts as a process
    with no database; one that wants the other state sets it (mirrors services/zoe-data/tests/conftest.py)."""
    try:
        import db_pool
    except Exception:  # noqa: BLE001 - a slim lane without asyncpg has no pool to speak of
        yield
        return
    monkeypatch.setattr(db_pool, "_ever_initialised", False, raising=False)
    yield


@pytest.fixture(autouse=True)
def _harness_quiet_hours_not_wall_clock(monkeypatch):
    """Harness quiet hours (``scripts/maintenance/harness_quiet.py``, #2145) refuse the probe, the bar, the day-sim
    and the person bench 07:00-22:00 LOCAL, and ssh to the panel to yield to it. A unit test that drives one of
    their ``main()``s must depend on neither: measured 2026-10-19, 21 such ``ci_safe`` tests (probe, bar, gate
    check) fail 07:00-22:00 on this box, and 07:00-22:00 UTC on a GitHub runner, so the REQUIRED ``validate``
    lane would go red every afternoon, Perth time. ``ZOE_HARNESS_FORCE`` is the guard's own deliberate override
    (both checks skipped, no ssh). ``test_harness_quiet.py`` clears it in its own autouse fixture, which runs
    after this one, so the real hours and panel rules are still tested there."""
    monkeypatch.setenv("ZOE_HARNESS_FORCE", "1")


@pytest.fixture(autouse=True)
def _forget_session_epochs_off_the_live_home(monkeypatch, tmp_path):
    """``forget_session`` persists each member's latest-forget epoch to ``~/.zoe/forget_session_epochs.json`` and has no env knob, so
    every test whose forget changed something wrote the box's LIVE file (measured 2026-11-14 with a throwaway HOME: 22 ``ci_safe``
    files, real member ids among the keys), and the epochs an earlier test left there changed the sidecar session id a later test saw
    (``test_flue_client_wire`` failed on a home that had run the suite before). Each test gets its own file and an empty table."""
    import forget_session

    monkeypatch.setattr(forget_session, "_PATH", tmp_path / "forget_session_epochs.json")
    monkeypatch.setattr(forget_session, "_EPOCH", {})
    monkeypatch.setattr(forget_session, "_LOADED", False)


@pytest.fixture(autouse=True)
def _night_extract_off_the_live_home(monkeypatch, tmp_path):
    """The shadow night pre-pass keeps its proposals and erase marks under ``~/.zoe/night-extract`` unless ``ZOE_NIGHT_EXTRACT_DIR``
    is set; a member erase reaches it. The zoe-data lane pins it per test, this lane did not (``test_memory_service_fixes.py`` wrote
    ``.erased.json`` and ``.lock`` there)."""
    monkeypatch.setenv("ZOE_NIGHT_EXTRACT_DIR", str(tmp_path / "night-extract"))


@pytest.fixture(autouse=True)
def _no_owner_voice_clip_expectations(monkeypatch, tmp_path):
    """The voice probe's owner labels live OFF the repo (~/.zoe/voice-gate/clip_expectations.json, T-3) and are
    read by default; a unit test must never pick up the household's file. Point it at an absent temp path (a test
    that wants labels writes its own and passes ``--expectations``)."""
    monkeypatch.setenv("ZOE_VOICE_CLIP_EXPECTATIONS", str(tmp_path / "no-owner-clip-expectations.json"))


@pytest.fixture(autouse=True)
def _no_live_cold_first_turn(monkeypatch):
    """The probe's cold first-turn stage sends a REAL brain turn (evict, quiet-window wait, wake warm, ask). A unit test
    that drives a probe ``main()`` must never reach the brain: switch the stage off by its own env default (the stage's
    own tests call ``judge_cold_start`` / ``run_cold_start_stage`` directly)."""
    monkeypatch.setenv("ZOE_VOICE_PROBE_COLD_CHECK", "0")


# Every mutating ``MemoryService`` method REQUIRES ``acting=`` (``services/zoe-data/memory_actor.py``; production has no default).
# A unit test that calls the service directly is nobody asking: for test callers only, a call that does not say is AUTOMATIC
# (the same rule, and the same list of methods, as ``services/zoe-data/tests/conftest.py``).
@pytest.fixture(autouse=True)
def _memory_service_calls_from_tests_are_automatic(monkeypatch):
    import functools
    import importlib.util

    mod = sys.modules.get("memory_service")
    cls = getattr(mod, "MemoryService", None)
    if isinstance(cls, type) and "ingest" in cls.__dict__ and "memory_actor" in sys.modules:
        spec = importlib.util.spec_from_file_location("_zoe_memory_writers", _ZOE_DATA / "tests" / "memory_writers.py")
        writers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(writers)
        automatic = sys.modules["memory_actor"].AUTOMATIC
        for name in writers.MUTATING:
            real = cls.__dict__.get(name)
            if real is None or hasattr(real, "unwrapped"):
                continue

            def make(real):
                @functools.wraps(real)
                async def as_nobody(self, *args, **kw):
                    kw.setdefault("acting", automatic)
                    return await real(self, *args, **kw)

                as_nobody.unwrapped = real
                return as_nobody

            monkeypatch.setattr(cls, name, make(real))      # restored at teardown: the shared class never keeps the default
    yield
