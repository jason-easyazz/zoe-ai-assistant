"""`.github/workflows/close-replaced.yml`: merging a PR closes the open PRs its body says it replaces - and ONLY those.

Like the greptile-gate tests, these EXECUTE the real embedded `actions/github-script` body against a stubbed GitHub API. The
failure being pinned: the old matcher took "replaces #N" anywhere, so "does not replace #123", a quoted line or a code sample
could close an unrelated PR when the merge landed. Invented numbers only."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.ci_safe]
node = shutil.which("node")
if not node and os.environ.get("CI"):
    raise RuntimeError("node is required in CI for the close-replaced workflow tests")
pytestmark.append(pytest.mark.skipif(not node, reason="node not available (non-CI)"))

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "close-replaced.yml"


def _script() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["close-replaced"]["steps"]
    one = [st for st in steps if "github-script" in str(st.get("uses", ""))]
    assert len(one) == 1
    return one[0]["with"]["script"]


HARNESS = textwrap.dedent("""
    const SRC = require('fs').readFileSync(process.argv[2], 'utf8');
    const O = JSON.parse(process.argv[3]);
    const closed = [];
    const context = { repo: { owner: 'o', repo: 'r' }, payload: { pull_request: { number: 900, body: O.body } } };
    const github = { rest: {
      pulls: {
        get: async ({ pull_number }) => {
          const t = O.targets[String(pull_number)];
          if (!t) throw new Error('Not Found');
          return { data: { state: t.state || 'open', head: { repo: t.fork ? { full_name: 'x/r' } : { full_name: 'o/r' } } } };
        },
        update: async ({ pull_number }) => { closed.push(pull_number); return {}; },
      },
      issues: { createComment: async () => ({}) },
    } };
    const core = { info() {}, warning() {} };
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
    new AsyncFunction('github', 'context', 'core', SRC)(github, context, core)
      .then(() => console.log(JSON.stringify(closed.sort((a, b) => a - b))));
""")

TARGETS = {str(n): {} for n in (5, 6, 7, 8, 123)}


def run(body: str, targets=None) -> list[int]:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "script.js").write_text(_script())
        (Path(d) / "harness.js").write_text(HARNESS)
        r = subprocess.run([node, str(Path(d) / "harness.js"), str(Path(d) / "script.js"),
                            json.dumps({"body": body, "targets": targets or TARGETS})],
                           capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_control_a_line_that_starts_with_replaces_closes_that_pr():
    assert run("Some summary.\n\nReplaces #5\n") == [5]
    assert run("supersedes #6, #7 and #8") == [6, 7, 8]
    assert run("- Replaces #5") == [5]


@pytest.mark.parametrize("body", [
    "This does not replace #123 at all.",
    "We never replaces #123.",
    "Replaces #123 is NOT what this does.",
    "> Replaces #123 (a quote of the old PR)",
    "Use `Replaces #123` in the body to close one.",
    "Replaces `not` #123",                       # inline code between the word and the number is not a declaration
    "Replaces `x`#123",
    "- Supersedes ``a`` #123",
    "```\nReplaces #123\n```",
    "~~~md\nReplaces #123\n~~~",
    "It replaces #123 in some sense, said the author.",
    "see PR text: replaces #123",
])
def test_mentions_that_are_not_a_declaration_close_nothing(body):
    assert run(body) == []


def test_text_after_a_closed_fence_counts_again():
    assert run("```\nReplaces #123\n```\nReplaces #5") == [5]


def test_only_open_pull_requests_of_this_repository_are_closed():
    targets = {"5": {"state": "closed"}, "6": {"fork": True}, "7": {}}
    assert run("Replaces #5\nReplaces #6\nReplaces #7\nReplaces #99", targets) == [7]    # closed, fork, open, missing


def test_a_pr_never_closes_itself():
    assert run("Replaces #900\nReplaces #5") == [5]
