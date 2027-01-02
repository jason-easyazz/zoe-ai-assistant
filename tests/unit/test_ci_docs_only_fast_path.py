"""The docs-only CI fast path (validate.yml `changes` job + tools/ci/changed_scope.py), 2026-12-06.

The heavy lanes skip their STEPS on a docs-only PR but still conclude `success`, so the `validate` aggregator's "every needed job must SUCCEED" rule is
untouched. These tests pin: the classifier fails closed, the privacy canary + validate_structure still run on a docs PR, every skippable step is
gated on the SAME condition, and the aggregator's verdict script is still red on a skipped heavy job.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
SCOPE = REPO / "tools" / "ci" / "changed_scope.py"
GATE = "needs.changes.outputs.docs_only != 'true'"
HEAVY = ("zoe-auth", "zoe-data-shard", "unit-shard", "collect", "zoe-data-py312-shard")


def _spec() -> dict:
    return yaml.safe_load((REPO / ".github" / "workflows" / "validate.yml").read_text())


def _run(paths: list[str], repo: Path) -> str:
    r = subprocess.run([sys.executable, str(SCOPE), "--repo", str(repo)], input="\n".join(paths), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture()
def fake_repo(tmp_path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    def g(*a): subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, env=env)
    g("init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text('p = "docs/knowledge/pinned-note.md"\n')
    (tmp_path / "docs" / "knowledge").mkdir(parents=True)
    (tmp_path / "docs" / "knowledge" / "pinned-note.md").write_text("x\n")
    (tmp_path / "docs" / "knowledge" / "free-note.md").write_text("x\n")
    g("add", "-A"); g("commit", "-q", "-m", "x")
    return tmp_path


def test_a_non_markdown_tool_under_docs_that_names_the_file_spoils_docs_only(fake_repo):
    """The reference search covers docs/ too (non-Markdown files only): a script under docs/ that names a Markdown file makes a change to it code-relevant."""
    (fake_repo / "docs" / "tools").mkdir()
    (fake_repo / "docs" / "tools" / "check.py").write_text('NAME = "tool-named.md"\n')
    (fake_repo / "docs" / "knowledge" / "tool-named.md").write_text("x\n")
    subprocess.run(["git", "-C", str(fake_repo), "add", "-A"], check=True, capture_output=True)      # git grep reads TRACKED files
    assert _run(["docs/knowledge/tool-named.md"], fake_repo) == "docs_only=false"
    assert _run(["docs/knowledge/free-note.md"], fake_repo) == "docs_only=true"


def test_plain_docs_markdown_is_docs_only(fake_repo):
    assert _run(["docs/knowledge/free-note.md", "docs/knowledge/brand-new.md", "NOTES.md"], fake_repo) == "docs_only=true"


@pytest.mark.parametrize("paths", [
    [],                                             # unknown is not docs-only
    ["docs/knowledge/pinned-note.md"],              # a test names it
    ["AGENTS.md"], ["CLAUDE.md"], ["services/zoe-data/AGENTS.md"],
    ["docs/research/anything.md"],                  # a test scans the directory
    ["docs/knowledge/free-note.md", "tests/test_x.py"],         # one code file spoils it
    ["docs/knowledge/flag-inventory.json"], ["docs/img/a.png"], ["scripts/x.sh"], ["../etc/x.md"], ["/abs/x.md"],
])
def test_anything_else_is_not_docs_only(fake_repo, paths):
    assert _run(paths, fake_repo) == "docs_only=false"


def test_classifier_fails_closed_without_a_git_repo(tmp_path):
    assert _run(["docs/knowledge/free-note.md"], tmp_path) == "docs_only=false"


def test_real_repo_pins_the_files_tests_read():
    assert _run(["docs/knowledge/landing-tooling.md"], REPO) == "docs_only=false"   # tests/unit/test_landing_* read it
    assert _run(["AGENTS.md"], REPO) == "docs_only=false"


def test_every_heavy_job_gates_each_step_on_changes():
    jobs = _spec()["jobs"]
    for j in HEAVY:
        assert jobs[j]["needs"] == ["changes"], j
        assert "if" not in jobs[j], f"{j}: a job-level `if` would make a skipped job (red in `validate`) - gate the STEPS instead"
        for s in jobs[j]["steps"]:
            cond = str(s.get("if", ""))
            assert GATE in cond or "steps.deps.outcome == 'success'" in cond, (j, s.get("name") or s.get("uses"))


def test_the_py312_verdict_job_does_no_work_on_a_docs_pr_but_still_concludes():
    job = _spec()["jobs"]["zoe-data-py312"]
    *work, verdict = job["steps"]
    for s in work:
        cond = str(s.get("if", ""))
        assert GATE in cond or "steps.deps.outcome == 'success'" in cond, s.get("name") or s.get("uses")
    assert str(verdict["if"]).replace(" ", "") == "${{always()}}"


def test_docs_prs_still_run_structure_checks_and_the_canary():
    jobs = _spec()["jobs"]
    assert "changes" in jobs["checks"]["needs"]
    steps = {s.get("name"): s for s in jobs["checks"]["steps"]}
    assert "if" not in steps["Validate project structure"] and "if" not in steps["Validate critical files"]
    canary = next(s for n, s in steps.items() if str(n).startswith("Household-data canary"))
    assert "docs_only == 'true'" in canary["if"]
    assert "privacy_canary" in canary["run"] and "missing_key_policy" in canary["run"]
    assert "ZOE_PRIVACY_CANARY_KEY" in canary["env"]
    assert "if" not in jobs["secret-scan"]


def test_validate_gate_still_needs_changes_and_still_rejects_skipped():
    v = _spec()["jobs"]["validate"]
    assert "changes" in v["needs"] and str(v["if"]).replace(" ", "") == "${{always()}}"
    ledger = next(s for s in v["steps"] if s.get("name", "").startswith("Every collected test ran"))
    assert "docs_only != 'true'" in ledger["if"]
    verdict = v["steps"][-1]
    script = textwrap.dedent(verdict["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0])
    ok = {j: {"result": "success", "outputs": {}} for j in v["needs"]}
    def rc(needs):
        return subprocess.run([sys.executable, "-c", script], env={**os.environ, "NEEDS_JSON": json.dumps(needs)}, capture_output=True).returncode
    assert rc(ok) == 0
    for j in v["needs"]:
        assert rc({**ok, j: {"result": "skipped"}}) == 1, j      # a SKIPPED job is red: the fast path must succeed, not skip


def test_changes_job_fails_closed_on_every_non_pr_event():
    step = next(s for s in _spec()["jobs"]["changes"]["steps"] if s.get("id") == "scope")
    assert 'EVENT" != "pull_request"' in step["run"] and "docs_only=false" in step["run"]
    assert "continue-on-error" not in step and not _spec()["jobs"]["changes"].get("continue-on-error")


def test_changes_classifies_from_the_checkout_not_the_api():
    """A force-push between the event and the job must not pair one revision's checkout with another's file list."""
    job = _spec()["jobs"]["changes"]
    run = next(s for s in job["steps"] if s.get("id") == "scope")["run"]
    assert "gh api" not in run and "GH_TOKEN" not in str(job)
    assert "HEAD^2" in run and "diff --name-only --no-renames HEAD^1 HEAD" in run
    assert job["steps"][0]["with"]["fetch-depth"] == 2
    assert "pull-requests" not in str(job.get("permissions"))
