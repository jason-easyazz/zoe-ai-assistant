"""Pin every per-user LIVE store to a throwaway directory before any zoe-data module imports.

Why this exists: `memory_service._MEMPALACE_DATA` (the MemPalace/Chroma directory) is
read from the environment AT IMPORT and defaults to the operator's own palace
(``~/.mempalace``); the voice STT log defaults to ``~/.zoe-voice/voice_stt.jsonl``.
A test that drives a real handler against a fake database still reaches the real
MemoryService — ``test_people_create_fk_ensure_user.py`` runs
``_execute_people_create_direct``, whose ``_store_person_memory`` ingests a
"Person in contacts" fact — so every local run of the suite appended synthetic
contact drawers for the fixture users ``u1`` / ``newbie`` / ``existing`` to the
HOUSEHOLD palace. Measured 2026-09-29: 225 of 482 live drawers were test rows
(135 written on a single day of agent test runs), all counted by the nightly
memory-quality snapshot and all visible to recall.

pytest imports this conftest before it collects any module under this directory,
so the pin lands before ``memory_service`` is imported. It is UNCONDITIONAL: an
operator-exported ``MEMPALACE_DATA_DIR`` that points at the live palace must not
leak into the suite either. ``HOME`` itself is deliberately NOT redirected — the
venv, model caches and the MiniLM ONNX cache live under it and a fresh HOME would
turn every session into a network download.

Add every new live-store env knob HERE, not in the test that happens to notice it.
``test_live_store_isolation.py`` is the negative control (fails under ``--noconftest``).
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

_LIVE_STORE_MODULES = ("memory_service", "routers.voice_tts")
_too_late = [name for name in _LIVE_STORE_MODULES if name in sys.modules]
if _too_late:  # a pin after the import is a silent no-op — fail loudly instead
    raise RuntimeError(
        f"live-store pin came too late: {_too_late} imported before tests/conftest.py"
    )

ZOE_TEST_STORE_DIR = tempfile.mkdtemp(prefix="zoe-test-stores-")
atexit.register(shutil.rmtree, ZOE_TEST_STORE_DIR, ignore_errors=True)  # no /tmp litter per session
# No test may inherit the CALLER's git config. A `git commit` in a test's temp repo otherwise runs whatever the caller configured:
# a signing program (`commit.gpgsign`), a credential helper, `core.hooksPath` hooks, an `init.defaultBranch`. Measured 2026-11-14 with the
# network blocked: 3 `ci_safe` files of this lane failed only because the box's commit-signing program could not reach its server. A neutral identity is
# supplied, so a box with no identity (a GitHub runner) and an owner's box see the same git. Pinned by tests/unit/test_git_config_isolation.py.
_GIT_CONFIG = os.path.join(ZOE_TEST_STORE_DIR, "gitconfig")
with open(_GIT_CONFIG, "w", encoding="utf-8") as _fh:
    _fh.write("[user]\n\tname = Zoe Test\n\temail = zoe-test@example.invalid\n")
os.environ.update(GIT_CONFIG_GLOBAL=_GIT_CONFIG, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
os.environ["MEMPALACE_DATA_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "mempalace")
os.environ["ZOE_VOICE_STT_LOG"] = os.path.join(ZOE_TEST_STORE_DIR, "voice_stt.jsonl")
# The write-time reject ledger (memory_reject_ledger) persists day counters under ~/.zoe by default.
os.environ["ZOE_MEMORY_REJECT_LEDGER"] = os.path.join(ZOE_TEST_STORE_DIR, "memory-reject-ledger.json")
# The structural floors' off-path verifier is the one caller of the LIVE brain's endpoint in the memory path; a test that exercises it
# turns it on with a stubbed client (test_structural_verifier.py, test_structural_claims_digest.py). No other test may reach it.
# Running timers are snapshotted to ~/.zoe/timers.json by default: a test must never touch the operator's own.
os.environ["ZOE_TIMER_STORE"] = os.path.join(ZOE_TEST_STORE_DIR, "timers.json")
# The pre-rendered acknowledgement bank (voice_ack_bank) keeps WAVs under ~/.zoe/voice-ack-cache by default.
os.environ["ZOE_ACK_CACHE_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "voice-ack-cache")
os.environ["ZOE_STRUCTURAL_VERIFIER"] = "off"
# The post-turn 4B callers wait out a hot conversation (brain_slot_guard). A test that drives a brain turn and then a
# background pass in one process would sleep for the quiet window: off for the suite, on in test_brain_slot_guard.py.
os.environ["ZOE_BRAIN_SLOT_GUARD"] = "off"
# reply_polish (default ON in production) holds a reply back at sentence boundaries to judge a closing question, so a brain stream
# arrives in different CHUNKS than the fake brain sent; the many seam tests that assert exact chunks use the raw stream. Off for the
# suite, on in test_reply_polish.py (which clears it and drives the wrapper itself).
os.environ["ZOE_REPLY_POLISH"] = "off"
# The app log. A test that enters the FastAPI lifespan (a TestClient context) runs ``configure_logging``, which attaches a handler
# to the ROOT logger writing to ``$ZOE_LOG_DIR`` (default ``~/.zoe-logs/zoe-data.app.log``) - the live server's own log. Measured
# 2026-10-13: three CI-runner pytest runs (118 lines each) and one agent worktree run put 355 synthetic-user ``memory_forget_cascade:
# no database`` / ``NOT erased`` warnings into it, indistinguishable from a real half-done forget. Read at call time, so this pin holds.
os.environ["ZOE_LOG_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "logs")
# The local utterance-text logs (local_text_logs): the forget cascade and MemoryService.delete_user REWRITE them, so unpinned a unit test of
# either would strip the household's real router shadow log / intent-miss log. Read at call time, so this pin holds.
os.environ["ZOE_ROUTER_HEAD_LOG"] = os.path.join(ZOE_TEST_STORE_DIR, "router_head_shadow.jsonl")
os.environ["ZOE_INTENT_MISS_LOG"] = os.path.join(ZOE_TEST_STORE_DIR, "intent-misses.jsonl")
# ... and the owner's opt-in recall-gate trace, which the same erasers rewrite (recall_gate_trace.erase_all / erase_entity) even when the
# trace flag is off: unpinned, a forget test would wipe a real trace under ~/.zoe/recall-gate-trace. Read at call time, so this pin holds.
os.environ["ZOE_RECALL_GATE_TRACE_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "recall-gate-trace")
# ... and ``local_text_logs.sweep()`` DELETES the owner scripts' one-off backups (router-shadow-*, migrate-hermes-env-*, dead-units-*) past 14 days.
os.environ["ZOE_ADHOC_BACKUP_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "adhoc-backups")
# The router retrain ledger (router_retrain_ledger, Phase 3 of the struggle loop) lives under ~/.zoe/router_retrain by default, and every
# forget / user delete reaches it (struggle_proposals.forget_events / forget_user): a test's forget must never edit the live ledger.
os.environ["ZOE_ROUTER_RETRAIN_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "router_retrain")
os.environ["ZOE_OMI_REPASS_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "omi-repass")      # the night re-pass hypotheses + work files: forget_user() / sweep_work() DELETE here
# The Zoe OS shadow client (os_shadow.py): EVERY path it reads (credentials, roster, the kernel's socket named in creds.json, the parked
# forgets and their lock) lives under ZOE_OS_SHADOW_DIR, default ~/.zoe/os-shadow - the LIVE install. MemoryService.delete_user and
# the forget paths call it unconditionally, so without this pin a test's member delete could reach the live kernel or write its park
# file. Pinned before any import (the module starts its worker at import when the flag is on: pinned off here too); each test then gets
# its own empty directory (``_os_shadow_private_state``) and a guard fails any test that leaves the client on a real state dir.
# UNCONDITIONAL (never setdefault): an inherited value - the live dir, or an empty one that falls back to it - must not survive.
# The Home Assistant bridge: a test whose fake misses the sender must hit a dead address, never the live bridge on this box
# (a stray run once posted a real device command). UNCONDITIONAL, before any import: several modules read it at import.
os.environ["ZOE_HA_BRIDGE_URL"] = "http://127.0.0.1:9"
# shadow-pin-start
os.environ["ZOE_OS_SHADOW_DIR"] = os.path.join(ZOE_TEST_STORE_DIR, "os-shadow")
os.environ["ZOE_OS_LIST_SHADOW"] = "off"
os.environ["ZOE_OS_SHADOW_VERBS"] = "list_add"
# shadow-pin-end
# The known state paths that default under ``~/.zoe`` (2026-10-29: the suite wrote 6 test panel ids into the LIVE ``~/.zoe/warm-speaker.json``.
# ``warm_speaker._path()`` refuses the live file only while ``PYTEST_CURRENT_TEST`` is set, and its ``warm-speaker-save`` thread outlives the
# test that spawned it - the save ran with the guard off and landed on the real path). A session-wide pin makes the real path unreachable
# from ANY thread at ANY time; the autouse fixture below gives each test its own file so no state leaks between tests.
# Deliberately NOT pinned: ``ZOE_KV_MISS_ALERT_STATE`` - setting it would switch ``kv_miss_alert`` ON under test (it sends a Telegram alert).
# Not yet pinned (config-object / flag-gated-off paths, none written by a default test): the ``ZOE_PI_*`` evidence + shadow jsonl under
# ``~/.zoe/data``, the memory-loop log and palace-compaction backups. A path found leaking goes in ``_STATE_PINS`` + the test's ``_STATE_VARS``.
_STATE_PINS = (
    ("ZOE_WARM_SPEAKER_STATE", "warm-speaker.json"),
    ("ZOE_WARM_MEMO_STATE", "warm-memo.json"),
    ("ZOE_OMI_AUDIT_PATH", "omi-audit.jsonl"),
    ("ZOE_OMI_AUDIO_DIR", "omi-recordings"),
    ("ZOE_CHANGE_NOTICES_STATE_DIR", "change-notices"),
    ("ZOE_DEPLOY_STATE_DIR", "deploy"),
    ("NIGHT_DIR", "night-window"),
    ("ZOE_PIPELINE_STORE_PATH", "engineering_pipeline_runs.jsonl"),
    ("ZOE_MULTICA_DISPATCH_PAUSE_FILE", "multica_dispatch_paused"),
    ("ZOE_VOICE_GREETING_STATE_PATH", "voice_greeting_state.json"),
    ("ZOE_MULTICA_KILL_SWITCH", "multica_kill_switch"),
    ("ZOE_BLUETOOTH_AUDIT_PATH", "bluetooth-audit.jsonl"),
    ("ZOE_VAPID_KEY_PATH", "vapid_keys.json"),
    # ytmusic_signin reads this AT IMPORT. Unpinned, 20 tests of the sign-in flow reached _clear_viewer_token() and removed the real
    # ~/.zoe-ytmusic/viewer-token, the live LAN viewer's per-session secret (found 2026-11-14 by the home-write guard).
    ("ZOE_YTMUSIC_SECRET_DIR", "ytmusic-secrets"),
)
for _var, _leaf in _STATE_PINS:
    os.environ[_var] = os.path.join(ZOE_TEST_STORE_DIR, _leaf)
# ``main`` discovers this host's LAN address AT IMPORT by "connecting" a UDP socket to a public address when ``ZOE_HOST_LAN_IP`` is unset,
# so every test that imports ``main`` asked the host's routing table and got an allow-list that differs online vs offline (measured
# 2026-11-14: 17 ``ci_safe`` files). Pinned to the value ``zoe_agent`` already defaults to, so the prompt bytes do not change.
# ``setdefault``: a lane that sets its own keeps it. Pinned by test_host_lan_ip_pinned.py.
os.environ.setdefault("ZOE_HOST_LAN_IP", "192.168.1.218")
# The session-wide value, kept so test_live_store_isolation can prove this layer on its own (the per-test fixture overrides the variable).
os.environ["ZOE_TEST_SESSION_WARM_SPEAKER_STATE"] = os.environ["ZOE_WARM_SPEAKER_STATE"]

# ``forget_session`` (stdlib-only) keeps its epochs at a module-level path under ``~/.zoe`` with no env knob. Session-wide pin here, so a
# module-scoped fixture or a thread that outlives its test still cannot reach the live file; the autouse fixture below adds per-test isolation.
import forget_session as _forget_session  # noqa: E402

_forget_session._PATH = type(_forget_session._PATH)(ZOE_TEST_STORE_DIR) / "forget_session_epochs.json"


import pytest  # noqa: E402

# No test may reach the LIVE brain's llama-server (:11434): the nightly runner and agent worktrees share this box with it, and a
# test's prompt swaps the household's voice prefix out of the one slot (2026-12-05 deep dive). Real transports only; fakes untouched.
# Found the same way as ``forget_session`` above (services/zoe-data on the path): this conftest is also loaded from a copy outside the
# tree (tests/unit/test_capture_erase_isolation.py), where its own directory is not services/zoe-data/tests.
_SUITE_TESTS_DIR = os.path.join(os.path.dirname(os.path.abspath(_forget_session.__file__)), "tests")
if _SUITE_TESTS_DIR not in sys.path:
    sys.path.append(_SUITE_TESTS_DIR)
import live_brain_guard  # noqa: E402

live_brain_guard.install(os.path.join(ZOE_TEST_STORE_DIR, "live-brain-offenders.txt"))

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

def _load_home_write_guard():
    """tools/ci/home_write_guard.py, loaded by path (one module however many lanes' conftests load it)."""
    import importlib.util
    name = "zoe_home_write_guard"
    src = os.path.join(_REPO_ROOT, "tools", "ci", "home_write_guard.py")
    if name not in sys.modules:
        if not os.path.isfile(src):
            return None          # a copy of this conftest outside the repo (the isolation tests copy it into a bare tree): no guard
        spec = importlib.util.spec_from_file_location(name, src)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


_home_write_guard = _load_home_write_guard()
if _home_write_guard is not None:
    _home_write_guard.install(checkout=_REPO_ROOT)


@pytest.fixture(autouse=True)
def _no_writes_under_the_real_home_or_the_checkout(request):
    """The pins above cover the state paths somebody already found. This is the guard for the next one: a ``ci_safe`` test that writes
    under the real home directory or into the checkout fails, naming the path (tools/ci/home_write_guard.py; an unmarked test is
    not enforced - it runs only on the device, where its writes were never measured)."""
    if _home_write_guard is None:
        yield
        return
    yield from _home_write_guard.fixture_body(enforce=request.node.get_closest_marker("ci_safe") is not None, request=request)


@pytest.fixture(autouse=True)
def _music_prefs_are_per_test(tmp_path, monkeypatch):
    """``music_service`` remembers the household's default speaker in ``data/music_prefs.json`` BESIDE THE MODULE, so a test of a
    targeted play or transfer wrote the checkout it ran from (found 2026-11-14 by the home-write guard: ``test_ma_ondemand.py`` and
    ``test_music_bridge.py``; in the live checkout that file is the household's real default speaker), and the next test read it."""
    try:
        import music_service
    except Exception:  # noqa: BLE001 - not importable in this lane: nothing to isolate
        yield
        return
    monkeypatch.setattr(music_service, "_PREFS_PATH", tmp_path / "music_prefs.json")
    yield

# Collection-time pin precedes every service import; the fixture then isolates
# each test, including tests that inherit extra reach enabled from the shell.
_ERASE_PATHS = {
    "ZOE_ROUTER_HEAD_LOG": "router_head_shadow.jsonl",
    "ZOE_INTENT_MISS_LOG": "intent-misses.jsonl",
    "ZOE_VOICE_STT_LOG": "voice_stt.jsonl",
    "ZOE_TELEGRAM_STT_CAPTURE_DIR": "telegram-capture",
    "ZOE_RECALL_GATE_TRACE_DIR": "recall-gate-trace",
    "ZOE_ADHOC_BACKUP_DIR": "adhoc-backups",
}
for _var, _leaf in _ERASE_PATHS.items():
    os.environ[_var] = os.path.join(ZOE_TEST_STORE_DIR, _leaf)


def _shadow_dir_violation() -> str:
    """'' when the Zoe OS shadow client points at a test directory; else what is wrong. The real install is ~/.zoe/os-shadow (and
    anything under ~/.zoe); a test's own directory is under the session store or pytest's tmp."""
    raw = os.environ.get("ZOE_OS_SHADOW_DIR", "")
    if not raw:
        return "ZOE_OS_SHADOW_DIR unset: the client falls back to ~/.zoe/os-shadow (the live install)"
    where = os.path.realpath(raw)
    live = os.path.realpath(os.path.join(os.path.expanduser("~"), ".zoe"))
    if where == live or where.startswith(live + os.sep):
        return "ZOE_OS_SHADOW_DIR points under ~/.zoe (the live install)"
    return ""


@pytest.fixture
def shadow_dir_violation():
    """The guard itself, for test_os_shadow_test_isolation.py (inline here so a copied conftest loads on its own)."""
    return _shadow_dir_violation


_shadow_bad_uses: list = []        # the guard's record of THIS test: every shadow-dir read made while the env pointed at a real dir


@pytest.fixture
def shadow_guard_uses():
    """The guard's record for this test (test_os_shadow_test_isolation.py's negative control reads and then clears it)."""
    return _shadow_bad_uses


@pytest.fixture(autouse=True)
def _os_shadow_private_state(monkeypatch, tmp_path):
    """Each test: its own EMPTY shadow directory (no kernel ever provisioned: a forget is the flag-off no-op, nothing is parked), the
    switch off unless the test turns it on. The guard: ``os_shadow.state_dir`` (the ONE place the client, the authority and the speaker
    find every path) is wrapped, and a test FAILS if the client read its state dir while the env pointed at the live install (unset,
    empty, or under ~/.zoe). A test that clears the env on purpose without touching the client (the flag-default smoke test) is not
    a violation: only a USE is."""
    import os_shadow

    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(tmp_path / "os-shadow"))
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    del _shadow_bad_uses[:]
    real = os_shadow.state_dir

    def guarded_state_dir():
        bad = _shadow_dir_violation()
        if bad:
            _shadow_bad_uses.append(bad)
        return real()

    monkeypatch.setattr(os_shadow, "state_dir", guarded_state_dir)
    yield
    uses = list(_shadow_bad_uses)
    del _shadow_bad_uses[:]
    assert not uses, f"this test used the Zoe OS shadow client against a real state dir: {uses[0]}"


_HERE = os.path.dirname(os.path.realpath(__file__))
_TEST_DIRS = tuple(os.path.join(os.path.realpath(p), "") for p in (_HERE, os.path.join(_HERE, "..", "..", "..", "tests")))


_SVC_DIR = os.path.dirname(_HERE)
#: The thin snapshot-taking wrappers a caller is looked THROUGH, as (file, function name): a name alone would let any service
#: function that happens to be called ``member`` or ``stamps_now`` hide the service code that called it from the strict guard.
_TRANSPARENT = frozenset(
    {(os.path.join(_SVC_DIR, f"{mod}.py"), "stamps_now") for mod in (
        "calendar_service", "journal_service", "list_service", "message_door", "note_service", "people_service",
        "reminder_service", "routine_door", "memory_door")}
    | {(os.path.join(_SVC_DIR, "memory_actor.py"), "member")}
)


def _no_test_is_the_entry() -> bool:
    """``kernel_door.STRICT_SCOPE`` for the suite: an erase-stamp snapshot taken with a door on and NO request scope open raises,
    unless the snapshot is taken by the TEST'S OWN code: starting from the first frame above the snapshot takers (kernel_door's
    own frames and the thin ``stamps_now`` / ``member`` wrappers listed in ``_TRANSPARENT``, matched by file AND name, are looked
    through), every frame up to a ``test*`` function is in a test file (the test, or a lambda / closure / helper it defined and
    called, plays the entry point). The moment a frame OUTSIDE the test files is met first (a service call, an app driven over
    ASGI, a thread, a job) strict applies: that code must open a scope or sit behind the middleware, and a missing scope fails."""
    import sys

    kd = getattr(sys.modules.get("kernel_door"), "__file__", None)
    f = sys._getframe(1)
    while f is not None and (f.f_code.co_filename == kd or (f.f_code.co_filename, f.f_code.co_name) in _TRANSPARENT):
        f = f.f_back
    while f is not None and f.f_code.co_filename.startswith(_TEST_DIRS):
        if f.f_code.co_name.startswith("test"):
            return False
        f = f.f_back
    return True


@pytest.fixture(autouse=True)
def _unscoped_snapshots_fail_loudly(monkeypatch):
    import kernel_door

    monkeypatch.setattr(kernel_door, "STRICT_SCOPE", _no_test_is_the_entry)
    yield


@pytest.fixture(autouse=True)
def _local_erase_paths_are_per_test(monkeypatch, tmp_path):
    for name, leaf in _ERASE_PATHS.items():
        monkeypatch.setenv(name, str(tmp_path / "zoe-test-stores-local" / leaf))
    # A sync test that runs a route helper directly holds a per-turn erase epoch in the main thread's context: the next test starts
    # as a fresh request does, with none.
    import local_text_logs
    local_text_logs._TURN_EPOCH.set(None)


def pytest_configure(config) -> None:
    """Arm the offline guard for the OFFLINE TIER's files in this lane (tools/ci/offline_guard.py): a tier test that
    reaches for a non-loopback address fails by name. Pinned by tests/unit/test_offline_tier.py."""
    if any(getattr(p, "ZOE_OFFLINE_GUARD_PLUGIN", False) for p in config.pluginmanager.get_plugins()):
        return                                # already loaded with -p (offline_tier.py, --offline-tier)
    import importlib.util
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "tools", "ci", "offline_guard.py")
    if not os.path.isfile(src) or config.pluginmanager.has_plugin("offline_guard"):
        return                                # a copy of this conftest outside the repo (isolation tests), or already registered
    spec = importlib.util.spec_from_file_location("offline_guard", src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("offline_guard", mod)
    spec.loader.exec_module(mod)
    config.pluginmanager.register(mod, "offline_guard")


@pytest.fixture(autouse=True)
def _exact_words_in_process_index():
    """The owner's verbatim-turn index (``exact_words``) is a Postgres table in production; no test has that pool. Since
    ``MemoryService.delete_user`` FAILS CLOSED when the verbatim erase fails, a test of the delete must not reach for a pool
    that is not there: every test gets the in-process index (a test that wants the SQL one sets it itself)."""
    import erase_watermark
    import exact_words
    import night_store
    import struggle_detector
    erase_watermark.set_backend(erase_watermark.MemoryBackend())   # delete_user records the member's erase mark first (fail closed)
    exact_words.set_backend(exact_words.MemoryBackend())
    night_store.set_backend(night_store.MemoryBackend())     # the night mind's tables are Postgres in production; same rule
    struggle_detector.set_backend(struggle_detector.MemoryBackend())   # struggle_events too (delete_user / forget fail closed)
    yield
    erase_watermark.set_backend(None)
    exact_words.set_backend(None)
    night_store.set_backend(None)
    struggle_detector.reset()     # the worker task belongs to this test's loop
    struggle_detector.set_backend(None)


def _drain_warm_speaker_savers():
    """Join any in-flight ``warm-speaker-save`` thread so one test's background write never lands inside the next test."""
    import threading
    for t in threading.enumerate():
        if t.name == "warm-speaker-save" and t is not threading.current_thread():
            t.join(5)


@pytest.fixture(autouse=True)
def _warm_speaker_private_state(monkeypatch, tmp_path):
    """Each test gets its OWN warm-speaker memo file and a fresh in-process view, so a ``note()`` in one test is neither written to
    the live ``~/.zoe/warm-speaker.json`` nor read back by the next test through the shared session file. The background saver is
    drained before the globals are swapped and again on teardown, so a thread from test A cannot observe or persist test B's state."""
    import warm_speaker      # stdlib-only module; an import failure here is a real regression and must fail loudly

    _drain_warm_speaker_savers()
    monkeypatch.setenv("ZOE_WARM_SPEAKER_STATE", str(tmp_path / "warm-speaker.json"))
    monkeypatch.setattr(warm_speaker, "_mem", {})            # restored on teardown (module globals via monkeypatch)
    monkeypatch.setattr(warm_speaker, "_last_written", {})
    monkeypatch.setattr(warm_speaker, "_loaded", False)
    monkeypatch.setattr(warm_speaker, "_save_failed", False)
    monkeypatch.setattr(warm_speaker, "_bg_running", False)
    monkeypatch.setattr(warm_speaker, "_bg_pending", False)
    yield
    _drain_warm_speaker_savers()

@pytest.fixture(autouse=True)
def _self_review_private_dirs(monkeypatch, tmp_path):
    """The nightly self-review's private records and the self-improver's candidate file live under ``~/.zoe``: every test (the forget
    cascade's ``self_review`` step, ``struggle_detector.delete_user``) reads and writes a per-test directory, never the box's own."""
    monkeypatch.setenv("ZOE_SELF_REVIEW_DIR", str(tmp_path / "self-review"))
    monkeypatch.setenv("ZOE_SELF_REVIEW_IMPROVER_DIR", str(tmp_path / "self-improver"))
    monkeypatch.setenv("ZOE_NIGHT_EXTRACT_DIR", str(tmp_path / "night-extract"))     # the shadow night pre-pass's proposals: the cascade / member erase use a per-test dir
    yield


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
def _db_pool_never_initialised(monkeypatch):
    """``db_pool.pool_ever_initialised()`` is process-global and sticky (a pool that existed and was lost is a FAULT to the forget
    cascade, a process that never had one is not). A test that really calls ``init_pool`` (or a lifespan with a faked asyncpg) must not
    leave it True for the next forget test: every test starts as a process with no database; one that wants the other state sets it."""
    try:
        import db_pool
    except Exception:  # noqa: BLE001 - a slim lane without asyncpg has no pool to speak of
        yield
        return
    monkeypatch.setattr(db_pool, "_ever_initialised", False, raising=False)
    yield


@pytest.fixture(autouse=True)
def _contact_offer_policy_starts_empty():
    """``contact_offer_policy``'s per-user cooldown is process-global: an offer voiced in one test must not be cooling down in the next."""
    try:
        import contact_offer_policy
    except Exception:  # noqa: BLE001
        yield
        return
    contact_offer_policy.reset()
    yield
    contact_offer_policy.reset()


@pytest.fixture(autouse=True)
def _voice_activity_stamp_starts_empty(monkeypatch):
    """``voice_activity``'s household stamp is process-global: any earlier test that drives a voice endpoint leaves a fresh stamp,
    and ``omi_recordings.last_voice_age_s`` (min of the stamp and the session table) then reads "panel busy", so every pendant
    transcription test later in the lane sat at ``pending`` (#2234 CI). Each test starts as a process with no voice turn yet."""
    try:
        import voice_activity
    except Exception:  # noqa: BLE001
        yield
        return
    monkeypatch.setattr(voice_activity, "_LAST_VOICE_ACTIVITY_MONO", None)
    yield


@pytest.fixture(autouse=True)
def _reply_polish_and_write_gate_state_is_per_test():
    """``reply_polish`` remembers whether a session's last reply ended on a question, and ``write_intent_gate`` the last noted turn;
    both are process-wide dicts keyed by (user, session), which tests reuse ("jason", "s1"). Clear them around every test."""
    for name in ("reply_polish", "write_intent_gate"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.reset_state()
    yield
    for name in ("reply_polish", "write_intent_gate"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.reset_state()


@pytest.fixture(autouse=True)
def _restraint_head_worker_never_outlives_its_test(monkeypatch):
    """``restraint_head.defer`` starts a daemon worker that embeds through the (native) tokenizer + ONNX session. Left running it
    races the NEXT test's model load / the interpreter's finalisation - the 2026-10-29 ``Fatal Python error: Segmentation fault`` in
    ``tokenize <- restraint_head._run_worker`` ~95% through the ci_safe lane. Join it after every test that started one.

    The idle worker notices its stop event only between ``_QUEUE.get(timeout=_POLL_S)`` polls (by design: no shared wake-up a
    replacement worker could steal), so the join below cost every test that stamped a memory the full 0.5 s poll - ~4 min of
    the lane (2026-11-10 durations). The poll is shortened for the test (restored by monkeypatch AFTER the join, since this
    fixture depends on it); a test that pins its own ``_POLL_S`` still wins, being set later."""
    mod = sys.modules.get("restraint_head")
    if mod is not None:
        monkeypatch.setattr(mod, "_POLL_S", 0.01)
    yield
    mod = sys.modules.get("restraint_head")
    if mod is not None:
        if not mod.stop_worker(30.0):
            pytest.fail("restraint_head worker still running 30s after its test ended (stuck inside the embedder?)")


@pytest.fixture
def jason_signed_in_at_the_panel(monkeypatch):
    """OPT-IN (never autouse): "jason" holds a fresh PIN sign-in at whatever panel asks, so a DEVICE-token biometric enrolment
    has a server-verified member to write (``biometric_scope.resolve_enroll_target``, 2026-10-19). Enrolment-shape tests that
    are not about WHO is enrolled use it; the identity tests in ``test_biometric_ownership_scope.py`` set their own."""
    import biometric_scope

    async def _pin(_panel_id, only_user=None):
        return "jason" if only_user in (None, "jason") else None   # a keyed read matches only that member's row

    biometric_scope.reset_enrolment_grants()
    monkeypatch.setattr(biometric_scope, "_fresh_panel_member", _pin)
    yield
    biometric_scope.reset_enrolment_grants()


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


# ---- memory: who is acting ---------------------------------------------------------------------------------------------------------
# Every mutating ``MemoryService`` method REQUIRES ``acting=`` (``memory_actor``): production has no default, and
# ``tests/test_memory_one_writer.py`` checks every production call site says who is acting. A TEST that calls the service directly
# is nobody asking: for test callers only, a call that does not say is AUTOMATIC. ``unwrapped`` on each method is the real one
# (the test that a missing ``acting`` is a TypeError uses it).
def _memory_tests_act_as_nobody(cls, monkeypatch) -> None:
    import functools

    try:
        # ``memory_writers`` lives in THIS tests folder. A test that copies this conftest ALONE into a scratch folder
        # (tests/unit/test_capture_erase_isolation.py) has no memory tests to protect and no such module: nothing to wrap.
        # Only that module being absent is tolerated; an error inside it still fails the run.
        from memory_writers import MUTATING
    except ModuleNotFoundError as exc:
        if exc.name != "memory_writers":
            raise
        return
    import memory_actor

    for name in MUTATING:
        real = cls.__dict__.get(name)
        if real is None or hasattr(real, "unwrapped"):
            continue

        def make(real):
            @functools.wraps(real)
            async def as_nobody(self, *args, **kw):
                kw.setdefault("acting", memory_actor.AUTOMATIC)
                return await real(self, *args, **kw)

            as_nobody.unwrapped = real
            return as_nobody

        monkeypatch.setattr(cls, name, make(real))      # restored at teardown: the shared class never keeps the default


@pytest.fixture(autouse=True)
def _memory_service_calls_from_tests_are_automatic(monkeypatch):
    """Applied to whichever ``memory_service`` module is loaded now (a test may have reloaded or replaced it)."""
    mod = sys.modules.get("memory_service")
    if mod is None:
        try:
            import memory_service as mod
        except Exception:  # noqa: BLE001 - a test that stubs the module out has no service to wrap
            mod = None
    cls = getattr(mod, "MemoryService", None)
    if isinstance(cls, type) and "ingest" in cls.__dict__:
        _memory_tests_act_as_nobody(cls, monkeypatch)
    yield


@pytest.fixture(autouse=True)
def _no_test_reads_a_scene_from_the_real_bridge(monkeypatch):
    """``home_runnables`` reads what a scene or script does from the bridge on loopback, where the LIVE bridge listens on a
    Zoe host. No test may reach it: every test starts with a bridge that has no such endpoint (so a scene is unreadable and
    adult-only, the day-one state) and an empty verdict cache. A test that wants a readable scene replaces ``_read``."""
    try:
        import home_runnables
    except Exception:  # noqa: BLE001 - not importable in this lane: nothing to isolate
        yield
        return

    async def _no_endpoint(entity_id):
        return None

    monkeypatch.setattr(home_runnables, "_read", _no_endpoint)
    monkeypatch.setattr(home_runnables, "_CACHE", {})
    yield


@pytest.fixture
def scenes_anyone_may_run(monkeypatch, _no_test_reads_a_scene_from_the_real_bridge):
    """OPT-IN: the bridge reads every scene and script as lights only, so a test about something else (a timeout, a name
    match) runs its scene for the caller it has. Who may run what is ``tests/test_home_runnables.py``."""
    import home_runnables

    async def _lights_only(entity_id):
        return {"readable": True, "actions": [{"entity_id": "light.test_lamp", "service": "", "state": "on"}]}

    monkeypatch.setattr(home_runnables, "_read", _lights_only)


@pytest.fixture(autouse=True)
def _owner_backfill_steady_state(monkeypatch):
    """Every test starts in the service's steady state: the one-time owner backfill is done (``memory_service`` done-bool True, no
    chain registered), so provenance lookups go straight to the strict owner listing. Tests of the window before it set it back."""
    try:
        import memory_service
    except Exception:  # noqa: BLE001 - a slim lane without the memory service
        yield
        return
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", True)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_RUNNER", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_TASK", None)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_FAILED_AT", None)
    yield


@pytest.fixture(autouse=True)
def reminder_scan_unlocked_shim(monkeypatch):
    """Most reminder suites hand ``schedule_due_reminder`` a fake db with no ``transaction`` and there is no pool: let them run it
    unlocked, LOUDLY (a CRITICAL log). The service never sets this; the suites that prove the lock turn it back off."""
    import proactive.triggers.reminder_scan as _scan
    monkeypatch.setattr(_scan, "UNLOCKED_SHIM_FOR_TESTS", True)


def pytest_terminal_summary(terminalreporter, exitstatus, config):  # noqa: ARG001
    """Name every test the live-brain guard refused (tests/live_brain_guard.py), so the offender is visible in a CI log."""
    path = os.path.join(ZOE_TEST_STORE_DIR, "live-brain-offenders.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            rows = sorted(set(fh.read().splitlines()))
    except OSError:
        return
    if rows:
        terminalreporter.section("live brain guard: requests refused")
        for row in rows:
            terminalreporter.write_line(row)
