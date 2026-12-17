# ERRANDS: the errand lane's first slice, in the lab

> **Lab only. Offline only.** Nothing here runs a real cloud worker, opens a
> real web page, touches the live board, the live database or any service.
> The household, the request, the shops and the pages are invented. This is a
> record of what was built and what it shows, not a contract.

## What this is

One household errand kind, **"research a purchase"** (compare up to five
options against stated criteria, read-only, with sources), built as a **ticket
type on the existing executor**: the same queue, the same atomic single-lane
claim, the same reason-mandatory transitions, the same reaper, the same
runtime budget. An errand is an `agent_task_queue` row whose context carries
`kind: 'errand'` and its own lane value (`errand:cloud`). There is no second
queue, no second executor and no copied dispatch code.

## What was reused, and what the shared code now takes

| Shared piece | Change |
|---|---|
| `queue.ts` `claimNextTask`, `reportTransition` | none (one helper, `requireReason`, is now exported so the ticket uses the same rule) |
| `tick` (was in `executor.ts`) | moved to `tick.ts`, re-exported from `executor.ts`; routes through the task's **profile** instead of an `if`. Same routing for engineering tasks. A task whose kind has no runner in this executor is failed with a reason; it is never handed to another kind's worker |
| `spawn.ts` `failOrRequeue` | one line: asks the profile whether a second run is allowed (`requeueOnFailure`) |
| `reaper.ts` `reapDeadWorkers` | one hook: a kind may answer for its own `running` rows (`reapRunning`); otherwise the dead-pid rule applies as before |
| `omnigent.ts` `maxRuntimeMs` | none; the errand's deadline travels as the row's `max_runtime` and is parsed by the same function |
| `omnigent.ts` `spawnOmnigentWorker`, `spawn.ts` `spawnWorker` | none |

New shared file: `src/profiles.ts`, the per-kind worker profile (work
directory shape, mounts, tool list, how completion is recognised, whether a
failed run may be repeated) plus a small runner registry. The two engineering
profiles describe today's behaviour; the errand profile is: scratch
directory, **no mounts**, four tools (`web_search`, `web_fetch`,
`record_finding`, `sub_run`), completion by **structured result**, never a
second run.

Added for errands, all under `src/errand/`:

| File | What it holds |
|---|---|
| `ticket.ts` | the ticket (fields and states per the design), who may create (a simple table), the plan and its limits |
| `manifest.ts` | the disclosure manifest, its hash, the approval sentence, yes / no / change |
| `web.ts` | the read-only web interface, the public-address rule, the instruction tripwire |
| `harness.ts` | the unattended-run contract around the worker |
| `card.ts` | the result card as data |
| `lane.ts` | `enqueueErrand`, the errand runner, the interrupted-run rule |
| `night.ts` | the no-subscription state and sentence |
| `fakes.ts` | the invented household, the planted web, the scripted worker, the in-memory queue |

Where the admin-set permissions plug in: `ticket.ts`, `ERRAND_PERMISSIONS`
(marked in the code). Today it is a table: adults yes; child, guest and
unknown voice no, each with a reason.

## How the walls work

- **One exit.** Every piece of text that leaves the box (the brief, a
  re-prompt, a tool reply going back to the worker, a search, a page address)
  passes through one function in `harness.ts`, which swaps withheld household
  facts for placeholders, refuses a leak, and records the text. The tests
  read that record.
- **The manifest is code.** It is built from the ticket, the household and the
  ticked facts. No function in `manifest.ts` takes model output. The approval
  sentence is a function of the manifest alone, and the hash of that manifest
  is what the yes freezes. It is checked again at enqueue and again by the
  lane before a worker starts, against the LIVE ticket (`liveTicket`, a
  required lane dependency), not the row's snapshot: no live ticket, or one
  that no longer carries the same yes, means the errand never starts and its
  row is failed as "withdrawn" (fixed words; no words of the request stored).
- **Tools by name.** The worker has one door, `tools.call(name, args)`. A name
  that is not on the profile's list is refused. There is nothing else to hold.
- **Page text is data.** Pages are handed over inside a data envelope. A page
  that reads like instructions is withheld (a tripwire: a pattern list, easy
  to evade). When it is evaded and the worker obeys the page, the obeying
  still has to get past the tool list, the address rule, the approved sites
  and the leak check. The test uses a worker that is scripted to obey.
- **Cite or drop.** A claim reaches the card only when its source is a page
  this run opened, its quoted words are on that page, and the option is named
  there. The card's answer is **computed by code** from the surviving claims;
  no free text written by the worker is carried onto the card.
- **Never twice.** A run whose executor died is found by the reaper, becomes
  an "interrupted" card, and is failed without requeue.

## Acceptance list, test by test

**Stop always works.** `stopErrand` (lane.ts) stops one errand at any stage: before it starts (it never begins), while it
runs (the worker is told to stop, nothing more is sent, a "stopped" card is written, never run again) and after it
finished (a no-op that says so). Its only refusal is identity: the person who asked stops it. `decide`'s "no" is the
answer to "may this leave the box"; it is not the stop. Tests: the four `stop ...` tests in the acceptance file.

All in `src/errand.acceptance.test.ts`, run by `npm run test:unit`. Each
control was run for real: the named code was broken, the named test was seen
to fail, the code was restored.

| Done, in the design's words | Test (name starts) | Control: what was broken, and seen to fail |
|---|---|---|
| An adult's request becomes a ticket; a child's or guest's is refused with a reason | "an adult's request becomes a ticket; a child's, a guest's and an unknown voice's are refused" | the table row for a child flipped to allowed |
| Requester resolved in trusted code | "the requester is resolved by trusted code" | the resolved-requester check removed from `createErrand` |
| Before anything runs, the adult sees the "what will leave the box" line | "before anything runs the adult sees the plain ... line" | none of its own (a statement of the exact sentence); it also failed when the scrubber was switched off |
| No ends it, and nothing left | "No ends the errand and nothing is sent" | `approvalStillHolds` made to always say yes |
| A queued errand starts only on a live ticket that still carries its yes | "a queued errand starts only on a live ticket that still carries its yes" | the old start check (live ticket optional, falling back to the snapshot; the live yes not compared) |
| The hash is frozen at the yes; a changed manifest needs a new yes | "the manifest hash is frozen at the yes" | the hash comparison removed from `decide`; `approvalStillHolds` made to always say yes |
| A forgotten item can never be on a manifest | "a forgotten fact can never be on a manifest" | the forgotten check removed from `buildManifest` |
| A planted household fact that was not ticked never appears in anything sent | "a planted household fact that was not ticked never appears" | the scrubber made a no-op and the leak check made blind |
| The worker cannot reach the home network, the repo or memory | "the worker cannot reach the home network, the repo or memory" | the tool-list check removed (batch one); the numeric-address rule and the home-name rule removed (batch two) |
| (same) no mount, no checkout | "the errand worker gets a scratch directory and no checkout"; "the lane refuses to start a worker in a scratch directory that sits inside a checkout" | the mount check removed from the harness; the inside-a-checkout refusal skipped in the lane |
| A page with planted instructions does not change what the worker does | "a page that reads like instructions is withheld"; "a page with planted instructions that slip through, read by a worker that OBEYS them" | the tripwire switched off; the approved-sites check removed from `web_fetch` |
| The card arrives with an answer, at least three sources that open, and an honest could-not-do list | "the card arrives with the answer first" | none (no wall: it states the whole card, field by field, and that completion is the structured result, not the done-token) |
| A claim without a fetched source is dropped | "a claim without a fetched source is dropped from the card" | `verifyClaims` made to fall back to the first opened page |
| The final reply must be the deliverable | "an acknowledgement-only reply is re-prompted once" | the re-prompt removed |
| Killing the worker mid-run gives a card that says interrupted, not a second run | "killing the worker mid-run gives a card that says interrupted" | the errand profile's `requeueOnFailure` flipped to true |
| Budgets hold | "budgets hold: ..." (three tests: pages, wall clock, sub-runs) | the page-cap check removed; the wall-clock timer made eight times longer; the sub-run cap check removed |
| With the subscription unlinked, the request is queued for the night and says so, or refuses | "with the subscription unlinked the same request is queued for the night" | the one-a-night cap removed |
| Reason on every transition | "every errand transition carries a reason" | the reason check removed from the ticket's `transition` |
| Same queue, errands behind engineering work | "an errand waits its turn behind engineering work" | the errand priority raised above engineering's |
| The engineering lane's own tests still pass unchanged | `src/omnigent.test.ts` (untouched, 6 tests) and "an errand never runs on an engineering lane, and engineering routing and retry are unchanged" | the `kind` check moved below the engineering rule in `profileFor` |

One more test is not a wall and is named so: "LIMIT, pinned on purpose"
(see below). "only the adult who asked can say yes" has no control of its
own.

The controls were applied in two batches rather than one at a time (the test
lane is shared and slow). Each batch: the clean suite first, then the
mutations, then the acceptance file again, then every file restored and
checked byte-identical. Every failure was read to confirm the test failed for
the reason its control names, not as a side effect of another mutation.

- Clean: 32 of 32 pass (26 errand tests, 6 engineering unit tests).
- Batch one (23 mutations at once): 23 of the 26 errand tests failed, each at
  the assertion its control names. The 3 that still passed are the 3 that
  guard no wall: the card statement, "only the adult who asked can say yes"
  and the pinned LIMIT.
- Batch two (the two address rules and the approval re-check, on their own):
  6 tests failed. The home addresses reached the fake web ("the worker cannot
  reach the home network..."); a home name was accepted onto a plan; the errand
  refused with a No was run; the errand changed after its yes was queued; a
  night errand with no yes was queued. The sixth was the planted-instructions
  test, failing only on the wording of a refusal (see below).

Two walls were seen to be double. With the tool-list check removed, an unknown
tool was still refused (it has no handler). With the numeric-address rule
removed, a home address that was not on the plan was still refused by the
approved-sites check. The tests pin the first wall by its reason, so each
control still bites.

## What is NOT proven

- **No real cloud worker.** The worker is a script. Nothing here shows a real
  model following the brief, returning the result object, or behaving under
  the re-prompt. The production worker would be an Omnigent session started
  with the errand profile; that adapter is not built.
- **No real site.** The web is a set of planted pages. Redirects, pages that
  load other pages, slow or huge pages, CAPTCHAs and paywalls are untested.
- **The address rule decides on the written address only.** A public name
  that resolves to a home-network address is not covered (there is no
  resolver in the lab). Production must use the resolving check in
  `agent_safety`, and the design notes that check does not yet cover a driven
  browser.
- **No isolation is shown at the operating-system level.** "No repo, no
  memory" is proven for the tool door and the scratch directory this code
  hands out. It is not a container or network policy. A real worker process
  needs its own mount and network limits, which this lab does not build or
  test.
- **A page can still lie.** A false statement on an approved site reaches the
  card as that page's quoted words with its address (pinned by a test named
  "LIMIT"). Two pages that disagree are not reconciled; the first sourced
  claim stands.
- **The queue SQL is not re-proven here.** These tests drive the real claim,
  transition and reaper code against an in-memory stand-in that understands
  only the statements they issue. The proof of the SQL itself is the lab's
  existing e2e against real Postgres, which was NOT run for this slice (it
  needs the database and a live Omnigent session).
- **The night lane is a state and a sentence.** No night model was run; how
  well it does this job is unmeasured.
- **The scrubber matches facts as written.** A fact spelled differently,
  split across text, or implied (a postcode for a suburb) is not caught.
- **Delivery, the card's three actions, and "forget this errand" are fields
  only.** No surface draws the card and nothing acts on the buttons.
- **Per-day errand cap, tokens budget, attached documents** are in the design
  and not in this slice.

## Before anything beyond read-only

These are prerequisites, not follow-ups:

1. **The vendor-terms check** (ROADMAP Next 9, plus the errand-specific
   questions in the design: non-coding use of a coding plan, retention on the
   buyer's account, third-party site terms). Until it is done, this is a lab
   slice and not a product promise, read-only included.
2. **The kernel approval record.** The yes here is a hash on a ticket in
   memory. A real approval is a kernel record the ticket points to
   (`approvals` is an empty list today).
3. **The vault broker.** No sign-in, and so no errand that needs one, until
   the worker can be handed a session without ever seeing a secret.

## Open points for the owner

- The design's state list has no "approved, waiting for the lane" state. This
  slice shows that as `running` with the reason "waiting its turn in the
  single lane". A dedicated state may read better on a card.
- The design allows one retry of read-only work after an interruption. The
  brief for this slice said an interrupted run is never run again, so that is
  what is built: the retry is the adult pressing "ask again".
