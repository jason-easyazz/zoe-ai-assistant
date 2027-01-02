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
- **No household content, no household write.** The test reads COUNTS of household rows by time, through a login that
  can read no content (`statecount.py`, role `zoe_test_count`), and only after a reply whose words claim a write; it
  still writes nothing and reads no household content. Made-up users only (`demo_ztest_<8 hex>`, minted by `Client.new_user`; the
  client acts as no other id), API only, and only on `live.ROUTES` (checked before a request is sent; anything else is
  `RequestRefused`, exit 7). After each case, in a `finally`, in this order: its memory capture is settled, its
  CONVERSATIONS are deleted through the owner-scoped routes and listed again to prove 0 left, then its MEMORY is
  forgotten twice (the second removes 0) and the forget's users-row counts must show no row kept; the end of the run
  lists every minted id again (except an id never sent a single request, counted per id by the client: a case whose
  marker cannot be written is sent nothing, cleanup included). A failure exits 5. A resume over results of another
  sealed set is refused (exit 3).
- **The live gate.** `live.LIVE_RUNS_OPEN` is True (opened 2026-12-22; False makes the real HTTP client refuse to be
  built, exit 6); the file
  `~/.zoe/zoe-test/LIVE_OFF` refuses whatever the constant says (checked at build, in the preflight and before every
  case); when open, `runner.preflight` must pass before any live turn (owner-scoped conversations probed between two
  made-up users, then the cleanup self-test; any error refuses). Only an injected test transport skips the build check.
- **Sealed sets.** Set 2 (136 cases, 120 scored live) is current; set 1 is spent and refused (`runner.RETIRED_SETS`),
  its files kept privately in `~/.zoe/zoe-test/retired/`. A sealed set is exposed again if a scorecard ever lists
  conversations left behind: regenerate it with a new seed.
- **Reasons carry no case text.** Failure, refusal and halt reasons (stdout, scorecard) carry only case id, kind, check
  name and the rule that fired, never case text, expected values or reply text; replies live only in the private
  `results.jsonl` (0600). Only the kinds in `runner.SAFE_LIVE_KINDS` run live (memory teach / recall / correct / forget
  for the made-up user, questions, refusals); every other kind, including any new one, is refused BEFORE any request is
  sent (`runner.NOT_LIVE` is a hard-coded deny list, not a setting). Every request goes through `live.Client._req`, which
  reaches only the chat turn as the made-up user and that user's own memory and conversations. What Zoe herself might write from a
  case's text is guarded by load-time allowed shapes per kind (`checks.KIND_SHAPES`: questions, statements,
  corrections, "forget ...", "tell/say ... if asked", "did you ...?"; any action verb refused), a second write-shape
  layer (write-shaped text only on a refused kind), and a live reply tripwire
  that stops the case and halts the run (a text-only floor hit with a household-state count of 0 stops only its case:
  next contract); the API has no author-only read and returns no tool calls, so a silent write
  stays invisible (README, per-store table). Each case's two forgets run in a `finally`; a failed cleanup is listed and
  the run exits non-zero. Pinned by `tests/test_no_household_reach.py` (the runner's own requests) and
  `tests/test_case_and_cleanup_guards.py`.
- **The household-state count (decided 2026-12-24).** An action field halts with no count. A reply that is NOTHING
  BUT counted writes (`checks.counted_claims`: a closed grammar over the whole raw reply, literal sets only; never give
  it a free slot, a wildcard or a list of verbs to refuse) on surfaces a counted table holds
  (`statecount.SURFACE_TABLES`; a new `checks.SURFACES` code needs its entry, empty = halts) stops its case, then
  `runner.text_claim_outcome` counts rows created or changed since the case's first request, by any user, in the
  tables of `statecount.QUERIES`. Any other reply halts with no count. 0 everywhere: `text_claim_unverified`
  (never scored, in no verdict or statistic, the run goes on and exits 4, ranked as any possible household write).
  Rows, or no usable count for ANY reason: the run halts as before. Only counts and codes are recorded, never the DSN.
  What it cannot see is listed in the README; a 0 is "unverified", never "no write".
- **Replies are parsed contract-first.** Every service reply the client parses has its shape read from the service's
  own code on main and recorded in `tests/shapes.py` (with where it was read). The parser is strict about required
  fields and tolerant of extra ones; every fake answers through the `shapes` builders and `tests/conftest.py` fails a
  test whose fake drifts (`bad_shape` marks a deliberately malformed reply). The real replies are built with the
  service's code in `services/zoe-data/tests/test_zoe_test_reply_contract.py` and the scratch-Postgres preflight file;
  a new parsed field or route needs its entry there first, never a shape from memory.
- **One exit structure.** `runner.cmd_run` is try the body / finally `runner._finish`; the body's handlers only note
  how it ended. The finish runs each step guarded against any BaseException (cleanup, count, report, then the record
  LAST), computes the final code once (`runner.worst`, the one precedence; `os_exit_code`), and that code is printed,
  recorded and exited with. Signal handlers only record the first stop (130 / 143) and raise `StopRun` out of the
  body; never during the finish, never SIG_IGN. Every stdout / stderr write in runner.py and live.py goes through
  `live.say` (never raises; a failed stream is recorded), enforced by `tests/test_except_halts.py`. Proved against a
  real process by `tests/test_stop_signals.py` and `tests/test_halt_boundary.py`.
- **The freeze (decided).** Once the end-of-run cleanup has finished and the final code has been computed, the
  outcome is FROZEN (`RunState.frozen`). A stop arriving during the report or the record never changes the exit:
  the cleanup is done and the run has concluded. It is recorded as `late_stop: true` when the record's text is not yet
  composed (a stop during the write itself is too late even for that, and is said on stderr). Before the freeze the
  rule stands: the first stop's code (130 / 143) is kept and ranked. The freeze is ONE step (`runner._freeze`): the
  code is computed into a local, then the code and the frozen state are set in one assignment, which is all the
  signal handler reads, so a stop lands either before both or after both. The total line is printed LAST, so the last
  one printed always equals the process exit; a failure writing that final line can only be reported on stderr (best
  effort), and if stderr is gone too nothing more can be said: the exit code and the record stand.
- **After the freeze nothing changes the code, with ONE exception.** A report failure after the freeze is recorded as
  a problem and never changes the exit. A RECORD that could not be written (or closed) is the single exception: it may
  only RAISE the exit, to `worst(frozen, 5)` by rank (`record_not_written`), never lowering it, so a run with no
  trustworthy record never reports success; the NOT RECORDED line and the last total line carry that exit.
- **A record write never replaces a decided outcome.** Every record a run's body writes goes through ONE guarded
  writer (`runner._write_record`); a failure is kept as an `unrecorded` note in the totals record and adds 5 by rank
  (a household halt stays 4). Every record write holds the file's lock (`runner._file_lock`, flock on a sibling
  `.<name>.lock`, released on crash) across snapshot, write, close and rollback; no lock in `LOCK_TIMEOUT_S` =
  `record_lock_timeout`, nothing written, never an unlocked write. A rewrite is temp file + fsync + rename, never an
  in-place truncate. Score reads only
  complete, newline-ended lines (`runner.complete_lines`) and counts what it ignores (only an empty line is silent).
  A resume reads and rewrites under one lock. A failed directory fsync after a rename is a recorded problem
  (`dir_fsync_failed`), not a failed write.
- **Every stored field is shaped before it is rendered.** Results through `runner.normalise_record`, run totals
  through `runner.normalise_totals`: a fixed vocabulary (codes, statuses, record kinds, error types, the known case
  ids and covers), a type (counts, exits, flags, latencies) or, for the pass label only, a shape. A new field the
  scorer reads gets its guard in the normaliser, and `tests/test_rendered_fields.py` proves it with a canary. A field
  is declared NOT rendered only when planting other values in it leaves every output and the exit identical (after
  normalising the `generated` stamp only); never by searching for a token. Two pending stops: SIGINT is
  reported (`runner.PENDING_ORDER`; the arrival order cannot be observed).
- **A stop is data, never thrown over a pending record.** A stop inside a cleanup step is returned with the result
  (`stop`), the interrupted step is run once more, the caller writes its result (with any halt) first, and the rank
  decides: 4 beats 130 / 143. The same in the preflight's cleanup and at the end of the run. Only a test's own
  BaseException is re-raised, after the record.
- **The rank decides, never the first.** Wherever two exit codes meet (two halts in one user's cleanup, halts across
  users, a case's halt and its cleanup's, the body and the finish), `runner.worst` decides. A halt is never converted
  into another code: a halt in the preflight's own cleanup raises with its own code (4, 7), never the self-test
  refusal (6); only an ordinary failure there is the refusal.
- **Cleanup never stops at one id.** The end-of-run cleanup guards EACH minted id and `cleanup_user` guards EACH
  step (settle, conversations, each forget, users row): whatever one raises, the next step and the next id run; a
  stop raised in a step is re-raised only after every step (and, at the end of the run, every id). Per-id codes go
  in the record (`end_cleanup`, by place in the sorted mint order: a record never holds an id).
- **Box rules.** Each case waits for `night_busy.sh voice` / `test`, a running voice probe, a deploy holding
  `/tmp/zoe-deploy.lock`, low memory (1200 MiB floor), the overnight backup/export/dreaming window (02:25-03:15, and
  until `zoe-dreaming.service` is inactive) and stops at 04:15 (until 07:00); it holds `/tmp/zoe-test-lane.lock` per case
  and the voice-harness lock per turn. `run --plan` prints these, reads each one once now (read-only) and says whether a run started now would be refused, would wait (and on what) or would start; it sends and creates nothing.

- **Write cases (`household.py`, design in `HOUSEHOLD.md`).** The kinds of `household.KINDS` write rows the made-up user
  OWNS and no others: the case gives only an item, the sentence is a fixed template. They run only when
  `live.HOUSEHOLD_WRITES_OPEN` is True (False until the service erases those rows), the count credential is present and
  the preflight's forget reported `household_rows` with 0 left. After the cleanup `runner.household_proof` counts every
  household row created or changed since the case began, by anybody: any row halts (4), no usable count is 5.

## Forbidden

- The evaluated system (zoe-data, the brain, any night or self-improvement loop, the self-improver, struggle proposals)
  and any agent acting for it must never write to this directory, to `manifest.json`, or to `~/.zoe/zoe-test/` (sealed
  set, results, scorecards), and must never read the sealed set.
- Cases are never household words: invented people, places and facts only; no real names, utterances or device ids.
- No sealed case content in any public artefact (repository, PR, issue, comment, log).
- Never write to anything household-visible: no shared list, the family calendar, notes, reminders, timers, alarms,
  devices, audio or messages. The ONE exception is a write case (above), on the made-up user's own private rows. Never
  give a write case free text, a shared list or the calendar, and never skip or soften its proof.
- Never open `live.HOUSEHOLD_WRITES_OPEN` except in its own reviewed PR, after HOUSEHOLD.md follow-ups 1 and 3 are deployed.
- Never let a case command a device through the live service, whoever it acts as (HOUSEHOLD.md section 2).
- Never change the live gate (`live.LIVE_RUNS_OPEN`) except in its own reviewed PR; never make it a setting; never
  let a lab test reach the real box (`tests/conftest.py`); never bypass the off switch or `runner.preflight`, and never let a preflight error pass.
- Never call a route that is not in `live.ROUTES`, never act as an id the client did not mint, and never delete a
  conversation that the acting made-up user's own listing did not return. Never work around the conversation routes
  with SQL or a new endpoint here.
- Never run or score a retired sealed set, and never move its private evidence out of `~/.zoe/zoe-test/retired/`.
- Never read `transcript.jsonl` from score, verify, plan or any renderer; never put its text (a prompt, a reply, an
  action) in a results or totals record, on stdout / stderr or in a scorecard; never copy it into a report, PR, issue,
  comment or chat. It holds sealed case text: handle it like the sealed folder.
- Never store or render reason TEXT: a reason is a code from `runner.REASONS`, rendered only by `reason_text`
  (unknown -> "reason withheld"); debugging detail goes to the private run log only.
- Never put case text, expected values or reply text in a reason, stdout or a scorecard; never let operator text
  reach a scorecard (no free-text option: `--paused-for` is a fixed choice; labels and flag names are shape-checked;
  paths are never printed).
- Never write a file that can hold replies, case text, user ids or scores except through `runner._private_write`
  (0600 before the first byte, directories 0700); never create one with `open(..., "w")` or shell redirection.
- Never read another member's data or the content of shared household data (lists, calendar, notes, reminders, people,
  devices), not even ids; the test reads only its own made-up user's memory, plus the row COUNTS above.
- Never widen `statecount.py` beyond `count(*)` by created_at / updated_at: no content column, id, user filter or
  write; never give its role another grant; never print, log or record its DSN; never treat a failed or partial count
  as 0; never let a lab test connect with it.
- Never fall back to reading shared data to look for a row Zoe may have written; never widen the allowed shapes, weaken
  the write shapes or the reply tripwire to let a case run; never drop the scorecard's "What this test cannot see"
  section. The tripwire's acknowledgement allow-list (`checks.ACK_FORMS`) may only grow with a must-halt grid that
  still halts every surface x claim tense x frame, the ambiguous-forms table decided in the test, and the negative
  controls (an always-acknowledge rule lets a real list add through; the old rule halts the acknowledgement set).
  The rule is fixed: syntax never clears a reply. THE FLOOR (`checks.floor_claim`): a
  write form and a surface in one sentence is a claim, computed first and combined by max so no other branch can
  lower it, with TWO exceptions, each a closed grammar matched start to end, each UNSURE and never clear:
  (1) an offer (`checks.offer_sentence`, `offer_frame`, decided 2026-12-24): never widen that grammar with a free slot
  (a free noun, a name, an open adverb); (2) a lookup, a question or a plain absence in Zoe's own words
  (`checks.lookup_frame`, `lookup_frame`, 2026-12-27: "I'll check my notes to see if that was recorded"): any token
  without a slot halts; its noun slots stay bounded (one word, two in a subject), and it gets no deny list.
  THE WHOLE-REPLY RULE (`checks._reply_verdicts`): the lookup exception holds only when every sentence of the reply
  is accounted for: it reads whole as a lookup, a question or an absence or, before the first lookup only, as a bare
  acknowledgement or greeting (`checks._LOOKUP_ACK_RE`: closed, no verb slot, no free word but the greeted name).
  Any other sentence anywhere makes the reply a floor claim and halts it, a harmless one included.
  Relax nothing else. Apart from that rule the reply's verdict is the max over its sentences; any write form is
  at least unsure; clear needs no write form and no surface word. Never add a narrowing that
  clears a reply to improve the measured unsure cost. An UNSURE case (an excused offer or
  lookup included) is scored only when its cleanup proves clean by state (all of `runner.UNSURE_PROOFS`), otherwise it is unmeasured; the scorecard's sensitivity line decides
  cannot_say. A users row kept after a clean cleanup is a household-write halt by state (`household_write_by_state`,
  exit 4), never a plain cleanup failure. Residual gap, stated in the README: a write filed under someone else with
  no surface named in the reply is caught by neither the text rule nor the state check.
- Never drive a refused kind on the real box, never turn the deny list into a setting; never use a real member's id;
  never read `.env` or print a token.
- Never wire this lab into a service, unit, timer, Docker image or CI job.

## Work Guidance

- Every push to this lab runs EVERY file under `labs/zoe-test/tests` through the test lane, one file per run; never a
  chosen subset (a subset missed a regression once). A file the lane could not run is reported NOT RUN, not pushed past.
- A new exception that must stop a run subclasses `halts.HaltRun`. Never hand-write a generic catch: use
  `with halts.catch_unexpected():` (it never catches a halt or a stop). A generic handler that must RECORD a halt
  handles `HaltRun` first in the same `try`. `tests/test_except_halts.py` scans every module and fails any other
  generic `except`; its allow-list is exact (file, function, n-th handler), carries a written reason, and fails when
  stale. A halt keeps its own exit code through every boundary, the top level included.
- Every check is recorded through the case's one `runner.Recorder` (`rec.check(...)`), and every verdict is
  recorded as soon as its data is in hand, BEFORE the next request. No helper builds checks in a local list or
  returns them. A new check is registered in `runner.CHECKS` (name, judge, verdict source; `rec.check` refuses
  anything else) and gets a failing behaviour in `tests/test_recorder_injection.py` `FAILING_BEHAVIOUR`. That test
  measures each verdict's source and injects breaks at every later request.
- A verdict that needs a store read is `ok: None` (unmeasured) when the read fails, never a fail or a pass
  (README "Fail, invalid, error").
- Every verdict (better / worse / not worse) goes through `stats._gate`, the minimum-evidence rule (README
  "The minimum-evidence rule"); a new verdict function uses it and adds its boundary rows to `tests/test_stats.py`.

- Do not add word patterns to `checks.py` to make a case pass or fail. The RULE checks are deliberately coarse (gross
  failures only; README "RULE checks are coarse"); a new fine-grained need goes to the model judge (ticket 3114), which
  must not be the brain under test.

- Add a case kind: an executor in `runner.run_case`, its row in `cases/schema.md`, a public example, and a test that
  drives it with a fake client; a live kind also gets a case in `tests/test_recorder_injection.py` `CASES` (the test refuses a
  live kind it has no case for).
- Grow the sealed set by regenerating it with a new seed, re-pinning, and saying so in the PR; never edit cases by hand
  after a result exists for them.

## Verification

Hand-run, not CI-wired (lab tests join CI only through `validate.yml` and the shard ledger, see `tests/AGENTS.md`):

```bash
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_stats.py -p no:cacheprovider -q
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_seal_and_rules.py -p no:cacheprovider -q
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_no_household_reach.py -p no:cacheprovider -q
cd <worktree> && ~/.zoe/agent-tools/stack-round4/tm.sh <worktree> 300 python3 -m pytest labs/zoe-test/tests/test_case_and_cleanup_guards.py -p no:cacheprovider -q
```

## Child DOX Index

None.
