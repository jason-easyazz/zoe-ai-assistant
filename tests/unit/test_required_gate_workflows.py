"""Structural guards for the DETERMINISTIC required merge gate.

The re-tiering (2026-07-31) made the required set `validate` and `secret-scan` —
deterministic and locally runnable — and demoted Greptile to advisory.

`voice-gate` is deliberately NOT required. Branch protection's name-only
`contexts` cannot authenticate a check's PRODUCER: any workflow job named
`voice-gate` publishes a check of that name automatically, so a PR could satisfy
the gate with its own trivially-passing job. A code-scanning guard against that
was tried and abandoned as an arms race (the first version keyed on a two-space
indent and was bypassed with four). The check still runs and still fails closed;
enforcement lives in the post-merge deploy gate plus review. See
docs/knowledge/merge-and-deploy.md.

Two failure modes of a required-status-check gate are structural rather than
behavioural, so they are asserted here rather than in a behavioural suite:

  * **A required context that does not report BLOCKS FOREVER.** GitHub waits for
    it indefinitely; there is no timeout. A `paths:` filter, a job-level `if:`
    without `always()`, or a required context no workflow produces at all each
    freeze `main` permanently — and the freeze includes the PR carrying the fix.
    (Measured 2026-07-27: a Copilot outage deadlocked every open PR this way.)
  * **A required context can be created by accident.** Any workflow holding
    `checks: write` can publish a run whose name matches a required context. The
    demotion of Greptile is only real while nothing re-publishes it.

These are cheap to assert and expensive to discover in production.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"

# The required contexts, mirroring branch protection. Kept as a literal so that a
# change to the gate has to touch this list, this test, and branch protection in
# the same PR — the coupling is the point.
REQUIRED_CONTEXTS = ("validate", "secret-scan")


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _on(spec: dict) -> dict:
    # YAML 1.1 parses a bare `on:` key as the boolean True. Accept both.
    return spec.get("on", spec.get(True, {})) or {}


def test_every_required_context_is_produced_by_a_job():
    """A required context nothing produces never reports, and a context that never
    reports blocks every PR permanently.

    Both required contexts are plain jobs in `validate.yml`. (`voice-gate` is NOT
    in this set — it is informational; see the module docstring.)"""
    produced = {}
    for wf in WORKFLOWS.glob("*.yml"):
        spec = yaml.safe_load(wf.read_text())
        for job_id, job in (spec.get("jobs") or {}).items():
            # The check-run name is the job's `name:` if set, else its id.
            produced[job.get("name", job_id)] = wf.name
    missing = [c for c in REQUIRED_CONTEXTS if c not in produced]
    assert not missing, (
        f"required contexts with no producer: {missing}. Adding one of these to "
        f"branch protection would freeze main permanently. Produced: {sorted(produced)}")


def test_voice_gate_reports_on_every_pull_request():
    """An informational check earns its keep only by being present every time.

    A signal that is ABSENT on some PRs reads as "fine" and quietly stops being
    looked at; one that is reliably there is worth heeding when it goes red. A
    `paths:` filter is the classic way to lose that — the workflow simply does not
    report on unmatched PRs. (When this check WAS slated to be required, the same
    filter would have blocked those PRs forever instead. Same rule, milder
    consequence.)"""
    spec = _load("voice-gate.yml")
    pr = _on(spec)["pull_request_target"] or {}
    assert "paths" not in pr and "paths-ignore" not in pr, (
        "voice-gate must NOT use a paths filter: the voice-path decision belongs in "
        "the scope JOB, which always runs and always reports.")
    # `edited` is what GitHub fires on a BASE-BRANCH retarget, which changes the
    # diff without moving the head SHA. Without it a retargeted PR keeps a scope
    # verdict computed against the old base.
    assert "edited" in pr["types"], pr["types"]
    for t in ("opened", "synchronize", "reopened"):
        assert t in pr["types"], pr["types"]


def test_voice_gate_verdict_job_always_reports():
    """`if: always()` plus `needs` on both jobs is the mechanism: without it, a
    skipped `replay-evidence` skips the verdict too, and no check is published at
    all — the silent-absence failure the test above is about."""
    jobs = _load("voice-gate.yml")["jobs"]
    verdict = jobs["verdict"]
    assert str(verdict["if"]).strip() == "always()", verdict.get("if")
    assert set(verdict["needs"]) == {"scope", "replay-evidence"}, verdict["needs"]

    # The expensive half must be the ONLY conditional one, and must be the only
    # job pinned to the self-hosted box.
    assert jobs["replay-evidence"]["runs-on"] == "self-hosted"
    assert "needs.scope.outputs.voice" in str(jobs["replay-evidence"]["if"])
    assert jobs["scope"]["runs-on"] == "ubuntu-latest"
    assert verdict["runs-on"] == "ubuntu-latest"


def test_voice_gate_definition_is_immutable_from_the_pr():
    """Still load-bearing even though the check is informational.

    On a plain `pull_request` trigger GitHub runs the workflow file FROM THE PR
    HEAD — so a PR could edit this file to delete the fork gate or repoint the
    trusted checkout at its own head, and that second one is arbitrary code
    execution on the Jetson. The honesty of the signal matters too: a verdict a PR
    can rewrite to `success` is worse than no verdict. `pull_request_target` reads
    the definition from the BASE ref, which the PR cannot rewrite."""
    spec = _load("voice-gate.yml")
    on = _on(spec)
    assert "pull_request_target" in on, (
        "voice-gate must trigger on pull_request_target: with `pull_request` the PR "
        "supplies the workflow definition and can author its own required check")
    assert "pull_request" not in on, (
        "a `pull_request` trigger alongside pull_request_target reintroduces a "
        "PR-authored run of this workflow")


def test_voice_gate_publishes_its_check_against_the_pr_head():
    """A `pull_request_target` run is associated with the BASE commit, so a job
    NAMED `voice-gate` would report against the base SHA and the result would not
    appear on the commit under review at all. Publish explicitly against
    `pull_request.head.sha`."""
    jobs = _load("voice-gate.yml")["jobs"]
    assert "voice-gate" not in jobs, (
        "a job named `voice-gate` under pull_request_target reports on the BASE sha, "
        "not the PR head — publish it explicitly instead")
    script = ""
    for step in jobs["verdict"]["steps"]:
        script += str((step.get("with") or {}).get("script", ""))
    assert "checks.create" in script, script[:400]
    assert "head_sha: headSha" in script, script[:400]
    assert "pr.head.sha" in script, script[:400]
    assert "name: CONTEXT" in script and "const CONTEXT = 'voice-gate'" in script


def test_no_voice_gate_job_ever_checks_out_pr_controlled_code():
    """THE security property. A pull request is untrusted input, and this workflow
    runs a job on the Jetson that also runs the live voice brain.

    Two attacks, one rule. BYPASS: a PR that edits `voice_gate_check.py` to print
    `voice=false` waves itself through, because the gate was running the PR's own
    classifier. RCE: a fork PR touching any voice-path file executes its own
    `voice_gate_check.py` ON THE JETSON. Both are closed by never checking out
    anything the PR author controls — every checkout pins `base.sha`.

    `actions/checkout` with NO `ref:` is the dangerous default here: on a
    `pull_request` event it checks out the PR's merge commit, which contains the
    PR's code. An unpinned checkout in this workflow is a bug, not a shortcut."""
    jobs = _load("voice-gate.yml")["jobs"]
    seen = 0
    for job_id, job in jobs.items():
        for step in job.get("steps") or []:
            if "checkout" not in str(step.get("uses", "")):
                continue
            seen += 1
            with_ = step.get("with") or {}
            ref = str(with_.get("ref", ""))
            assert ref, (
                f"{job_id}: checkout with no explicit `ref:` — that default checks out "
                "the PR MERGE COMMIT (attacker-controlled code). Pin base.sha.")
            assert "base.sha" in ref, (
                f"{job_id}: checkout ref {ref!r} is not the base commit. Never fetch or "
                "run PR-controlled code in this workflow — the PR enters as DATA only.")
            assert "head" not in ref, f"{job_id}: checkout ref names the PR head: {ref!r}"
            # A leftover credential on the long-lived self-hosted runner is its own
            # problem, separate from what code got checked out.
            assert with_.get("persist-credentials") is False, (
                f"{job_id}: checkout must set persist-credentials: false")
    assert seen >= 2, f"expected checkouts in scope + replay-evidence, saw {seen}"


def test_self_hosted_job_is_gated_against_untrusted_forks():
    """Defence in depth: even with only trusted code executing, a fork must not be
    able to make the production box do work on demand. Same-repo PRs run normally;
    a fork needs an explicit maintainer label."""
    evidence = _load("voice-gate.yml")["jobs"]["replay-evidence"]
    cond = str(evidence["if"])
    assert "head.repo.full_name == github.repository" in cond, cond
    assert "voice-gate-approved" in cond, cond
    assert evidence["runs-on"] == "self-hosted"


def _executed_shell(job: dict) -> str:
    """The shell a job actually RUNS, with comment lines stripped.

    Matching raw `run:` text is not good enough: these blocks are heavily
    commented, and the comments name the very flags being asserted. A mutation
    that deleted `--expect-revision` from the real command left the explanatory
    comment behind and the naive check stayed green — caught by mutation-testing
    this suite, which is exactly what that exercise is for."""
    out = []
    for step in job.get("steps") or []:
        for line in str(step.get("run", "")).splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                out.append(stripped)
    return "\n".join(out)


def test_voice_gate_binds_evidence_to_the_pr_head():
    """Freshness + status do not bind an artifact to the code under review. The
    self-hosted assertion must pass the PR head sha so an artifact produced for
    `main` — or any other commit — cannot clear this PR."""
    job = _load("voice-gate.yml")["jobs"]["replay-evidence"]
    run = _executed_shell(job)
    assert "--expect-revision" in run, run
    env = {}
    for s in job["steps"]:
        env.update(s.get("env") or {})
    assert "pull_request.head.sha" in str(env.get("HEAD_SHA", "")), env


def test_voice_gate_reuse_reads_pr_objects_as_data_only():
    """Evidence reuse (2026-11-11) makes the self-hosted job FETCH the PR head's and the
    probed commit's git objects. That is only safe while they stay DATA: every git command
    in this workflow is a fetch into the private refs/voice-gate/ namespace (no tags, no
    FETCH_HEAD), nothing checks out / merges / resets / builds them, the probed sha comes
    only from the checker's validated --print-artifact-commit, and the assertion that
    consumes them is the BASE checker with --allow-reuse beside --expect-revision."""
    spec = _load("voice-gate.yml")
    shell = "\n".join(_executed_shell(job) for job in spec["jobs"].values())
    git_cmds = re.findall(r"(?<![-\w])git\s+(?:-C\s+\S+\s+)?([a-z-]+)", shell)
    assert git_cmds and set(git_cmds) == {"fetch"}, git_cmds
    joined = shell.replace("\\\n", " ")
    fetches = re.findall(r"git fetch[^\n|]*", joined)
    assert len(fetches) == 2, fetches
    for f in fetches:
        assert "--no-tags" in f and "--no-write-fetch-head" in f and ":refs/voice-gate/" in f, f
    for banned in ("checkout ", "switch ", "worktree", "reset ", "merge ", "npm ", "pip ", "make "):
        assert not re.search(rf"(?<![-\w]){re.escape(banned)}", joined), banned
    assert 'probed="$(python3 scripts/maintenance/voice_gate_check.py --print-artifact-commit)"' in joined
    evidence = _executed_shell(spec["jobs"]["replay-evidence"])
    assert re.search(r'--expect-revision "\$\{HEAD_SHA\}" --allow-reuse', evidence), evidence


def test_voice_gate_consumes_the_pr_as_data_not_code():
    """The changed-file list comes from the API, not from running git over a
    checkout of the PR. Reading a filename can do nothing."""
    run = _executed_shell(_load("voice-gate.yml")["jobs"]["scope"])
    assert "--changed-files-from" in run, run
    assert "/files" in run, run
    # The classifier that RUNS must be the one from the base checkout, never a
    # path that could resolve into PR-controlled content.
    assert "scripts/maintenance/voice_gate_check.py" in run, run


def test_pr_files_jq_filter_surfaces_rename_source_paths():
    """FIX: `.filename` alone reports only a rename's DESTINATION path — the
    API's `.previous_filename` (the source) was being discarded. Renaming a
    gated voice file (e.g. services/zoe-data/fast_tiers.py) to a non-matching
    path would then silently classify as no voice-path change. The `--jq`
    filter that builds changed-files.txt must emit BOTH names for a rename, and
    this asserts it against a real `jq`, not just a substring in the YAML."""
    jq = shutil.which("jq")
    if not jq:
        pytest.skip("jq not available in this environment")
    run = _executed_shell(_load("voice-gate.yml")["jobs"]["scope"])
    m = re.search(r"--jq '([^']*)'", run)
    assert m, f"no --jq filter found in the scope job's changed-file fetch: {run}"
    filt = m.group(1)
    assert "previous_filename" in filt, (
        f"the jq filter drops previous_filename, the rename-evasion bug: {filt!r}")

    sample = [
        {"filename": "services/zoe-data/renamed_away.py",
         "previous_filename": "services/zoe-data/fast_tiers.py", "status": "renamed"},
        {"filename": "docs/PLANS.md", "status": "modified"},
    ]
    proc = subprocess.run([jq, "-r", filt], input=json.dumps(sample),
                          capture_output=True, text=True, check=True)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert "services/zoe-data/fast_tiers.py" in lines, (
        f"renamed-away voice file's OLD path missing from jq output: {lines}")
    assert "services/zoe-data/renamed_away.py" in lines, lines
    assert "docs/PLANS.md" in lines, lines


def test_checks_write_is_never_granted_at_workflow_level():
    """`checks: write` is the capability to SATISFY the merge gate, so it is scoped
    to the single job that publishes, never to a whole workflow.

    A workflow-level grant hands the write-capable token to every job in the file —
    including `replay-evidence`, which runs on the Jetson. A long-lived production
    box holding a token that can satisfy branch protection is a standing risk that
    job has no use for: it reads one JSON file."""
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        spec = yaml.safe_load(wf.read_text())
        top = spec.get("permissions") or {}
        assert not (isinstance(top, dict) and top.get("checks") == "write"), (
            f"{wf.name} grants checks:write at WORKFLOW level — every job in the file "
            "inherits it. Move it to the one job that publishes.")


def test_voice_gate_checks_write_is_scoped_to_the_verdict_job_only():
    """Pinned by job. `verdict` publishes the context; nothing else may be able to."""
    jobs = _load("voice-gate.yml")["jobs"]
    holders = [j for j, cfg in jobs.items()
               if (cfg.get("permissions") or {}).get("checks") == "write"]
    assert holders == ["verdict"], f"checks:write must be verdict-only, got {holders}"
    evidence = jobs["replay-evidence"]["permissions"]
    assert evidence.get("checks") is None, (
        "the SELF-HOSTED job must never hold checks:write — it runs on the Jetson")
    assert set(evidence) == {"contents"} and evidence["contents"] == "read", (
        f"replay-evidence must be read-only, got {evidence}")
    # Every job declares its own block: a job-level `permissions:` REPLACES the
    # workflow default wholesale, so an undeclared job silently inherits.
    for job_id, cfg in jobs.items():
        assert "permissions" in cfg, f"{job_id} does not declare its own permissions"


def test_checks_write_is_held_by_exactly_the_two_workflows_that_need_it():
    """`checks: write` is the capability to publish — or silently SATISFY — a check
    of any name. It is the single most dangerous permission in this repo, so the
    holder list is pinned by name.

    Exactly two may hold it, for different reasons:
      * `voice-gate.yml` publishes its own INFORMATIONAL `voice-gate` check (a
        pull_request_target run is associated with the base commit, so the check
        has to be published against the PR head explicitly);
      * `break-glass.yml` publishes substitute REQUIRED contexts during an outage.

    Both are `pull_request_target`, i.e. their definitions come from the base ref
    and a PR cannot rewrite them. That pairing is the point: a workflow holding
    this permission must not be one a PR can author — for break-glass because it
    could otherwise satisfy the merge gate, and for voice-gate because a verdict a
    PR can rewrite to `success` is worse than no verdict at all."""
    holders = {}
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        spec = yaml.safe_load(wf.read_text())
        # JOB level — the workflow level is asserted empty of it separately, so
        # scanning only the top would now match nothing and pass vacuously.
        for cfg in (spec.get("jobs") or {}).values():
            if ((cfg.get("permissions") or {}).get("checks") == "write"):
                holders[wf.name] = spec
    assert sorted(holders) == ["break-glass.yml", "voice-gate.yml"], (
        f"unexpected workflows holding checks:write: {sorted(holders)}")
    for name, spec in holders.items():
        assert "pull_request_target" in _on(spec), (
            f"{name} can publish a required context but is not pull_request_target — a "
            "PR could supply its definition and publish its own green context")
        assert "pull_request" not in _on(spec), (
            f"{name} also triggers on `pull_request`, which runs a PR-authored copy of a "
            "workflow that can publish required contexts")


def test_break_glass_is_admin_only_and_audited():
    """The break-glass exists so a required-check OUTAGE cannot permanently freeze
    a solo-owner repo. Its safety is entirely in these properties, so pin them."""
    src = (WORKFLOWS / "break-glass.yml").read_text()
    # Admin, verified against the API — applying a label needs only `write`.
    assert "getCollaboratorPermissionLevel" in src
    assert "!== 'admin'" in src
    # Single-use: the label is removed so the override cannot become standing.
    assert "removeLabel" in src
    # Permanent audit trail.
    assert "createComment" in src
    assert "BREAK-GLASS" in src
    # It must not run on every label — only its own.
    spec = _load("break-glass.yml")
    assert "break-glass" in str(spec["jobs"]["break-glass"]["if"])
    # pull_request_target: the privileged definition comes from the BASE branch, so
    # a PR cannot rewrite the override workflow in its own head commit.
    assert "pull_request_target" in _on(spec)


def test_break_glass_covers_exactly_the_required_contexts():
    """Its context list is hardcoded (reading branch protection needs an admin
    token it deliberately lacks). Drift means either an uncoverable stuck check —
    the freeze it exists to prevent — or an override of something not required."""
    src = (WORKFLOWS / "break-glass.yml").read_text()
    line = [ln for ln in src.splitlines() if "const REQUIRED" in ln]
    assert len(line) == 1, line
    for ctx in REQUIRED_CONTEXTS:
        assert f"'{ctx}'" in line[0], f"{ctx} missing from break-glass coverage: {line[0]}"
    assert line[0].count("'") == 2 * len(REQUIRED_CONTEXTS), (
        f"break-glass covers contexts that are not required: {line[0]}")


def test_greptile_is_not_in_the_required_set():
    """The whole point of the re-tiering: a non-deterministic SaaS reviewer is not
    on the required path. If someone re-adds it, this test and the branch-protection
    change have to be argued for together."""
    assert not any("reptile" in c for c in REQUIRED_CONTEXTS), REQUIRED_CONTEXTS


# --- hang bounds -------------------------------------------------------------
# GitHub's default job timeout is 6 h. On 2026-10-27 `validate` hung ~4 h on #2110
# and ~6 h on #2141 (real deadlocks in the PRs) with nothing alerting. A timeout
# turns a hang into a FAILED job, which IS a conclusion, so the "required context
# must always report" rule above still holds.

def _pytest_steps(job: dict):
    for step in job.get("steps", []):
        code = "\n".join(
            ln for ln in (step.get("run", "") or "").splitlines() if not ln.lstrip().startswith("#")
        )
        if re.search(r"\bpytest\b", code):
            yield step


def test_every_pytest_step_in_validate_has_a_timeout_and_hang_dump():
    jobs = _load("validate.yml")["jobs"]
    seen = 0
    for jname, job in jobs.items():
        for step in _pytest_steps(job):
            seen += 1
            where = f"{jname}: {step.get('name')}"
            tm = step.get("timeout-minutes")
            assert isinstance(tm, int) and 0 < tm <= 60, f"{where}: needs a sane step timeout-minutes, got {tm!r}"
            if jname in _COLLECT_ONLY:
                assert "--collect-only" in step["run"], where
                continue
            m = re.search(r"faulthandler_timeout=(\d+)", step["run"])
            assert m, f"{where}: pytest must pass -o faulthandler_timeout so a hang dumps its stack"
            assert int(m.group(1)) < tm * 60, f"{where}: faulthandler must fire before the step is killed"
    assert seen >= 7, f"expected the known pytest lanes, found {seen}"


def test_every_validate_workflow_job_has_a_job_timeout_above_its_step_sum():
    for jname, job in _load("validate.yml")["jobs"].items():
        jt = job.get("timeout-minutes")
        assert isinstance(jt, int) and 0 < jt <= 120, f"{jname}: needs job-level timeout-minutes, got {jt!r}"
        total = sum(s.get("timeout-minutes", 0) for s in _pytest_steps(job))
        assert jt > total, f"{jname}: job timeout {jt} must exceed the pytest step timeouts ({total})"
    for ctx in REQUIRED_CONTEXTS:
        assert "timeout-minutes" in _load("validate.yml")["jobs"][ctx]


# Exact budgets. Re-cut 2026-11-10 when the gate was sharded: a zoe-data shard (1/4 of a lane that took
# 18-26 min serially) and a tests/unit shard (1/2 of 10-13 min) are each expected at ~6-8 min, so 25 min per
# shard step is >= 3x; the py312 lane has the same four shards and the same budget (2027-01-02: unsharded it had grown to
# 35-41 min against a 40 min step and timed out on most runs). Loosening one is a
# deliberate edit to this table (floor: >= 2x p90, so a slow runner never turns a healthy lane red;
# ceiling: well under GitHub's 6 h default).
_STEP_BUDGET_MIN = {
    ("zoe-data-shard", "Lane — zoe-data (ci_safe) shard"): 25,
    ("unit-shard", "Lane — tests/unit (ci_safe) shard"): 25,
    ("checks", "Lane — Home Assistant MCP bridge"): 5,
    ("zoe-auth", "Lane — zoe-auth (full)"): 5,
    ("checks", "People MemPalace integration cleanup"): 5,
    ("checks", "People graph invariants on CI PostgreSQL"): 5,
    ("checks", "Panel action queue rules on CI PostgreSQL"): 5,
    ("collect", "Collect — zoe-data (ci_safe), full selection"): 5,
    ("collect", "Collect — tests/unit (ci_safe), full selection"): 5,
    ("zoe-data-py312-shard", "Lane — zoe-data (ci_safe) on Python 3.12 shard"): 25,
    ("zoe-data-py312", "Collect — zoe-data (ci_safe) on Python 3.12, full selection"): 5,
}
_JOB_BUDGET_MIN = {"changes": 5, "checks": 30, "zoe-auth": 15, "zoe-data-shard": 35, "unit-shard": 35, "collect": 15, "validate": 10,
                   "zoe-data-py312-shard": 35, "zoe-data-py312": 15, "deps-resolvable": 15, "secret-scan": 10}
# Jobs whose pytest steps only COLLECT (--collect-only) never run a test, so they need no per-test hang dump.
_COLLECT_ONLY = {"collect", "zoe-data-py312"}


_PER_TEST_HANG_S = 300   # no ci_safe test legitimately runs 5 minutes


def test_lane_timeout_budgets_are_pinned_exactly():
    jobs = _load("validate.yml")["jobs"]
    assert set(jobs) == set(_JOB_BUDGET_MIN), "new job in validate.yml: give it a budget here"
    for jname, want in _JOB_BUDGET_MIN.items():
        assert jobs[jname].get("timeout-minutes") == want, jname
    for (jname, sname), want in _STEP_BUDGET_MIN.items():
        step = next(s for s in jobs[jname]["steps"] if s.get("name") == sname)
        assert step.get("timeout-minutes") == want, (jname, sname)
        if jname in _COLLECT_ONLY:
            continue
        # faulthandler_timeout is PER TEST (pytest restarts the timer for every test), so it is a short per-test hang budget, not the step
        # budget: a test hanging late in a 24-min lane must still dump its stack well before the step is killed.
        assert f"faulthandler_timeout={min(_PER_TEST_HANG_S, want * 60 - 60)}" in step["run"], (jname, sname)
    found = {(j, s["name"]) for j, job in jobs.items() for s in _pytest_steps(job)}
    assert found == set(_STEP_BUDGET_MIN), found ^ set(_STEP_BUDGET_MIN)


# --- the sharded gate (2026-11-10) -------------------------------------------
# The lanes run as parallel jobs and the REQUIRED context is an aggregator job named `validate`. The classic
# ways an aggregator turns a red shard green — or never reports — are each pinned here.

_INFORMATIONAL = {"zoe-data-py312-shard", "zoe-data-py312", "deps-resolvable", "secret-scan"}
_GATE_NEEDS = ("changes", "checks", "zoe-auth", "zoe-data-shard", "unit-shard", "collect")


def _validate_jobs() -> dict:
    return _load("validate.yml")["jobs"]


def test_validate_is_an_always_running_aggregator_over_every_gate_job():
    jobs = _validate_jobs()
    agg = jobs["validate"]
    assert agg.get("name", "validate") == "validate" and "strategy" not in agg, "the required check would be renamed"
    # Without always() a failed/cancelled/skipped need SKIPS the aggregator: a skipped required check counts as
    # passing in branch protection, and on some paths the context never reports at all.
    assert str(agg["if"]).replace(" ", "") == "${{always()}}", agg.get("if")
    gate = {j for j in jobs if j not in _INFORMATIONAL and j != "validate"}
    assert set(agg["needs"]) == gate == set(_GATE_NEEDS), (
        f"validate must need EVERY gate job: needs={sorted(agg['needs'])}, gate={sorted(gate)}")
    for j in gate | {"validate"}:
        assert not jobs[j].get("continue-on-error"), j
        assert not any(s.get("continue-on-error") for s in jobs[j]["steps"]), j


def test_no_shard_check_name_collides_with_a_required_context():
    """A matrix instance publishes `<name>` with the matrix value substituted. None may be named like a required
    context, or a shard could satisfy (or shadow) the gate by name."""
    for jid, job in _validate_jobs().items():
        if jid == "validate" or "strategy" not in job:
            continue
        for g in job["strategy"]["matrix"]["group"]:
            name = str(job.get("name", jid)).replace("${{ matrix.group }}", str(g))
            assert name not in REQUIRED_CONTEXTS, name


def _verdict_script() -> str:
    import textwrap

    step = _validate_jobs()["validate"]["steps"][-1]
    assert "always()" in str(step.get("if")), "the verdict step must run even after a failed verification step"
    assert "toJSON(needs)" in str(step["env"]["NEEDS_JSON"])
    m = re.search(r"python3 - <<'PY'\n(.*?)\n\s*PY\s*$", step["run"], re.S)
    assert m, step["run"][:300]
    return textwrap.dedent(m.group(1))


def _verdict(needs: dict) -> int:
    import os
    import sys

    env = dict(os.environ, NEEDS_JSON=json.dumps(needs))
    return subprocess.run([sys.executable, "-c", _verdict_script()], env=env,
                          capture_output=True, text=True).returncode


def test_the_verdict_passes_only_when_every_need_succeeded():
    """BEHAVIOURAL: run the aggregator's real verdict script against simulated `needs` contexts."""
    ok = {j: {"result": "success", "outputs": {}} for j in _GATE_NEEDS}
    assert _verdict(ok) == 0
    for j in _GATE_NEEDS:
        for bad in ("failure", "cancelled", "skipped", ""):
            needs = json.loads(json.dumps(ok))
            needs[j]["result"] = bad
            assert _verdict(needs) == 1, (j, bad)
    # a dropped need and a foreign need both fail closed
    assert _verdict({j: v for j, v in ok.items() if j != "unit-shard"}) == 1
    assert _verdict(dict(ok, extra={"result": "success"})) == 1
    assert _verdict({}) == 1


def test_the_verdict_names_exactly_the_jobs_the_aggregator_needs():
    """The script's expected set and the job's `needs:` must be the same list, or one can drift silently."""
    m = re.search(r"expected = \{([^}]*)\}", _verdict_script())
    assert m
    assert set(re.findall(r'"([^"]+)"', m.group(1))) == set(_validate_jobs()["validate"]["needs"])


def test_the_postgres_steps_fail_on_any_skipped_test():
    """ZOE_REQUIRE_PG_TESTS only turns a missing database / driver into a failure; a test skipped for any other reason would
    leave the step green with nothing proven. Both real-PostgreSQL steps fail the step when pytest reports a skip."""
    steps = {s.get("name"): s for s in _load("validate.yml")["jobs"]["checks"]["steps"]}
    for name in ("People graph invariants on CI PostgreSQL", "Panel action queue rules on CI PostgreSQL"):
        run = steps[name]["run"]
        assert steps[name]["env"]["ZOE_REQUIRE_PG_TESTS"] == "1", name
        assert "-rs" in run and "| tee /tmp/" in run and "rc=${PIPESTATUS[0]}" in run, name
        assert 'grep -Eq "[0-9]+ skipped"' in run and "exit 1" in run and 'exit "$rc"' in run, name
