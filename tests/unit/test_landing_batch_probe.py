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
  if [ -n "${STUB_HOLD:-}" ]; then   # behave like the real lander towards the voice hold: take it (the sweep disarms + records), hand it back on exit
    . "$(dirname "$0")/landing_lib.sh"; landing_voice_hold_take "$1" >/dev/null 2>&1
    trap 'landing_voice_hold_handoff "${LANDING_BATCH_OWNER:-}" >/dev/null 2>&1' EXIT
    # a PR put on a hold list / parked WHILE the batch runs (after the sweep recorded it)
    [ -n "${STUB_HOLD_PR:-}" ] && { mkdir -p "$LANDING_HOME/coord"; echo "$STUB_HOLD_PR" >> "$LANDING_HOME/coord/hold.txt"; }
    [ -n "${STUB_PARK:-}" ] && echo "$STUB_PARK" >> "$LANDING_HOME/probe-failed-heads.txt"
  fi
  c=$LANDING_PROBE_COMMIT
  files=$(git -C "$ZOE_LANDING_REPO" ls-tree -r --name-only "$c" | grep -v '^base' | sort | tr '\n' ',')
  echo "probe $files" >> "$CALLS"
  [ -n "${PUSH_DURING_PROBE:-}" ] && python3 - "$FAKE_GH_STATE" "$PUSH_DURING_PROBE" <<'PY'
import json, sys
s = json.load(open(sys.argv[1])); s["prs"][sys.argv[2]]["headRefOid"] = "f" * 40; json.dump(s, open(sys.argv[1], "w"))
PY
  st=pass; case "$files" in *bad_*) st=fail;; esac
  case "$files" in *pair_a*pair_b*) st=fail;; esac   # two PRs that pass apart and fail together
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
        self.armed: set[str] = set()      # PRs whose auto-merge is armed before the batch starts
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
        self.rig.set_state({"prs": {pr: {"headRefOid": h, "armed": pr in self.armed} for pr, h in self.heads.items()}, "threads": {}})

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


def test_a_queue_of_one_returns_before_the_night_check_and_before_any_github_call(world):
    """landing_batch_prepare counts the queue file FIRST: with fewer than two PRs it runs no night check and makes no gh call of its own, so the
    queue-of-one path costs exactly what it costs with the switch off. Control: the count removed -> the night check and the pre-check's `gh pr view`
    run (red)."""
    world.branch("1", {"f1.txt": "1"})
    nb = world.copy / "night_busy.sh"
    shutil.copy(nb, world.copy / "night_busy_real.sh")
    nb.write_text('#!/bin/bash\necho "$*" >> "$CALLS.nb"\nexec bash "$(dirname "$0")/night_busy_real.sh" "$@"\n')
    world.run_queue("1", ZOE_LANDING_BATCH_PROBE="0")
    off_gh, off_nb = world.rig.gh_calls(), (Path(f"{world.calls}.nb").read_text() if Path(f"{world.calls}.nb").exists() else "")
    world.rig.gh_log.write_text("")
    Path(f"{world.calls}.nb").write_text("")
    world.run_queue("1")
    on_nb = Path(f"{world.calls}.nb").read_text()
    assert world.rig.gh_calls() == off_gh, "a queue of one made GitHub calls the switch-off path does not"
    assert on_nb == off_nb, "a queue of one ran a night check the switch-off path does not"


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


def _commit(repo: Path, rel: str, text: str, msg: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)
    git(repo, "add", "-A")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True, capture_output=True, env=GENV)
    return git(repo, "rev-parse", "HEAD")


def _write_evidence(w, pr: str, probed_head: str, prefix: str, combined: str, out: Path) -> None:
    art = tmp_art = out.parent / f"art-{pr}.json"
    tree = git(w.repo, "rev-parse", f"{combined}^{{tree}}")
    art.write_text(json.dumps({"status": "pass", "revision": {"commit": combined, "tree": tree}}))
    r = subprocess.run(["python3", str(LANDING / "batch_evidence.py"), "write", "--repo", str(w.repo), "--artifact", str(tmp_art), "--pr", pr,
                        "--probed-head", probed_head, "--prefix-commit", prefix, "--combined-commit", combined, "--members", "1,2", "--out", str(out)],
                       capture_output=True, text=True, env=GENV)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_later_pr_editing_an_earlier_prs_voice_file_leaves_the_earlier_pr_unbound(tmp_path):
    """The probe ran on the FINAL combined tree. PR1 adds a voice file; PR2 (later) MODIFIES it. PR1's head equals its prefix exactly, but the PR1
    version of that file was never in the probed tree - bind must refuse (PR1 lands alone). A later PR that only ADDS another voice file is refused too (it could
    be the module the earlier PR imports); a later PR that only edits docs still binds."""
    w = World(tmp_path)
    git(w.repo, "checkout", "-q", "-B", "m", w.base)
    p1 = _commit(w.repo, "services/zoe-data/fast_tiers.py", "T = 1\n", "pr1 adds a voice file")
    p2_edit = _commit(w.repo, "services/zoe-data/fast_tiers.py", "T = 2\n", "pr2 edits it")
    out = tmp_path / "ev-edit.json"
    _write_evidence(w, "1", p1, p1, p2_edit, out)
    r = _bind(w, out, p1, tmp_path / "slot-edit.json")
    assert r.returncode == 1 and "fast_tiers.py" in r.stdout and "never probed" in r.stdout, r.stdout + r.stderr
    assert not (tmp_path / "slot-edit.json").exists()
    git(w.repo, "checkout", "-q", "-B", "m2", p1)
    p2_add = _commit(w.repo, "services/zoe-data/voice_tts.py", "V = 1\n", "pr2 adds another voice file")
    out2 = tmp_path / "ev-add.json"
    _write_evidence(w, "1", p1, p1, p2_add, out2)
    r = _bind(w, out2, p1, tmp_path / "slot-add.json")        # an ADDED voice file can repair an earlier member that imports it: refused too
    assert r.returncode == 1 and "voice_tts.py" in r.stdout and not (tmp_path / "slot-add.json").exists(), r.stdout
    git(w.repo, "checkout", "-q", "-B", "m3", p1)
    p2_doc = _commit(w.repo, "docs/note.md", "n\n", "pr2 edits docs")
    out3 = tmp_path / "ev-doc.json"
    _write_evidence(w, "1", p1, p1, p2_doc, out3)
    assert _bind(w, out3, p1, tmp_path / "slot-doc.json").returncode == 0


def test_a_later_pr_masking_an_earlier_prs_failure_leaves_the_earlier_pr_unbound(tmp_path):
    """RED CONTROL (i). PR1's own tree holds a voice file that would FAIL a replay; PR2 (later) modifies / deletes it, so the COMBINED tree replays green.
    PR1's head equals its prefix exactly, yet the version of that file PR1 ships was never replayed: PR1 must NOT bind (it lands through the serial
    voice gate on its own), while PR2 - the last member, whose prefix IS the combined tree - may. Both the edit and the delete are covered."""
    w = World(tmp_path)
    git(w.repo, "checkout", "-q", "-B", "m", w.base)
    p1 = _commit(w.repo, "services/zoe-data/fast_tiers.py", "BROKEN = 1\n", "pr1 ships a voice file that would fail")
    masked = {"edit": _commit(w.repo, "services/zoe-data/fast_tiers.py", "BROKEN = 0\n", "pr2 fixes it, masking pr1")}
    git(w.repo, "checkout", "-q", "-B", "m2", p1)
    git(w.repo, "rm", "-q", "services/zoe-data/fast_tiers.py")
    subprocess.run(["git", "-C", str(w.repo), "commit", "-q", "-m", "pr2 deletes it"], check=True, capture_output=True, env=GENV)
    masked["delete"] = git(w.repo, "rev-parse", "HEAD")
    for kind, combined in masked.items():
        out = tmp_path / f"ev-{kind}.json"
        _write_evidence(w, "1", p1, p1, combined, out)
        r = _bind(w, out, p1, tmp_path / f"slot-{kind}.json")
        assert r.returncode == 1 and "never probed" in r.stdout, (kind, r.stdout, r.stderr)
        assert not (tmp_path / f"slot-{kind}.json").exists(), "an unbound member must have no evidence in the slot"
        out2 = tmp_path / f"ev2-{kind}.json"
        _write_evidence(w, "2", combined, combined, combined, out2)          # the last member: prefix == combined
        assert _bind(w, out2, combined, tmp_path / f"slot2-{kind}.json").returncode == 0


def test_two_prs_that_pass_apart_and_fail_together_bind_to_nothing_from_the_combined_probe(world):
    """RED CONTROL (ii). pair_a.txt (PR1) and pair_b.txt (PR2) each replay green alone but the combined tree fails. The failing combined probe must
    bind neither PR: each is probed alone (the serial gate's own probe, one member) and its evidence names only itself, never the failed combined commit."""
    world.branch("1", {"pair_a.txt": "a"})
    world.branch("2", {"pair_b.txt": "b"})
    r = world.run_queue("1", "2")
    probes = [c for c in world.log() if c.startswith("probe")]
    assert len(probes) == 3, probes                                   # combined (fails), then 1 alone, then 2 alone
    assert "pair_a" in probes[0] and "pair_b" in probes[0] and "pair_a" in probes[1] and "pair_b" not in probes[1] and "pair_b" in probes[2]
    for n in ("1", "2"):
        rec = json.loads(Path(f"{world.calls}.ev.{n}").read_text())
        assert rec["members"] == [n], f"PR{n} was bound by a probe that included the other: {rec['members']}"
        assert rec["artifact"]["status"] == "pass"
    assert "bisecting" in r.stdout


def test_bound_evidence_keeps_the_replays_original_commit_and_tree_ids(tmp_path):
    w = World(tmp_path)
    git(w.repo, "checkout", "-q", "-B", "m", w.base)
    p1 = _commit(w.repo, "services/zoe-data/fast_tiers.py", "T = 1\n", "pr1")
    out = tmp_path / "ev.json"
    _write_evidence(w, "1", p1, p1, p1, out)
    head = _commit(w.repo, "docs/note.md", "n\n", "docs only")
    assert _bind(w, out, head, tmp_path / "slot.json").returncode == 0
    art = json.loads((tmp_path / "slot.json").read_text())
    orig_tree = git(w.repo, "rev-parse", f"{p1}^{{tree}}")
    assert art["probed_revision"] == {"commit": p1, "tree": orig_tree}
    assert art["batch"]["replay_commit"] == p1 and art["batch"]["replay_tree"] == orig_tree
    assert art["revision"]["commit"] == head, "the gates still match a head against revision"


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


def _probe_only_prefix(world, *, conflicting: bool, extra_state: dict | None = None, lead_armed: bool = False):
    """Run the REAL top of land_voice_pr.sh (everything before the probe/bind block: night gate, checks, conflict step, docs-chain wait,
    voice-hold step, update-branch step) in probe-only mode against fakes, then stop. Returns (CompletedProcess, marker path)."""
    world.branch("1", {"f1.txt": "1"})
    prs = {"1": {"headRefOid": world.heads["1"], "mergeable": "CONFLICTING" if conflicting else "MERGEABLE", "armed": lead_armed}}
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
def test_probe_only_never_resolves_or_updates_but_disarms_and_holds(world, conflicting):
    """Probe-only skips the resolver and update-branch BY MODE (they push; no second state read to race), even for a CONFLICTING lead - but it still
    DISARMS the lead's own earlier auto-merge and TAKES the voice hold, whose sweep drops every other armed PR's auto-merge (batch members included)
    so nothing merges mid-probe; the release (EXIT trap) re-arms them bound to their heads. Control: the disable-auto / hold take put back under
    `[ -z "$PROBE_COMMIT" ]` -> the lead's arm and the other PR's arm are left standing (red)."""
    other = "9"
    r, marker = _probe_only_prefix(world, conflicting=conflicting, extra_state={"prs": {other: {"headRefOid": "c" * 40, "armed": True}}},
                                   lead_armed=True)
    assert r.returncode == 0 and "SLICE_END_REACHED" in r.stdout, r.stdout + r.stderr
    assert f"HEAD_SHA={world.base}" in r.stdout, "probe-only probes the combined commit, not the PR head"
    assert not marker.exists(), "the conflict resolver must not run in probe-only mode"
    calls = world.rig.gh_calls()
    assert not any(c.startswith("pr update-branch") for c in calls), calls
    assert "pr merge 1 --disable-auto" in calls, f"the lead's earlier arm must be dropped before the probe: {calls}"
    assert f"pr merge {other} --disable-auto" in calls, f"another armed PR (a batch member) must be swept off by the hold: {calls}"
    assert "voice hold taken" in r.stdout
    assert not any(c.startswith("pr merge 1") and "--squash" in c and "--auto" in c for c in calls), f"probe-only never ARMS the lead: {calls}"
    assert not (world.rig.home / "coord" / "voice-hold").exists(), "the hold is released on exit"


def _slice(world, name: str, pr: str, tail: str = "", **env_extra):
    """The REAL top of land_voice_pr.sh (up to the probe / bind block) for PR <pr>, run with the given env; the EXIT trap fires at the appended exit."""
    code = (LANDING / "land_voice_pr.sh").read_text()
    cut = code.index('if [ -n "$BATCH_EVID" ]; then\n  # batch mode')
    sliced = world.copy / f"{name}.sh"
    sliced.write_text(code[:cut] + '\n' + tail + '\necho SLICE_END_REACHED\nexit 0\n')
    (world.tmp / "env").write_text("")
    (world.tmp / "wts").mkdir(exist_ok=True)
    resolver = world.tmp / "resolve.sh"
    resolver.write_text("#!/bin/bash\nexit 0\n"); resolver.chmod(0o755)
    env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "ZOE_LANDING_ENV_FILE": str(world.tmp / "env"), "ZOE_LANDING_PANEL_HOST": "",
                           "ZOE_LANDING_WORKTREES": str(world.tmp / "wts"), "ZOE_LANDING_RESOLVE_SCRIPT": str(resolver), **GENV_KEYS, **env_extra})
    return subprocess.run(["bash", str(sliced), pr, "", f"b{pr}", "t"], env=env, cwd=world.repo, capture_output=True, text=True, timeout=120,
                          stdin=subprocess.DEVNULL)


def test_the_batch_keeps_one_voice_hold_and_re_arms_nothing_until_it_is_done(world):
    """The probe-only lander and each member lander HAND the hold to the queue shell on exit (no re-arm): the PR the sweep disarmed (#9, armed by
    someone else, maybe a batch member) is re-armed ONLY by the queue shell's cleanup, after every member's evidence was bound. Control: the old exit
    (release -> re-arm) puts the swept PR's auto-merge back straight after the probe (red)."""
    for n in "12":
        world.branch(n, {f"f{n}.txt": n})
    owner = subprocess.Popen(["sleep", "300"])            # a live "queue shell"
    try:
        world.rig.set_state({"prs": {"1": {"headRefOid": world.heads["1"]}, "2": {"headRefOid": world.heads["2"]}, "9": {"headRefOid": "c" * 40, "armed": True}},
                             "threads": {"1": {"total": 0, "unresolved": []}, "2": {"total": 0, "unresolved": []}}})
        hold = world.rig.home / "coord" / "voice-hold"
        disarmed = world.rig.home / "coord" / "voice-hold-disarmed.txt"
        probe = _slice(world, "probe_slice", "1", LANDING_PROBE_COMMIT=world.base, LANDING_PROBE_OUT=str(world.tmp / "o.json"),
                       LANDING_PROBE_LEAD_HEAD=world.heads["1"], LANDING_BATCH_OWNER=str(owner.pid))
        assert probe.returncode == 0 and "SLICE_END_REACHED" in probe.stdout, probe.stdout + probe.stderr
        assert hold.read_text().split()[:2] == ["batch", str(owner.pid)], f"the hold must be handed to the queue shell: {hold.read_text()!r}"
        assert disarmed.read_text().split()[0] == "9", "the swept PR stays recorded"
        assert not any(c.startswith("pr merge 9") and "--auto" in c and "--disable-auto" not in c for c in world.rig.gh_calls()), "re-armed after the probe"
        member = _slice(world, "member_slice", "2", LANDING_BATCH_EVIDENCE=str(world.tmp / "ev.json"), LANDING_BATCH_OWNER=str(owner.pid))
        assert "voice hold taken" in member.stdout, member.stdout + member.stderr      # a member lander takes the batch's hold over ...
        assert hold.read_text().split()[:2] == ["batch", str(owner.pid)], "... and hands it back"
        assert not any(c.startswith("pr merge 9") and "--auto" in c and "--disable-auto" not in c for c in world.rig.gh_calls()), "re-armed between members"
        # the queue shell's cleanup is the ONE release: it re-arms the swept PR
        script = (f'. "{world.copy}/landing_lib.sh"; echo "batch $$ $(landing_pid_start $$) $(landing_now)" > "$ZOE_LANDING_VOICE_HOLD"; '
                  f'BATCH_ID=x-1; landing_batch_cleanup')
        env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "ZOE_LANDING_VOICE_HOLD": str(hold), **GENV_KEYS})
        c = subprocess.run(["bash", "-c", script], env=env, cwd=world.repo, capture_output=True, text=True, timeout=60)
        assert c.returncode == 0, c.stdout + c.stderr
        assert not hold.exists()
        assert any(x.startswith("pr merge 9") and "--squash" in x and "--auto" in x for x in world.rig.gh_calls()), "cleanup must re-arm the swept PR"
    finally:
        owner.kill()


def test_a_pre_armed_member_isolated_as_failing_is_not_re_armed_when_the_queue_releases_the_hold(world):
    """PR2 and PR3 were armed BEFORE the batch; the lander's hold sweep disarms them and records them for re-arming. PR2 then fails bisection (rc 4, parked):
    the queue's final release (landing_batch_cleanup, the REAL hold code) must re-arm PR3 but NOT PR2 - its failed head must not get auto-merge back.
    Control: without the record being dropped, PR2 is re-armed on its failed head (red)."""
    world.branch("1", {"f1.txt": "1"})
    world.branch("2", {"bad_2.txt": "x"})
    world.branch("3", {"f3.txt": "3"})
    world.armed = {"2", "3"}
    r = world.run_queue("1", "2", "3", STUB_HOLD="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert world.results() == {"1": "0", "2": "4", "3": "0"}, (world.results(), r.stdout)
    calls = world.rig.gh_calls()
    rearm = lambda n: [c for c in calls if c.startswith(f"pr merge {n} ") and "--squash" in c and "--auto" in c]
    assert rearm("3"), f"the cleanup must still re-arm the member that did not fail: {calls}"
    assert not rearm("2"), f"a PR isolated as failing must not be re-armed on its failed head: {rearm('2')}"
    assert not (world.rig.home / "coord" / "voice-hold").exists(), "the queue's cleanup releases the hold"


@pytest.mark.parametrize("how", ["held", "parked"])
def test_a_member_held_or_parked_mid_batch_is_not_re_armed_at_cleanup(world, how):
    """PR2 and PR3 were armed before the batch and recorded by the sweep. While the batch runs PR3 is put on the hold list (or its head is parked): the
    release re-checks at release time and re-arms PR2 but NOT PR3 - a held PR must not merge. Control: no re-check -> PR3 is re-armed (red)."""
    world.branch("1", {"f1.txt": "1"})
    world.branch("2", {"f2.txt": "2"})
    world.branch("3", {"f3.txt": "3"})
    world.armed = {"2", "3"}
    extra = {"STUB_HOLD_PR": "3"} if how == "held" else {"STUB_PARK": f"3:{world.heads['3'][:12]}"}
    r = world.run_queue("1", "2", "3", STUB_HOLD="1", **extra)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = world.rig.gh_calls()
    rearm = lambda n: [c for c in calls if c.startswith(f"pr merge {n} ") and "--squash" in c and "--auto" in c]
    assert rearm("2"), f"a member that is neither held nor parked is re-armed at cleanup: {calls}"
    assert not rearm("3"), f"a {how} PR must not be re-armed: {rearm('3')}"


def test_the_solo_path_uses_the_fixed_production_locks_and_poll_unless_the_test_switch_is_on(world):
    """Batch flag OFF and every override set: the lander still uses main's fixed values (the shared brain-window / voice-harness locks, a 60 s poll). Only
    LANDING_TEST_MODE=1 - set by the test rig alone - reads the overrides. Main hard-coded all three (land_voice_pr.sh lines 97, 103, 88 there)."""
    world.branch("1", {"f1.txt": "1"})
    world.rig.set_state({"prs": {"1": {"headRefOid": world.heads["1"]}}, "threads": {"1": {"total": 0, "unresolved": []}}})
    knobs = {"ZOE_LANDING_BATCH_PROBE": "0", "LANDING_BRAIN_WINDOW_LOCK": "/x/brain", "LANDING_VOICE_HARNESS_LOCK": "/x/harness", "LANDING_CPU_POLL_S": "7"}
    tail = 'echo "LOCKS=$BRAIN_WINDOW_LOCK $VOICE_HARNESS_LOCK $CPU_POLL_S"'
    off = _slice(world, "locks_off", "1", tail, **knobs)
    assert "LOCKS=/tmp/zoe-brain-window.lock /tmp/zoe-voice-harness.lock 60" in off.stdout, off.stdout + off.stderr
    on = _slice(world, "locks_on", "1", tail, LANDING_TEST_MODE="1", **knobs)
    assert "LOCKS=/x/brain /x/harness 7" in on.stdout, on.stdout + on.stderr


def test_an_ineligible_pr_run_solo_inside_a_batch_queue_also_hands_the_hold_back(world):
    """A PR the batch left out runs its lander WITHOUT batch evidence, but in the same queue: its exit must hand the hold back to the queue shell too,
    or its release re-arms the swept PRs before the remaining members are bound. Control: the exit keyed on carrying evidence -> released (red)."""
    world.branch("2", {"f2.txt": "2"})
    owner = subprocess.Popen(["sleep", "300"])
    try:
        world.rig.set_state({"prs": {"2": {"headRefOid": world.heads["2"]}, "9": {"headRefOid": "c" * 40, "armed": True}},
                             "threads": {"2": {"total": 0, "unresolved": []}}})
        r = _slice(world, "solo_in_batch", "2", LANDING_BATCH_OWNER=str(owner.pid))
        hold = world.rig.home / "coord" / "voice-hold"
        assert "voice hold taken" in r.stdout and hold.read_text().split()[:2] == ["batch", str(owner.pid)], (r.stdout, r.stderr)
        assert not any(c.startswith("pr merge 9") and "--auto" in c and "--disable-auto" not in c for c in world.rig.gh_calls())
    finally:
        owner.kill()


def _batch_bind_of(code: str) -> str:
    start = code.index("batch_bind(){")
    return code[start:code.index("\n}\n", start) + 3]


def test_two_members_editing_different_voice_files_never_livelock_on_a_refused_bind(tmp_path):
    """A passing combined probe over PR1 (edits fast_tiers.py) and PR2 (edits voice_tts.py): PR1's bind is refused (PR2 changed a voice file it
    never had in its prefix), and the lander must then PROBE THAT HEAD ITSELF - never exit 5 for a re-queue that would refuse again next cycle. Once
    PR1 is merged, PR2's head IS the probed combined tree, so its bind succeeds. Each member therefore ends solo-probed or bound. Control: the old
    refusal path (exit 5 'NOT arming; re-queue') -> no `batch_bind` fallback, red."""
    w = World(tmp_path)
    code = (LANDING / "land_voice_pr.sh").read_text()
    assert "NOT arming; re-queue (exit 5)" not in code, "a refused bind must not re-queue"
    git(w.repo, "checkout", "-q", "-B", "m", w.base)
    base2 = _commit(w.repo, "services/zoe-data/fast_tiers.py", "A = 0\n", "voice file a")
    base2 = _commit(w.repo, "services/zoe-data/voice_tts.py", "B = 0\n", "voice file b")
    p1 = _commit(w.repo, "services/zoe-data/fast_tiers.py", "A = 1\n", "pr1 edits a")
    git(w.repo, "checkout", "-q", "-B", "m2", base2)
    p2 = _commit(w.repo, "services/zoe-data/voice_tts.py", "B = 1\n", "pr2 edits b")
    git(w.repo, "checkout", "-q", "--detach", p1)
    subprocess.run(["git", "-C", str(w.repo), "merge", "-q", "--no-ff", "-m", "combined", p2], check=True, capture_output=True, env=GENV)
    combined = git(w.repo, "rev-parse", "HEAD")
    ev1, ev2 = tmp_path / "ev1.json", tmp_path / "ev2.json"
    _write_evidence(w, "1", p1, p1, combined, ev1)
    _write_evidence(w, "2", p2, combined, combined, ev2)
    fn = _batch_bind_of(code)

    def run(evidence: Path, head: str, slot: Path):
        script = f'log(){{ echo "$*"; }}; {fn}\nBATCH_EVID="{evidence}" HEAD_SHA="{head}"; batch_bind; echo "rc=$?"'
        env = {**os.environ, "LANDING_DIR": str(LANDING), "LANDING_REPO": str(w.repo), "LANDING_GATE_CHECK": str(CHECKER),
               "LANDING_VOICE_ARTIFACT": str(slot)}
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    r1 = run(ev1, p1, tmp_path / "slot1.json")
    assert "rc=1" in r1.stdout and "falling back to a solo probe" in r1.stdout and not (tmp_path / "slot1.json").exists(), r1.stdout + r1.stderr
    # PR1 merged (squash): PR2's head after update-branch has exactly the probed combined tree
    git(w.repo, "checkout", "-q", "--detach", combined)
    r2 = run(ev2, combined, tmp_path / "slot2.json")
    assert "rc=0" in r2.stdout and (tmp_path / "slot2.json").exists(), r2.stdout + r2.stderr


def test_a_singleton_that_fails_after_being_pushed_is_requeued_not_parked_on_its_new_head(world):
    """A single PR whose probe FAILED but whose head moved during that probe: the failure belongs to the old head. rc 5 (re-queue), nothing filed under
    the artifact dir - filing it would park the new, never-probed head. Control: no head comparison -> rc 4 and a retagged artifact (red)."""
    world.branch("1", {"bad_1.txt": "x"})
    world.branch("2", {"f2.txt": "2"})
    r = world.run_queue("1", "2", PUSH_DURING_PROBE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert world.results()["1"] == "5" and "was pushed during its (failed) probe" in r.stdout, (world.results(), r.stdout)
    assert not (world.rig.home / "probe-artifacts" / "1.json").exists(), "a failure for the old head must not be filed"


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
def test_probe_only_runs_the_whole_probe_with_a_passing_stub_and_never_arms_but_disarms_and_holds(world):
    """The REAL land_voice_pr.sh, start to finish, in probe-only mode: night gate, lock + lane + household-quiet + Kokoro order, a STUBBED passing
    probe, the artifact copied out, exit 0 - and across all of it the lead's earlier arm is dropped, the voice hold is taken then released, and nothing is ARMED; no update-branch, no gate rerun."""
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
                           "LANDING_VOICE_HARNESS_LOCK": str(world.tmp / "harness.lock"), "ZOE_LANDING_VOICE_HOLD_SWEEP": "0",
                           "LANDING_CPU_POLL_S": "0", "LANDING_TEST_MODE": "1", **GENV_KEYS})
    r = subprocess.run(["bash", str(LANDING / "land_voice_pr.sh"), "1", "", "b1", "t"], env=env, cwd=world.repo, capture_output=True, text=True,
                       timeout=240, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "combined probe PASS" in r.stdout, r.stdout
    art = json.loads(out.read_text())
    assert art["status"] == "pass" and art["revision"]["commit"] == world.base
    calls = world.rig.gh_calls()
    assert "pr merge 1 --disable-auto" in calls, f"the lead's earlier arm must be dropped: {calls}"
    assert not any(c.startswith("pr merge") and "--auto" in c and "--disable-auto" not in c for c in calls), f"probe-only must never ARM: {calls}"
    assert not any(c.startswith("pr update-branch") or c.startswith("run rerun") for c in calls), calls
    assert "voice hold taken" in r.stdout
    assert not (world.rig.home / "coord" / "voice-hold").exists(), "released on exit"


STUB_PROBE_FAIL = STUB_PROBE_PYTHON.replace('"status":"pass"', '"status":"fail"').replace('echo "probe - ok"', 'echo "probe - not ok"') \
    .replace('mkdir -p "$(dirname "$ZOE_VOICE_ARTIFACT")"', 'touch "$PROBE_RAN_MARK"; mkdir -p "$(dirname "$ZOE_VOICE_ARTIFACT")"')


def _real_member_with_a_refused_bind(world, lander: Path | None = None):
    """The REAL land_voice_pr.sh run as a MEMBER lander of a batched queue, start to finish, for PR1 whose batch evidence is REFUSED at bind (a later member
    added a voice file PR1 never had) and whose solo probe is a stubbed FAILING probe that records that it ran. Returns (completed, probe-ran marker, hold path)."""
    world.branch("1", {"services/zoe-data/fast_tiers.py": "T = 1\n"})
    head1 = world.heads["1"]
    git(world.repo, "checkout", "-q", "--detach", head1)
    combined = _commit(world.repo, "services/zoe-data/voice_tts.py", "V = 1\n", "a later member adds a voice file")
    git(world.repo, "checkout", "-q", "--detach", world.base)
    ev = world.tmp / "ev1.json"
    _write_evidence(world, "1", head1, head1, combined, ev)
    for name, body in (("awk", FAKE_AWK), ("curl", FAKE_CURL)):
        (world.rig.bin / name).write_text(body); (world.rig.bin / name).chmod(0o755)
    mark = world.tmp / "probe-ran"
    py = world.tmp / "probe-python"; py.write_text(STUB_PROBE_FAIL); py.chmod(0o755)
    (world.tmp / "env").write_text(""); (world.tmp / "wts").mkdir(exist_ok=True)
    world.rig.set_state({"prs": {"1": {"headRefOid": head1, "armed": True}}, "threads": {"1": {"total": 0, "unresolved": []}}})
    owner = subprocess.Popen(["sleep", "300"])
    world._owner = owner
    # the earlier probe-only sweep recorded PR1's pre-batch arm for re-arming (the lead of that probe was another PR)
    (world.rig.home / "coord").mkdir(parents=True, exist_ok=True)
    (world.rig.home / "coord" / "voice-hold-disarmed.txt").write_text(f"1 {head1}\n")
    stat = Path(f"/proc/{owner.pid}/stat").read_text()
    start = stat[stat.rindex(")") + 2:].split()[19]            # field 22: the owner's start time, as landing_pid_start reads it
    (world.rig.home / "coord" / "voice-hold").write_text(f"batch {owner.pid} {start} {NOON}\n")      # the batch's own hold, as its probe-only lander left it
    env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "LANDING_BATCH_EVIDENCE": str(ev), "LANDING_BATCH_OWNER": str(owner.pid),
                           "ZOE_LANDING_ENV_FILE": str(world.tmp / "env"), "ZOE_LANDING_PANEL_HOST": "", "ZOE_LANDING_WORKTREES": str(world.tmp / "wts"),
                           "ZOE_LANDING_PYTHON": str(py), "ZOE_LANDING_SETTLE_S": "0", "PROBE_RAN_MARK": str(mark),
                           "ZOE_VOICE_ARTIFACT": str(world.tmp / "slot" / "voice_regression_last.json"),
                           "ZOE_TEST_LANE_LOCK": str(world.tmp / "lane.lock"), "LANDING_BRAIN_WINDOW_LOCK": str(world.tmp / "brain.lock"),
                           "LANDING_VOICE_HARNESS_LOCK": str(world.tmp / "harness.lock"), "ZOE_LANDING_VOICE_HOLD_SWEEP": "0",
                           "LANDING_CPU_POLL_S": "0", "LANDING_TEST_MODE": "1", **GENV_KEYS})
    r = subprocess.run(["bash", str(lander or (LANDING / "land_voice_pr.sh")), "1", "", "b1", "t"], env=env, cwd=world.repo, capture_output=True,
                       text=True, timeout=240, stdin=subprocess.DEVNULL)
    return r, mark


_NEEDS_AWK_CURL = pytest.mark.skipif(not os.path.exists("/usr/bin/awk") or not os.path.exists("/usr/bin/curl"), reason="needs /usr/bin/awk and curl")


@_NEEDS_AWK_CURL
def test_the_real_lander_probes_a_refused_member_itself_and_never_exits_5(world):
    """Livelock, through the REAL lander: PR1's batch bind is refused; the lander must run its OWN probe (the stub probe records that it was called) and
    finish with the probe's verdict (4 here), not exit 5 for a re-queue that would refuse again. Control: the old exit-5 branch (6d475de8's script)
    never probes and exits 5 (red)."""
    try:
        r, mark = _real_member_with_a_refused_bind(world)
        assert "falling back to a solo probe" in r.stdout, r.stdout + r.stderr
        assert mark.exists(), "the solo fallback probe never ran"
        assert r.returncode == 4, f"expected the probe verdict (4), got {r.returncode}: {r.stdout[-600:]}"
    finally:
        world._owner.kill()


@_NEEDS_AWK_CURL
def test_a_pre_armed_member_whose_bind_is_refused_and_whose_solo_probe_fails_is_not_re_armed(world):
    """Pre-armed member, refused bind, FAILING solo fallback probe (exit 4), through the real lander and then the queue's real cleanup: the exit-4 trap drops
    the PR's re-arm record, so the final release does not put auto-merge back on the failed head. Control: without the drop on exit 4 the record survives
    and cleanup re-arms it (red)."""
    try:
        r, _mark = _real_member_with_a_refused_bind(world)
        assert r.returncode == 4, r.stdout + r.stderr
        hold = world.rig.home / "coord" / "voice-hold"
        assert hold.read_text().split()[:2] == ["batch", str(world._owner.pid)], "the failed member hands the hold back, as every lander does"
        script = (f'. "{world.copy}/landing_lib.sh"; echo "batch $$ $(landing_pid_start $$) $(landing_now)" > "$ZOE_LANDING_VOICE_HOLD"; '
                  f'BATCH_ID=x-1; landing_batch_cleanup')
        env = world.rig.env(**{"ZOE_LANDING_NOW_EPOCH": NOON, "ZOE_LANDING_VOICE_HOLD": str(hold), **GENV_KEYS})
        c = subprocess.run(["bash", "-c", script], env={**env, "LANDING_BATCH_OWNER": str(os.getpid())}, cwd=world.repo, capture_output=True,
                           text=True, timeout=60)
        assert c.returncode == 0, c.stdout + c.stderr
        assert not any(x.startswith("pr merge 1 ") and "--squash" in x and "--auto" in x for x in world.rig.gh_calls()), "re-armed on the failed head"
    finally:
        world._owner.kill()


def test_a_failed_retag_is_requeued_not_reported_as_parked(world):
    """A single PR fails its probe but its artifact cannot be filed under its head: the queue says rc 5 (re-queue), never rc 4 with nothing to read."""
    world.branch("1", {"bad_1.txt": "x"})
    world.branch("2", {"f2.txt": "2"})
    r = world.run_queue("1", "2", ZOE_LANDING_ARTIFACT_DIR="/dev/null/x")
    assert r.returncode == 0, r.stdout + r.stderr
    assert world.results()["1"] == "5" and "could not be filed" in r.stdout, (world.results(), r.stdout)
