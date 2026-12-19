"""download_gguf_models.sh: verified model download (pinned sha256 + size, space check, resume, .ready marker).

Runs the real script with a FAKE curl and FAKE df on PATH and a tiny fake models.lock in a temp dir; no network, no
real model. Pinned behaviours: a good file passes and gets .ready; a corrupt file is refused with one plain sentence,
no .ready and the old good file survives; a .part is resumed (curl -C -) and only renamed after the hash matches; too
little space is refused before curl is ever called; an already-verified file is not fetched again; an UNSET pin never replaces an existing file (it is kept, nothing is
fetched) and only installs, with a warning, when nothing is there yet; an unwritable marker path shows only the plain
sentence; --with-router installs the Hugging Face CLI when neither hf nor huggingface-cli is present.

Negative controls run (break the code, see it fail, restore): (a) skipping the hash comparison in verified_download
made test_corrupt_download_is_refused fail; (b) removing the free-space check made test_too_little_space_refused_before_download
fail; (c) dropping the .ready short-circuit/hash match made test_already_verified_is_not_fetched_again fail;
(d) reverting df to unformatted awk output made the large-free-space tests fail; (e) making lock_pin return an empty pin on a
missing/malformed lock made the fail-closed tests fail; (f) pointing the drafter URL at MTP/ made the good-download test fail; (g) restoring the old "UNSET installs over any file"
branch made test_unset_pin_never_replaces_existing_file fail; (h) moving the redirect back before 2> made
test_marker_write_failure_is_loud fail on the extra shell error line; (i) dropping the pip3 install step made
test_router_installs_hf_cli_when_missing fail.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/setup/download_gguf_models.sh"
BRAIN = "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf"
MTP = "mtp-gemma-4-E4B-it.gguf"
BRAIN_BYTES = b"brain-bytes-" * 100
MTP_BYTES = b"drafter-" * 50

FAKE_CURL = r"""#!/usr/bin/env bash
out=""; resume=0; url=""
while [ $# -gt 0 ]; do
  case "$1" in -o) out="$2"; shift 2;; -C) resume=1; shift 2;; -*) shift;; *) url="$1"; shift;; esac
done
echo "curl resume=$resume url=$url" >> "$FAKE_LOG"
src="$FAKE_SERVER/${url#https://example.invalid/r/}"
[ -f "$src" ] || exit 22
if [ "$resume" = 1 ] && [ -f "$out" ]; then tail -c +$(( $(stat -c %s "$out") + 1 )) "$src" >> "$out"; else cp "$src" "$out"; fi
"""
# Honours `df --output=avail -B1 <dir>` (the real call): FAKE_FREE_BYTES bytes, header line first.
FAKE_DF = '#!/usr/bin/env bash\nprintf "Avail\\n%s\\n" "${FAKE_FREE_BYTES}"\n'
FAKE_MV = '#!/usr/bin/env bash\nr=0; for a in "$@"; do [ -e "${a%.part}.ready" ] && r=1; done\necho "mv ready_exists=$r" >> "$FAKE_LOG"\nexec /bin/mv "$@"\n'
FAKE_SHA = '#!/usr/bin/env bash\necho "hash" >> "$FAKE_LOG"\nexec /usr/bin/sha256sum "$@"\n'


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@pytest.fixture()
def env(tmp_path):
    bindir, server, models = tmp_path / "bin", tmp_path / "server", tmp_path / "models"
    for d in (bindir, server):
        d.mkdir()
    (server / BRAIN).write_bytes(BRAIN_BYTES)
    (server / MTP).write_bytes(MTP_BYTES)
    for n, body in (("curl", FAKE_CURL), ("df", FAKE_DF), ("mv", FAKE_MV), ("sha256sum", FAKE_SHA)):
        (bindir / n).write_text(body)
        (bindir / n).chmod(0o755)
    lock = tmp_path / "models.lock"

    def write_lock(brain_sha=None, brain_bytes=len(BRAIN_BYTES)):
        lock.write_text(json.dumps({"models": [
            {"role": "brain", "path": f"models/gemma4-e4b-qat/{BRAIN}", "sha256": brain_sha or _sha(BRAIN_BYTES), "bytes": brain_bytes},
            {"role": "mtp", "path": f"models/gemma4-e4b-qat/{MTP}", "sha256": _sha(MTP_BYTES), "bytes": len(MTP_BYTES)},
        ]}, indent=2))
    write_lock()
    e = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_SERVER=str(server), FAKE_LOG=str(tmp_path / "log"),
             FAKE_FREE_BYTES="1287168000000", ZOE_MODELS_LOCK=str(lock), MODEL_DOWNLOAD_BASE_URL="https://example.invalid/r", HOME=str(tmp_path))
    (tmp_path / "log").write_text("")

    def run():
        return subprocess.run(["bash", str(SCRIPT), "--models-dir", str(models)], env=e, capture_output=True, text=True, timeout=60)
    return type("E", (), dict(run=staticmethod(run), models=models, log=tmp_path / "log", env=e, write_lock=staticmethod(write_lock), server=server))


def calls(env):
    return [line for line in env.log.read_text().splitlines() if line]


def fetches(env):
    """Only the downloads. A file on disk is hashed again on every run by design (the marker alone is never trusted),
    so "not fetched again" counts curl calls, never hash calls."""
    return [c for c in calls(env) if c.startswith("curl ")]


def test_good_download_passes_and_writes_ready_last(env):
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert not (env.models / f"{BRAIN}.part").exists()
    assert (env.models / f"{BRAIN}.ready").read_text().split()[0] == _sha(BRAIN_BYTES)
    assert (env.models / f"{MTP}.ready").exists()


def test_ready_is_written_last_after_hash_and_rename(env):
    """Order proof via fake mv/sha256sum logging. Control: write .ready before the mv (or before the hash) in
    verified_download and this fails (mv sees ready_exists=1 / no hash line first)."""
    assert env.run().returncode == 0
    log = [c for c in calls(env) if c.startswith(("hash", "mv "))]
    assert log and log[0] == "hash" and "mv ready_exists=0" in log
    assert log.index("hash") < log.index("mv ready_exists=0")
    assert all(c != "mv ready_exists=1" for c in log)
    assert (env.models / f"{BRAIN}.ready").exists()


def test_corrupt_download_is_refused(env):
    env.write_lock(brain_sha="0" * 64)
    r = env.run()
    assert r.returncode != 0
    assert "damaged or is not the expected file" in r.stderr
    assert not (env.models / f"{BRAIN}.ready").exists()
    assert not (env.models / BRAIN).exists()
    assert "Traceback" not in r.stderr


def test_corrupt_download_keeps_existing_good_file(env):
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"old-good-file")
    env.write_lock(brain_sha="0" * 64)  # nothing the server has can match
    r = env.run()
    assert r.returncode != 0
    assert (env.models / BRAIN).read_bytes() == b"old-good-file"
    assert not (env.models / f"{BRAIN}.ready").exists()


def test_partial_is_resumed(env):
    env.models.mkdir()
    (env.models / f"{BRAIN}.part").write_bytes(BRAIN_BYTES[:300])
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert any("resume=1" in c and BRAIN in c for c in calls(env))


def test_too_little_space_refused_before_download(env):
    env.env["FAKE_FREE_BYTES"] = "1024"
    r = env.run()
    assert r.returncode != 0
    assert "Not enough disk space" in r.stderr and "needs" in r.stderr and "free" in r.stderr
    assert calls(env) == []
    assert not (env.models / f"{BRAIN}.part").exists()


def test_already_verified_is_not_fetched_again(env):
    assert env.run().returncode == 0
    n, hashed = len(fetches(env)), calls(env).count("hash")
    r = env.run()
    assert r.returncode == 0
    assert len(fetches(env)) == n
    assert calls(env).count("hash") > hashed     # verified again from the bytes, not taken on the marker's word
    assert "already verified" in r.stdout


def test_existing_good_file_without_ready_is_adopted_not_refetched(env):
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(BRAIN_BYTES)
    (env.models / MTP).write_bytes(MTP_BYTES)
    assert env.run().returncode == 0
    assert fetches(env) == [] and "hash" in calls(env)     # adopted because its bytes match the pin
    assert (env.models / f"{BRAIN}.ready").exists()


def _edit_lock(env, fn):
    p = Path(env.env["ZOE_MODELS_LOCK"])
    d = json.loads(p.read_text())
    fn(d)
    p.write_text(json.dumps(d))  # single line on purpose: the parser must not depend on layout


def _plain_one_line(r):
    lines = [l for l in r.stderr.splitlines() if l.strip()]
    assert len(lines) == 1, r.stderr
    return lines[0]


@pytest.mark.parametrize("edit,missing", [
    (lambda m: m.update(sha256="UNSET"), "checksum"),
    (lambda m: m.pop("bytes"), "size"),
    (lambda m: (m.update(sha256="UNSET"), m.pop("bytes")), "checksum and size"),
])
def test_missing_pin_never_installs_when_nothing_is_there(env, edit, missing):
    """UNSET sha or missing size: nothing is fetched or installed, one plain sentence naming the missing pin.
    Control: the 8833996b6 code installed the file unverified (exit 0)."""
    _edit_lock(env, lambda d: edit(d["models"][0]))
    r = env.run()
    assert r.returncode != 0
    assert f"no pinned {missing} in the model checksum list" in _plain_one_line(r)
    assert not (env.models / BRAIN).exists() and not (env.models / f"{BRAIN}.part").exists()
    assert fetches(env) == []


@pytest.mark.parametrize("edit", [lambda m: m.update(sha256="UNSET"), lambda m: m.pop("bytes")])
def test_missing_pin_keeps_existing_file_untouched(env, edit):
    """Control: the old code re-downloaded over / adopted the file without proof."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"old-good-file")
    _edit_lock(env, lambda d: edit(d["models"][0]))
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert (env.models / BRAIN).read_bytes() == b"old-good-file"
    assert not any(BRAIN in c for c in fetches(env))
    assert not (env.models / f"{BRAIN}.ready").exists()
    assert "kept the file already in place untouched" in r.stdout
    assert r.stderr == ""                                           # the note is not a second stderr sentence


NOISE = '#!/usr/bin/env bash\necho "noisy tool error one" >&2\necho "noisy tool error two" >&2\nexit 1\n'


def _tool(env, name, body):
    p = Path(env.env["PATH"].split(":")[0]) / name
    p.write_text(body)
    p.chmod(0o755)


@pytest.mark.parametrize("case", ["mkdir", "mv", "sha256sum", "stat", "df", "curl", "marker", "corrupt", "mismatch_then_curl_fails"])
def test_every_failure_is_exactly_one_plain_line(env, tmp_path, case):
    """Each failure path prints one sentence and nothing a tool said itself. Control: on 8833996b6 mkdir, mv, sha256sum,
    stat and df leaked their own stderr lines (mkdir/mv/sha256sum/stat/df/marker cases fail there)."""
    if case == "mkdir":
        (tmp_path / "blocker").write_text("a file, not a folder")
        env.models = tmp_path / "blocker" / "models"
    elif case == "mv":
        _tool(env, "mv", NOISE)
    elif case == "sha256sum":
        _tool(env, "sha256sum", NOISE)
    elif case == "stat":
        _tool(env, "stat", NOISE)
    elif case == "df":
        _tool(env, "df", NOISE)
    elif case == "curl":
        _tool(env, "curl", "#!/usr/bin/env bash\nexit 22\n")
    elif case == "marker":
        env.models.mkdir()
        (env.models / BRAIN).write_bytes(BRAIN_BYTES)
        (env.models / f"{BRAIN}.ready").mkdir()
    elif case == "corrupt":
        env.write_lock(brain_sha="0" * 64)
    elif case == "mismatch_then_curl_fails":
        env.models.mkdir()
        (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))     # present, wrong bytes: it will be replaced
        _tool(env, "curl", "#!/usr/bin/env bash\nexit 22\n")
    r = subprocess.run(["bash", str(SCRIPT), "--models-dir", str(env.models)], env=env.env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "noisy tool error" not in r.stderr
    _plain_one_line(r)


def test_minified_valid_lock_still_verifies(env):
    _edit_lock(env, lambda d: None)
    assert env.run().returncode == 0
    assert (env.models / f"{BRAIN}.ready").exists()


def test_missing_lock_fails_closed(env):
    Path(env.env["ZOE_MODELS_LOCK"]).unlink()
    r = env.run()
    assert r.returncode != 0 and "cannot read the model checksum list" in r.stderr
    assert calls(env) == [] and not (env.models / BRAIN).exists()


def test_malformed_lock_fails_closed(env):
    Path(env.env["ZOE_MODELS_LOCK"]).write_text('{"models": [ {"path": ')
    r = env.run()
    assert r.returncode != 0 and "cannot read the model checksum list" in r.stderr
    assert calls(env) == [] and not (env.models / BRAIN).exists()


def test_absent_entry_fails_closed(env):
    _edit_lock(env, lambda d: d["models"].pop(0))
    r = env.run()
    assert r.returncode != 0 and "has no entry" in r.stderr
    assert calls(env) == [] and not (env.models / BRAIN).exists()


def test_bad_sha_entry_fails_closed(env):
    _edit_lock(env, lambda d: d["models"][0].update(sha256="nothex"))
    r = env.run()
    assert r.returncode != 0 and "damaged entry" in r.stderr
    assert calls(env) == []


def test_drafter_url_path_is_the_published_root_file(env):
    """The fake server keys on the FULL url path: a wrong directory (e.g. MTP/) would 404 and fail every test above."""
    assert env.run().returncode == 0
    assert any(c.endswith(f"/r/{MTP}") for c in calls(env))


def test_free_space_over_2gib_is_not_saturated(env, tmp_path):
    """The real brain needs ~4.2 GB; mawk's printf %d saturates at 2^31 and refused it. Fake df reports 5e9 free,
    the pin asks for 4215695776 bytes: the space check must pass (curl is reached; the later size mismatch is expected).
    Control: restore `awk '{printf "%d"}'` in _vd_free_bytes; under mawk the first assertion fails. The awk shim
    forces mawk when installed."""
    import shutil
    if shutil.which("mawk"):
        shim = tmp_path / "awkshim"; shim.mkdir(); (shim / "awk").symlink_to(shutil.which("mawk"))
        env.env["PATH"] = f"{shim}:{env.env['PATH']}"
    env.env["FAKE_FREE_BYTES"] = "5000000000"
    env.write_lock(brain_bytes=4215695776)
    r = env.run()
    assert "Not enough disk space" not in r.stderr
    assert any(BRAIN in c for c in calls(env))
    out = subprocess.run(["bash", "-c", f'err(){{ :; }}; source {REPO}/scripts/setup/lib/verified_download.sh; _vd_free_bytes /'],
                         env=env.env, capture_output=True, text=True).stdout.strip()
    assert out == "5000000000"


def test_ready_marker_does_not_bypass_hashing(env):
    """Same-length corrupted file plus a marker claiming it is good must be re-verified and replaced.
    Control: restore the .ready short-circuit before the hash in verified_download; the file stays corrupt."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))
    (env.models / f"{BRAIN}.ready").write_text(f"{_sha(BRAIN_BYTES)}  {len(BRAIN_BYTES)}\n")
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert any(BRAIN in c for c in calls(env))


def test_marker_write_failure_is_loud(env):
    """A directory squatting on the .ready path makes the marker write fail: non-zero and a plain sentence.
    Control: drop the `|| return 1` / write check in _vd_mark_ready; the run then exits 0."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(BRAIN_BYTES)
    (env.models / f"{BRAIN}.ready").mkdir()
    r = env.run()
    assert r.returncode != 0
    assert "could not write its marker" in r.stderr
    assert "Is a directory" not in r.stderr          # bash's own redirect error must not precede the plain sentence
    assert r.stderr.lstrip().splitlines()[0].count("could not write its marker") == 1


def _sandbox(env, tmp_path):
    """A PATH of symlinks with no real hf / huggingface-cli, in front of the fake tools."""
    import shutil
    safe = tmp_path / "safe"; safe.mkdir()
    for t in ("bash", "env", "python3", "awk", "tail", "tr", "stat", "du", "cut", "find", "head", "rm", "mkdir", "dirname",
              "cat", "sed", "grep", "rmdir", "date", "sort", "tput", "sleep", "touch", "ls", "basename", "readlink", "uname",
              "cp", "chmod", "tee", "mktemp"):
        w = shutil.which(t, path=os.environ["PATH"])
        if w and not (safe / t).exists():
            (safe / t).symlink_to(w)
    bindir = Path(env.env["PATH"].split(":")[0])
    env.env["PATH"] = f"{bindir}:{safe}"
    env.env["FAKE_BIN"] = str(bindir)
    return bindir


FAKE_HF = r"""#!/usr/bin/env bash
echo "hf $*" >> "$FAKE_LOG"
while [ $# -gt 0 ]; do [ "$1" = --local-dir ] && d="$2"; shift; done
mkdir -p "$d"
case "$FAKE_HF_MODE" in
  ok) echo x > "$d/router.gguf" ;;
  partial) echo part > "$d/router.gguf"; exit 1 ;;
  ok_pinned) echo x > "$d/router.gguf"; printf right > "$d/pinned.gguf" ;;
  partial_pinned) echo part > "$d/router.gguf"; printf right > "$d/pinned.gguf"; exit 1 ;;
  partial_wrong_pinned) printf wrong > "$d/pinned.gguf"; exit 1 ;;
  empty) : > "$d/router.gguf" ;;
  none) : ;;
  mismatch) printf wrong > "$d/pinned.gguf" ;;
esac
"""


def _run_router(env):
    return subprocess.run(["bash", str(SCRIPT), "--models-dir", str(env.models), "--with-router"], env=env.env,
                          capture_output=True, text=True, timeout=60)


def test_router_installs_hf_cli_when_missing(env, tmp_path):
    """--with-router on a host with no hf / huggingface-cli: a (fake) pip3 is called and the router download then runs.
    Control: remove the pip3 install step; the run then dies."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "pip3").write_text('#!/usr/bin/env bash\necho "pip3 $*" >> "$FAKE_LOG"\ncp "$FAKE_BIN/hf.real" "$FAKE_BIN/hf"\n')
    (bindir / "pip3").chmod(0o755)
    (bindir / "hf.real").write_text(FAKE_HF); (bindir / "hf.real").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("pip3 install") and "huggingface_hub" in c for c in calls(env))
    assert (tmp_path / "models/functiongemma-270m/router.gguf").exists()


@pytest.mark.parametrize("mode", ["partial", "empty"])
def test_router_failure_or_empty_file_is_refused_and_cleaned(env, tmp_path, mode):
    """A failing CLI that leaves a partial .gguf, or an empty file: non-zero, one plain sentence, file removed so the
    next run tries again. Control: 8833996b6 ignored the exit status and counted any .gguf as success."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = mode
    r = _run_router(env)
    assert r.returncode != 0
    assert "router decoder" in _plain_one_line(r)
    assert not list((tmp_path / "models/functiongemma-270m").glob("*.gguf"))
    env.env["FAKE_HF_MODE"] = "ok"          # next run tries again and succeeds
    assert _run_router(env).returncode == 0
    assert (tmp_path / "models/functiongemma-270m/router.gguf").stat().st_size > 0


def test_router_good_run_succeeds(env, tmp_path):
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    r = _run_router(env)
    assert r.returncode == 0, r.stderr


def test_mismatched_file_replaced_says_so_on_the_success_line_only(env):
    """A mismatched file is replaced by the verified download; the fact is on the success line, never an early warning
    (stderr stays empty). Control: b54f21755 printed a separate warning on stderr first."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert r.stderr.strip() == ""
    assert "replaced a copy that did not match its checksum" in r.stdout
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES


def test_mismatch_failure_sentence_says_old_file_untouched(env):
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))
    _tool(env, "curl", "#!/usr/bin/env bash\nexit 22\n")
    r = env.run()
    assert r.returncode != 0 and "left it untouched" in _plain_one_line(r)
    assert (env.models / BRAIN).read_bytes() == b"x" * len(BRAIN_BYTES)


def test_router_empty_file_from_earlier_run_is_not_skipped(env, tmp_path):
    """An empty .gguf already present BEFORE the run must be removed and fetched again, not skipped.
    Control: b54f21755 skipped on any .gguf (compgen) and left the empty file."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    rd = tmp_path / "models/functiongemma-270m"; rd.mkdir(parents=True)
    (rd / "router.gguf").write_bytes(b"")
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    assert (rd / "router.gguf").stat().st_size > 0
    assert any(c.startswith("hf download") for c in calls(env))
    assert "replaced a bad file (router.gguf)" in r.stdout          # the success line says plainly that it replaced a bad file


@pytest.mark.parametrize("unpinned", ["a-unpinned.gguf", "z-unpinned.gguf"])
def test_router_unpinned_file_is_named_whichever_side_of_a_pinned_one_it_sorts(env, tmp_path, unpinned):
    """A good pinned file and a good unpinned one are both present: the success line names the unpinned file as not
    checksum-verified whichever sorts first. Control: one `goodpinned` overwritten per file lost the notice when the unpinned
    file sorted before the pinned one."""
    rd = _router_with_pinned_file(env, tmp_path, b"right")
    (rd / unpinned).write_bytes(b"working-router")
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    assert f"not checksum-verified: {unpinned}" in r.stdout


def test_router_removal_that_reports_failure_but_removed_the_file_is_not_recreated(env, tmp_path):
    """rm removes a bad router file and exits 1: the run fails with one sentence that says the file is gone, and the file is NOT
    recreated as an empty one. Control: the fallback recreated it, then told the owner to remove it."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    rd = tmp_path / "models/functiongemma-270m"; rd.mkdir(parents=True)
    (rd / "router.gguf").write_bytes(b"")
    _tool(env, "rm", '#!/usr/bin/env bash\n/bin/rm "$@"\ncase "$*" in *router.gguf*) exit 1;; esac\nexit 0\n')
    r = _run_router(env)
    assert r.returncode != 0 and "reported a failure although the file is gone" in _one_sentence(r)
    assert not (rd / "router.gguf").exists()


def test_router_good_existing_file_is_still_skipped(env, tmp_path):
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    rd = tmp_path / "models/functiongemma-270m"; rd.mkdir(parents=True)
    (rd / "router.gguf").write_bytes(b"good")
    assert _run_router(env).returncode == 0
    assert not any(c.startswith("hf download") for c in calls(env))


@pytest.mark.parametrize("case", ["pip_fails", "router_mkdir_fails", "hf_fails", "hf_empty"])
def test_router_failures_are_exactly_one_plain_line(env, tmp_path, case):
    """pip3 (noisy, exits 1), router mkdir, the hf CLI failing, and hf leaving an empty file: each prints one sentence,
    no tool text, non-zero. Control: on b54f21755 pip output and mkdir's own error leaked (pip_fails and
    router_mkdir_fails fail there) and the empty-file case still passes by design."""
    bindir = _sandbox(env, tmp_path)
    env.env["FAKE_HF_MODE"] = {"hf_fails": "partial", "hf_empty": "empty"}.get(case, "ok")
    if case == "pip_fails":
        (bindir / "pip3").write_text('#!/usr/bin/env bash\necho "noisy tool error one"\necho "noisy tool error two" >&2\nexit 1\n')
        (bindir / "pip3").chmod(0o755)
    else:
        (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    if case == "router_mkdir_fails":
        (tmp_path / "models").write_text("a file, not a folder")
        models = tmp_path / "m2"
    else:
        models = env.models
    r = subprocess.run(["bash", str(SCRIPT), "--models-dir", str(models), "--with-router"], env=env.env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "noisy tool error" not in r.stderr + r.stdout.split("Installing")[-1]
    line = _plain_one_line(r)
    if case == "pip_fails":
        assert "details are in" in line
    if case == "router_mkdir_fails":
        # only the ROUTER folder fails: the brain and drafter went in first, and the sentence is the router mkdir's own.
        # Control: drop the `|| die` on `mkdir -p "$ROUTER_DIR"` and set -e ends the run with mkdir's own text instead.
        assert (models / BRAIN).exists() and (models / MTP).exists()
        assert "could not create the folder" in line and "mkdir:" not in r.stderr + r.stdout


def _router_env(env, tmp_path, mode):
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = mode
    rd = tmp_path / "models/functiongemma-270m"; rd.mkdir(parents=True)
    return rd


@pytest.mark.parametrize("mode", ["ok", "partial"])
def test_router_good_file_beside_empty_leftover_is_untouched(env, tmp_path, mode):
    """Judge each file on its own: the empty leftover goes, the good one keeps its bytes and mtime, no download is
    attempted (so even a CLI that would fail cannot hurt it), and the run succeeds and its success line names the bad file it
    removed. Control: be8564f21 deleted every .gguf when any was empty, then fetched; with a failing CLI neither file was left."""
    rd = _router_env(env, tmp_path, mode)
    good = rd / "good.gguf"; good.write_bytes(b"working-router")
    os.utime(good, (1_000_000_000, 1_000_000_000))
    (rd / "empty.gguf").write_bytes(b"")
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    assert "removed the bad router file empty.gguf" in r.stdout
    assert good.read_bytes() == b"working-router" and int(good.stat().st_mtime) == 1_000_000_000
    assert not (rd / "empty.gguf").exists()
    assert not any(c.startswith("hf download") for c in calls(env))


def test_router_skip_line_for_unpinned_file_carries_the_note(env, tmp_path):
    rd = _router_env(env, tmp_path, "ok")
    (rd / "router.gguf").write_bytes(b"good")
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    skip = [l for l in r.stdout.splitlines() if "already present" in l][0]
    assert "not checksum-verified" in skip and "not pinned" in skip


def test_router_pinned_mismatch_removed_alone_good_one_kept(env, tmp_path):
    """A file the lock pins that fails its check is removed on its own (named on the success line); an unrelated good file beside it survives."""
    rd = _router_env(env, tmp_path, "partial")
    (rd / "good.gguf").write_bytes(b"good")
    (rd / "pinned.gguf").write_bytes(b"wrong")
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    r = _run_router(env)
    assert r.returncode == 0, r.stderr
    assert "removed the bad router file pinned.gguf" in r.stdout
    assert (rd / "good.gguf").read_bytes() == b"good" and not (rd / "pinned.gguf").exists()
    assert not any(c.startswith("hf download") for c in calls(env))


def test_router_failed_cli_leaves_nothing_at_the_final_path(env, tmp_path):
    """The CLI exits non-zero having written a file that matches its models.lock pin and an unproven partial: both live only in
    the staging folder, which is removed, so nothing is at the final path and no staging folder is left behind.
    Control: letting the CLI write straight into the router folder left both files there."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "partial_pinned"
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    r = _run_router(env)
    rd = tmp_path / "models/functiongemma-270m"
    assert r.returncode != 0
    assert "router decoder" in _plain_one_line(r)
    assert not list(rd.glob("*.gguf"))
    assert not list(rd.glob(".part.*"))


def test_curl_failure_on_a_terminal_prints_only_the_sentence(env):
    """With stderr on a real terminal the old code used --progress-bar, whose output came before the error sentence.
    The fake curl prints progress whenever it is asked for a progress bar. Control: 93e59132c fails this."""
    import pty
    _tool(env, "curl", '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = --progress-bar ] && echo "######## 12%" >&2; done\nexit 22\n')
    master, slave = pty.openpty()
    p = subprocess.Popen(["bash", str(SCRIPT), "--models-dir", str(env.models)], env=env.env, stdout=subprocess.DEVNULL,
                         stderr=slave, stdin=subprocess.DEVNULL)
    os.close(slave)
    p.wait(timeout=60)
    out = b""
    try:
        while True:
            chunk = os.read(master, 4096)
            if not chunk:
                break
            out += chunk
    except OSError:
        pass
    os.close(master)
    lines = [l for l in out.decode().replace("\r", "\n").splitlines() if l.strip()]
    assert p.returncode != 0
    assert len(lines) == 1 and "download of" in lines[0] and "######" not in out.decode(), lines


def _one_sentence(r):
    line = _plain_one_line(r)
    plain = line.replace("\x1b[0m", "").replace("\x1b[0;31m", "")
    assert plain.rstrip().endswith("."), line
    assert ". " not in plain.rstrip()[:-1], line      # a second sentence would show as ". " mid-line
    return line


def _gguf_env(env, tmp_path, hf_mode, pip_noisy=False):
    bindir = _sandbox(env, tmp_path)
    env.env["FAKE_HF_MODE"] = hf_mode or "ok"
    if pip_noisy:
        (bindir / "pip3").write_text("#!/usr/bin/env bash\necho boom >&2\nexit 1\n"); (bindir / "pip3").chmod(0o755)
    elif hf_mode is not None:
        (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    return bindir


@pytest.mark.parametrize("case", [
    "unknown_arg", "lock_missing", "lock_no_entry", "lock_bad_entry", "pin_missing", "mkdir", "space", "curl",
    "corrupt", "mismatch_curl", "mv", "marker", "pip_fails", "hf_still_missing", "router_mkdir", "hf_fails",
    "hf_empty", "hf_no_file", "hf_pin_mismatch"])
def test_every_failure_message_is_one_sentence_on_one_line(env, tmp_path, case):
    """Every message that precedes a non-zero exit: exactly one line, one sentence (ends with a single full stop, no
    '. ' mid-line). Control: a6afe8e84 had two- and three-sentence messages (e.g. 'Run this again.' as its own sentence)."""
    args = ["--models-dir", str(env.models)]
    if case == "unknown_arg":
        args = ["--bogus"]
    elif case == "lock_missing":
        Path(env.env["ZOE_MODELS_LOCK"]).unlink()
    elif case == "lock_no_entry":
        _edit_lock(env, lambda d: d["models"].pop(0))
    elif case == "lock_bad_entry":
        _edit_lock(env, lambda d: d["models"][0].update(sha256="nothex"))
    elif case == "pin_missing":
        _edit_lock(env, lambda d: d["models"][0].update(sha256="UNSET"))
    elif case == "mkdir":
        (tmp_path / "blocker").write_text("file"); args = ["--models-dir", str(tmp_path / "blocker" / "m")]
    elif case == "space":
        env.env["FAKE_FREE_BYTES"] = "1024"
    elif case == "curl":
        _tool(env, "curl", "#!/usr/bin/env bash\nexit 22\n")
    elif case == "corrupt":
        env.write_lock(brain_sha="0" * 64)
    elif case == "mismatch_curl":
        env.models.mkdir(); (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))
        _tool(env, "curl", "#!/usr/bin/env bash\nexit 22\n")
    elif case == "mv":
        _tool(env, "mv", "#!/usr/bin/env bash\nexit 1\n")
    elif case == "marker":
        env.models.mkdir(); (env.models / BRAIN).write_bytes(BRAIN_BYTES); (env.models / f"{BRAIN}.ready").mkdir()
    else:   # router cases
        args += ["--with-router"]
        mode = {"hf_fails": "partial", "hf_empty": "empty", "hf_no_file": "none", "hf_pin_mismatch": "mismatch"}.get(case, "ok")
        if case == "pip_fails":
            _gguf_env(env, tmp_path, None, pip_noisy=True)
        elif case == "hf_still_missing":
            bindir = _gguf_env(env, tmp_path, None)
            (bindir / "pip3").write_text("#!/usr/bin/env bash\nexit 0\n"); (bindir / "pip3").chmod(0o755)
        else:
            _gguf_env(env, tmp_path, mode)
        if case == "router_mkdir":
            (tmp_path / "models").write_text("file"); args = ["--models-dir", str(tmp_path / "m2"), "--with-router"]
        if case == "hf_pin_mismatch":
            _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                           "sha256": _sha(b"right"), "bytes": 5}))
    r = subprocess.run(["bash", str(SCRIPT), *args], env=env.env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0, (case, r.stdout)
    _one_sentence(r)
    if case == "router_mkdir":
        assert (tmp_path / "m2" / BRAIN).exists() and (tmp_path / "m2" / MTP).exists()     # the brain path succeeded
        assert "could not create the folder" in _plain_one_line(r) and "mkdir:" not in r.stderr + r.stdout


def _router_entry(missing):
    e = {"role": "router", "path": "models/functiongemma-270m/pinned.gguf", "sha256": _sha(b"right"), "bytes": 5}
    if missing == "sha":
        e["sha256"] = "UNSET"
    else:
        e.pop("bytes")
    return e


@pytest.mark.parametrize("missing", ["sha", "size"])
@pytest.mark.parametrize("where", ["existing", "fresh"])
def test_router_incomplete_lock_entry_is_refused(env, tmp_path, missing, where):
    """A router file whose lock entry has an UNSET sha or no size is refused (plain sentence, non-zero), never accepted as
    unpinned and never size-filled from the file; no .ready marker appears. Control: restore the old
    `!= "UNSET"` / size-from-file lines in router_file_ok and these fail (exit 0)."""
    rd = _router_env(env, tmp_path, "mismatch")
    _edit_lock(env, lambda d: d["models"].append(_router_entry(missing)))
    if where == "existing":
        (rd / "pinned.gguf").write_bytes(b"right")
    r = _run_router(env)
    assert r.returncode != 0
    assert "incomplete entry" in r.stderr
    _one_sentence(r)
    assert not list(rd.glob("*.ready"))
    if where == "fresh":
        # a fresh download whose lock entry is incomplete must not be left installed (it is checked before it lands)
        assert not (rd / "pinned.gguf").exists() and not list(rd.glob("*.gguf")) and not list(rd.glob(".part.*"))
    if where == "existing":
        assert (rd / "pinned.gguf").read_bytes() == b"right"       # never deleted over a lock problem
        assert not any(c.startswith("hf download") for c in calls(env))


def test_failed_removal_of_old_marker_fails_the_download(env):
    """A stale .ready that cannot be removed must fail the replacement, not survive it. Control: put `2>/dev/null` back
    with no check on the rm in verified_download; the run then exits 0 with the stale marker still there."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))       # present but wrong: it will be replaced
    (env.models / f"{BRAIN}.ready").write_text("stale\n")
    _tool(env, "rm", '#!/usr/bin/env bash\nfor a in "$@"; do case "$a" in *.ready) exit 1;; esac; done\nexec /bin/rm "$@"\n')
    r = env.run()
    assert r.returncode != 0
    assert "could not remove the old marker" in r.stderr
    assert "did not match its checksum so I left it untouched" in r.stderr   # the existing file's fate is still said, in the same sentence
    _one_sentence(r)
    assert fetches(env) == []                                        # failed before anything was fetched
    assert (env.models / BRAIN).read_bytes() == b"x" * len(BRAIN_BYTES)


def test_failed_removal_of_old_marker_with_no_existing_file_is_one_plain_sentence(env):
    """No file in place: the marker sentence stands alone and does not claim a file failed its checksum."""
    env.models.mkdir()
    (env.models / f"{BRAIN}.ready").write_text("stale\n")
    _tool(env, "rm", '#!/usr/bin/env bash\nfor a in "$@"; do case "$a" in *.ready) exit 1;; esac; done\nexec /bin/rm "$@"\n')
    r = env.run()
    assert r.returncode != 0
    assert "could not remove the old marker" in r.stderr and "did not match" not in r.stderr
    _one_sentence(r)


def test_missing_python3_is_one_plain_sentence_without_shell_noise(env, tmp_path):
    """PATH with no python3: exactly one sentence on stderr, non-zero, nothing fetched, no bash "command not found".
    Control: remove the `command -v python3` line from lock_pin and bash's own error precedes a different sentence."""
    import shutil
    safe = tmp_path / "nopy"; safe.mkdir()
    for t in ("bash", "env", "awk", "tail", "tr", "stat", "du", "cut", "find", "head", "rm", "mkdir", "dirname", "cat", "sed",
              "grep", "rmdir", "date", "sort", "tput", "sleep", "touch", "ls", "basename", "readlink", "uname", "cp", "chmod",
              "tee", "mktemp"):
        w = shutil.which(t, path=os.environ["PATH"])
        if w and not (safe / t).exists():
            (safe / t).symlink_to(w)
    bindir = env.env["PATH"].split(":")[0]
    env.env["PATH"] = f"{bindir}:{safe}"
    assert shutil.which("python3", path=env.env["PATH"]) is None
    r = env.run()
    assert r.returncode != 0
    assert "python3" in r.stderr and "not installed" in r.stderr
    assert "command not found" not in r.stderr
    _one_sentence(r)
    assert fetches(env) == []
    assert not env.models.exists() or not list(env.models.glob("*.ready"))


def _path_lacking(env, tmp_path, missing):
    """A PATH holding every tool the script uses (the fake curl/df/mv/sha256sum first, real ones otherwise) except `missing`."""
    import shutil
    d = tmp_path / f"lacking-{missing}"; d.mkdir()
    bindir = Path(env.env["PATH"].split(":")[0])
    for t in ("bash", "env", "awk", "tail", "tr", "stat", "du", "cut", "find", "head", "rm", "mkdir", "dirname", "cat", "sed",
              "grep", "rmdir", "date", "sort", "tput", "sleep", "touch", "ls", "basename", "readlink", "uname", "cp", "chmod",
              "tee", "mktemp", "python3", "curl", "sha256sum", "df", "mv"):
        if t == missing:
            continue
        src = bindir / t if (bindir / t).exists() else shutil.which(t, path=os.environ["PATH"])
        if src:
            (d / t).symlink_to(src)
    env.env["PATH"] = str(d)
    assert shutil.which(missing, path=env.env["PATH"]) is None
    return d


@pytest.mark.parametrize("tool", ["curl", "sha256sum", "stat", "df", "python3", "mv", "rm", "mkdir", "mktemp"])
def test_a_missing_tool_is_one_sentence_naming_it_with_no_shell_noise(env, tmp_path, tool):
    """PATH lacking one required tool: the one preflight stops the run before anything is touched, with exactly one sentence that
    names the tool, non-zero, nothing fetched and no bash "command not found". Control: without the preflight a missing curl
    printed bash's own "curl: command not found" before the script's sentence."""
    _path_lacking(env, tmp_path, tool)
    r = env.run()
    assert r.returncode != 0
    assert f"I need {tool} " in _one_sentence(r)
    assert "command not found" not in r.stderr and r.stdout == ""
    assert fetches(env) == [] and not env.models.exists()


def test_router_without_any_way_to_get_the_cli_is_one_sentence(env, tmp_path):
    """--with-router with no hf, no huggingface-cli and no pip3: one sentence from the preflight, before anything is fetched."""
    _path_lacking(env, tmp_path, "pip3")
    r = _run_router(env)
    assert r.returncode != 0 and "I need hf (or huggingface-cli, or pip3 to install it)" in _one_sentence(r)
    assert "command not found" not in r.stderr and fetches(env) == []


@pytest.mark.parametrize("kind", ["brain", "drafter"])
@pytest.mark.parametrize("ok", [True, False])
def test_an_existing_empty_model_file_is_a_bad_file_named_on_success_or_failure(env, kind, ok):
    """An EMPTY brain or drafter in place is treated exactly like a mismatched one: replaced only by a verified download, the
    success line says it replaced an empty copy, and a failed download says the empty file was left untouched.
    Control: the `-s` test skipped the empty file, so neither line mentioned it."""
    name = BRAIN if kind == "brain" else MTP
    env.models.mkdir()
    if kind == "drafter":
        (env.models / BRAIN).write_bytes(BRAIN_BYTES)        # the brain is fine, so the run reaches the drafter
    (env.models / name).write_bytes(b"")
    if not ok:
        _failing_curl(env, b"x" * 40)
    r = env.run()
    if ok:
        assert r.returncode == 0, r.stderr
        assert f"{name} downloaded and verified (replaced an empty copy that did not match its checksum)" in r.stdout
        assert (env.models / name).stat().st_size > 0
    else:
        assert r.returncode != 0
        assert "the empty file already there did not match its checksum so I left it untouched" in r.stderr
        _one_sentence(r)
        assert (env.models / name).read_bytes() == b""


def test_models_dir_without_a_value_is_a_plain_failure(env):
    """--models-dir as the last argument must hit the script's own sentence, not bash's unbound-variable error."""
    r = subprocess.run(["bash", str(SCRIPT), "--models-dir"], env=env.env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "unbound" not in r.stderr
    assert "needs a folder" in r.stderr
    _one_sentence(r)


def test_existing_brain_with_missing_pin_plus_failing_drafter_is_one_stderr_sentence(env):
    """Brain file in place with no pinned checksum (kept, noted on stdout) and a drafter that cannot be installed: stderr
    is exactly the drafter's one sentence. Control: with the note on stderr (warn) there were two sentences."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"old-good-file")
    _edit_lock(env, lambda d: (d["models"][0].update(sha256="UNSET"), d["models"][1].update(sha256="UNSET")))
    r = env.run()
    assert r.returncode != 0
    assert "kept the file already in place untouched" in r.stdout
    assert f"{MTP} has no pinned checksum" in _one_sentence(r)
    assert (env.models / BRAIN).read_bytes() == b"old-good-file"


def test_router_damaged_lock_entry_is_refused_not_treated_as_unpinned(env, tmp_path):
    """A router file whose lock entry exists but has a bad sha is refused with one sentence; the file is kept, never
    accepted, no marker, no download. Control: the old `if pin=$(lock_pin ...)` treated every failure as unpinned (exit 0)."""
    rd = _router_env(env, tmp_path, "mismatch")
    _edit_lock(env, lambda d: d["models"].append(dict(_router_entry("sha"), sha256="nothex")))
    (rd / "pinned.gguf").write_bytes(b"right")
    r = _run_router(env)
    assert r.returncode != 0
    assert "damaged entry for a router file" in _one_sentence(r)
    assert (rd / "pinned.gguf").read_bytes() == b"right"
    assert not list(rd.glob("*.ready"))
    assert not any(c.startswith("hf download") for c in calls(env))


@pytest.mark.parametrize("missing", ["sha", "size"])
def test_router_file_with_an_incomplete_entry_fails_the_run_even_beside_a_good_one(env, tmp_path, missing):
    """A router file that cannot be verified is never waved through: the good file beside it is left alone, the unverified one is
    untouched and never accepted (no .ready marker), nothing is fetched, and the run exits non-zero in one sentence that names
    it. Control: the old run succeeded with only a warning (exit 0) because another file was good."""
    rd = _router_env(env, tmp_path, "mismatch")
    _edit_lock(env, lambda d: d["models"].append(dict(_router_entry(missing), path="models/functiongemma-270m/a-pinned.gguf")))
    (rd / "a-pinned.gguf").write_bytes(b"right")
    (rd / "good.gguf").write_bytes(b"working-router")
    r = _run_router(env)
    assert r.returncode != 0
    assert "could not verify the router file a-pinned.gguf" in _one_sentence(r)
    assert "already present" not in r.stdout
    assert (rd / "good.gguf").read_bytes() == b"working-router"
    assert (rd / "a-pinned.gguf").read_bytes() == b"right"
    assert not list(rd.glob("*.ready"))
    assert not any(c.startswith("hf download") for c in calls(env))


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
@pytest.mark.parametrize("mode", ["fail", "printfail"])
def test_router_file_whose_check_fails_fails_the_run_even_beside_a_good_one(env, tmp_path, tool, mode):
    """The pinned router file's stat/sha256sum fails (silently, or after printing the right answer) while an unpinned good file
    sits beside it: non-zero, one sentence naming the unverified file, both files untouched. Control: exit 0 with a warning."""
    rd = _router_with_pinned_file(env, tmp_path, b"right")
    (rd / "good.gguf").write_bytes(b"working-router")
    _flaky(env, tool, mode, "pinned.gguf")
    r = _run_router(env)
    assert r.returncode != 0
    assert "could not verify the router file pinned.gguf" in _one_sentence(r)
    assert (rd / "pinned.gguf").read_bytes() == b"right" and (rd / "good.gguf").read_bytes() == b"working-router"
    assert not any(c.startswith("hf download") for c in calls(env))


def test_a_marker_that_rm_did_not_remove_fails_the_download(env):
    """rm exits 0 but the old .ready marker is still there: the download fails before anything is fetched, in one sentence.
    Control: with only rm's status checked the run carried on and fetched."""
    env.models.mkdir()
    (env.models / f"{BRAIN}.ready").write_text("stale\n")
    _tool(env, "rm", '#!/usr/bin/env bash\ncase "$*" in *.ready*) exit 0;; esac\nexec /bin/rm "$@"\n')
    r = env.run()
    assert r.returncode != 0
    assert "could not remove the old marker" in _one_sentence(r)
    assert fetches(env) == []


def test_lock_reader_stderr_never_reaches_the_user(env):
    """python3 (the lock reader) writes noise to stderr and fails: the only stderr is the one failure sentence. Control: the
    reader's stderr was not suppressed, so its text came out before the sentence."""
    env.models.mkdir()
    _tool(env, "python3", '#!/usr/bin/env bash\necho "Traceback: noisy python error" >&2\nexit 1\n')
    r = env.run()
    assert r.returncode != 0
    assert "noisy python error" not in r.stdout + r.stderr
    _one_sentence(r)
    assert fetches(env) == []


@pytest.mark.parametrize("entry", ["incomplete_sha", "incomplete_size", "damaged"])
def test_router_download_never_installs_a_file_whose_lock_entry_is_incomplete_or_damaged(env, tmp_path, entry):
    """The CLI SUCCEEDS and stages two files: one whose models.lock entry is incomplete or damaged, one the lock does not list.
    The lock check runs on both: the unlisted one is installed (the router is unpinned by design), the one with the bad entry is
    NOT installed (the entry is the problem, so it is refused, never size-filled or accepted), no staging folder is left, and the
    run exits non-zero. Control: make router_file_ok accept an incomplete or damaged entry and pinned.gguf lands at the final
    path; take the final gate out and the run exits 0 beside the good file."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok_pinned"
    ent = {"incomplete_sha": _router_entry("sha"), "incomplete_size": _router_entry("size"),
           "damaged": dict(_router_entry("sha"), sha256="nothex")}[entry]
    _edit_lock(env, lambda d: d["models"].append(ent))
    r = _run_router(env)
    rd = tmp_path / "models/functiongemma-270m"
    assert any(c.startswith("hf download") for c in calls(env))     # the CLI ran: the lock check had real files to judge
    assert r.returncode != 0                                          # a refused file fails the run, even beside a good one
    assert "did not install the router file pinned.gguf" in _one_sentence(r)
    assert (rd / "router.gguf").exists()                              # the good file stays: a good file is never deleted
    assert not (rd / "pinned.gguf").exists()
    assert not list(rd.glob("*.ready")) and not list(rd.glob(".part.*"))


def test_router_download_discards_a_file_that_fails_its_complete_lock_entry(env, tmp_path):
    """Negative control for the test above: with a COMPLETE entry the same fetch, which SUCCEEDS, does discard the bad file.
    The CLI must succeed so router_file_ok is what decides (a CLI that exits non-zero is cleaned up before the lock check runs).
    Control: make router_file_ok accept a size/checksum mismatch (return 0 before the compare) and pinned.gguf lands installed."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "mismatch"      # exit 0, stages pinned.gguf holding b"wrong" against a pin for b"right"
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    r = _run_router(env)
    rd = tmp_path / "models/functiongemma-270m"
    assert any(c.startswith("hf download") for c in calls(env))     # the CLI ran and succeeded: the lock check had a file to judge
    assert r.returncode != 0
    assert "does not match its pinned checksum" in r.stderr
    assert not (rd / "pinned.gguf").exists()
    assert not list(rd.glob("*.gguf")) and not list(rd.glob(".part.*"))


def _failing_curl(env, body: bytes):
    """A curl that leaves `body` in the .part and then fails, like a dropped connection."""
    blob = env.server.parent / "partial-blob"
    blob.write_bytes(body)
    env.env["FAKE_PART_BLOB"] = str(blob)
    _tool(env, "curl", '#!/usr/bin/env bash\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                       'cat "$FAKE_PART_BLOB" > "$out"\nexit 18\n')


@pytest.mark.parametrize("body,kept", [
    (BRAIN_BYTES + b"extra", False),              # longer than the pin: can never be the file
    (b"x" * len(BRAIN_BYTES), False),             # full length, wrong checksum
    (BRAIN_BYTES[:300], True),                    # shorter and unprovable yet: kept so the next run resumes it
])
def test_failed_transfer_discards_a_damaged_part_but_keeps_a_resumable_one(env, body, kept):
    """After a failed transfer a .part that can no longer become the file is discarded at once (no wasted extra run); a
    shorter one is kept to resume. Control: keeping every .part (the old behaviour) fails the two discard cases."""
    _failing_curl(env, body)
    r = env.run()
    assert r.returncode != 0
    part = env.models / f"{BRAIN}.part"
    assert part.exists() is kept
    _one_sentence(r)


# A checking tool that FAILS (non-zero, or exit 0 with no output) says nothing about the file: it is "unknown", never "different".
_TOOL_MODES = {
    "fail": '#!/usr/bin/env bash\ncase "$*" in *{match}*) exit 1;; esac\nexec {real} "$@"\n',
    "empty": '#!/usr/bin/env bash\ncase "$*" in *{match}*) exit 0;; esac\nexec {real} "$@"\n',
    # prints the REAL answer, then exits non-zero: the output must not be believed
    "printfail": '#!/usr/bin/env bash\ncase "$*" in *{match}*) {real} "$@"; exit 1;; esac\nexec {real} "$@"\n',
    "real": '#!/usr/bin/env bash\nexec {real} "$@"\n',
}


def _flaky(env, tool, mode, match):
    real = {"sha256sum": "/usr/bin/sha256sum", "stat": "/usr/bin/stat"}[tool]
    _tool(env, tool, _TOOL_MODES[mode].format(match=match, real=real))


def _router_with_pinned_file(env, tmp_path, content):
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok"
    env.models.mkdir(exist_ok=True)
    (env.models / BRAIN).write_bytes(BRAIN_BYTES); (env.models / MTP).write_bytes(MTP_BYTES)   # verified with the real tools
    rd = tmp_path / "models/functiongemma-270m"; rd.mkdir(parents=True)
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    (rd / "pinned.gguf").write_bytes(content)
    return rd


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
@pytest.mark.parametrize("mode", ["fail", "empty", "printfail"])
def test_router_file_is_kept_when_a_checking_tool_fails(env, tmp_path, tool, mode):
    """A failing or empty sha256sum/stat answer is unknown, not a mismatch: the (good) router file stays, the run exits
    non-zero with one plain sentence, nothing is fetched and no marker is written. Control: the old code compared the empty
    answer with the pin, called it a mismatch and deleted the file."""
    rd = _router_with_pinned_file(env, tmp_path, b"right")
    _flaky(env, tool, mode, "functiongemma")
    r = _run_router(env)
    assert r.returncode != 0
    assert (rd / "pinned.gguf").read_bytes() == b"right"
    assert "could not check" in _one_sentence(r)
    assert not any(c.startswith("hf download") for c in calls(env))
    assert not list(rd.glob("*.ready"))


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
def test_router_real_mismatch_still_discards_with_working_tools(env, tmp_path, tool):
    """Control for the test above: the same tools answering normally, a real mismatch is still discarded (and re-fetched)."""
    rd = _router_with_pinned_file(env, tmp_path, b"wrong")
    _flaky(env, tool, "real", "functiongemma")
    r = _run_router(env)
    assert not (rd / "pinned.gguf").exists() or (rd / "pinned.gguf").read_bytes() != b"wrong"
    assert any(c.startswith("hf download") for c in calls(env))


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
@pytest.mark.parametrize("mode", ["fail", "empty", "printfail"])
def test_failed_checking_tool_never_replaces_or_deletes_a_model_file(env, tool, mode):
    """verified_download: an existing brain file whose hash/size cannot be read is left untouched with one sentence, and
    nothing is fetched over it; a complete .part whose hash cannot be read is kept, not discarded as damaged."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(BRAIN_BYTES)
    _flaky(env, tool, mode, BRAIN)
    r = env.run()
    assert r.returncode != 0
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert "could not check" in _one_sentence(r)
    assert fetches(env) == []


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
@pytest.mark.parametrize("mode", ["fail", "printfail"])
def test_part_is_kept_when_its_check_cannot_run(env, tool, mode):
    """A complete .part whose checking tool prints the right answer and then exits 1 is NOT installed (printfail), and is kept."""
    env.models.mkdir()
    (env.models / f"{BRAIN}.part").write_bytes(BRAIN_BYTES)          # complete and good, but the tool cannot say so
    _flaky(env, tool, mode, ".part")
    r = env.run()
    assert r.returncode != 0
    assert (env.models / f"{BRAIN}.part").read_bytes() == BRAIN_BYTES
    assert not (env.models / BRAIN).exists() and not list(env.models.glob("*.ready"))
    assert "could not check" in _one_sentence(r)


_RM_STUB = '#!/usr/bin/env bash\ncase "$*" in *{match}*) exit 1;; esac\nexec /bin/rm "$@"\n'


def test_router_file_that_can_be_neither_removed_nor_emptied_is_refused_every_later_run(env, tmp_path):
    """A pinned file that fails its checksum cannot be removed (rm stubbed) AND cannot be truncated (read-only): the first run
    fails loudly, and the NEXT run, with rm still broken, must refuse it too rather than take it for a good model. Once the
    owner removes the file by hand the run recovers. Control: without the .unusable marker the second run took it as present."""
    if os.geteuid() == 0:
        pytest.skip("root can empty a read-only file, so the case cannot be built")
    rd = _router_with_pinned_file(env, tmp_path, b"wrong")
    (rd / "pinned.gguf").chmod(0o444)
    _tool(env, "rm", _RM_STUB.format(match=".gguf"))
    r = _run_router(env)
    assert r.returncode != 0 and "could not remove" in _one_sentence(r)
    assert (rd / "pinned.gguf").stat().st_size > 0, "setup: the file must be neither removable nor emptiable"
    assert (rd / "pinned.gguf.unusable").exists()
    for _ in range(2):
        r2 = _run_router(env)
        assert r2.returncode != 0 and "already present" not in r2.stdout
        assert "marked unusable" in _one_sentence(r2)
    assert not any(c.startswith("hf download") for c in calls(env)), "a refused file must not be fetched over"
    _tool(env, "rm", '#!/usr/bin/env bash\nexec /bin/rm "$@"\n')
    (rd / "pinned.gguf").unlink()
    assert _run_router(env).returncode == 0


def test_pinned_mismatch_router_file_that_cannot_be_removed_fails_in_one_sentence(env, tmp_path):
    rd = _router_with_pinned_file(env, tmp_path, b"wrong")
    _tool(env, "rm", _RM_STUB.format(match=".gguf"))
    r = _run_router(env)
    assert r.returncode != 0 and "could not remove" in _one_sentence(r)
    assert (rd / "pinned.gguf").exists()
    assert not any(c.startswith("hf download") for c in calls(env))


def test_part_that_cannot_be_removed_fails_in_one_sentence(env):
    _failing_curl(env, BRAIN_BYTES + b"extra")          # an oversized .part must go; rm cannot remove it
    _tool(env, "rm", _RM_STUB.format(match=".part"))
    r = env.run()
    assert r.returncode != 0 and "could not remove" in _one_sentence(r)
    assert (env.models / f"{BRAIN}.part").exists()


def test_unwritable_tmpdir_is_one_sentence_not_a_bash_redirect_error(env, tmp_path):
    """mktemp's result is checked first. Control: the old fallback redirected pip's log into the missing folder and bash
    printed its own 'No such file or directory' line ahead of the sentence."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "pip3").write_text("#!/usr/bin/env bash\nexit 0\n"); (bindir / "pip3").chmod(0o755)
    env.env["TMPDIR"] = str(tmp_path / "no" / "such" / "dir")
    r = _run_router(env)
    assert r.returncode != 0
    assert "No such file" not in r.stderr
    assert "temporary file" in _one_sentence(r)


FAKE_HF_TWO = FAKE_HF.replace("  ok) echo x > \"$d/router.gguf\" ;;", "  ok) echo x > \"$d/router.gguf\"; echo y > \"$d/second.gguf\" ;;")


def test_router_move_failure_keeps_the_file_that_did_move(env, tmp_path):
    """The mv of ONE staged router file fails noisily while another staged file moves fine: non-zero, one plain sentence naming the
    file that did not move, none of mv's own text, no staging folder, and the file that DID move stays (a good file is never
    deleted). Control: the old rollback removed the installed file."""
    rd = _router_env(env, tmp_path, "ok")
    (Path(env.env["PATH"].split(":")[0]) / "hf").write_text(FAKE_HF_TWO)
    _tool(env, "mv", '#!/usr/bin/env bash\ncase "$*" in *second.gguf*) echo "mv: noisy tool error" >&2; exit 1;; esac\nexec /bin/mv "$@"\n')
    r = _run_router(env)
    assert r.returncode != 0
    assert "noisy tool error" not in r.stdout + r.stderr
    assert "could not move the downloaded router file second.gguf" in _one_sentence(r)
    assert (rd / "router.gguf").read_bytes() == b"x\n" and not (rd / "second.gguf").exists()
    assert not list(rd.glob(".part.*"))


def test_router_staging_cleanup_failure_is_said_plainly_and_fails(env, tmp_path):
    """rm of the staging folder fails (noisily): the run says it could not remove the folder, prints none of rm's text, exits
    non-zero, and does not claim it removed anything. The file that did land stays (a good file is never deleted). Control: the
    old `rm -rf ... || true` ended 0, or said "I removed what it left" with the folder still there."""
    rd = _router_env(env, tmp_path, "ok")
    _tool(env, "rm", '#!/usr/bin/env bash\ncase "$*" in */.part.*) echo "rm: noisy tool error" >&2; exit 1;; esac\nexec /bin/rm "$@"\n')
    r = _run_router(env)
    assert r.returncode != 0
    assert "noisy tool error" not in r.stdout + r.stderr
    assert "could not remove the download folder" in _one_sentence(r)
    assert (rd / "router.gguf").stat().st_size > 0
    env.env["FAKE_HF_MODE"] = "partial"          # a failed CLI under the same broken rm must not say it removed the leftovers
    (rd / "router.gguf").unlink()
    r2 = _run_router(env)
    assert r2.returncode != 0 and "noisy tool error" not in r2.stdout + r2.stderr
    assert "could not remove what it left" in _one_sentence(r2) and "I removed what it left" not in r2.stderr


def test_a_part_whose_size_cannot_be_read_says_the_mismatched_file_was_left_untouched(env):
    """Before anything lands, every failure about a file that did not match its checksum says that file was left untouched.
    Control: drop `$rn` from the unknown-size sentence and this fails."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))          # present but wrong
    (env.models / f"{BRAIN}.part").write_bytes(b"some")
    _flaky(env, "stat", "fail", ".part")
    r = env.run()
    assert r.returncode != 0
    assert "could not check" in r.stderr and "did not match its checksum so I left it untouched" in r.stderr
    _one_sentence(r)
    assert (env.models / BRAIN).read_bytes() == b"x" * len(BRAIN_BYTES)


def test_a_failed_marker_write_after_a_replacement_says_the_copy_was_replaced_not_untouched(env):
    """After the move the old copy is gone: the sentence must say it was replaced, never that it was left untouched. The move
    is followed by a folder appearing on the marker path, so the marker write (not the earlier marker removal) is what fails.
    Control: drop the replaced note from the marker sentence and this fails."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))
    _tool(env, "mv", '#!/usr/bin/env bash\n/bin/mv "$@" || exit 1\nfor a in "$@"; do last="$a"; done\n'
                     'case "$last" in *.gguf) /bin/mkdir -p "$last.ready";; esac\n')
    r = env.run()
    assert r.returncode != 0
    line = _one_sentence(r)
    assert "could not write its marker" in line and "replaced the copy that did not match its checksum" in line
    assert "untouched" not in line
    assert (env.models / BRAIN).read_bytes() == BRAIN_BYTES


@pytest.mark.parametrize("free", ["999999999999", "not-a-number"])
def test_df_that_prints_then_fails_does_not_authorise_a_download(env, free):
    """df prints plenty of free space (or junk) and then exits 1: free space is unknown, so nothing is fetched and no file is
    touched, in one plain sentence. Control: the old pipeline kept the printed number and downloaded."""
    env.models.mkdir()
    (env.models / BRAIN).write_bytes(b"x" * len(BRAIN_BYTES))       # present but wrong: it would be replaced
    _tool(env, "df", f'#!/usr/bin/env bash\nprintf "Avail\\n%s\\n" "{free}"\nexit 1\n')
    r = env.run()
    assert r.returncode != 0
    assert "could not check the free space" in _one_sentence(r)
    assert fetches(env) == []
    assert (env.models / BRAIN).read_bytes() == b"x" * len(BRAIN_BYTES)


def test_pip3_that_installs_the_cli_then_exits_1_is_a_failure(env, tmp_path):
    """pip3 puts a working hf in place and prints success, then exits 1: the install is not believed, nothing is downloaded,
    one plain sentence. Control: ignoring pip3's status would run the router download."""
    rd = _router_env(env, tmp_path, "ok")
    bindir = Path(env.env["PATH"].split(":")[0])
    (bindir / "hf").rename(bindir / "hf.real")                       # no hf on PATH until pip3 "installs" it
    (bindir / "pip3").write_text('#!/usr/bin/env bash\ncp "$FAKE_BIN/hf.real" "$FAKE_BIN/hf"\necho "Successfully installed huggingface_hub"\nexit 1\n')
    (bindir / "pip3").chmod(0o755)
    r = _run_router(env)
    assert r.returncode != 0
    assert "could not install the Hugging Face tool" in _one_sentence(r)
    assert not any(c.startswith("hf download") for c in calls(env))
    assert not list(rd.glob("*.gguf"))


@pytest.mark.parametrize("tool", ["sha256sum", "stat"])
@pytest.mark.parametrize("mode", ["fail", "printfail"])
def test_router_download_whose_check_fails_beside_a_good_file_fails_the_run(env, tmp_path, tool, mode):
    """The CLI succeeds and stages a pinned file plus an unlisted good one; the checking tool fails on the pinned one (silently,
    or after printing the right answer). The unlisted file is installed, the pinned one is not, and the run exits non-zero."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "ok_pinned"
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    _flaky(env, tool, mode, "pinned.gguf")
    r = _run_router(env)
    rd = tmp_path / "models/functiongemma-270m"
    assert r.returncode != 0
    assert "did not install the router file pinned.gguf" in _one_sentence(r)
    assert (rd / "router.gguf").exists() and not (rd / "pinned.gguf").exists()
    assert not list(rd.glob(".part.*"))


def test_router_download_with_a_real_mismatch_beside_a_good_file_fails_the_run(env, tmp_path):
    """A staged file that really fails its pin, beside a good unlisted one: non-zero, the good one stays."""
    bindir = _sandbox(env, tmp_path)
    (bindir / "hf").write_text(FAKE_HF.replace("  mismatch)", '  mismatch_two) echo x > "$d/router.gguf"; printf wrong > "$d/pinned.gguf" ;;\n  mismatch)')); (bindir / "hf").chmod(0o755)
    env.env["FAKE_HF_MODE"] = "mismatch_two"
    _edit_lock(env, lambda d: d["models"].append({"role": "router", "path": "models/functiongemma-270m/pinned.gguf",
                                                   "sha256": _sha(b"right"), "bytes": 5}))
    r = _run_router(env)
    rd = tmp_path / "models/functiongemma-270m"
    assert r.returncode != 0 and "did not install the router file pinned.gguf" in _one_sentence(r)
    assert (rd / "router.gguf").exists() and not (rd / "pinned.gguf").exists()


_RM_REMOVES_THEN_FAILS = '#!/usr/bin/env bash\n/bin/rm "$@"\ncase "$*" in *{match}*) exit 1;; esac\nexit 0\n'


def test_rm_that_removes_the_old_marker_but_exits_1_fails_the_download(env):
    """rm removes the stale .ready marker and then exits non-zero: its status is believed, so the download fails before fetching.
    Control: with only the existence check after `rm ... || true`, the run carried on and fetched."""
    env.models.mkdir()
    (env.models / f"{BRAIN}.ready").write_text("stale\n")
    _tool(env, "rm", _RM_REMOVES_THEN_FAILS.format(match=".ready"))
    r = env.run()
    assert r.returncode != 0 and "could not remove the old marker" in _one_sentence(r)
    assert fetches(env) == []


def test_rm_that_removes_the_staging_folder_but_exits_1_is_reported(env, tmp_path):
    """The staging folder is gone but rm said it failed: the run says it could not remove it and exits non-zero."""
    _router_env(env, tmp_path, "ok")
    _tool(env, "rm", _RM_REMOVES_THEN_FAILS.format(match=".part."))
    r = _run_router(env)
    assert r.returncode != 0 and "could not remove the download folder" in _one_sentence(r)


# ── the whole table: every (existing-file state x pin state) for the router, and for the brain / drafter ─────────────────────
# The rule each row pins, in the PR body's words: a file with an INCOMPLETE or damaged pin is kept untouched and refused (an empty
# one too: the lock entry is read before the size); an unpinned router file is accepted as is unless empty; a fully pinned file that
# is empty, partial or mismatched is replaced by a download that verifies, and says so; a good one is skipped.

_FAKE_HF_PINNED = FAKE_HF.replace("  mismatch)", '  right_pinned) printf right > "$d/pinned.gguf" ;;\n  mismatch)')
_STATES = {"empty": b"", "partial": b"ri", "mismatched": b"wrong", "good": b"right"}


def _router_table_case(env, tmp_path, pin, state):
    rd = _router_env(env, tmp_path, "ok" if pin == "none" else "right_pinned")
    (Path(env.env["PATH"].split(":")[0]) / "hf").write_text(_FAKE_HF_PINNED)
    name = "router.gguf" if pin == "none" else "pinned.gguf"
    entries = {"full": {"sha256": _sha(b"right"), "bytes": 5}, "incomplete_sha": {"sha256": "UNSET", "bytes": 5},
               "incomplete_size": {"sha256": _sha(b"right")}}
    if pin != "none":
        _edit_lock(env, lambda d: d["models"].append(dict({"role": "router", "path": f"models/functiongemma-270m/{name}"}, **entries[pin])))
    if state != "absent":
        (rd / name).write_bytes(_STATES[state])
    r = _run_router(env)
    return rd, name, r, any(c.startswith("hf download") for c in calls(env))


@pytest.mark.parametrize("pin", ["none", "incomplete_sha", "incomplete_size", "full"])
@pytest.mark.parametrize("state", ["absent", "empty", "partial", "mismatched", "good"])
def test_router_table_every_file_state_against_every_pin_state(env, tmp_path, pin, state):
    rd, name, r, fetched = _router_table_case(env, tmp_path, pin, state)
    path = rd / name
    if pin == "none":
        assert r.returncode == 0, r.stderr
        if state in ("absent", "empty"):
            assert fetched and path.stat().st_size > 0                           # downloaded
            if state == "empty":
                assert "replaced a bad file (router.gguf)" in r.stdout            # and says so, naming it
        else:
            assert not fetched and path.read_bytes() == _STATES[state]            # unpinned: accepted as is, untouched
            assert "not checksum-verified: router.gguf" in r.stdout
    elif pin.startswith("incomplete"):
        assert r.returncode != 0 and not list(rd.glob("*.ready"))
        _one_sentence(r)
        if state == "absent":
            assert fetched and not path.exists()                                  # fetched, then refused at the lock check
        else:
            assert not fetched and path.read_bytes() == _STATES[state]            # kept untouched, refused, nothing fetched
    else:
        assert r.returncode == 0, r.stderr
        if state == "good":
            assert not fetched and path.read_bytes() == b"right" and "already present" in r.stdout
        else:
            assert fetched and path.read_bytes() == b"right"                      # downloaded and verified
            if state != "absent":
                assert "replaced a bad file (pinned.gguf)" in r.stdout


_BRAIN_STATES = {"empty": b"", "partial": BRAIN_BYTES[:10], "mismatched": b"x" * len(BRAIN_BYTES), "good": BRAIN_BYTES}


@pytest.mark.parametrize("pin", ["none", "incomplete_sha", "incomplete_size", "full"])
@pytest.mark.parametrize("state", ["absent", "empty", "partial", "mismatched", "good"])
def test_brain_table_every_file_state_against_every_pin_state(env, pin, state):
    if pin == "none":
        _edit_lock(env, lambda d: d["models"].__setitem__(slice(None), [m for m in d["models"] if not m["path"].endswith(BRAIN)]))
    elif pin == "incomplete_sha":
        env.write_lock(brain_sha="UNSET")
    elif pin == "incomplete_size":
        _edit_lock(env, lambda d: [m.pop("bytes") for m in d["models"] if m["path"].endswith(BRAIN)])
    env.models.mkdir()
    if state != "absent":
        (env.models / BRAIN).write_bytes(_BRAIN_STATES[state])
    r = env.run()
    path = env.models / BRAIN
    brain_fetched = any(c.startswith("curl ") and BRAIN in c for c in calls(env))
    if pin == "none":
        assert r.returncode != 0 and "has no entry for" in _one_sentence(r) and not brain_fetched
        assert (not path.exists()) if state == "absent" else path.read_bytes() == _BRAIN_STATES[state]
    elif pin.startswith("incomplete"):
        assert not brain_fetched and not list(env.models.glob(f"{BRAIN}.ready"))
        if state == "absent" or state == "empty":
            assert r.returncode != 0 and "will not install it without proof" in _one_sentence(r)   # nothing to keep: refused
            assert (not path.exists()) if state == "absent" else path.read_bytes() == b""
        else:
            assert r.returncode == 0, r.stderr                                    # a non-empty file is kept untouched, nothing fetched
            assert path.read_bytes() == _BRAIN_STATES[state] and "kept the file already in place untouched" in r.stdout
    else:
        assert r.returncode == 0, r.stderr
        assert path.read_bytes() == BRAIN_BYTES
        if state == "good":
            assert not brain_fetched and f"{BRAIN} already verified, skipping" in r.stdout
        else:
            assert brain_fetched
            expect = {"absent": f"{BRAIN} downloaded and verified", "empty": "replaced an empty copy that did not match its checksum",
                      "partial": "replaced a copy that did not match its checksum",
                      "mismatched": "replaced a copy that did not match its checksum"}[state]
            assert expect in r.stdout
            if state == "absent":
                assert "replaced" not in r.stdout.split(BRAIN, 1)[1].split("\n", 1)[0]


# --- symlinked model files: size, hash and file tests all FOLLOW the link (stat -L, like sha256sum / -s / -f) -----------------------
def _link_brain(env, tmp_path, body):
    """models/<BRAIN> is a symlink to a real file outside the models folder holding ``body``."""
    target = tmp_path / "elsewhere" / "real-brain.gguf"
    target.parent.mkdir()
    target.write_bytes(body)
    env.models.mkdir()
    (env.models / BRAIN).symlink_to(target)
    return target


def test_symlinked_good_model_is_accepted_without_download(env, tmp_path):
    """Control: with plain `stat` (no -L) the link's own size (a few bytes) mismatches the pin, the good model counts as corrupt and
    is re-downloaded - and with no free space the run fails (the reviewer's reproduction)."""
    target = _link_brain(env, tmp_path, BRAIN_BYTES)
    (env.models / MTP).write_bytes(MTP_BYTES)          # the drafter is already good too: nothing at all may be fetched
    env.env["FAKE_FREE_BYTES"] = "0"
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert not fetches(env)
    assert f"{BRAIN} already verified, skipping" in r.stdout
    assert (env.models / BRAIN).is_symlink() and target.read_bytes() == BRAIN_BYTES   # adopted in place, link and target untouched
    assert (env.models / f"{BRAIN}.ready").read_text().split() == [_sha(BRAIN_BYTES), str(len(BRAIN_BYTES))]


def test_symlink_to_mismatched_file_is_replaced_by_a_real_file_and_target_kept(env, tmp_path):
    """A link to a wrong file is a bad file: the verified download replaces the LINK with a real file (mv renames over the link, it
    does not write through it), so the wrong target is left exactly as it was."""
    target = _link_brain(env, tmp_path, b"x" * len(BRAIN_BYTES))     # right size, wrong bytes: only the hash can tell
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert [c for c in fetches(env) if BRAIN in c]
    assert not (env.models / BRAIN).is_symlink() and (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert target.read_bytes() == b"x" * len(BRAIN_BYTES)
    assert "replaced a copy that did not match its checksum" in r.stdout


def test_dangling_symlink_is_a_bad_file_and_never_written_through(env, tmp_path):
    """A link to nothing is absent/bad: handled like the empty-file rule. The download replaces the link with a real file; nothing is
    created at the link's dead target."""
    dead = tmp_path / "gone" / "brain.gguf"
    env.models.mkdir()
    (env.models / BRAIN).symlink_to(dead)
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert not (env.models / BRAIN).is_symlink() and (env.models / BRAIN).read_bytes() == BRAIN_BYTES
    assert not dead.exists() and not dead.parent.exists()
    assert "replaced an empty copy that did not match its checksum" in r.stdout


def test_dangling_symlink_with_refused_download_is_left_alone(env, tmp_path):
    """No free space: the dangling link is not removed or followed; the one failure sentence says the bad file was left untouched."""
    dead = tmp_path / "gone" / "brain.gguf"
    env.models.mkdir()
    (env.models / BRAIN).symlink_to(dead)
    env.env["FAKE_FREE_BYTES"] = "0"
    r = env.run()
    assert r.returncode != 0 and "Not enough disk space" in r.stderr
    assert (env.models / BRAIN).is_symlink() and not dead.parent.exists()
