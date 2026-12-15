"""scripts/landing/tidy_daily.sh: stray branches are backed up, then deleted - only when the backup holds the remote's
CURRENT tip, and only while the remote still points at it (review on #2801: a failed fetch must never let an older
backed-up copy stand in for newer commits). A real local bare repo plays GitHub; a small fake `gh` serves the listings."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "landing" / "tidy_daily.sh"

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
st = json.load(open(os.environ["FAKE_GH_STATE"]))
a = sys.argv[1:]
def opt(n): return a[a.index(n) + 1] if n in a else None
def emit(obj):
    jq = opt("--jq")
    r = subprocess.run(["jq", "-r", jq], input=json.dumps(obj), capture_output=True, text=True) if jq else None
    sys.stdout.write(r.stdout if r else json.dumps(obj))
if a[:2] == ["repo", "view"]:
    emit({"nameWithOwner": "o/r"})
elif a[:2] == ["pr", "list"]:
    s = opt("--state")
    if s in st.get("fail_lists", []):
        sys.exit(1)
    if "--draft" in a:
        if "draft" in st.get("fail_lists", []):
            sys.exit(1)
        emit([{"number": i, "title": f"d{i}", "updatedAt": "2026-01-01T00:00:00Z"} for i in range(st.get("drafts", 0))])
    elif s == "closed":
        emit([{"headRefName": b} for b in st.get("closed_heads", [])])
    else:
        emit([{"headRefName": h, "baseRefName": "main"} for h in st.get("open_heads", [])])
elif a[:1] == ["api"]:
    path = [x for x in a if x.startswith("repos/")][0]
    if "/branches" in path:
        emit([{"name": b} for b in st["branches"]])
    else:
        emit({"commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}})   # every branch is long idle
'''


def sh(*cmd, cwd=None, env=None):
    return subprocess.run(list(cmd), cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit(work: Path, branch: str, msg: str) -> str:
    sh("git", "checkout", "-q", "-B", branch, cwd=work)
    (work / f"{branch}.txt").write_text(msg)
    sh("git", "add", ".", cwd=work)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg, cwd=work)
    sh("git", "push", "-q", "-f", "origin", branch, cwd=work)
    return sh("git", "rev-parse", "HEAD", cwd=work)


@pytest.fixture()
def rig(tmp_path):
    remote = tmp_path / "github.git"
    sh("git", "init", "-q", "--bare", str(remote))
    work = tmp_path / "work"
    sh("git", "init", "-q", str(work))
    sh("git", "remote", "add", "origin", str(remote), cwd=work)
    commit(work, "main", "m")
    home = tmp_path / "home"
    home.mkdir()
    binp = tmp_path / "bin"
    binp.mkdir()
    (binp / "gh").write_text(FAKE_GH)
    (binp / "gh").chmod(0o755)
    env = dict(os.environ, PATH=f"{binp}:{os.environ['PATH']}", ZOE_LANDING_HOME=str(home), ZOE_LANDING_REPO=str(work),
               LANDING_TIDY_BACKUP=str(tmp_path / "backup"), FAKE_GH_STATE=str(tmp_path / "gh.json"), HOME=str(tmp_path))
    return {"remote": remote, "work": work, "home": home, "bin": binp, "env": env, "tmp": tmp_path}


def seed_seen(rig, branch, tip, days_ago=30):
    import time
    with open(rig["home"] / "tidy-seen.tsv", "a") as fh:
        fh.write(f"{branch}\t{tip}\t{int(time.time()) - days_ago * 86400}\n")


def run(rig, state, args=("--apply",)):
    Path(rig["env"]["FAKE_GH_STATE"]).write_text(json.dumps(state))
    subprocess.run(["bash", str(SCRIPT), *args], env=rig["env"], check=True, capture_output=True, text=True, timeout=120)


def remote_heads(rig):
    return sh("git", "for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=rig["remote"]).split()


def test_an_idle_branch_with_no_pr_is_backed_up_then_deleted_and_an_open_pr_branch_is_kept(rig):
    stray = commit(rig["work"], "stray", "s1")
    commit(rig["work"], "has-pr", "p1")
    seed_seen(rig, "stray", stray)                      # seen at this tip 30 days ago
    run(rig, {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"]})
    assert remote_heads(rig) == ["has-pr", "main"]
    backup = rig["tmp"] / "backup"
    assert sh("git", "-C", str(backup / "repo.git"), "rev-parse", "refs/heads/stray") == stray
    bundles = list(backup.glob("branches-*.bundle"))
    assert bundles and stray in sh("git", "bundle", "list-heads", str(bundles[0]))


def test_a_failed_fetch_never_lets_an_older_backup_stand_in_for_newer_commits(rig):
    old = commit(rig["work"], "stray", "old")
    backup = rig["tmp"] / "backup"
    sh("git", "init", "-q", "--bare", str(backup / "repo.git"))
    sh("git", "-C", str(backup / "repo.git"), "fetch", "-q", str(rig["remote"]), "+refs/heads/stray:refs/heads/stray")
    new = commit(rig["work"], "stray", "new")          # the remote moves on; the backup still holds the OLD commit
    assert new != old
    real_git = sh("bash", "-c", "command -v git")
    (rig["bin"] / "git").write_text(f'#!/bin/bash\nfor a in "$@"; do [ "$a" = fetch ] && exit 1; done\nexec {real_git} "$@"\n')
    (rig["bin"] / "git").chmod(0o755)                   # every fetch fails
    commit(rig["work"], "has-pr", "p1")                 # an open PR, so the run gets past its listing guards
    seed_seen(rig, "stray", new)                        # idle at the NEW tip long enough: only the stale backup can save it
    run(rig, {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"]})
    assert (rig["home"] / "tidy.log").read_text().count("could not list") == 0
    assert "stray" in remote_heads(rig), "the branch was deleted although its backup is older than the remote"
    assert sh("git", "rev-parse", "refs/heads/stray", cwd=rig["remote"]) == new


def test_a_branch_first_seen_today_is_never_deleted_however_old_its_commit(rig):
    """Review on #2801: a branch pushed today can point at an old commit. Idle means 14+ days unchanged in this tidy's own
    record, so a first sighting only starts the clock."""
    stray = commit(rig["work"], "stray", "s1")
    commit(rig["work"], "has-pr", "p1")
    run(rig, {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"]})
    assert "stray" in remote_heads(rig)
    assert f"stray\t{stray}\t" in (rig["home"] / "tidy-seen.tsv").read_text()


def test_a_failed_pr_listing_deletes_nothing_and_does_not_mark_the_day_done(rig):
    """Review on #2801: a failed closed-PR listing could leave a protected branch off the keep list; and the day's stamp is
    written only after a run that completed, so a transient failure is retried."""
    stray = commit(rig["work"], "stray", "s1")
    commit(rig["work"], "has-pr", "p1")
    seed_seen(rig, "stray", stray)
    run(rig, {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"], "fail_lists": ["closed"]})
    assert "stray" in remote_heads(rig)
    assert not list(rig["home"].glob(".tidy-daily-*"))


def test_without_apply_it_is_a_dry_run_that_deletes_nothing(rig):
    """scripts/AGENTS.md (review on #2801): destructive maintenance defaults to a dry run; without --apply the tidy names what
    it would delete and deletes nothing."""
    stray = commit(rig["work"], "stray", "s1")
    commit(rig["work"], "has-pr", "p1")
    seed_seen(rig, "stray", stray)
    run(rig, {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"]}, args=())
    assert "stray" in remote_heads(rig)
    assert "would back up and delete 1 branch(es): stray" in (rig["home"] / "tidy.log").read_text()



def test_a_dry_run_preview_never_suppresses_the_same_days_apply_run(rig):
    """Bot review on #2801: a preview stamped the day, so the --apply run (and autoland's) did nothing until tomorrow."""
    stray = commit(rig["work"], "stray", "s1")
    commit(rig["work"], "has-pr", "p1")
    seed_seen(rig, "stray", stray)
    state = {"branches": ["main", "stray", "has-pr"], "open_heads": ["has-pr"]}
    run(rig, state, args=())
    assert "stray" in remote_heads(rig) and not list(rig["home"].glob(".tidy-daily-*"))
    run(rig, state)                                     # --apply, same day
    assert "stray" not in remote_heads(rig)


def test_a_failed_draft_listing_does_not_stamp_the_day_or_refresh_the_report(rig):
    """Review on #2801: the stale-draft listing was the last step and its failure still stamped the day complete."""
    state = {"branches": ["main"], "open_heads": []}
    (rig["home"] / "tidy-report.txt").write_text("OLD REPORT\n")
    run(rig, dict(state, fail_lists=["draft"]))
    assert not list(rig["home"].glob(".tidy-daily-*")), "a failed draft listing must not stamp the day"
    assert (rig["home"] / "tidy-report.txt").read_text() == "OLD REPORT\n", "and the last good report is kept, not overwritten"
    run(rig, state)                                     # control: with the listing working the same run stamps and refreshes
    assert list(rig["home"].glob(".tidy-daily-*"))
    assert "OLD REPORT" not in (rig["home"] / "tidy-report.txt").read_text()


def test_a_possibly_truncated_draft_listing_does_not_stamp_the_day_or_refresh_the_report(rig):
    """Review on #2801: the stale-draft listing is capped at 400 like the protection lists, and a full page may be incomplete."""
    state = {"branches": ["main"], "open_heads": []}
    (rig["home"] / "tidy-report.txt").write_text("OLD REPORT\n")
    run(rig, dict(state, drafts=400))
    assert not list(rig["home"].glob(".tidy-daily-*")), "a possibly truncated draft listing must not stamp the day"
    assert (rig["home"] / "tidy-report.txt").read_text() == "OLD REPORT\n"
    run(rig, dict(state, drafts=3))                     # control: under the cap the report lists them and the day is stamped
    assert list(rig["home"].glob(".tidy-daily-*")) and "(3)" in (rig["home"] / "tidy-report.txt").read_text()
