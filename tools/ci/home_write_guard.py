"""A test run must not write under the real home directory or into the checkout - the guard behind the conftest pins.

Why: the service keeps state under ``~/.zoe`` and beside its own modules, and a test that reaches a real handler writes
there too. Each one was found by accident, after the damage (225 test drawers in the household palace, six test panel
ids in the live warm-speaker memo, five entries in the live forget-epoch file) and fixed by pinning ONE more path in a
conftest. This turns the class into a failing test: the three lanes' conftests install it, and any test that writes
under the home directory outside the allowlist below fails, naming the path.

How: ``sys.addaudithook`` sees every ``open`` for writing, ``mkdir``, ``rename``, ``remove``, ``rmdir``, ``symlink``,
``link``, ``truncate`` and ``sqlite3.connect`` made by THIS process, on any thread. It records the ones that land under
the real home directory (read from the password database and ``$HOME`` once, when the guard is installed, so a test that
points ``HOME`` at a temporary directory is not affected) or under the checkout the lane passes to ``install``, and are
not allowlisted; an autouse fixture in the lane's conftest (``fixture_body``) fails the test that was running. Deterministic (no clock, no sampling) and cheap (one tuple lookup per audited event; measured ~4% on the
zoe-data lane with a far chattier recording hook).

Relative paths: an ``open`` audit event carries the name as given and NOT the ``dir_fd`` it was opened against, so
``os.open("tg-1.wav", flags, dir_fd=fd)`` (code that pins each directory component, as the Telegram capture and the lab
lock do) cannot be told from a write into the current directory, nor the cwd from the directory the descriptor points at. A
relative open-for-write is therefore not reported at once: the hook records it as PENDING under every place it could land (the
cwd-resolved path, and the name joined to each directory this process holds a descriptor on, read from ``/proc/self/fd``, so a
``dir_fd`` INTO a guarded root is caught even when the cwd is outside it) with what each path was at the moment the hook first saw the
event (absent, or its mtime and size; the audit event fires before the open, so this is the state the open found). When the
per-test check runs (``take``), a pending path is reported only if, then, a file exists at it under a
guarded root AND it did not exist at the event or its mtime/size changed since. A write that lands elsewhere
leaves nothing there, so it drops out; a real relative write into the checkout or the home leaves its file and is caught.
Absolute paths (and every non-``open`` event) are judged exactly as before. Known limit: a relative-path file that is
created AND deleted inside the same test under a guarded root is not reported (an absolute one is).

Limits, stated so nobody trusts it for more than it does: it does not see a write made by a CHILD process (a script a
test runs), and an audit hook cannot be removed, so it stays for the life of the pytest process (it only records).

Pure stdlib. Loaded by path from each lane's conftest (``install()`` is idempotent across those loads).
"""
from __future__ import annotations

import os
import pwd
import stat
import sys
import tempfile
import threading
import urllib.parse

_STATE_ATTR = "_zoe_home_write_guard_state"          # on ``sys``: one state however many times this file is loaded
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# audit event -> ((index of a path the call WRITES, index of its dir_fd or None), ...). Shapes measured on CPython 3.10-3.13:
# os.mkdir(path, mode, dir_fd) / os.remove(path, dir_fd) / os.rename(src, dst, src_dir_fd, dst_dir_fd) /
# os.symlink(src, dst, dir_fd) / os.link(src, dst, src_dir_fd, dst_dir_fd); an absent dir_fd is -1. sqlite3.connect(database)
# does not carry its ``uri`` flag, so a ``file:`` name is always read as a URI (see ``_sqlite_target``).
_WRITES = {
    "os.mkdir": ((0, 2),), "os.remove": ((0, 1),), "os.rmdir": ((0, 1),), "os.truncate": ((0, None),),
    "os.rename": ((0, 2), (1, 3)), "os.symlink": ((1, 2),), "os.link": ((1, 3),), "sqlite3.connect": ((0, None),),
}
# Events that act on the LAST path component itself (a symlink there is removed / renamed / created, not followed), so only
# the parent is resolved. ``open``, ``os.truncate`` and ``sqlite3.connect`` follow a final symlink to where the bytes land.
_NO_FOLLOW_LAST = frozenset({"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.symlink", "os.link"})

# Path PARTS that are never a leak wherever they sit: interpreter and pytest caches, and git's own directory (the
# affected-tests selector keeps its content-keyed parse cache in the clone's .git, and a test runs it in-process).
ALLOWED_PARTS = ("__pycache__", ".pytest_cache", ".git")
# Under the home directory (paths relative to it), each with its reason. Keep these short: a new entry is a decision.
ALLOWED_TREES = (
    ".cache",            # tool caches (pip, uv, fontconfig, the zoe-auth test venv): not household state ...
)
# ... except Zoe's own files there, which are instruments' records (the voice probe's self-test trend), not caches.
REFUSED_UNDER_HOME = (".cache/zoe",)
# PENDING PR 2496 (it gives forget_session's epoch file a per-test store). Delete these entries when it lands.
ALLOWED_EXACT = (".zoe", ".zoe/forget_session_epochs.json")
ALLOWED_PREFIXES = (".zoe/.forget_session.",)         # that module's own atomic-write temp files


def _real(path: str, follow_last: bool = True) -> str:
    """The real location ``path`` names: symlinks resolved through the deepest EXISTING ancestor, the not-yet-created
    remainder appended (``os.path.realpath`` non-strict). Every root is stored in this form too, so a symlink into the home or
    the checkout cannot escape a lexical comparison, nor a symlinked root miss its real path. ``follow_last=False`` keeps the
    last component as named (the call acts on the link itself)."""
    if follow_last:
        return os.path.realpath(path)
    head, tail = os.path.split(os.path.abspath(path))
    return os.path.join(os.path.realpath(head), tail) if tail else os.path.realpath(head)


def _real_homes() -> tuple[str, ...]:
    homes = []
    for cand in (os.environ.get("HOME"), _passwd_home()):
        if cand:
            real = os.path.realpath(cand)
            if real not in homes and real != "/":
                homes.append(real)
    return tuple(homes)


def _passwd_home() -> str | None:
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:          # a uid with no passwd entry (some containers)
        return None


def _temp_roots() -> tuple[str, ...]:
    """Places that are throwaway by definition even when they sit under the home directory (a CI runner's temp does)."""
    roots = []
    for cand in (tempfile.gettempdir(), os.environ.get("RUNNER_TEMP"), os.environ.get("PYTEST_DEBUG_TEMPROOT")):
        if cand:
            real = os.path.realpath(cand)
            if real not in roots:
                roots.append(real)
    return tuple(roots)


def _exact_allowed() -> frozenset[str]:
    """Single paths the run itself writes. tools/ci/pytest_shard_ledger.py writes its ledger where ``PYTEST_SHARD_LEDGER``
    says: that file, the ``.tmp`` twin it is renamed from, and the directory entry it ``mkdir -p``s - never anything else
    in that directory (exempting the directory would exempt the home if the ledger were pointed there)."""
    ledger = os.environ.get("PYTEST_SHARD_LEDGER")
    if not ledger:
        return frozenset()
    real = _real(ledger)
    return frozenset({real, real + ".tmp", os.path.dirname(real)})


class _State:
    def __init__(self) -> None:
        self.homes = _real_homes()
        self.checkouts: list[str] = []                  # repo roots the lanes registered (``install(checkout=...)``)
        self.temp_roots = _temp_roots()
        self.exact_allowed = _exact_allowed()           # single real paths (not prefixes) the run itself writes
        self.extra_allowed: list[str] = []              # absolute prefixes a lane adds (see ``allow``)
        self.violations: list[tuple[str, str, str]] = []   # (event, path, thread name)
        # violations made BEFORE an unenforced test started (import/collection, a leftover thread): carried to the next enforced
        # test instead of being consumed by the unenforced one (see ``fixture_body``)
        self.held: list[tuple[str, str, str]] = []
        # relative open-for-write events awaiting their check (see the module docstring): cwd-resolved path ->
        # (thread name, None if the path was absent when first seen else (mtime_ns, size))
        self.pending: dict[str, tuple[str, tuple[int, int] | None]] = {}
        self.checked = 0
        self.lock = threading.Lock()
        self.enforcing = False                          # the test now running is enforced (set by ``fixture_body``)
        self.ever_enforced = False                      # at least one enforced test ran: the session-end drain applies
        self.enabled = True                             # the mechanism tests switch recording off for a negative control


def _state() -> _State | None:
    return getattr(sys, _STATE_ATTR, None)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def classify(path: str, state: _State) -> bool:
    """True when ``path`` (absolute and REAL - see ``_real``; every root is real too) is a write the guard refuses."""
    home = next((h for h in state.homes if _under(path, h)), None)
    checkout = next((c for c in state.checkouts if _under(path, c)), None)
    if home is None and checkout is None:
        return False
    if path == home or path in state.exact_allowed:     # touching the directory entry itself (mkdir -p ~) is not a leak
        return False
    # A temp root exempts only what is INSIDE the guarded root it sits in (a CI runner's temp is under its home). A guarded
    # root that itself sits under the system temp dir (a scratch checkout in /tmp) is not exempted by that. The checkout is
    # judged FIRST and only by its own rule: a path in the checkout is exempt only under a temp root that sits inside the
    # checkout (``TMPDIR`` pointed into the clone), never because a temp root under the home CONTAINS the checkout (a clone
    # made inside ``RUNNER_TEMP``). In CI the checkout is ``$HOME/work/<repo>/<repo>`` beside ``RUNNER_TEMP``, and pytest's
    # tmp dirs are under the system temp dir, so neither case changes what CI exempts today.
    root = checkout if checkout is not None else home
    if any(temp != root and _under(temp, root) and _under(path, temp) for temp in state.temp_roots):
        return False
    if any(path.startswith(prefix) for prefix in state.extra_allowed):
        return False
    if any(p in ALLOWED_PARTS for p in path.split(os.sep)) or path.endswith(".pyc"):
        return False
    if checkout is not None:                             # the checkout is not a place for a test's files, wherever it sits
        return True
    rel = os.path.relpath(path, home)
    if any(rel == refused or rel.startswith(refused + "/") for refused in REFUSED_UNDER_HOME):
        return True
    if rel in ALLOWED_EXACT or rel.startswith(ALLOWED_PREFIXES):
        return False
    return not any(rel == tree or rel.startswith(tree + "/") for tree in ALLOWED_TREES)


def _sqlite_target(database) -> str | None:
    """The file a ``sqlite3.connect`` may WRITE, or None. In-memory and anonymous temp databases are None; a ``file:`` URI
    is parsed to its path (``file:/p``, ``file:///p``, ``file://localhost/p``, ``file:rel``; percent-decoded), None when its
    ``mode`` is ``memory`` or ``ro`` (a read). The audit event does not carry ``uri=``, so ``file:`` is always parsed: a
    non-URI name that starts with ``file:`` is vanishingly rare, and parsing it errs towards checking."""
    if isinstance(database, int):
        return None
    name = os.fsdecode(database)
    if not name or name == ":memory:":
        return None
    if not name.startswith("file:"):
        return name
    rest, _, query = name[len("file:"):].partition("#")[0].partition("?")
    if rest.startswith("//"):                           # an authority: SQLite accepts only an empty one or "localhost"
        authority, slash, rest = rest[2:].partition("/")
        if authority not in ("", "localhost"):
            return None                                  # SQLite refuses the URI: nothing is opened
        rest = slash + rest
    path = urllib.parse.unquote(rest)
    params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
    if not path or path == ":memory:" or params.get("mode") in ("memory", "ro"):
        return None
    return path


def _resolve(path, dir_fd=None, follow_last: bool = True) -> str | None:
    try:
        if isinstance(path, int):
            return None                                  # an already-open descriptor: its open() was seen
        path = os.fsdecode(path)
        if not path:
            return None
        if not os.path.isabs(path) and isinstance(dir_fd, int):
            base = os.readlink(f"/proc/self/fd/{dir_fd}")      # shutil.rmtree & co. work relative to a directory fd
            path = os.path.join(base, path)
        return _real(path, follow_last)
    except (OSError, TypeError, ValueError):
        return None


def _record(state: _State, event: str, path, dir_fd=None) -> None:
    if event == "sqlite3.connect":
        path = _sqlite_target(path)
        if path is None:
            return
    resolved = _resolve(path, dir_fd, follow_last=event not in _NO_FOLLOW_LAST)
    if resolved is None or not classify(resolved, state):
        return
    with state.lock:
        state.violations.append((event, resolved, threading.current_thread().name))


def _dir_fd_bases() -> list[str]:
    """The real directories this process holds open descriptors on. The ``open`` audit event does not name the ``dir_fd`` a
    relative open used, so every held directory is a candidate base for it (judged later by what appears there)."""
    bases = []
    try:
        fds = os.listdir("/proc/self/fd")
    except OSError:
        return bases
    for name in fds:
        link = f"/proc/self/fd/{name}"
        try:
            if not stat.S_ISDIR(os.stat(link).st_mode):
                continue
            bases.append(os.readlink(link))
        except OSError:                                  # the descriptor closed under us, or no /proc: nothing to add
            continue
    return bases


def _record_relative(state: _State, path) -> None:
    """A relative open-for-write: remember each place it could land (the cwd, and every directory descriptor held open, since
    it may be ``dir_fd``-relative) with that path's state now (the open has not happened yet) - judged in ``take``."""
    rel = os.fsdecode(path)
    candidates = [_resolve(path)] + [_real(os.path.join(base, rel)) for base in _dir_fd_bases()]
    for resolved in dict.fromkeys(c for c in candidates if c is not None):
        if not classify(resolved, state):
            continue
        try:
            st = os.stat(resolved)
            before = (st.st_mtime_ns, st.st_size)
        except OSError:
            before = None
        with state.lock:
            state.pending.setdefault(resolved, (threading.current_thread().name, before))      # the FIRST sighting is the baseline


def _settle(state: _State) -> None:
    """Judge the pending relative opens: a violation only if the cwd-resolved file exists now and is new or changed."""
    with state.lock:
        pending, state.pending = state.pending, {}
    for resolved, (thread, before) in pending.items():
        try:
            st = os.stat(resolved)
        except OSError:
            continue                                     # nothing at the cwd-resolved path: a dir_fd write landed elsewhere
        if before is None or (st.st_mtime_ns, st.st_size) != before:
            with state.lock:
                state.violations.append(("open for writing", resolved, thread))


def _hook(event: str, args) -> None:
    if event != "open" and event not in _WRITES:
        return
    state = _state()
    if state is None or not state.enabled:
        return
    try:
        if event == "open":
            path, mode, flags = args
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
            if writes:
                if isinstance(path, (str, bytes, os.PathLike)) and not os.path.isabs(os.fsdecode(path)):
                    _record_relative(state, path)
                else:
                    _record(state, "open for writing", path)
            return
        for path_i, fd_i in _WRITES[event]:
            if path_i < len(args):
                fd = args[fd_i] if fd_i is not None and fd_i < len(args) else None
                _record(state, event, args[path_i], fd if isinstance(fd, int) and fd >= 0 else None)
    except Exception:                                    # noqa: BLE001 - an audit hook must never break the audited call
        return


def install(checkout: str | None = None) -> bool:
    """Start recording (idempotent); ``checkout`` adds a repo root to guard. Returns whether the guard is on."""
    state = _state()
    if state is None:
        state = _State()
        setattr(sys, _STATE_ATTR, state)
        if state.enabled:
            sys.addaudithook(_hook)
    if checkout:
        real = os.path.realpath(checkout)
        if real not in state.checkouts:
            state.checkouts.append(real)
    return state.enabled


def allow(prefix: str) -> None:
    """Allow writes to paths that START WITH this absolute prefix, for the rest of the process (a lane's conftest decision)."""
    state = _state()
    if state is not None:
        state.extra_allowed.append(_real(prefix))


def take() -> list[tuple[str, str, str]]:
    """The violations recorded since the last call (each is reported once)."""
    state = _state()
    if state is None:
        return []
    _settle(state)
    with state.lock:
        new = state.violations[state.checked:]
        state.checked = len(state.violations)
    return new


def describe(violations, when: str) -> str:
    seen, lines = set(), []
    for event, path, thread in violations:
        if (event, path) not in seen:
            seen.add((event, path))
            lines.append(f"  - {event}: {path}" + ("" if thread == "MainThread" else f"   [thread {thread}]"))
    return (
        f"this test run wrote under the real home directory or the checkout {when}:\n" + "\n".join(lines) + "\n"
        "A test must keep its files under tmp_path. If product code chose the path, pin it for the suite: an env knob or a "
        "monkeypatched module path in the lane's conftest (services/zoe-data/tests/conftest.py is the pattern), never a "
        "new entry in tools/ci/home_write_guard.py ALLOWED_TREES unless the path is a cache."
    )


def fixture_body(enforce: bool = True, request=None):
    """The body of each lane's autouse fixture (``yield from`` it). A write made before the test started (at import or
    collection, or by a thread an earlier test left running) fails the first enforced test after it, and says so. Pass
    ``request`` so the guard also checks after the WHOLE teardown (see ``_Drain``): a finalizer that runs after this fixture
    (an earlier-initialised autouse fixture, or one with module/session scope) is caught too."""
    import pytest

    state = _state()
    if state is not None:
        state.enforcing = bool(enforce)
        state.ever_enforced = state.ever_enforced or bool(enforce)
    if request is not None:
        _register_drain(request.config)
    before = take()
    if state is not None and not enforce:
        with state.lock:
            state.held.extend(before)                  # not this test's writes: kept for the next enforced test
        before = []
    elif state is not None:
        with state.lock:
            before, state.held = state.held + before, []
    if before and enforce:
        pytest.fail(describe(before, "BEFORE this test started (at import/collection, or from a thread an earlier test "
                                     "left running)"), pytrace=False)
    yield
    during = take()                                  # an unenforced test's own writes are recorded, then dropped by design
    if during and enforce:
        pytest.fail(describe(during, "during this test"), pytrace=False)


def _drain_plugin():
    """The pytest plugin object (built lazily: this module imports pytest only inside a running pytest).

    Writes made after ``fixture_body``'s own final ``take()``: finalizers of fixtures set up before it (an autouse fixture
    initialised earlier) and of module/session-scoped fixtures run AFTER it. The teardown wrapper checks again once the whole
    teardown has run and fails THAT test (an ERROR at teardown of the test whose teardown ran them); the session-end drain
    catches anything written after the last test's teardown and turns a passing run red."""
    import pytest

    class _Drain:
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_runtest_teardown(self, item, nextitem):
            try:
                return (yield)
            finally:
                state = _state()
                late = take() if state is not None else []
                if late and state.enforcing:
                    pytest.fail(describe(late, "AFTER the guard's own check, in a fixture finalizer that ran later"),
                                pytrace=False)

        def pytest_sessionfinish(self, session, exitstatus):
            state = _state()
            late = take() if state is not None else []
            if late and state.ever_enforced:
                sys.stderr.write("\n" + describe(late, "AFTER the last test (session-level finalizers)") + "\n")
                if not session.exitstatus:
                    session.exitstatus = 1

    return _Drain()


def _register_drain(config) -> None:
    if not config.pluginmanager.has_plugin("zoe-home-write-guard-drain"):
        config.pluginmanager.register(_drain_plugin(), "zoe-home-write-guard-drain")
