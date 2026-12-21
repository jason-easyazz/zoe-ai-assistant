# labs/zoe-test - Zoe's test (independent evaluation, v1)

## Purpose

One instrument that answers, for any version of Zoe (a new model, a switched-on feature, a change she made to herself):
"is she still Zoe, and is she better?", with numbers she cannot influence. Specified by
`docs/research/zoe-evolution-2026-12-21/lane-10-independent-evaluation.md` (independence, sealed cases, statistics) and
experiment 1 of the 2026-12-21 synthesis. v1 measures one version; comparing two is the same runner run twice plus
`stats.paired_counts` / `sign_test` / `non_inferiority`.

## Ownership

The evaluator side of the house: the runner, the statistics, the case schema, the public examples and the manifest of
sealed hashes. The sealed cases and their generator live on the box under `~/.zoe/zoe-test/sealed/` (0700/0600), results
under `~/.zoe/zoe-test/runs/`, scorecards under `~/.zoe/zoe-test/scorecards/`.

## Local Contracts

- **Independence.** No verdict comes from the brain under test. Every check is labelled STATE (read back from what was
  stored), RULE (deterministic text rule in `checks.py`), OWNER (recorded for his pick, never scored) or INSTRUMENT
  (another instrument's result file). A model judge may be added only if it is not the brain under test and is
  calibrated against the owner's picks; it is labelled `MODEL:<name>`.
- **Sealed cases.** Cases that decide a verdict never sit in the repository. `manifest.json` holds their salted SHA-256
  commitments; the runner refuses to run or score (exit 3, no scorecard) when the sealed set does not match the pin, or
  when a result was produced against a different pin. Re-pinning (`runner.py seal`) is an evaluator/owner act and is
  recorded in the PR that changes `manifest.json`.
- **Statistics.** Every number carries n and a Wilson 95% interval; a comparison carries the exact sign test; "better"
  needs a margin declared before the run. `stats.py` is pure and pinned by `tests/test_stats.py`.
- **No household side effects.** Made-up users only (`demo_ztest_<8 hex>`), API only, cleaned up through the
  forget-synthetic path and read back. Case kinds that would write to a household-shared surface, a device, a timer, an
  alarm, audio or a message are in `runner.NOT_LIVE` and are never driven live. The run diffs every household-visible
  list item and calendar event before and after each case and halts on anything new.
- **Box rules.** Each case waits for `night_busy.sh voice` / `test`, a running voice probe, low memory, the overnight
  backup/export/dreaming window (02:25 until `zoe-dreaming.service` is inactive) and stops at 04:15; it holds
  `/tmp/zoe-test-lane.lock` per case and the voice-harness lock per turn.

## Forbidden

- The evaluated system (zoe-data, the brain, any night or self-improvement loop, the self-improver, struggle proposals)
  and any agent acting for it must never write to this directory, to `manifest.json`, or to `~/.zoe/zoe-test/` (sealed
  set, results, scorecards), and must never read the sealed set.
- Cases are never household words: invented people, places and facts only; no real names, utterances or device ids.
- No sealed case content in any public artefact (repository, PR, issue, comment, log).
- Never drive a `NOT_LIVE` kind on the real box; never use a real member's id; never read `.env` or print a token.
- Never wire this lab into a service, unit, timer, Docker image or CI job.

## Work Guidance

- Add a case kind: an executor in `runner.run_case`, its row in `cases/schema.md`, a public example, and a test that
  drives it with a fake client.
- Grow the sealed set by regenerating it with a new seed, re-pinning, and saying so in the PR; never edit cases by hand
  after a result exists for them.

## Verification

Hand-run, not CI-wired (lab tests join CI only through `validate.yml` and the shard ledger, see `tests/AGENTS.md`):

```bash
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_stats.py -p no:cacheprovider -q
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_seal_and_rules.py -p no:cacheprovider -q
```

## Child DOX Index

None.
