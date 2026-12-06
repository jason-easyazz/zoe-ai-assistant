"""scripts/landing - the BATCHED VOICE CHECK (landing_batch.sh, batch_evidence.py; ZOE_LANDING_BATCH_PROBE), 2026-12-06.

Real git (a throwaway origin + the "live checkout" clone), the fake `gh` (landing_fakes.py) and a STUB lander that stands in for
land_voice_pr.sh: in probe-only mode it judges the combined commit (a `bad_*` file in the tree = a failing probe) and writes an artifact,
in per-PR mode it only logs the evidence handed to it. Synthetic data only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.unit.landing_fakes import LANDING, NEEDS_TOOLS, REPO, Rig, epoch

pytestmark = [pytest.mark.ci_safe, NEEDS_TOOLS]

NOON = str(epoch("2026-10-29", "12:00"))
CHECKER = REPO / "scripts" / "maintenance" / "voice_gate_check.py"
GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

STUB = r'''#!/bin/bash
# stub land_voice_pr.sh. probe-only: the combined commit fails iff its tree holds a bad_* file; per-PR: log the evidence it was handed.
if [ -n "${LANDING_PROBE_COMMIT:-}" ]; then
  c=$LANDING_PROBE_COMMIT
  files=$(git -C "$ZOE_LANDING_REPO" ls-tree -r --name-only "$c" | grep -v '^base' | sort | tr '\n' ',')
  echo "probe $files" >> "$CALLS"
  [ -n "${PUSH_DURING_PROBE:-}" ] && python3 - "$FAKE_GH_STATE" "$PUSH_DURING_PROBE" <<'PY'
import json, sys
s = json.load(open(sys.argv[1])); s["prs"][sys.argv[2]]["headRefOid"] = "f" * 40; json.dump(s, open(sys.argv[1], "w"))
PY
  st=pass; case "$files" in *bad_*) st=fail;; esac
  tree=$(git -C "$ZOE_LANDING_REPO" rev-parse "$c^{tree}")
  printf '{"status":"%s","timestamp":"2026-10-29T00:00:00Z","revision":{"commit":"%s","tree":"%s","dirty":false,"clean_verified":true}}' "$st" "$c" "$tree" > "$LANDING_PROBE_OUT"
  [ "$st" = pass ] && exit 0; exit 4
fi
echo "land $1 evidence=${LANDING_BATCH_EVIDENCE:-none}" >> "$CALLS"
[ -n "${LANDING_BATCH_EVIDENCE:-}" ] && cp "$LANDING_BATCH_EVIDENCE" "$CALLS.ev.$1"   # the queue deletes its evidence dir when done
exit 0
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=GENV).stdout.strip()


class World:
    def __init__(self, tmp: Path):
        self.rig = Rig(tmp)
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=GENV)
        self.repo = self.rig.repo
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, env=GENV, capture_output=True)
        self.put("base.txt", "base\n")
        git(self.repo, "add", "-A")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "base"], check=True, capture_output=True,
                       env={**GENV, "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"})   # old: wait_deploy's age rule passes
        git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.heads: dict[str, str] = {}
        self.copy = tmp / "landing-copy"
        shutil.copytree(LANDING, self.copy)
        (self.copy / "land_voice_pr.sh").write_text(STUB)
        self.calls = tmp / "calls.log"
        self.calls.touch()
        (self.rig.home / "voice-day-ok").write_text("2026-10-29\n")

    def put(self, rel: str, text: str) -> None:
        (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / rel).write_text(text)

    def branch(self, pr: str, files: dict[str, str]) -> str:
        git(self.repo, "checkout", "-q", "-B", f"b{pr}", self.base)
        for rel, text in files.items():
            self.put(rel, text)
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-q", "-m", f"pr{pr}")
        git(self.repo, "push", "-q", "-f", "origin", f"b{pr}")
        self.heads[pr] = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "--detach", self.base)
        return self.heads[pr]

    def state(self) -> None:
        self.rig.set_state({"prs": {pr: {"headRefOid": h} for pr, h in self.heads.items()}, "threads": {}})

    def queue(self, *prs: str) -> Path:
        q = self.tmp / "queue.txt"
        q.write_text("".join(f"{pr} /w/{pr} b{pr} t{pr}\n" for pr in prs))
        return q

    def run_queue(self, *prs: str, **extra: str) -> subprocess.CompletedProcess:
        self.state()
        env = self.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "ZOE_LANDING_BATCH_PROBE": "1", "CALLS": str(self.calls),
                              "ZOE_LANDING_WORKTREES": str(self.tmp / "wts"), "ZOE_LANDING_ARTIFACT_DIR": str(self.rig.home / "probe-artifacts"),
                              **GENV_KEYS, **extra})
        (self.tmp / "wts").mkdir(exist_ok=True)
        return subprocess.run(["bash", str(self.copy / "land_queue.sh"), str(self.queue(*prs))], env=env, cwd=self.repo,
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)

    def log(self) -> list[str]:
        return [ln for ln in self.calls.read_text().splitlines() if ln]

    def results(self) -> dict[str, str]:
        return dict(ln.split() for ln in (self.rig.home / "last-results.txt").read_text().splitlines())


GENV_KEYS = {k: GENV[k] for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
                                   "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}


@pytest.fixture()
def world(tmp_path):
    return World(tmp_path)


def test_three_clean_prs_are_covered_by_one_probe_and_each_lands_with_its_own_evidence(world):
    for n in "123":
        world.branch(n, {f"f{n}.txt": n})
    r = world.run_queue("1", "2", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    log = world.log()
    assert [c for c in log if c.startswith("probe")] == ["probe f1.txt,f2.txt,f3.txt,"], "ONE probe of the combined tree"
    lands = [c for c in log if c.startswith("land")]
    assert [c.split()[1] for c in lands] == ["1", "2", "3"], "landed in queue order, one lander per PR"
    for n, c in zip("123", lands):
        assert c.split("evidence=")[1].endswith(f"/{n}.json")
        rec = json.loads(Path(f"{world.calls}.ev.{n}").read_text())
        assert rec["pr"] == n and rec["probed_head"] == world.heads[n] and rec["members"] == ["1", "2", "3"]
        assert rec["prefix_tree"] == git(world.repo, "rev-parse", f"{rec['prefix_commit']}^{{tree}}")
    assert world.results() == {"1": "0", "2": "0", "3": "0"}


def test_a_failing_pr_is_isolated_by_bisection_and_parked_like_a_solo_probe_fail(world):
    world.branch("1", {"f1.txt": "1"})
    world.branch("2", {"bad_2.txt": "x"})
    world.branch("3", {"f3.txt": "3"})
    r = world.run_queue("1", "2", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    probes = [c for c in world.log() if c.startswith("probe")]
    assert probes == ["probe bad_2.txt,f1.txt,f3.txt,", "probe f1.txt,", "probe bad_2.txt,f3.txt,", "probe bad_2.txt,", "probe f3.txt,"]
    assert world.results() == {"1": "0", "2": "4", "3": "0"}
    lands = [c.split()[1] for c in world.log() if c.startswith("land")]
    assert lands == ["1", "3"], "the failing PR never reaches a lander (and never arms)"
    snap = json.loads((world.rig.home / "probe-artifacts" / "2.json").read_text())
    assert snap["revision"]["commit"] == world.heads["2"], "filed under the PR's OWN head, so the voice loop's retry/park rule reads it"
    assert snap["status"] == "fail"


def test_a_pr_that_conflicts_is_skipped_and_requeued_the_rest_are_probed(world):
    world.branch("1", {"shared.txt": "one"})
    world.branch("2", {"shared.txt": "two"})
    world.branch("3", {"f3.txt": "3"})
    r = world.run_queue("1", "2", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [c for c in world.log() if c.startswith("probe")] == ["probe f3.txt,shared.txt,"]
    assert world.results()["2"] == "5" and "does not merge cleanly" in r.stdout
    assert [c.split()[1] for c in world.log() if c.startswith("land")] == ["1", "3"]


def test_a_push_during_the_probe_leaves_that_pr_uncovered(world):
    for n in "123":
        world.branch(n, {f"f{n}.txt": n})
    r = world.run_queue("1", "2", "3", PUSH_DURING_PROBE="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert world.results()["3"] == "5" and "was pushed during the probe" in r.stdout
    assert [c.split()[1] for c in world.log() if c.startswith("land")] == ["1", "2"]


def test_the_switch_off_and_a_queue_of_one_run_the_solo_path_only(world):
    for n in "12":
        world.branch(n, {f"f{n}.txt": n})
    world.run_queue("1", "2", ZOE_LANDING_BATCH_PROBE="0")
    assert world.log() == ["land 1 evidence=none", "land 2 evidence=none"]
    world.calls.write_text("")
    world.run_queue("1")
    assert world.log() == ["land 1 evidence=none"], "a batch of one behaves exactly as today"


def test_held_drafts_and_unresolved_threads_stay_out_of_the_batch(world):
    for n in "1234":
        world.branch(n, {f"f{n}.txt": n})
    (world.rig.home / "coord" / "hold.txt").write_text("1\n")
    world.state()
    st = json.loads(world.rig.state_file.read_text())
    st["prs"]["2"]["isDraft"] = True
    st["threads"]["3"] = {"total": 1, "unresolved": [0]}
    world.rig.set_state(st)
    # run_queue rewrites the state, so patch after: use the lower-level path
    world.heads = dict(world.heads)
    env = world.rig.env(ZOE_LANDING_NOW_EPOCH=NOON, ZOE_LANDING_BATCH_PROBE="1", CALLS=str(world.calls),
                        ZOE_LANDING_WORKTREES=str(world.tmp / "wts"), **GENV_KEYS)
    (world.tmp / "wts").mkdir(exist_ok=True)
    r = subprocess.run(["bash", str(world.copy / "land_queue.sh"), str(world.queue("1", "2", "3", "4"))], env=env, cwd=world.repo,
                       capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    # 1 held, 2 draft, 3 has a thread: only #4 is eligible = no batch (needs 2+); every PR takes the ordinary path
    assert [c for c in world.log() if c.startswith("probe")] == []
    assert "on a hold list" in r.stdout


def _bind(world, evidence: Path, head: str, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["python3", str(LANDING / "batch_evidence.py"), "bind", "--repo", str(world.repo), "--evidence", str(evidence),
                           "--head", head, "--checker", str(CHECKER), "--out", str(out)], capture_output=True, text=True, env=GENV)


def test_evidence_binds_to_the_head_main_plus_earlier_members_produces_and_only_there(tmp_path):
    w = World(tmp_path)
    w.branch("1", {"services/zoe-data/fast_tiers.py": "T = 1\n"})
    w.branch("2", {"services/zoe-data/voice_tts.py": "V = 1\n"})
    w.run_queue("1", "2")
    ev = Path(f"{w.calls}.ev.2")
    rec = json.loads(ev.read_text())
    # PR1 squash-merges into main; update-branch merges main into PR2's branch => the head's tree IS the probed prefix tree
    git(w.repo, "checkout", "-q", "-B", "side", w.base)
    w.put("services/zoe-data/fast_tiers.py", "T = 1\n")
    git(w.repo, "add", "-A"); git(w.repo, "commit", "-q", "-m", "squash of #1")
    m1 = git(w.repo, "rev-parse", "HEAD")
    git(w.repo, "checkout", "-q", "--detach", w.heads["2"])
    git(w.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "--no-ff", "-m", "Merge main", m1)
    n2 = git(w.repo, "rev-parse", "HEAD")
    out = tmp_path / "slot.json"
    r = _bind(w, ev, n2, out)
    assert r.returncode == 0, r.stdout + r.stderr
    art = json.loads(out.read_text())
    assert art["revision"]["commit"] == n2 and art["revision"]["tree"] == git(w.repo, "rev-parse", f"{n2}^{{tree}}")
    assert art["batch"]["probed_in_combination"] is True and art["batch"]["pr_head_in_combined_tree"] == w.heads["2"]
    assert art["status"] == "pass"
    # a head that differs from the probed prefix tree by a VOICE file is refused (a later push cannot ride on the batch's evidence)
    w.put("services/zoe-data/extra_voice.py", "X = 1\n")
    git(w.repo, "add", "-A"); git(w.repo, "commit", "-q", "-m", "late push")
    late = git(w.repo, "rev-parse", "HEAD")
    r = _bind(w, ev, late, tmp_path / "slot2.json")
    assert r.returncode == 1 and "voice-relevant" in r.stdout and not (tmp_path / "slot2.json").exists()
    # a docs-only difference is still fine (the same rule rebind uses)
    git(w.repo, "reset", "-q", "--hard", n2)
    (w.repo / "docs").mkdir(exist_ok=True)
    w.put("docs/note.md", "n\n")
    git(w.repo, "add", "-A"); git(w.repo, "commit", "-q", "-m", "docs")
    assert _bind(w, ev, git(w.repo, "rev-parse", "HEAD"), tmp_path / "slot3.json").returncode == 0
    # a rebased / unrelated head does not contain the probed PR head: refused
    git(w.repo, "checkout", "-q", "--detach", w.base)
    assert _bind(w, ev, git(w.repo, "rev-parse", "HEAD"), tmp_path / "slot4.json").returncode == 1
    assert rec["probed_head"] == w.heads["2"]


def test_the_lander_wires_probe_only_and_batch_modes_without_touching_the_solo_path():
    code = (LANDING / "land_voice_pr.sh").read_text()
    # probe-only exits BEFORE any arm; batch mode binds evidence instead of probing; both are env-gated and unset by default
    assert code.index("PROBE-ONLY (batched voice check)") < code.index("gh pr merge \"$PR\" --squash --auto")
    assert 'if [ -n "$BATCH_EVID" ]; then' in code and "batch_evidence.py\" bind" in code
    assert "unset LANDING_BATCH_EVIDENCE LANDING_PROBE_COMMIT" in code, "the modes must not leak into child processes"
    # the arm is still bound to HEAD_SHA, which a batch bind only ever sets to a head it just verified
    assert '--match-head-commit "$HEAD_SHA"' in code
    lib = (LANDING / "landing_lib.sh").read_text()
    assert "landing_batch.sh" in lib
    q = (LANDING / "land_queue.sh").read_text()
    assert "landing_batch_prepare" in q and "ZOE_LANDING_BATCH_PROBE" in q


def _probe_only_prefix(world, *, conflicting: bool, extra_state: dict | None = None):
    """Run the REAL top of land_voice_pr.sh (everything before the probe/bind block: night gate, checks, conflict step, docs-chain wait,
    voice-hold step, update-branch step) in probe-only mode against fakes, then stop. Returns (CompletedProcess, marker path)."""
    world.branch("1", {"f1.txt": "1"})
    prs = {"1": {"headRefOid": world.heads["1"], "mergeable": "CONFLICTING" if conflicting else "MERGEABLE"}}
    prs.update((extra_state or {}).get("prs", {}))
    world.rig.set_state({"prs": prs, "threads": {"1": {"total": 0, "unresolved": []}}})
    marker = world.tmp / "resolver-ran"
    resolver = world.tmp / "resolve.sh"
    resolver.write_text(f"#!/bin/bash\ntouch {marker}\nexit 0\n")
    resolver.chmod(0o755)
    (world.tmp / "env").write_text("")
    code = (LANDING / "land_voice_pr.sh").read_text()
    cut = code.index('if [ -n "$BATCH_EVID" ]; then\n  # batch mode')
    script = code[:cut] + '\necho SLICE_END_REACHED HEAD_SHA=$HEAD_SHA\nexit 0\n'
    sliced = world.copy / "land_voice_pr_prefix.sh"
    sliced.write_text(script)
    env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "LANDING_PROBE_COMMIT": world.base, "LANDING_PROBE_OUT": str(world.tmp / "out.json"),
                           "LANDING_PROBE_LEAD_HEAD": world.heads["1"], "ZOE_LANDING_RESOLVE_SCRIPT": str(resolver),
                           "ZOE_LANDING_ENV_FILE": str(world.tmp / "env"), "ZOE_LANDING_PANEL_HOST": "",
                           "ZOE_LANDING_WORKTREES": str(world.tmp / "wts"), **GENV_KEYS})
    (world.tmp / "wts").mkdir(exist_ok=True)
    r = subprocess.run(["bash", str(sliced), "1", "", "b1", "t"], env=env, cwd=world.repo, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    return r, marker


@pytest.mark.parametrize("conflicting", [True, False])
def test_probe_only_never_resolves_updates_arms_or_touches_the_voice_hold(world, conflicting):
    """Probe-only skips the resolver / update-branch / hold BY MODE (no second state read to race): even for a CONFLICTING lead, and with another PR's
    auto-merge recorded as disarmed by a hold, nothing is resolved, updated, armed or re-armed, and the hold file is neither written nor released."""
    other = "9"
    disarmed = world.rig.home / "coord" / "voice-hold-disarmed.txt"
    disarmed.write_text(f"{other} {'c' * 40}\n")
    r, marker = _probe_only_prefix(world, conflicting=conflicting, extra_state={"prs": {other: {"headRefOid": "c" * 40}}})
    assert r.returncode == 0 and "SLICE_END_REACHED" in r.stdout, r.stdout + r.stderr
    assert f"HEAD_SHA={world.base}" in r.stdout, "probe-only probes the combined commit, not the PR head"
    assert not marker.exists(), "the conflict resolver must not run in probe-only mode"
    calls = world.rig.gh_calls()
    assert not any(c.startswith("pr update-branch") for c in calls), calls
    assert not any(c.startswith("pr merge") and "--auto" in c and "--disable-auto" not in c for c in calls), calls
    assert "voice hold taken" not in r.stdout
    assert not (world.rig.home / "coord" / "voice-hold").exists(), "the hold must not be taken"
    assert disarmed.read_text() == f"{other} {'c' * 40}\n", "release/re-arm must not run (it would re-arm other PRs' auto-merge)"
    assert not any(c.startswith(f"pr merge {other}") for c in calls), calls
    assert not any("pr list" in c for c in calls), "the hold sweep (which disarms others) must not run"


def test_a_solo_lander_still_takes_the_hold_and_updates_the_branch(world):
    """Control: without probe-only the same real code DOES take the hold and run update-branch (so the guard above is what skipped them)."""
    world.branch("1", {"f1.txt": "1"})
    world.rig.set_state({"prs": {"1": {"headRefOid": world.heads["1"]}}, "threads": {"1": {"total": 0, "unresolved": []}}})
    code = (LANDING / "land_voice_pr.sh").read_text()
    cut = code.index('if [ -n "$BATCH_EVID" ]; then\n  # batch mode')
    sliced = world.copy / "solo_prefix.sh"
    sliced.write_text(code[:cut] + '\necho SLICE_END_REACHED\nexit 0\n')
    (world.tmp / "env").write_text("")
    (world.tmp / "wts").mkdir(exist_ok=True)
    env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "ZOE_LANDING_ENV_FILE": str(world.tmp / "env"), "ZOE_LANDING_PANEL_HOST": "",
                           "ZOE_LANDING_WORKTREES": str(world.tmp / "wts"), "ZOE_LANDING_VOICE_HOLD_SWEEP": "0", **GENV_KEYS})
    r = subprocess.run(["bash", str(sliced), "1", "", "b1", "t"], env=env, cwd=world.repo, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    assert "voice hold taken" in r.stdout and any(c.startswith("pr update-branch") for c in world.rig.gh_calls()), r.stdout + r.stderr


FAKE_AWK = """#!/bin/bash
# a quiet CPU for the lander's load gate; everything else is the real awk
case "$*" in *loadavg*) echo 0.10; exit 0;; esac
exec /usr/bin/awk "$@"
"""
FAKE_CURL = """#!/bin/bash
# Kokoro's health port answers; every other URL (the file:// household-quiet read) goes to the real curl
case "$*" in *10201*) echo '{"pipeline_loaded":true}'; exit 0;; esac
exec /usr/bin/curl "$@"
"""
STUB_PROBE_PYTHON = """#!/bin/bash
# stands in for `python3 scripts/maintenance/voice_regression_probe.py --service-dir <wt>/services/zoe-data`: a PASSING probe of that worktree's commit
for a in "$@"; do case "$prev" in --service-dir) sd=$a;; esac; prev=$a; done
wt=${sd%/services/zoe-data}
c=$(git -C "$wt" rev-parse HEAD); t=$(git -C "$wt" rev-parse "HEAD^{tree}")
mkdir -p "$(dirname "$ZOE_VOICE_ARTIFACT")"
printf '{"status":"pass","timestamp":"2026-10-29T00:00:00Z","revision":{"commit":"%s","tree":"%s","dirty":false,"clean_verified":true}}' "$c" "$t" > "$ZOE_VOICE_ARTIFACT"
echo "probe - ok"
"""


@pytest.mark.skipif(not os.path.exists("/usr/bin/awk") or not os.path.exists("/usr/bin/curl"), reason="needs /usr/bin/awk and curl")
def test_probe_only_runs_the_whole_probe_with_a_passing_stub_and_still_never_arms_or_touches_auto_merge(world):
    """The REAL land_voice_pr.sh, start to finish, in probe-only mode: night gate, lock + lane + household-quiet + Kokoro order, a STUBBED passing
    probe, the artifact copied out, exit 0 - and across all of it not one `gh pr merge` (no arm, no disable-auto), no update-branch, no gate rerun."""
    world.branch("1", {"f1.txt": "1"})
    world.rig.set_state({"prs": {"1": {"headRefOid": world.heads["1"], "armed": True}}, "threads": {"1": {"total": 0, "unresolved": []}}})
    for name, body in (("awk", FAKE_AWK), ("curl", FAKE_CURL)):
        (world.rig.bin / name).write_text(body); (world.rig.bin / name).chmod(0o755)
    py = world.tmp / "probe-python"; py.write_text(STUB_PROBE_PYTHON); py.chmod(0o755)
    (world.tmp / "env").write_text("")
    (world.tmp / "wts").mkdir(exist_ok=True)
    out = world.tmp / "out.json"
    env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "LANDING_PROBE_COMMIT": world.base, "LANDING_PROBE_OUT": str(out),
                           "LANDING_PROBE_LEAD_HEAD": world.heads["1"], "ZOE_LANDING_ENV_FILE": str(world.tmp / "env"), "ZOE_LANDING_PANEL_HOST": "",
                           "ZOE_LANDING_WORKTREES": str(world.tmp / "wts"), "ZOE_LANDING_PYTHON": str(py), "ZOE_LANDING_SETTLE_S": "0",
                           "ZOE_VOICE_ARTIFACT": str(world.tmp / "slot" / "voice_regression_last.json"),
                           "ZOE_TEST_LANE_LOCK": str(world.tmp / "lane.lock"), "LANDING_BRAIN_WINDOW_LOCK": str(world.tmp / "brain.lock"),
                           "LANDING_VOICE_HARNESS_LOCK": str(world.tmp / "harness.lock"), "ZOE_LANDING_VOICE_HOLD_SWEEP": "0", **GENV_KEYS})
    r = subprocess.run(["bash", str(LANDING / "land_voice_pr.sh"), "1", "", "b1", "t"], env=env, cwd=world.repo, capture_output=True, text=True,
                       timeout=240, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "combined probe PASS" in r.stdout, r.stdout
    art = json.loads(out.read_text())
    assert art["status"] == "pass" and art["revision"]["commit"] == world.base
    calls = world.rig.gh_calls()
    assert not any(c.startswith("pr merge") for c in calls), f"probe-only must not touch auto-merge at all: {calls}"
    assert not any(c.startswith("pr update-branch") or c.startswith("run rerun") for c in calls), calls
    assert not (world.rig.home / "coord" / "voice-hold").exists()
