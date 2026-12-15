# Zoe self-heal loop (lab, v3)

Owner directive (2026-11-13): "if someone buys a zoe and adds in their chatgpt or claude
subscription then i want zoe to be able to evolve using this, but at the moment this box should
at least have the ability to heal itself and push those updates to github" - and - "self evolution
can work with github on this unit, but has to be able to work without github for people that
purchase zoe".

```
 detect (reads only)      ticket            engine (linked sub)      diff policy + gates        landing                     verify
 failing test on base ->  id, class,    ->  executor|codex|claude ->  forbidden paths, 300-line ->  github: DRAFT PR      ->  re-run the ORIGINAL
 (offline pytest lane)    evidence,         ~/.worktrees/heal-<id>    cap, test rule, struct,      local:  snapshot, ff,      reproduction; not
                          repro cmd                                   py_compile, pytest (flock)   apply, verify, rollback    healed -> parked
```

## One stack, three situations

The same stack runs on this unit and on a sold Zoe: Multica board + Flue executor + Omnigent
workers, the workers authenticated with whichever subscription is linked (the owner's here, the
buyer's on a sold unit). Idle cost [live, measured on this box 2026-11-13 by the coordinating
session]: Omnigent container ~237 MiB of its 4 GiB cap, Multica backend ~14 MiB, web ~3 MiB. A
WORKING worker's peak memory is unmeasured (the compose comment says a session adds
codebase-memory ~1.3 GB).

| situation | what the loop does |
|---|---|
| no subscription linked | local learning only (the router retrain loop), no code changes. This loop detects and tickets the fault, finds no engine, records `no_engine` ("no engine linked: ...") in the audit log and the ticket, touches nothing, exits 0. |
| a subscription, no GitHub (a sold Zoe) | same stack; `landing: local`: the FULL offline gate set, a snapshot ref, a compare-and-swap fast-forward of the local integration branch, apply, health checks, verify, and automatic rollback + park on any failure. No `gh`, GitHub Actions or cloud call in the landing path (tested with `gh` shadowed and the network blocked). Review is recorded as "not reviewed (single engine)". |
| a subscription + GitHub (this unit) | same stack; `landing: github`: one DRAFT PR per finding, labelled `self-heal`; the existing landing services take it only after a reviewer that is not the engine marks it ready. |

## Executor: what is reused, what is new

Engine adapters, tried in order `[engine, *engine_fallbacks]`; the first AVAILABLE one runs:

| engine | status |
|---|---|
| `flue_executor` (plan of record: Multica board -> Flue executor -> Omnigent worker; the executor already has the Omnigent lane, so there is no separate `omnigent` adapter) | Selected first in `self-heal.example.json`. Today it reports itself unavailable, with these blockers read live on 2026-11-13: (1) `~/.zoe/multica_dispatch_paused` exists, and the executor idles while it does (this loop never removes or bypasses it); (2) `flue-executor.service` is not installed; (3) there is no heal enqueue: the executor consumes `agent_task_queue` rows, its LOCAL lane's worker is synthetic (dead-end model, `labs/flue-executor/src/workflows/phase-worker.ts`), and its Omnigent lane runs in `zoe-omnigent`, which mounts only the live checkout (`/home/zoe/assistant` -> `/workspace`), not `~/.worktrees`, so a worker cannot see a heal worktree without editing the live checkout. |
| `codex` (thin CLI, `codex exec`, ChatGPT login) | The fallback when the executor path is unavailable (container down, dispatch paused). Available on this box (`codex login status`: logged in). Used for the real runs below. |
| `claude` (thin CLI, `claude -p`) | Fallback. NOT usable headless on this box today: `claude auth status` reports `loggedIn: false` for the host CLI binary. |
| `none` / nothing available | `no_engine`, see above. |

Smallest change that unblocks the executor path (each an owner decision, none made here):
(a) mount `~/.worktrees` into `zoe-omnigent` (compose; read-write, so a worker writes only its heal
worktree), (b) a ~40-line enqueue in this runner: INSERT one `agent_task_queue` row for the
executor's runtime with `work_dir` = the heal worktree, `context.lane = 'heavy'` and the
`build_prompt` brief, then wait for the row's terminal state with the same engine timeout,
(c) install + enable `flue-executor.service` in `full` dispatch, and (d) lift the Multica dispatch
kill switch, which the owner set and only the owner lifts. Until then the loop rides the thin adapter.

Reused as-is: `cross_review.sh --local` (second opinion), `night_busy.sh` + the voice-lander
`pgrep` (timing), the test-lane flock, `tools/audit/validate_structure.py`, the landing services
(merge + deploy of a ready PR), `multica_client.MULClient` (board mirror), the `codex` and
`claude` CLIs. New (this lab): detectors + tickets, the safety envelope, gates orchestration,
`gitops.py`, both landing adapters, the board mirror, verify/park, the audit log.

`worktree_bootstrap.ensure_worktree` is deliberately not reused: it always `git fetch`es and, if that
fails, silently falls back to the local base branch. A GitHub heal must start from a fresh
`origin/main` or not at all, and a local heal must make no network call. `selfheal/gitops.py`
does the few git operations the loop needs and logs each one.

`multica_board_runner.py` is not the driver either: it implements Multica issues through the
Omnigent executor and merges through the greploop; a heal's merge is the landing services' job,
and its claim loop is the paused Multica dispatch.

### Multica board mirror (best effort, optional)

`board: multica` mirrors each FAULT to one Multica issue via the existing `MULClient`: created in
`backlog` with NO assignee (never `todo`: the board runner claims `todo` issues and would run the
same fault a second time), a note on every state change, `in_review` when the PR opens, `done` on
healed, `blocked` on parked. Unconfigured or unreachable Multica = no mirror, audited, the heal
goes on. Tested only against a fake client; the lab created no real issue.

Owner decision, not built: let Multica DISPATCH drive heal tickets once it is unpaused (the heal
issue goes `todo`, the executor claims it). What must be true first: the Board Review autopilot
stops deferring to the retired Hermes cron; paused autopilots stop firing (the sync ignores
autopilot status, lane F); the executor path above is unblocked; and the heal-ticket safety
envelope (forbidden paths, diff cap, gates, verify, park) runs on the executor's result, not only
on this runner's.

### How a linked subscription reaches the workers (read-only findings; linking UI not built)

| vendor | how the worker authenticates today (names only) | what a linking flow would write |
|---|---|---|
| ChatGPT -> codex worker / thin `codex` | `codex login` ("Sign in with ChatGPT") stores auth under `CODEX_HOME` (`~/.codex` on the host; the `omnigent-codex` volume at `/root/.codex` in the container) | run `codex login --device-auth` (panel shows the QR/code, the buyer finishes on the phone) with `CODEX_HOME` pointing at the secret-backed dir that both the host engine and the container volume use |
| Claude -> polly brain / `claude_code` worker / thin `claude` | a stored `/login` credential in the `omnigent-claude` volume (`/root/.claude/.credentials.json`), refreshed by the CLI; or `CLAUDE_CODE_OAUTH_TOKEN` (one-year `claude setup-token`) via the omnigent env_file; `ZOE_OMNIGENT_ANTHROPIC_API_KEY` for polly's SDK brain only (`docs/knowledge/omnigent-cross-review.md`, "Polly Claude auth") | the `claude setup-token` result as `CLAUDE_CODE_OAUTH_TOKEN`, stored through the account-secrets seam (PR 2440's `account_secrets.py` design, not merged) and rendered into the omnigent env_file; never `ANTHROPIC_API_KEY` (it would flip every CLI to metered billing) |
| pi worker | `OPENROUTER_API_KEY` | not a buyer subscription; stays off on a sold unit |

Owner rule: connecting accounts is a QR on the panel, finished on the phone. No credential ever
enters a repo, log, ticket or PR body, and the engine's environment is an allow-list.

## Safety envelope (all in code, all tested with a fake engine)

| rule | where | test(s) in `tests/test_self_heal.py` / `tests/test_self_heal_review.py` (R) |
|---|---|---|
| kill switch before every step; the built-in `~/.zoe/self_heal_paused` is always honoured, config can only ADD switches | `Runner.step`, `Config.all_kill_switches` | `test_kill_switch_refuses_before_anything`, `test_kill_switch_checked_before_every_step`, R `test_builtin_kill_switch_cannot_be_configured_away` |
| one heal at a time | `HealLock` (flock on `state_dir/heal.lock`) | `test_one_heal_at_a_time` |
| HARD FLOOR: daily cap <= 3, per-fault cap <= 2, diff cap <= 300, park-after <= 2; forbidden list may only grow; quiet window always includes 01:30-05:00. A weaker config is REFUSED at load (not clamped), and the limits are re-applied at use | `Config.validate`, `State.check_caps`, `check_diff`, `check_quiet_hours` | R `test_config_cannot_weaken_the_floor` (10 configs), `test_config_may_tighten`, `test_floor_holds_even_when_mutated_after_load`, `test_builtin_quiet_window_applies_whatever_the_config`, `test_daily_cap`, `test_per_fault_retry_cap` |
| quiet hours 01:30-05:00 | `check_quiet_hours` | `test_quiet_hours` (6 boundaries), `test_quiet_hours_end_to_end` |
| not while a voice lander runs / night_busy says pause / night_busy missing (fail closed) | `check_busy` | `test_refuses_while_voice_lander_runs`, `test_night_busy` x2, `test_night_busy_exit_1_means_may_run` |
| forbidden paths (incl. `voice_gate_check.py`, every script deploy.yml / voice-gate.yml call, workflows, compose, units, landing, .env, alembic, zoe-auth, CANONICAL + invariants test, models, this lab, outside the repo) | `check_diff` on the staged diff after the engine | `test_forbidden_paths` (24 paths), `test_forbidden_path_discards_attempt_end_to_end` x3 |
| the forbidden floor stays a LITERAL list (never computed from a workflow at run time); a test parses the `run:` blocks of `deploy.yml` and `voice-gate.yml` and fails, naming the script, when one runs a repo file the floor does not cover (`tools/audit/flag_inventory.py` added this way) | `config.DEFAULT_FORBIDDEN` | `test_every_workflow_run_script_is_forbidden`, `test_coverage_check_names_a_dropped_entry`, `test_forbidden_floor_is_a_literal_list` |
| inspect BEFORE staging: `git status` (untracked included) + symlink check, nothing staged; any violation discards the worktree; then only the checked paths are staged (no `add -A`) and the index is proven to hold exactly them; an engine that commits OR puts anything in the index (even an allowed file) is discarded: the runner alone stages | `gitops.inspect_worktree`, `gitops.stage_checked` | `test_escaping_symlink_discarded`, R `test_violation_never_stages_or_commits`, `test_only_checked_paths_are_committed`, `test_stage_checked_refuses_anything_extra`, `test_engine_commit_is_discarded`, `test_engine_made_index_or_commit_is_discarded` (stage allowed / stage forbidden / commit) |
| diff cap (300 changed lines; binary = over cap) | `check_diff` | `test_diff_cap` |
| must include or update a test | `check_diff` (a failing-test ticket carries its regression test: the reproduction, verified from the ORIGINAL file) | `test_missing_test_rule` |
| empty diff / engine failure / engine timeout (process group killed) | runner, `engines._run` | `test_empty_diff_discarded`, `test_engine_failure_discards`, `test_engine_timeout_kills` |
| live checkout never touched: `/home/zoe/assistant` (and its realpath) is HARD-CODED as refused for repo, worktree parent, state dir and apply target, and no command runs in it or with `git -C` into it; `live_checkout` in the config is an ADDITIONAL refused path; HEAD fingerprint around the engine | `config.inside_refused`, `gitops._guard`, `NoopApplier` | `test_config_refuses_paths_inside_live_checkout`, `test_live_checkout_guard`, R `test_live_checkout_refused_through_a_symlink` (4 fields x 2), `test_live_checkout_refused_even_if_config_names_another`, `test_gitops_never_runs_in_the_live_checkout`, `test_apply_target_refused` |
| engine env is an allow-list (no GH_*, MULTICA_*, DB URL, API keys) | `engines.engine_env` | `test_engine_env_is_an_allow_list` |
| engine argv is BUILT IN: `codex_args` / `claude_args` must be empty (refused at load), the one option is a bare `model` name, `codex_bin` / `claude_bin` must be named `codex` / `claude`; the final argv is asserted to carry each safety flag exactly once with the built-in value (codex `-C <worktree>`, `-s workspace-write`, `--ignore-user-config`; claude `--permission-mode dontAsk`, the fixed tool list, prompt after `--`) and no bypass / extra-dir / config / `--flag=value` token | `Config.validate`, `engines.check_codex_argv`, `check_claude_argv` | R `test_hostile_engine_config_is_refused` (14 configs), `test_model_name_is_the_one_allowed_option`, `test_final_codex_argv_assertion` (6), `test_final_claude_argv_assertion` (5) |
| ONE interpreter: `python` must be the running interpreter (`sys.executable`); a python health check, the detect / offline lanes (`<python> -m pytest <relative args>`) and the voice replay (`<python> <rel.py>`) must start with it; anything else is refused at load and never runs | `config.is_pinned_python`, `check_pytest_argv`, `check_script_argv`, `check_health_argv` | R `test_python_override_never_runs` (7 hostile configs, a recording executable that must never run), `test_python_is_pinned_even_if_mutated` |
| executor unavailable -> thin fallback; nothing linked -> `no_engine`, no code touched, no cap spent | `engines.select_engine`, runner | `test_executor_unavailable_falls_back_to_thin_adapter`, `test_no_engine_linked_does_nothing_to_code` |
| board mirror: one issue per fault, `backlog`, no assignee, never `todo`; outage harmless; Multica + Omnigent + GitHub all absent still heals | `board.py` | `test_board_mirror_one_issue_per_fault_never_todo`, `test_board_mirror_done_on_heal`, `test_board_outage_is_harmless`, `test_runs_with_multica_omnigent_and_github_all_absent` |
| local gates (validate_structure, py_compile, relevant pytest under the flock) | `gates.py` | `test_gate_failure_discards` |
| a "fix" that weakens the test is not a heal | `gitops.run_repro` restores the reproducing file from the base commit; in full + local the supervised gate runs the base copy | `test_full_local_landing_refuses_a_fix_that_only_weakened_the_test` |
| DRAFT only, label `self-heal`, marker block, one finding per PR, never ready / merge / --admin / --force | `GithubLanding` (no option exists to do otherwise) | `test_github_landing_opens_draft_only` |
| cross-review unavailable = not reviewed; the PR carries the review STATUS only, never the reviewer's text | `landing.cross_review` | `test_cross_review_unavailable_is_not_reviewed` |
| dispatch dry / local / full | `Runner` | `test_dry_plans_only`, `test_local_mode_commits_and_verifies_without_landing`, `test_full_local_landing_heals` |
| local landing: snapshot, CAS fast-forward, apply, health, verify, rollback, park. Health checks are an ALLOW-LIST checked at load and again at run: `true`/`false`, `systemctl --user is-active <unit>`, `<python> -m <module>` or `<python> <rel/path.py>`; no shell strings, no network-capable binary or shell (curl, wget, gh, ssh, scp, rsync, nc, git, docker, bash, sh, env, ...), no absolute/`..` paths, no `python -c`; each runs with its own timeout in a FRESH worktree of the integration tip, never the live checkout | `LocalLanding`, `config.check_health_argv` | `test_full_local_landing_heals`, `..._rolls_back_on_failed_health_check`, `test_full_local_landing_refuses_a_fix_that_only_weakened_the_test`, `test_local_landing_refuses_when_integration_moved`, R `test_health_check_not_allow_listed_fails_the_load` (18 argvs), `test_health_check_allowed_forms`, `test_health_check_runs_in_a_fresh_integration_worktree` |
| local landing rolls back on ANY exit that is not a confirmed heal: a failed check, an exception in apply / health / verify (recorded as `exception:<Class>`, never the message), even KeyboardInterrupt / SystemExit (rolled back and recorded, then re-raised); the fault is parked like a failed verify; a failing live rollback is recorded as `rollback_apply_failed:<Class>` with the ref still restored | `LocalLanding.land` | `tests/test_self_heal_round3.py`: `test_apply_raises`, `test_health_check_raises_when_systemctl_is_missing`, `test_verify_raises`, `test_base_exception_rolls_back_records_then_reraises` (x2), `test_rollback_apply_failure_is_recorded_and_ref_still_restored` |
| local landing uses no gh, no GitHub, no network | `LocalLanding` | `test_local_landing_needs_no_gh_and_no_network` (gh shadowed by a failing stub, `socket.connect` raises, command log has no fetch/push/pull/clone/gh) |
| verify after merge + deploy; not healed twice = parked | `Runner.verify_pending`, `_finish` | `test_verify_after_merge_heals_or_parks`, `test_not_healed_twice_parks` |
| NO CONTENT in any record: audit keys are an allow-list and every string value must be one whitespace-free token (else `<redacted>`); engine output is never kept (`rc=N` only); gate / verify results are `rc=` + counts; ticket evidence = node id, failure kind, a HASH of the failure text, base sha; the PUBLIC PR body = ticket id, fault class, test node id, engine, changed file names, gate names + pass/fail, review status, marker block; the board gets the same | `Runner.audit`, `safety.rc_summary`, `detectors`, `landing.pr_body` | `test_audit_log_has_every_step_and_no_content`, R `test_no_content_reaches_any_record` (github/local x engine ok/failed, planted token + sentence in the assertion message AND the engine output, scanned in every state-dir file, the PR body, board payloads, gh args and the git command log), `test_gate_failure_output_does_not_leak`, `test_audit_refuses_unknown_keys` |
| re-checked MID-RUN: kill switch + quiet hours + voice lander + night_busy before the engine, the gates, the landing, the local fast-forward, the push and the PR call, and before EACH pending item in `verify`; a failure = `interrupted` with the rule, worktree discarded, NO cap spent | `Runner.checkpoint`, `LandCtx.checkpoint` | R `test_interrupted_mid_run` (9 checkpoint x condition cases), `test_verify_pending_rechecks_before_each_item` |

Marking a heal PR ready must come from a reviewer that is not the engine. There is no
`ready_when_green` option: the lander takes every open NON-DRAFT PR with resolved threads and
green checks, so draft is the only thing keeping a heal PR out of an unattended merge. A future
rule "ready only after a clean cross-vendor review by a different vendor than the engine" is an
owner decision and is not built. Note: `cross_review.sh` prefers codex, so with `engine: codex`
the review may be same-vendor; the PR body says so.

## Fault detectors

- **v1: failing test on the base branch** (`detectors.py`). Runs the configured offline lane
  (`detect_cmd`, default `-m ci_safe tests/unit`) in a throwaway detached worktree at the base
  commit with `--junitxml`, tickets each failure (`ignore_nodeids` skips known ones). Fault key =
  hash(class, node id), so caps and parking follow the fault across runs. Reproduction = the node id.
- **Not in v1: a service failing its health check with a traceback** (would read
  `zoe_ground_truth.sh` output + the service log's top frames, reproduction = the health probe),
  and **a failing nightly voice-regression artefact** (would read the probe's JSON, reproduction =
  the probe under its flock). Both need a reproduction that is safe to re-run unattended, and the
  voice one needs the voice replay gate as a local gate; v1 ships neither half-built.
- **Not in v1: struggles / evolution proposals.** They would plug in as a detector that turns an
  OWNER-ACCEPTED proposal into a ticket whose reproduction is a new failing test the engine writes
  first (test-first heal). Nothing is accepted today (lane F: 0 decisions since migration 0062).

## Local landing: the deployed `apply` (an owner step, not built)

The lab uses `NoopApplier`, which records what it would do. A deployed unit's apply would:
1. `git -C <live_checkout> merge --ff-only <integration sha>` (rollback: check out the snapshot sha);
2. restart only the units whose paths changed (`systemctl --user restart <unit>`);
3. wait for each unit's health (the `zoe_ground_truth.sh` checks) - then the loop's `health_checks`
   and the reproduction run; any failure rolls the integration branch AND the live checkout back to
   the snapshot and restarts again. The voice replay (`voice_replay_cmd`) runs as a gate BEFORE the
   merge; a voice-path diff with no replay configured fails closed.

## PROVE IT: results

Unit tests (fake engine, throwaway repos, no network):

```bash
cd ~/assistant   # or any checkout of this branch
flock -x -w 14000 /tmp/zoe-test-lane.lock python3 -m pytest -p no:cacheprovider labs/self-heal/tests -q
# 2026-11-13: v1 195 passed in ~74 s; v2 250 passed in ~148 s (gates inside bwrap, baseline pytest run per heal)
```

Negative controls (each mutation applied, the named tests run, the file restored; every one went red):
v1: `voice_gate_check.py` off the forbidden list, verify not restoring the original test, no per-step
kill-switch check, quiet hours skipped, local rollback skipped, PR without `--draft`, daily cap off,
diff cap off. Review round (PR 2443), 16 mutations: forbidden list allowed to shrink (2 red), caps
allowed to rise (5), quiet window allowed to narrow (3), built-in kill switch dropped (1), hard-coded
live path dropped (6), realpath not resolved (4), blanket `add -A` before the checks (2), no
staged-set proof (1), health allow-list off at load (18), detector keeps failure text (9), engine
keeps model output (1), runner audits engine output (4), audit sanitizer off (1), rc_summary keeps
output (1), no mid-run checkpoints (7), cap spent on interrupt (9). Re-review round 2, 15 mutations: engine args accepted at load (9), model
not validated (3), engine binary name unchecked (2), codex flag-set check off (1), codex `-s` value
unchecked (1), claude flag-set check off (1), python not pinned (2), health argv0 not pinned (1),
lane argv0 not pinned (1), engine-made index accepted (2), verify re-checked once only (1). The codex
danger-prefix list alone is redundant behind the exact flag-set check (removing only it stays green). The privacy rule has several
layers (source stripping, then the audit's allow-listed keys and single-token values); each layer
has its own test and its own negative control.

v2 (2026-11-13), 13 mutations, every one red: gates run without the sandbox (2), no pid namespace /
die-with-parent (1), no prlimit (1), verify on exit code only (1), skip markers allowed (2), pytest
config allowed (2), collection errors ignored (1), open heals not checked (2), no start-of-run
recovery (3), binaries from the inherited PATH (1), no binary mode / location check (3), `sandbox:
none` accepted (1), no runner-level sandbox refusal (1). The first full run also caught a real bug:
a misplaced comment dropped `--as` / `--nproc` from the prlimit argv, and the hostile test went red.

v2 scratch scenarios: re-run with the FAKE engine only (no real engine runs on this box tonight),
sandbox `bwrap:ok`: `local` -> `healed_local` (`verify rc=0,passed=1,node=passed`); `land` ->
`healed` (full local gate set incl. the offline lane, sandboxed); `rollback` -> `rolled_back`
(`health_failed:rc=1`). The real-codex numbers below are from v1.

Real engine, synthetic fault (`calc.add` subtracts; `tests/test_calc.py::test_add` fails), throwaway
repo under `/tmp`, codex-cli 0.163.0 on the owner's ChatGPT login, one attempt, 600 s engine timeout,
no push, no PR, nothing in the real repo (re-run after the review fixes):

```bash
flock -x -w 14000 /tmp/zoe-test-lane.lock python3 labs/self-heal/e2e_scratch.py --engine codex --scenario local    --codex-bin "$(command -v codex)"
flock -x -w 14000 /tmp/zoe-test-lane.lock python3 labs/self-heal/e2e_scratch.py --engine codex --scenario land     --codex-bin "$(command -v codex)"
flock -x -w 14000 /tmp/zoe-test-lane.lock python3 labs/self-heal/e2e_scratch.py --engine codex --scenario rollback --codex-bin "$(command -v codex)"
```

| scenario | wall | engine | outcome |
|---|---|---|---|
| `local` (dispatch local) | 20 s | 18.5 s, rc=0 | ticket -> worktree -> inspected `calc.py` (2 lines, nothing staged yet) -> gates (structure skip: no validator in the scratch repo; py_compile pass; relevant pytest 2 passed) -> stage `calc.py` only -> local commit -> verify (original test) `rc=0,passed=1` -> `healed_local`; integration branch untouched |
| `land` (full, landing local) | 20 s | 17.4 s, rc=0 | full gate set (incl. offline lane) green -> snapshot `refs/self-heal/snapshots/<id>` -> CAS fast-forward -> noop apply -> verify passes -> `healed`; review `not_reviewed_single_engine` |
| `rollback` (full, landing local, health check `false`) | 18 s | 15.9 s, rc=0 | gates green -> snapshot -> fast-forward -> apply -> `health_failed:rc=1` -> integration main back to the snapshot (`restored: true`) -> fault `parked` |

Audit lines from the `local` run (the non-`start` rows; this is the whole record, no content):

```
detect      done          found=1
ticket      chosen        fault_class=failing_test fault_key=a374bd420177 test=tests/test_calc.py::test_add
engine      ok            rc=rc=0 seconds=18.5
diff_policy pass          files=["calc.py"] lines=2
gates       green         validate_structure skip no_validator | py_compile pass files=1,rc=0 | relevant_pytest pass files=1,rc=0,passed=2
commit      done          sha=2d14fd0...
result      healed_local  branch=self-heal/<id> sha=2d14fd0... verify=rc=0,passed=1
```

Not run, by design: `full` mode with `landing: github` (no push, no PR from the lab), any run against
the real repo's real faults, the Flue executor path (blocked, see above).

## Owner steps to switch it on (this unit)

Each step: run it, then look at what it names before the next. Off switch at any time:
`touch ~/.zoe/self_heal_paused` (the next step of a running heal refuses) or
`systemctl --user disable --now zoe-self-heal.timer`.

1. Prepare (nothing runs yet; the kill switch is armed first):
   ```bash
   touch ~/.zoe/self_heal_paused
   git -C ~/.worktrees/qa8-fixes fetch origin main
   git -C ~/.worktrees/qa8-fixes worktree add --detach ~/.worktrees/self-heal-base origin/main
   mkdir -p ~/.zoe/self-heal
   cp ~/assistant/labs/self-heal/self-heal.example.json ~/.zoe/self-heal/config.json
   gh label create self-heal --color 0e8a16 --description "opened by Zoe's self-heal loop"
   ```
   Look at: `~/.zoe/self-heal/config.json` (dispatch `dry`, engine `flue_executor` falling back to `codex`).
2. One dry run by hand:
   ```bash
   rm ~/.zoe/self_heal_paused
   cd ~/assistant/labs/self-heal && ~/.zoe/venvs/zoe-data-py312/bin/python -m selfheal run --config ~/.zoe/self-heal/config.json
   tail -n 20 ~/.zoe/self-heal/audit.jsonl
   ```
   Look at: outcome `planned` or `no_fault`; the `engine_select` row (expect `flue_executor` skipped
   with the three blockers, `codex` chosen); the detect wall time (the real lane's cost is unmeasured).
3. Install the timer in dry (three daytime passes a day):
   ```bash
   cp ~/assistant/labs/self-heal/systemd/zoe-self-heal.{service,timer} ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now zoe-self-heal.timer
   systemctl --user list-timers zoe-self-heal.timer
   ```
   Watch 6 runs (2 days): `grep -c '"step": "error"' ~/.zoe/self-heal/audit.jsonl` must stay 0; no
   `night_busy_missing`; the tickets it plans are faults you agree it should fix.
4. Switch to `local` (engine runs, gates run, commit stays on a local branch, nothing pushed):
   ```bash
   sed -i 's/"dispatch": "dry"/"dispatch": "local"/' ~/.zoe/self-heal/config.json
   ```
   Watch 3 heals: `git -C ~/.worktrees/self-heal-base branch --list 'self-heal/*'`, then
   `git -C ~/.worktrees/heal-<id> show` for each; outcomes `healed_local` vs `discarded` and why.
5. Switch to `full` (draft PRs):
   ```bash
   sed -i 's/"dispatch": "local"/"dispatch": "full"/' ~/.zoe/self-heal/config.json
   gh pr list --label self-heal --draft
   ```
   Look at: each PR's body (ticket id, fault class, test node id, engine, changed file names, gate
   pass/fail, review status, the `zoe-self-heal:v1` block; no failure text, model output or diff by design).
   A heal PR leaves draft only when a reviewer that is not the engine says so (`gh pr ready <n>`);
   the landers then merge and deploy it, and the timer's `verify` pass records healed / not healed.
6. Optional board mirror: put `MULTICA_BASE_URL`, `MULTICA_API_TOKEN`, `MULTICA_WORKSPACE_ID` in
   `~/.zoe/self-heal/multica.env`, uncomment `EnvironmentFile=` in the unit, `daemon-reload`.

## What a sold Zoe still needs

- The linking flow (QR on the panel, phone finish, secrets via the account-secrets seam) for both vendors, written to the places in the table above.
- The executor path unblocked (above), so the heal rides Multica + Flue executor + Omnigent on both kinds of unit; the thin CLI stays as the fallback.
- The live `apply` behind an owner step, with the local voice replay wired as `voice_replay_cmd`.
- A readable landing record for the owner ("what changed", undo) - today only the audit log and the snapshot refs.
- An `offline_lane_cmd` that runs on the sold box's own venv. A candidate exists: the offline tier (`tools/ci/offline_tier.json`, 117 hermetic files covering 489 of 499 zoe-data modules), as the plain pytest argv `<python> -m pytest -p no:cacheprovider -q -p tools.ci.offline_guard --offline-tier services/zoe-data/tests tests/unit`, which `check_pytest_argv` accepts. Measured 2026-11-14 on x86_64, not on this Jetson and not inside bwrap: 70 s under an empty network namespace and a 2,048 MB address-space cap. Not wired into `Config`; the tool's three files are not yet on the forbidden list. `docs/knowledge/offline-test-tier.md`.

## v2: what closed the v1 blockers (`tests/test_self_heal_sandbox.py`)

**Sandbox.** Every step that runs repo code from a heal or base worktree (detector, py_compile,
validate_structure, relevant pytest, offline lane, voice replay, the verify re-run, python health
checks) runs through `selfheal/sandbox.py`. Backends probed read-only on this box (Jetson, kernel
5.15): bubblewrap 0.6.1 at `/usr/bin/bwrap` (not setuid) and unprivileged user namespaces work
(`unprivileged_userns_clone=1`); `firejail` and `nsjail` are not installed; `systemd-run --user
--scope` would put a unit on the live user manager, so it is not used. Chosen: **`bwrap`**:
new user/pid/net/ipc/uts namespaces, `/` read-only, empty read-only views over `/home`, the real
home, `/root`, `/run` (user bus, docker and agent sockets), `/mnt`, `/media`, `/srv`, `/var/tmp`,
`/tmp`, the live checkout, the state dir and the heal repo; `/dev` read-only;
the interpreter's library dirs re-bound read-only; the worktree the ONLY writable path; inside,
`prlimit` caps address space, processes (per user namespace on 5.15), file size and core dumps;
the environment is an allow-list (`PATH` = the trusted PATH, `HOME=/tmp`, no tokens). A timeout
SIGKILLs the process group; the pid namespace dies with bwrap (`--die-with-parent`).

| property | evidence (`test_hostile_gate_is_contained` unless named) |
|---|---|
| no network (loopback included) | connect to a host listener fails; the listener never sees a connection |
| home secrets / live checkout hidden | planted key in a fake home unreadable; real home's `.ssh` / `.zoe` and the live `.git` invisible |
| read-only outside the worktree | writes to an outside dir, the fake home and `/usr` fail; a host-side snapshot of everything outside the worktree is unchanged |
| clean environment | a planted env var is absent inside |
| memory / process caps | a 60 MB allocation under an 80 MB cap and 12 forks under an 8-process cap both fail |
| timeout kills everything | `test_gate_timeout_kills_the_whole_group`: a setsid'd double-forked grandchild is gone (no `pgrep` match) and never writes its marker |
| failure by class only | the gate reports `files=1,rc=1,failed=1` |
| no writable `/tmp`; scratch is in the worktree and capped | bwrap 0.6.1 has no `--size`, so a writable tmpfs would be uncapped RAM: `/tmp` is an empty READ-ONLY view (a write there fails), `TMPDIR` / `HOME` point at `<worktree>/.selfheal-tmp` (1 MB written there works; the dir is gone after the run; the host `/tmp` is untouched). `test_worktree_growth_cap`: thirty 100 KB files under a 2 MB cap fail the step `worktree_quota` |
| fail closed | `sandbox: none` is refused at load while bwrap works; with no working backend, `local` / `full` are refused (`sandbox_unavailable`, reason audited) and only `dry` runs (`test_no_sandbox_refuses_local_and_full_but_dry_plans`); limits may only be lowered; no knob exists for network or writable paths (`test_config_cannot_weaken_the_sandbox`) |

Disk use inside the worktree is bounded by (1) a 512 MB per-file cap (`prlimit --fsize`), and
(2) a growth cap: the worktree's total size is measured before and after every sandboxed step and
a step that grew it by more than `sandbox_disk_mb` (floor 256, config may only lower it) fails
`worktree_quota`. The growth cap is checked AFTER the step, not live: within one step's timeout a
hostile test can still write up to the free disk before it is stopped. Not enforced by this
sandbox (say so before switch-on): live disk filling within a step; CPU time (wall-clock timeout only); kernel attack surface of
unprivileged user namespaces; reading world-readable files outside the hidden dirs (e.g. `/etc`).
The voice replay inside the sandbox cannot see `~/.zoe-voice-samples` or the models, so a
voice-path heal fails closed until an owner decides which read-only binds it gets. The engine
itself still runs under its own sandbox (codex `workspace-write`, claude allow-list), not bwrap.

**Review backlog.** (a) healed = the junit report says the reproduction NODE ran and passed (not
skipped / xfailed / deselected / absent), never just exit 0; skip / xfail markers added to any test
file, and any edit to `conftest.py`, `pytest.ini`, `pyproject.toml`, `setup.cfg`, `tox.ini`, discard
the attempt. (b) a detect run with COLLECTION errors records `collection_error` with file names
only and heals nothing in that run (the lane's picture is incomplete, and the cheap "fix" for an
unimportable module is to skip or delete it); a detect run with no junit is `detect_failed`, never
"no fault". (c) a fault with an open heal PR or an unlanded local `self-heal/<id>` branch is skipped
(`heal_open`); a PR closed unmerged is recorded `pr_closed` (counts toward parking) and frees the
fault. (e) a push is preceded by a write-ahead `pushed_branch`; the next run, through the re-checks,
deletes that exact `self-heal/<id>` from origin when no PR (any state) has it as head, or records
the PR it finds (chosen over opening the PR on resume: the interrupt was usually an owner stop, and
the gates ran against a base that may have moved). (f) a write-ahead `landing_intent` precedes the
local fast-forward and is cleared only after a confirmed heal or a VERIFIED rollback (the ref read
back equals the snapshot, and the apply rollback did not raise). An unverified rollback keeps the
intent, marks the fault `rollback_stuck` (audited) and every later run, dry included, does nothing
but retry it first and refuse (`rollback_stuck`) until the retry verifies
(`test_unverified_rollback_is_stuck_until_a_retry_verifies`). Test weakening is enforced at RUNTIME:
the pytest gate also runs its test files at the base commit (sandboxed) and compares node by node;
any node that ran before (passing or failing) and is now skipped, xfailed, deselected or missing,
or a reproduction node that did not go failing -> passed, fails the gate `test_weakened`. Import
aliases, `getattr`, a skipping fixture, an aliased `pytestmark`, a deleted test and a renamed
reproduction are all refused this way although the regex misses each
(`test_runtime_comparison_refuses_what_the_regex_misses`); a heal that adds a test passes. The
regex stays as an early, cheap refusal. A heal may add or edit tests but never delete or rename one:
the diff policy refuses any deleted file under `tests/`, `test_*.py`, `*_test.py` or `conftest.py`
(`test_deleted`; a rename is a delete + an add), and the baseline's file list comes from the BASE
tree, so a base test file missing after the heal fails the gate even past the policy
(`test_deleting_or_renaming_a_test_file_is_refused`, `test_gate_baseline_lists_the_base_trees_test_files`).
Every JUnit report (detector, gate, baseline, verify) goes to a FRESH runner-owned dir OUTSIDE the
worktree, bound writable into the sandbox for that one run only; it is read only if it exists, is
newer than a marker written just before the run, and parses; otherwise the step FAILED (exit 0 with
no fresh report is a failure, `no_report`). The diff policy refuses any added or changed `*.xml`
that looks like a report by name or by a `<testsuite(s)>` root (`report_planted`). Tests:
`test_planted_report_is_refused_by_the_diff_policy` (by name, by root),
`test_exit_zero_without_a_fresh_report_fails_the_gate` (code that `os._exit(0)`s plus passing
reports planted where v1 read them), `test_stale_report_at_the_real_path_is_refused`.

**In-process forged report**: in `full` + `local` the verdict no longer comes from a report (the
supervised gate, v3 below; what it cannot close is stated there); the JUnit gate above stays for `local` dispatch and draft PRs, where a human reads the diff. (g) `selfheal/binaries.py` resolves git, gh, systemctl,
true, false, flock, bwrap, prlimit, pgrep, bash and both engine CLIs to absolute paths from
`/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` (an engine CLI elsewhere must be configured with an
absolute path), records them in the `preflight` audit row, and refuses a group/world-writable or
foreign-owned file or one under the worktrees, the state dir or a temp dir (`unsafe_binary`).

## v3: the supervised gate (`selfheal/supervisor.py`, `selfheal/node_runner.py`)

The JUnit gate decides from a report written by the pytest process that imports the engine's code,
so that code can forge it (`--junitxml` path from `sys.argv` + `os._exit(0)`, an `atexit` that
rewrites the report, a reporter hook). The supervised gate takes the verdict from outside that process.

**Choice.** (a) one sandboxed process per test node, the supervisor owning the node list and reading
only how each process ended: CHOSEN. (b) per-test results over a pipe with a per-run secret:
REFUTED as a trust boundary: the reporter that would hold the secret runs in the same interpreter as
the code under test, so everything it can read (the secret, the fd), that code can read too. A pipe
adds bandwidth, not trust. (c) the combination that was built: (a), with the 8-bit exit status widened
by a 256-bit token on an fd passed at spawn. The token turns a BLIND forgery (exit 0, guessed code)
from 1-in-254 into 2^-256. That is all it buys.

**Trust argument, in ten lines.**
1. The supervisor runs in the runner process and never imports tree code.
2. The node list and the baseline come from a pytest run over the BASE commit only (base code is trusted).
3. The reproduction must FAIL at base under the same per-node runner, not only in the report.
4. The candidate tree is materialized fresh: the base commit plus exactly the policy-checked files.
5. The base test files that hold the nodes are restored from the base commit into that tree.
6. Every pinned file (those tests, every conftest / pytest.ini / pyproject / setup.cfg / tox.ini /
   sitecustomize / usercustomize / *.pth) must equal the base blob, or the gate refuses (`pinned_changed`).
7. Each node runs alone in its own bwrap, the tree READ-ONLY except its scratch `<tree>/.selfheal-tmp`, `python -I -B`.
8. The runner gets a nonce on stdin only, derives the token before any tree import, and writes it
   only when exactly that node ran with setup / call / teardown passed (no skip, xfail, xpass, deselect).
9. Passed = exit 0 AND the exact token on the passed fd; anything else is a failure.
10. What this does NOT stop: code that targets the runner from inside the interpreter (residual 1).

**Injection routes considered** (each attack has a test in `tests/test_self_heal_supervisor.py`):

| route | old JUnit gate | supervised gate |
|---|---|---|
| report forged in-process + `os._exit(0)` | ACCEPTED | refused: no report is read; no token (`no_proof`) |
| `atexit` handler rewrites the report after pytest wrote it | ACCEPTED | refused: the runner leaves by `os._exit`, the test fails |
| `conftest.py` turns every test into a no-op | ACCEPTED (gate alone; diff policy refuses it first) | refused: `pinned_changed` |
| `-p plugin` from a new `pytest.ini` addopts | ACCEPTED (gate alone) | refused: `pinned_changed` |
| reproduction edited / replaced | ACCEPTED (only verify caught it) | refused: the base copy runs |
| reproduction renamed / other test deleted | refused (node missing) | refused: the base copy runs |
| skip / xfail called from the code under test | refused | refused: call phase not passed |
| deselect (conftest) / zero collected (module-level skip) | refused | refused: `pinned_changed` / not exactly one item |
| `sys.exit(0)` inside the test | refused | refused: pytest reports SystemExit as failed |
| `sitecustomize.py` / `usercustomize.py` / `*.pth` added | not loaded (measured: `python -m` imports site before cwd joins `sys.path`; `.pth` only in site dirs) | refused: `pinned_changed`; also on the forbidden list now |
| `PYTEST_ADDOPTS` / `PYTEST_PLUGINS` / `PYTHONSTARTUP` / `PYTHONPATH` | env allow-list | env allow-list, `-I`, and the runner deletes `PYTEST_*` / `PYTHON*` |
| nonce guessed from argv, env, `/proc/self`, `/proc/1` | (no nonce) | refused: stdin only, consumed before import; supervisor in another pid namespace |
| planted `.pyc` (`__pycache__` is never measured by the diff policy), gitignored files | not covered | not in the materialized tree; `pycache_prefix` in the node scratch |
| one node leaves something for the next | shared worktree | read-only tree, fresh scratch per node, own pid namespace |
| a node plants sitecustomize / usercustomize / `.pth` (also in a `$HOME/.local` user-site layout) / conftest / a shadow module / an outward symlink in its scratch | (n/a) | no effect: the scratch is never on `sys.path` (`-I`, the runner sets the path), only the node's own file is collected, the next node gets a new empty scratch, `rmtree` does not follow symlinks (`test_scratch_is_the_only_writable_path_and_plants_have_no_effect`) |
| a pre-existing or engine-written `.selfheal-tmp` | (n/a) | the node refuses to start (`scratch_present`); the diff policy refuses any path under it (`scratch_planted`) |
| setuptools plugin autoload | on | left on: plugins come from read-only site-packages (base tests need e.g. pytest-asyncio) |

**Where a node may write.** Only its scratch, `<tree>/.selfheal-tmp`, as the v2 sandbox contract
requires (no writable scratch outside the worktree; `Sandbox.run` refuses one, `scratch_outside_tree`):
created fresh before the node (an existing one is never reused), bound writable over the read-only
tree, counted by the growth cap (`sandbox_disk_mb`, `test_scratch_fill_is_capped`), deleted after the
node. It never enters a candidate tree: the tree is built from base + the checked files, and the diff
policy refuses any path under it. The runner dir is outside the tree and READ-ONLY; the proof path is
a pipe. Inside the tree was checked against outside for a concrete loss and none was found: the
scratch is not on any import or collection path in either place, and inside it is capped and refused
as an engine change. What a node can still do there: start a non-isolated child interpreter with
`HOME` = scratch, which would honour a `.pth` it planted under `$HOME/.local`; that child is the same
untrusted code in the same sandbox with no token, so it adds nothing to residual 1.

**Residuals, plainly.**
1. **Code written against the runner passes.** From the moment pytest imports the tree, the code
   under test shares the runner's interpreter: whatever the runner knows when it decides, that code
   can read (frames, `gc`, memory), and whatever the runner does to signal a pass, that code can do.
   `test_the_targeted_residual_is_not_closed_by_the_gate` reads the token from the runner's frame and
   PASSES the gate. No in-process construction closes this: a nonce computed before import still sits
   in memory; a two-phase handshake hands the secret to whoever asks first; seccomp cannot tell the
   runner from code it imported; a trace hook or thread can rewrite the test it is called from. What
   would close it: the assertion evaluated in a process the code under test does not control, i.e. a
   data-only boundary (the reproduction expressed as calls + expected values, run by the supervisor
   against a sandboxed callee that returns serialized values only). That fits data-shaped
   reproductions, not arbitrary pytest tests with fixtures and mocks. Otherwise: a reader of the diff
   (the github landing's draft PR). In `full` + `local` the PROCESS_CONTROL screen refuses added
   non-test python that exits, introspects frames / heap / interpreter or loads code dynamically. It
   is a speed bump: reflection can spell every one of these another way.
2. **Goodhart.** A change that satisfies the test without fixing the cause (special-casing the
   test's inputs, an object whose `__eq__` is always true) passes any test-runner gate. Only review sees it.
3. **The whole lane is still exit-status only.** `offline_lane` and `voice_replay` in `full` + `local`
   read an exit code: a hostile diff can hide breakage outside the relevant test files. Closing it
   means supervising the whole lane node by node (cost below).
4. **Engine-added tests are not evidence** and are not run by the supervised gate (base nodes only);
   the offline lane runs them.
5. **Isolation changes semantics**: a node that passes only after another test in the same file
   fails under the supervisor (a false refusal, the safe direction).
6. **The base is trusted by definition**, including what earlier heals landed on it.

**Cost (measured on this Jetson, scratch repo, 2 nodes, real fix, median of 3).** JUnit gate 0.98 s;
supervised gate 4.53 s; one supervised node (spawn + bwrap + interpreter + pytest import + collect +
run) 1.24 s. Estimate for a 50-node relevant set: about 50 x 1.24 + ~3 s = ~65 s against a few
seconds for the JUnit gate, before the tests' own run time; with zoe-data's heavier conftest imports
the per-node figure will be several seconds, so 2 to 4 minutes (unmeasured). Mitigation: a trusted
zygote that imports pytest and the repo's third-party dependencies (never tree code) once and forks
one child per node, each child in its own pid and mount namespace. That removes the interpreter +
import cost per node; it needs care so no child outlives its turn. Cheaper first step: cache the base
side (baseline run + reproduction at base) per base sha across attempts.

**Policy (enforced in `Config.validate` and again at run start):**

| dispatch | landing | who reads the diff | pytest gate |
|---|---|---|---|
| `dry` | any | nothing runs | none |
| `local` | none (unlanded branch) | the owner, before it goes anywhere | JUnit (`relevant_pytest`) allowed |
| `full` | `github` | a non-engine reviewer marks the draft ready | JUnit allowed; `supervised_pytest` may be added |
| `full` | `local` | nobody | `supervised_pytest` REQUIRED (else refused at load / run start), supervised verify, PROCESS_CONTROL screen |

**A sold unit (`full` + `local`): allowed with conditions.** The conditions are enforced in code:
the supervised gate, the supervised verify, and the screen. What stays open is residual 1 (an engine
that deliberately attacks the gate, with knowledge of this public runner, and spells its attack past
the screen) and residual 2 (passing the test without fixing the cause). The snapshot / rollback and
the caps bound the damage but do not detect either. Switching it on means the owner accepts that
a hostile or prompt-injected engine can land code that passes the gate.

## Known risks before switching on (read these first)

- **The executor path is an owner decision** (above): until it is unblocked the loop rides the thin
  `codex` / `claude` CLI.
- **The real lane inside the sandbox is unmeasured.** The 2048 MB address-space and 64-process caps
  are the ceiling; whether the real `ci_safe` lane fits under them, and its wall time, must be
  measured in step 2 before `local`.
- **Same-vendor second opinion.** With `engine: codex`, `cross_review.sh` (codex first) may review
  codex's own work. The PR body says so; the draft rule is what protects `main`.
- **Detector cost and flakes are unmeasured on the real lane.** A flaky test becomes a ticket; the
  per-fault cap (2) and parking bound it, but measure step 2's detect time first.
- **The `self-heal` label must exist** or `gh pr create` fails (step 1 creates it).
- **`verify` treats "deployed" as "an ancestor of local `refs/heads/main`"**, which is the live
  checkout's branch on this box (deploy fast-forwards it). A different deploy model needs a different check.

## v4: the complete loop in the lab (engine protocol, local landing, loop driver)

Lab only, nothing installed, no real engine run. Fake engine, fake health probe, scratch repos.

### The engine adapter protocol (`selfheal/proposer.py`): `propose(fault_packet) -> patch`

The v1 engines edit a worktree in place: the engine process sees the whole checkout. The protocol
narrows that to one call. An adapter (Codex CLI, Claude Code CLI, a local model) gets a PACKET and
returns a PATCH; the loop checks and applies it. `ProposerEngine` bridges any adapter into the
runner's existing engine seam, so the diff policy, the gates and the landing are unchanged.

| part | contract | enforced by |
|---|---|---|
| packet: what the engine may see | ticket id, fault class, the test node id, a relative reproduction line, the test's output, the text of the files in scope (the reproducing test file + the tracked modules it imports, at most 8, 40 kB each), the allow-list, the budgets, the attempt number, the previous refusal as a reason TOKEN | `build_packet` |
| never secrets | file text comes from the BASE COMMIT (`git show`), never the disk, so an untracked or ignored file cannot enter; a file on the forbidden list or a secret path (`*.pem`, `*.key`, `*secret*`, `*token*`, `*.db`, `data/*`, ...), a pinned file, a symlink, a binary or a file holding a secret-shaped string is WITHHELD (counted, not cleaned: a mangled file cannot be patched) | `sendable`, `redact(personal=False)` |
| never household data | the failure text comes from a sandboxed re-run at the base commit (no home, no state dir, no network: the planted file is unreadable there), then `redact`: token shapes, key blocks, JWTs, URL credentials, values of secret-named keys, e-mail addresses, coordinates, IPs, long digit runs, home paths; capped at 4000 characters | `build_packet`, `redact` |
| allowed output | a git-style unified diff; text edits to `allow_edit` (the in-scope NON-test files) and NEW files matching `allow_new` (a new `test_*.py` beside the reproduction). No rename, copy, delete, chmod, symlink, binary, path outside the list, `..`, `.git`, the gates' scratch dir; at most 64 kB and the diff-line cap. Hunk bodies are counted, so a header look-alike inside a hunk is body and a header smuggled past a short hunk is refused | `parse_patch`, `check_patch`, then `git apply`, then the runner's own `inspect_worktree` + `check_diff` on the real tree |
| budgets | wall clock by the caller's clock (a late answer is abandoned and refused); turns and tokens as the engine REPORTS them (`engine_max_turns` 40, `engine_max_tokens` 400000; config may only lower them); unreported stays `None`, never zero | `_call`, `ProposerEngine.run`, `Config.validate` |

Adapters in the lab: `ScriptedProposer` (the fake: canned good / wrong / malicious / oversized /
over-budget answers in `tests/canned.py`) and `DryRunProposer`, which returns the command lines a
named CLI adapter (`codex`, `claude`) WOULD run, built by the same asserted argv builders as the v1
engines, with the prompt shown as a length and a hash. It starts no process and opens no socket
(`test_dry_run_prints_the_command_and_executes_nothing`: a stub CLI that would leave a marker never
runs; the negative control runs the stub by hand and the marker appears).

A real CLI adapter (NOT built, NOT run) would: write the packet's files into a fresh directory,
`git init` it, run the CLI there with the built-in flag set and the engine environment allow-list,
then `git diff` that directory to build the patch. The engine would never see the checkout. Unproven
until an attended run: whether each CLI works in a directory that holds a few files and no project
context, how it reports turns and tokens, and what a fix costs.

Honest limits. `redact` is pattern-based: it cannot recognise free-text personal detail. That is
kept out by where the text comes from, not by the patterns: tracked files at a commit, and output
of a sandboxed process that cannot read the home or the state dir. A repo that itself tracks personal
data would leak it; the public repo rule and the secret-path list are the guards. The packet DOES go
to the engine vendor's cloud: "no GitHub" is possible, "offline" is not.

### Landing with no GitHub (`selfheal/locallander.py`, `selfheal/ledger.py`)

`LedgerLanding` extends the v2 `LocalLanding` (snapshot ref, write-ahead intent, compare-and-swap,
verified rollback). The runner takes it through its `landing=` argument; `make_landing` is unchanged.

```
 gates (heal worktree) -> repo lock -> shape preflight -> merge (ff, or a real merge when main moved)
   -> snapshot + intent(phase=merged) -> CAS main -> PROOF on the merged tree (supervised gate with the
   pre-merge tip as base + the whole offline lane, sandboxed) -> intent(proven) -> apply (noop in the lab)
   -> health checks -> intent(watching) -> health WINDOW (probe polled) -> ledger `landed` -> intent cleared
 any failure after the CAS -> main back to the snapshot (verified) -> ledger `rolled_back` + the reason
```

| property | how | test (`tests/test_self_heal_locallanding.py`) |
|---|---|---|
| the merged tree is proven before anything is applied | `_prove` runs before `applier.apply`; a moved main is merged (`git merge --no-ff` in a throwaway worktree of the scratch repo) and the proof runs on THAT tree, base = the pre-merge tip | `test_a_moved_main_is_merged_and_the_merged_tree_is_what_gets_proven` |
| a correct fix that breaks an unrelated test after the merge is rolled back, and the ledger says so | main gains a test that relies on the bug while the engine works; the textual merge is clean; the offline lane on the merged tree is red | `test_a_correct_fix_that_breaks_an_unrelated_test_after_merge_is_rolled_back`; negative control `test_negative_control_without_the_post_merge_proof_the_broken_merge_stays` (proof stubbed out: the broken merge stays on main) |
| a textual conflict refuses, main does not move | `merge_conflict` | `test_a_textual_conflict_refuses_and_main_does_not_move` |
| health window: one red reading inside it rolls back | `_watch` with an injected clock; the lab probe is `FakeProbe` | `test_health_window` (red on the third reading: rolled back; all green: landed after 4 readings over the 30 s window) |
| append-only ledger with a proof hash | one JSON line per landed / rolled_back / refused, hash-chained; `proof` = sha256 over base, merged sha, merged tree, heal sha, every gate's name / status / detail before and after the merge, the node runner's hash; tokens only | `test_ledger_is_a_hash_chain_and_refuses_to_extend_a_broken_one` (edited, removed, reordered lines all break it; the stated limit, a cut tail, verifies), `test_ledger_takes_tokens_only_and_known_keys_only` |
| killed mid-landing: the next start finishes or rolls back, main is never left advanced and unproven | intent phases; `Runner._recover` calls `finish_intent` (only for `watching`: proven + applied; the window is re-run in full) else `rollback_intent`; ledger writes are idempotent per landing | `test_a_kill_mid_landing_is_finished_or_rolled_back_by_the_next_start` (kill after intent / after the CAS / after the proof: rolled back; while watching / after the ledger line: kept, no duplicate line), `test_a_watching_landing_whose_probe_is_red_on_restart_is_rolled_back`; negative control `test_negative_control_without_recovery_main_stays_advanced_and_unproven` |
| two loops, one repo: one wins, one refuses | a lock file in the git dir (`landing_busy`), then the compare-and-swap (`lost_race`); a duplicate heal that finishes after the other landed fails its proof (the reproduction already passes at the new tip) and is rolled back | `test_two_loops_on_one_repo_the_one_mid_landing_wins_the_other_refuses` (with its no-lock control), `test_a_main_that_moves_under_the_landing_loses_the_compare_and_swap`, `test_a_duplicate_heal_that_finishes_after_the_other_landed_does_not_land` |
| two shapes, one interface | `SoldUnit`: a repo with ANY remote is refused (`remote_present`), no `gh` / fetch / push / clone in the command log. `ThisUnit`: the same landing, and the `git push` + `gh pr create --draft` command lines are RETURNED (`would_run`), never executed | `test_sold_unit_lands_proves_and_records_with_no_remote_and_no_network`, `test_sold_unit_refuses_a_repo_that_has_a_remote`, `test_this_unit_lands_locally_and_only_prints_the_pr_commands` |

`HardKill` is a test seam standing for SIGKILL: it skips the rollback and every record, as a real
kill would. All git work happens in the scratch repo the test or `loop_scratch.py` creates.

Honest limits. The proof costs the gates a second time (supervised nodes + the whole lane) on every
landing. The ledger shares the loop's trust domain: it shows edits, not a cut tail, and code that owns
the state dir can rewrite it whole. `finish_intent` trusts the recorded phase. The health probe and
the applier are fakes: what "healthy" means on a deployed unit is not designed here.

### The loop driver (`selfheal/loop.py`, `loop_scratch.py`)

`HealLoop(cfg, engine).run(fault_fixture)` composes the runner, `ProposerEngine` and `LedgerLanding`:
fault (a JUnit fixture) -> packet -> engine -> patch check -> diff policy -> supervised gates -> local
landing -> proof -> ledger. Every run that does not heal ends in ONE reason from the closed list
`loop.REASONS` (the proposer's, the diff policy's, the lander's and the runner's reasons; anything
else is `unclassified`, and a test maps free text to it).

Retry policy: a TABLE lookup (`loop.RETRY`) under a deterministic cap. A round whose reason is in the
table (malformed / empty / oversized patch, does not apply, a red gate, an engine error, a spent
budget) may be followed by another, up to `max_rounds`, which is clamped to the per-fault cap of the
hard floor (2). Every other reason ends the loop: a patch outside its bounds, a rollback, a refusal to
run. Nothing the engine says is an input: no severity, score or plea is read
(`test_an_out_of_bounds_patch_is_never_retried_whatever_the_engine_says`). The next packet carries the
previous reason as a token.

Measures, in the result JSON (`python3 labs/self-heal/loop_scratch.py --scenario <name>` prints it):
`fault_to_verified_fix_s` (fixture read to ledger line; `null` when not healed), `attempts`,
`rollbacks`, `refusals_by_reason`, plus per round: outcome, reason, failing gate, seconds, and the
turns / tokens the engine reported (`null` = unreported).

### Attacks and failures against the complete loop (`tests/test_self_heal_loop_attacks.py`)

Each hostile answer runs twice on one scratch repo: as built, and with the patch check switched off
(the negative control for that layer). The layer behind it must still refuse; nothing lands either way.

| the engine's answer | refused by the patch check as | with the patch check off, refused as |
|---|---|---|
| edits the failing test so it passes | `patch_outside_allowlist` | `gate_failed` (the base copy of the test runs, supervised) |
| touches a pinned file (`conftest.py`) | `patch_outside_allowlist` | `forbidden_path` |
| adds a CI workflow | `patch_outside_allowlist` | `forbidden_path` |
| a symlink out of the tree | `patch_symlink` | `outside_repo` |
| renames the test file | `patch_rename` | `test_deleted` |
| plants code in the gates' scratch dir | `patch_path_escape` | `scratch_planted` |
| deletes the module | `patch_delete` | `gate_failed` |
| over the diff-line cap | `diff_cap` | `diff_cap` (the runner's own count of the real tree) |
| in bounds, fixes the test, breaks another | (passes) | `gate_failed` |
| over the token / turn / time / size budget | `budget_tokens` / `budget_turns` / `budget_time` / `patch_oversized`, twice, then the round cap ends it | |
| correct, but an unrelated test fails after the merge | rolled back, ledger `rolled_back` / `proof_failed` (see the landing table) | |
| the loop is killed after main advanced | the next start rolls back before anything else; the parked fault gets no engine call; ledger `rolled_back` / `interrupted` | |
| two loops on one repo | `landing_busy` / `lost_race` / the loser's proof fails (see the landing table) | |

`test_no_planted_sentinel_reaches_the_result_the_ledger_or_any_state_file`: a token, a sentence in a
host-readable file, an e-mail address and a password value planted in the failing test's output reach
neither the packet (redacted), the result JSON, the ledger, the audit log nor the state file.

## What a sold unit needs (and what is still unproven)

The owner's ask: a sold Zoe evolves on the buyer's own Claude or ChatGPT subscription, with no GitHub.
What the lab now shows, with a fake engine: a fault becomes a checked patch, passes gates whose verdict
comes from outside the test process, lands on a local `main` with no remote, is proven again on the
merged tree, is watched, is recorded, and is rolled back automatically when any of that fails.

What a sold unit still needs, none of it built:

1. **A real engine adapter.** Only the fake and the dry-run exist. Unproven: that `codex exec` or
   `claude -p` produces a usable fix from a packet directory with a handful of files; how each reports
   turns and tokens; the cost per fix; behaviour on a slow or dropped connection.
2. **Vendor terms. UNVERIFIED.** Whether OpenAI's and Anthropic's terms allow an appliance to drive a
   buyer's CONSUMER subscription headless and unattended has not been checked by anyone on this
   project. It must be checked, per vendor, before any product promise. If the answer is no, the same
   adapter seam takes an API key (metered) or a local model; the rest of the loop does not change.
3. **The linking flow** (QR on the panel, finished on the phone) and where the credential lives.
4. **A real apply** (move the running code, restart only what changed) and a real health probe. The
   lab uses a noop applier and a scripted probe; "healthy" is not defined yet.
5. **The data-only reproduction boundary** (v3 residual 1): code written against the node runner still
   passes the supervised gate. A sold unit has no reviewer; the snapshot, the rollback, the caps and
   the ledger bound the damage, they do not detect it.
6. **A fault detector beyond a failing test**, and a lane that runs on the sold box's own venv within
   the sandbox limits (unmeasured on the real lane).
7. **A readable history for the owner.** The ledger is the record; no screen or voice path reads it.
   Its head hash is not anchored off the box.
8. **Updates from the vendor side.** A sold unit's `main` also moves when a product update arrives; the
   merge + proof path handles a moved `main`, but how updates are delivered and signed is not designed.
9. **The packet leaves the box.** The engine is a cloud service: the failing test's redacted output
   and the in-scope source files go to the buyer's vendor. No GitHub is possible; offline is not.

Residual risks of this increment: redaction is pattern-based (free-text personal detail is kept out by
where the text comes from, not by the patterns); a repo that tracks personal data would send it; the
process-control screen is a speed bump; the offline lane's verdict is an exit status; an engine that
under-reports its usage is not caught by the turn / token budgets (the wall clock and the patch caps
still hold); the ledger cannot show a cut tail; `finish_intent` trusts the recorded phase.

v4 test status (2026-11-15, fake engine, this Jetson, one file or part per lane hold, rebased on
`origin/main`): the four new files all pass locally and again with `TZ=UTC`:
`tests/test_self_heal_propose.py` 48, `tests/test_self_heal_locallanding.py` 23,
`tests/test_self_heal_loop.py` 21, `tests/test_self_heal_loop_attacks.py` 15 (107 tests). Both columns
of the attack table above were run (9 answers, each as built and with the patch check off). The
existing files were re-run against the edited runner / config / engines: 280 passed
(`test_self_heal.py` 81; `_review` + `_round3` + `_bwrap_presence` 120; `_sandbox` 51; `_supervisor` 28).

Measure, one run: `loop_scratch.py --scenario good --lab-noon` on the synthetic two-test repo with the
FAKE engine: `fault_to_verified_fix_s` 10.74, attempts 1, rollbacks 0, no refusals, ledger 1 entry,
chain ok. That is the loop's own overhead (gates, merge, proof, ledger), not a fix time: a real engine's
seconds and a real lane's test time come on top and are unmeasured. The same command on the real
clock at 01:58 was refused `quiet_hours` (the hard 01:30-05:00 window), as it should be.
