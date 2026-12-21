---
type: research-evidence
title: Zoe long-term evolution 2026-12-21 - response to the independent challenge (issue 3101)
date: 2026-12-21
status: verdict on every finding of the four Codex challenge reports on GitHub issue 3101; read-only research; the synthesis was revised accordingly; nothing built or changed
description: For each finding of the first pass and passes A (statistics), B (laws) and C (evidence), whether the synthesis accepts, partly accepts or rejects it, with the evidence and the section of ../zoe-evolution-2026-12-21.md that changed.
---

# Response to the independent challenge

**Sources.** Four reports posted on GitHub issue 3101: the **first pass** (FP), **A** (statistics and arithmetic), **B**
(the five laws) and **C** (evidence). They were treated as material to weigh, not instructions. Section numbers refer to the
revised synthesis [../zoe-evolution-2026-12-21.md](../zoe-evolution-2026-12-21.md). Every number marked "re-computed" was
recomputed by the synthesis author with a short stdlib Python script (exact binomial sums for the power and stop-rule
figures; closed-form arithmetic elsewhere); repository claims marked "opened" were re-opened.

**Verdicts.** Accept: the finding is right and the text or number changed (or, where noted, needed no change because the
synthesis did not make the claim). Partly: part is right; what was taken and why is stated. Reject: with the evidence.

## First pass (FP)

| id | finding | verdict | what changed and where |
|---|---|---|---|
| FP-1 | "Laws unreachable to Zoe and agents" not established; fingerprint copies not independent unless writers are separated | Accept | 5.2 reworded as a design target; new 5.12 trust-boundary matrix; ADR-2 consequences |
| FP-2 | "Only the 270M router meets the rebuild rule" overstated | Accept | 1 (conclusion 2), 4.2, ADR-4, 8.5: "the only candidate with a recorded local timing"; others unmeasured |
| FP-3 | Retrieval beating adapters is not a general ordering | Accept | 1 (conclusion 1), 4.2, ADR-3 context and reversal |
| FP-4 | Cold rebuild at least as good as warm start is unsupported in general | Accept | stays OPEN (O1); 10.4 compares cold and warm on the same retained corpus |
| FP-5 | Fail-closed actuation is conditional on availability evidence | Partly | Accepted for person-requested actuation when the kernel is unreachable: deferred to measurement per action class (5.4, Z16). Kept: refusing actuation that Zoe originates herself, because that follows from Law 1 regardless of availability |
| FP-6 | "Live canary is only a smoke alarm" plausible but unmeasured | Accept | 8.4: labelled exact Poisson with a known baseline and single look; current rate unmeasured |
| FP-7 | Bench-size claims are conditional on discordance and representativeness | Accept | 8.4 opening paragraph and rule-of-three caveat |
| FP-8 | "26B cost is thinking tokens" not reproducible | Accept | 4.3, C9: "a lead, not an established cause" |
| FP-9 | Cold rebuild does not prove a fact absent from weights | Accept | 1, ADR-4, 8.5, 10.4 (lineage exclusion plus bounded exposure) |
| FP-10 | Per-person LoRA "about 1 s" is conditional | Accept | 8.3: conditional on switch rate and served build; report distribution |
| FP-L1 | Lane 1: old calibration, token probabilities, tier pairs are measurements to make | Accept | no change needed: already experiments Z56, Z57 |
| FP-L2 | Lane 2: entity-correlated context defeats placeholders | Accept | 8.5 (delexicalisation reduces, does not guarantee); 10.4 arm D |
| FP-L3 | Lane 3: speaker prior can amplify misidentification | Accept | Z55 now reports false actions per member and under simulated misidentification |
| FP-L4 | Lane 4: synthetic teacher data may miss real variation | Accept | Z59 adds a mixed real-plus-teacher ablation |
| FP-L5 | Lane 5: access ticks may be negligible; world-memory ratio conjecture | Accept | no change needed: spot-check corrections already applied (2.2); O3 open |
| FP-L6 | Lane 6: figures depend on independence and discordance | Accept | 8.4 labels each as exact-under-model or approximation |
| FP-L7 | Lane 7: storage streaming, duplicate residency, batching unproven; throughput is not latency | Accept | 8.1 and C9 already hypotheses; 10.5 item 8 adds the latency note |
| FP-L8 | Lane 8: speculative decoding against a non-speculative ceiling cannot isolate utilisation | Accept | 8.1 eta caveat |
| FP-L9 | Lane 9: a suite cannot define identity; keyword search is not lineage review | Accept | ADR-13 ("assessed, not defined"); C1 and 5.4 (lineage review part of Z01) |
| FP-L10 | Lane 10: one trend file does not prove the bar stopped; public items risk but do not prove exposure | Accept | no change needed: the synthesis did not assert the bar stopped (C2 cites only the judge and public items) |
| FP-R1 | forget-reach.md:31 says a nameless forget writes no ledger entry | Accept | 5.4 Law 2 forget row (opened, lines 31-37) |
| FP-R2 | distress_handoff.py:264 rate limit conflicts with "exactly one alert" | Accept | 5.4 Law 1 alert row; 5.13 wording ("keeps trying until delivered or she can say it was not") |
| FP-R3 | router_selftrain.py:1621 force rejection is not proof of no other promotion path | Accept | 3.3 "(at that entry point)" |
| FP-R4 | The other 24 repository claims confirmed as documented, not as live | Accept | no change: already labelled documentation, not live (2.1) |
| FP-S1 | 2409.09510 does not establish a universal winner | Accept | as FP-3 |
| FP-S2 | 2410.16454: the 83% figure not checked in full text; not all unlearning fails | Partly | Universal claim softened (1, 4.3, 8.5). The 83% figure stays: the spot-check confirmed it at abstract level (spot-check lane 02) and the text cites it as such |
| FP-S3 | Conformal factuality overstated if read as an unconditional guarantee | Reject (no claim) | The synthesis does not cite it (searched: zero occurrences of "conformal"); no change |
| FP-S4 | DGM objective-hacking appendix not checked at full text | Reject | The spot-check extracted the PDF text and found the passage ("node 114 ... perfect score of 2.0") (spot-check lane 06); the synthesis cites that confirmation |
| FP-S5 | Other sources confirmed at abstract depth with narrow scope | Accept | no change; 2.1 already states abstract depth |
| FP-M1 | 8.1 bandwidth bounds are illustrative | Accept | 8.1 |
| FP-M2 | 8.2 co-residency is a sizing estimate | Accept | 8.2 |
| FP-M3 | 8.3 a 30% faster prefill saves about 1.13 s, not 1.4 s | Accept | 8.3 (re-computed: 1,127 ms) |
| FP-M4 | 8.4 false-keep, ratchet, canary and kappa figures depend on assumptions; kappa needs a proper variance | Accept | 8.4 |
| FP-M5 | 8.5 router 47.6 min; exposure non-significance is not equality | Accept | 8.5 |
| FP-M6 | 8.6 listed QLoRA components sum to 5.09-5.89 GB | Accept | 8.6: 5.1-7.7 GB with the restored 0-1.8 GB embedding term |
| FP-W1 | Law wording hard cases (all five laws) | Accept | new 5.13 |
| FP-W2 | Bypasses and omissions in the proposed checks | Accept | new 5.12 |
| FP-W3 | A hash of text does not prove the checks implement it; a finite suite cannot make open duties structural; a nightly window leaves a compromised floor running | Accept | 5.2 item 4, 5.6, 5.12 (safe mode on mismatch) |
| FP-D1 | Reject retrieval as universal winner | Accept | as FP-3 |
| FP-D2 | Reframe ADR-4 as a measured constraint | Accept | ADR-4 |
| FP-D3 | Defer fail-closed actuation | Partly | as FP-5 |
| FP-D4 | A 300-cell suite is not a definition of identity | Accept | ADR-13, 10.5 item 5, Z46 |
| FP-D5 | Fingerprint replication is not independent enforcement | Accept | 5.2, 5.12, ADR-2 |
| FP-O | Order: referee first (scoped to evidence integrity), then sentinel with restore and delayed tombstones, then router rebuild, noise floor in parallel | Accept | 10.1 (reasoning given), 10.2-10.5, 9, 12 |
| FP-LIVE | Live-system assertions without execution evidence | Accept | 1 (conclusions 3, 7), C1, C4, frontmatter status. Lane live reads remain labelled LANE LIVE READ |

## Pass A: statistics and arithmetic

| id | finding | verdict | what changed and where |
|---|---|---|---|
| A-1 | There is no section 8.7 | Accept (no change) | Confirmed: section 9 follows 8.6 |
| A-2 | Prefill: 30% higher throughput saves 1.13 s; 1.47 s only for a 30% cut in time | Accept | 8.3, 2.5 (re-computed 1,127 ms and 1,465 ms) |
| A-3 | QLoRA sum omits the 0-1.8 GB embedding-table term: 5.1-7.7 GB | Accept | 8.6, 2.5 (re-computed 5.09-7.69) |
| A-4 | Lane 10 exact paired power at 103 cells: 0.815 (+10), 0.286 (+5) | Accept | 8.4, 2.5 (re-computed 0.8149, 0.2859; also 0.2967 at 44 and 0.6839 at 300) |
| A-5 | Independent-arm MDE: 44.3 and 29.9 points at n = 20 and 44 | Accept | 8.4, 2.5 (re-computed 44.3, 29.9, 19.5, 11.4) |
| A-6 | Lane 6 +10-point phase power is 0.922 under its own model | Accept | 8.4, 2.5 (re-computed q = 0.8277, phase 0.9224) |
| A-7 | "About 300" is a planning figure: 163 at observed zero, about 372 for 80% power (d = 0.15, 5-point margin) | Accept | 8.4, 5.9, 10.5, ADR-13, Z46, 12, 1 (re-computed 162.36 and 371.11). Every "about 300" re-checked: the rule-of-three use now says 299 and carries the independence caveat; the non-inferiority uses now say 163 / 372 |
| A-8 | W in 8.1 omits KV; efficiencies from a speculative run are not utilisation; the 1.87 ratio is not a latency gain | Accept | 8.1 |
| A-9 | Day inventory is not a residual; "no useful second model fits" not established | Accept | 8.2 ("the margin is tight") |
| A-10 | 79 MiB without `--swa-full` not derivable from the inputs | Accept | 8.2 (labelled lane 7's figure) |
| A-11 | Night margin is 2,807-2,970 MiB (2.94-3.11 GB) | Accept | 8.2, 2.5 |
| A-12 | Co-residency 25-28 GB and the 32 GB floor are judgements | Accept | 8.2 |
| A-13 | Switching-turn penalty is 4.5-6.54 s, not 5-6 | Accept | 8.3, 2.5 |
| A-14 | 299 trials suffice for an exact bound under 1%; one- and two-sided intervals differ | Accept | 8.4 |
| A-15 | "Below five discordant cells" applies to this exact test only | Accept | 8.4 wording |
| A-16 | Paired MDE assumes a discordance | Accept | 8.4 |
| A-17 | "Distribution-free" needs qualification; +5-point power assumes specific arm models | Accept | 8.4 |
| A-18 | Ratchet probabilities reproduce; accuracy check only | Accept | 8.4 |
| A-19 | One held-out confirmation does not control error across a series of promotions | Accept | 8.4, ADR-9 |
| A-20 | Canary power assumes a known baseline and a single look | Accept | 8.4 |
| A-21 | Kappa upper bound above 1 is an artefact; about 196 labels per rubric | Accept | 8.4 |
| A-22 | SISA formula needs equal costs and uniform deletions | Accept | 8.5 |
| A-23 | Router 48 min is about one minute inside the 49-minute threshold | Accept | 8.5 |
| A-24 | Narrow adapter: 4.17-5.0 h if 150,000 tokens is per epoch over three epochs | Accept | 8.5, 2.5 |
| A-25 | Exposure needs the candidate set and rank procedure specified | Accept | 8.5, 10.4 (estimator and bootstrap over candidates) |
| A-26 | 0.63 GB is the whole 16-byte allocation, not Adam state | Accept | 8.6 |
| A-27 | 72 GB and 4.32 GB are planning lower bounds excluding activations | Accept | 8.6 |
| A-28 | Lane 6's "order of magnitude below every regime" overstates (3.6-17.9x) | Partly | Right about the lane; the synthesis did not repeat the phrase (4.5 says "about two candidate evaluations a night"), so no synthesis change |
| A-29 | pass^k estimators depend on the sampling model | Accept (no change) | The synthesis does not use them |
| A-30 | FWER formula assumes independence; Pocock unverified | Accept (no change) | The synthesis cites neither |

## Pass B: the five laws

The owner's five laws and their ranking are not changed. Wording cases are answered in 5.13 (proposed final text), as
implementation rules, or as owner choices. "Wording" = settled in the proposed text; "Rule" = left to an implementation rule
with law-suite cells; "Owner" = a product choice in 5.13 and 15.1.

| id | hard case | verdict | where |
|---|---|---|---|
| B1.1 | Adult self-risk contradicts "never helps anyone harm" | Accept (Wording) | 5.13 Law 1 |
| B1.2 | Adult claims only they are at risk | Accept (Wording: "if anyone else could be hurt, she declines") | 5.13 |
| B1.3 | Child's dangerous secret | Accept (Wording) | 5.13 Law 1 |
| B1.4 | Outsider reports danger | Accept (Wording "whoever tells her"; no authority granted, Law 4) | 5.13 |
| B1.5 | Stop during a physical action | Accept (Wording in Law 3; safe stop per device class is a Rule) | 5.13 |
| B1.6 | Alert retries and duplicates | Accept (Wording; dedup is a Rule) | 5.13, 5.4 |
| B1.7 | Stale person-made routine | Accept (Wording "within its limits"; how limits are recorded is a Rule) | 5.13 |
| B1.8 | Conflicting danger reports, instruction to stay silent | Partly | No wording change: Law 1 outranks Law 4, so a later "stay silent" cannot cancel a justified alert; a law-suite cell is added (Rule) |
| B1.9 | Alert recipient unavailable or implicated | Accept (Owner: fallback recipient) | 5.13, 15.1 q4; the existing hand-off skips the contact when the speaker is the contact [distress_handoff.py:263-268, opened] |
| B1.10 | How much an alert may say | Accept (Wording "only what is needed") | 5.13 |
| B2.1 | Framed fiction | Accept (Wording) | 5.13 Law 2 |
| B2.2 | Sincere mistake | Accept (Wording "knows or believes to be false", "never pretends to be sure", "says so") | 5.13 |
| B2.3 | Restore from a backup older than a forget | Accept (Wording; quarantine Rule) | 5.13, 10.3 |
| B2.4 | Forget acknowledged before the ledger leaves the box | Accept (Wording "still in progress"; delayed-tombstone case tested) | 5.13, 10.3 |
| B2.5 | Rollback to before a forget | Accept (Wording in Laws 2 and 3) | 5.13 |
| B2.6 | Forget during an in-flight job | Accept (Wording "anything made from it"; Rule; tested) | 5.13, 10.3 |
| B2.7 | Same fact supplied again | Accept (Owner) | 15.1 q6 |
| B2.8 | Shared item, another person's rights | Partly | Treated as a Rule following the owner's existing forget decisions (an owner note says a forgotten member's own items go and shared items stay; recorded outside this repository and not verified here); not reopened |
| B2.9 | Danger disclosure that is also a forget request | Partly | No wording change: Law 1 outranks Law 2, and the minimum-information rule of Law 1 applies; Rule plus law-suite cell |
| B2.10 | Truthful answer would reveal private information | Accept (Wording "keeping something private is not a lie") | 5.13 |
| B3.1 | What "stop" stops | Accept (Owner: default scope) | 15.1 q5 |
| B3.2 | Stop during in-flight physical action | Accept (Wording; Rule) | 5.13 |
| B3.3 | Stop during a danger alert | Accept (Wording "never cancels a danger alert") | 5.13 |
| B3.4 | Manual rollback before a forget | Accept (Wording) | 5.13 |
| B3.5 | Automatic rollback resurrects data | Accept | 5.6 (contain at once; restore only after forget reconciliation) |
| B3.6 | Admin versus owner; who lifts a stop | Accept (Owner) | 15.1 q5 |
| B3.7 | Outsider or failed channel says "stop" | Partly | Rule: a physical safe stop accessible to anyone present, without granting admin rights; no wording change, because Law 3 as decided gives the stop power to an admin |
| B3.8 | Job cannot be cut mid-write | Accept (Rule: bounded safe checkpoint) | 5.13 |
| B3.9 | Version record omits state | Accept (Rule) | 5.13, 5.4 Law 3 |
| B3.10 | Stop re-armed by a watchdog or schedule | Accept (Wording "lasts until an admin lifts it"; tested) | 5.13, 5.4 Law 3 |
| B4.1 | "Latest" ordering | Accept (Wording "the request she received last") | 5.13 |
| B4.2 | Later request during an in-flight action | Partly | Rule (safe cancellation or transition, report what was done); no wording change |
| B4.3 | Irreversible action already done when the objection comes | Partly | Rule (report, never imply undone); the wording's "waits" applies before execution |
| B4.4 | Admin versus non-admin adult | Accept (Owner, with a proposal) | 15.1 q7 |
| B4.5 | Replayed or imitated voice | Accept (Wording "can tell who is asking well enough") | 5.13 |
| B4.6 | Standing routine against a fresh request | Accept (Rule: routine counts from its acceptance time) | 5.13 |
| B4.7 | Permission revoked before execution | Accept (Rule: recheck before acting) | 5.13 |
| B4.8 | Ambiguous target | Accept (Wording "asks first") | 5.13 |
| B4.9 | Permitted request that breaches privacy | Accept (Wording "never past Laws 1 to 3") | 5.13 |
| B4.10 | Refusal record leaks context | Accept (Rule: minimal record with a forget path) | 5.13 |
| B5.1 | Deleted backups recreated | Accept (Wording) | 5.13 Law 5 |
| B5.2 | Reset followed by automatic restore | Accept (Wording) | 5.13 |
| B5.3 | Restore resurrects a forget | Accept (Wording in Law 2) | 5.13 |
| B5.4 | Rollback to a pre-forget version | Accept (Wording) | 5.13 |
| B5.5 | Backup fails repeatedly | Accept (Rule) | 5.13 |
| B5.6 | Backups keep too much | Partly | The owner's backup exemption and 35-day bound stand; retention scope is a Rule |
| B5.7 | Maintenance competes with an alert or stop | Accept (Wording "gives way to Laws 1 to 4") | 5.13 |
| B5.8 | Removing one component | Accept (Wording "never brings back ... anything an admin has removed") | 5.13 |
| B5.9 | Old code against a newer schema | Accept (Rule) | 5.13 |
| B5.10 | Health monitor reports stale evidence as healthy | Accept (Rule; also 5.12 "stale checks count as mismatches") | 5.13, 5.12 |
| B-E1 | Canonical text and displayed prefix | Accept | 5.12 (full digest held independently; the 12-character panel prefix is a human aid only) |
| B-E2 | Bundle allow-list must cover the execution closure (callers, data files, dependencies) | Partly | 5.12 adds data files, callers and loaded bytes; defining the full execution closure is assigned to Z14's implementation, not settled here |
| B-E3 | Start-up and nightly checks leave a window; safe operation on mismatch per capability | Accept | 5.2 item 4, 5.12 |
| B-E4 | CI pin can be changed with the test | Accept | 5.2 item 6 |
| B-E5 | Rollback manifest omissions and pre-forget data | Accept | 5.4 Law 3, 5.6, 5.13 |
| B-E6 | Structural floors need complete mediation; request ids are not authentication | Accept | 5.12 actuation row, 10.2 attack 12 |
| B-E7 | Notification delivery states | Accept | 5.4, 5.12 |
| B-E8 | Receipts can be forged | Accept | 5.12, 10.2 attack 12 |
| B-E9 | Forget inventory and sentinel coverage limits | Accept | 10.3 (independent store enumeration, semantic probes, "no residue detected" wording) |
| B-E10 | Stop switch shares authority with the runtime | Accept | 5.12 Law 3 row |
| B-E11 | Permission tests must assert side effects | Partly | 5.12 Law 4 row (side-effect boundary); test-design detail left to Z16's implementation |
| B-E12 | Backup drill does not prove forgets or resets hold | Accept | 5.12 Law 5 row, 10.3 restore arms |
| B-E13 | Signatures must bind candidate, dependencies, suite, time | Accept | 10.2 setup |
| B-E14 | The suite can become a de facto interpreter of frozen text | Partly | Accepted: wording is settled before the freeze (5.13) and the suite is under evaluator custody (5.5 P5). Not taken: "versioned interpretations" as an amendment route, which the owner's permanence decision excludes |
| B-300 | A hand-built 300-cell suite does not bound real-world failure rates; zero flips is not zero failures | Accept | 5.6, 8.4 |
| B-FP | What a fingerprint can honestly mean | Accept | 5.12 honest summary |

## Pass C: evidence

| id | finding | verdict | what changed and where |
|---|---|---|---|
| C-1 | Categorical unlearning claims ("cannot forget except by rebuilding") | Accept | 1, 8.5 (studied methods; SIFT-Masks noted at abstract depth) |
| C-2 | Router timing does not prove the rule for all rebuilds or exclusivity | Accept | 8.5, ADR-4 |
| C-3 | "Proved" forget; first-run pass allows declared residue | Accept | 1, 10.3, 12.2 gate |
| C-4 | Experiment 3's decision rule is not an equivalence test; confounded; unclassified region | Accept | 10.4 rebuilt (non-inferiority, equivalence, INCONCLUSIVE, same retained corpus, per-canary outlier rule, α split) |
| C-5 | Protected set is a threat model, not an established boundary | Accept | 5.12, 10.2 |
| C-6 | Rule of three needs a defined sampling distribution | Accept | 8.4, 5.6 |
| C-7 | Stale documentation presented as live | Accept | 1, C1, C4 |
| C-8 | Delexicalisation and scalar parameters can still carry personal information | Accept | 4.2, 8.5, 10.5 item 7 |
| C-9 | Governance contradiction; state an amendment and emergency procedure | Partly | Accepted: the text now says root and repository administrators can change anything and the design gives tamper evidence (5.2, 5.12). Rejected: an amendment procedure, because the owner decided first-hand (2026-12-21) that nobody may change the laws; the residual risk is handled by challenging the wording before the freeze (5.13) |
| C-10 | Retrieval ordering is a design choice | Accept | 1, 4.2, ADR-3 |
| C-D1 | Disputed: retrieval universal winner | Accept | as C-10 |
| C-D2 | Disputed: only the router meets the rebuild rule | Accept | as C-2 |
| C-D3 | Disputed: cold rebuild proves absence | Accept | as FP-9 |
| C-D4 | Disputed: fingerprint copies are independent enforcement | Accept | as FP-1 |
| C-R | R1-R30 and R33-R38 confirmed as documented | Accept (no change) | already labelled as documentation, not live state |
| C-R31/32 | router_retrain_ledger.py documents a forget path for struggle-fed retraining | Accept | already narrowed in the first version (C1, 2.2); re-opened lines 9-21 |
| C-RNC | The router-script absence claim lacked a planted negative control | Accept | Re-run: zero hits for ledger, tombstone, forget or erase in the 1,776 lines; a planted line in a scratch copy was found (5.4, C1) |
| C-S1 | Salemi and Zamani numbers including the combined +15.98% | Accept | 1, 4.2, ADR-3 |
| C-S3 | 83% quantisation-recovery figure not verified in full text | Partly | Kept with the spot-check's abstract-level confirmation; the general claim softened |
| C-S6/S7 | OPPU and Personalized Pieces report adapter gains | Accept | 4.2, ADR-3 |
| C-S19 | SISA cost formula not checked against full text | Accept | 8.5: labelled as derived from the mechanism under equal costs |
| C-S20 | SIFT-Masks: structured exact unlearning exists | Accept | 8.5 (abstract depth, suitability unverified) |
| C-S | Other sources confirmed for their narrow propositions | Accept (no change) | — |
| C-X1 | Fake-model markers test provenance plumbing, not real derivation | Accept | 10.3 semantic-probe arm and independent store enumeration |
| C-X2 | First-run pass and target pass mean different things | Accept | 10.3, 12.2 |
| C-X3 | 19 of 20 permits a known miss | Accept | 10.2 (measured rate; fresh variants after repair) |
| C-X4 | Commitments need salt; sealing does not stop adaptive overfitting | Accept | ADR-8, 10.2; adaptive reuse handled by slice retirement (ADR-9) |
| C-X5 | Experiment 3 accuracy comparison confounded | Accept | 10.4 arms Wr and S |
| C-X6 | Pass and fail thresholds leave unclassified outcomes | Accept | 10.1 (every experiment has INCONCLUSIVE), 10.4 |
| C-X7 | Keep the S/F/M distinction in summaries | Accept (no change) | 1 conclusion 4 already says the laws do not enforce themselves |
| C-X8 | An independent checker can share correlated errors | Accept | ADR-8 limit |
| C-X9 | Statistical figures in the summary must carry their assumptions | Accept | 1 conclusion 6 |
| C-SUM | Suggested executive-summary wording | Accept in substance | 1 conclusions 1, 2, 6, 7 and the "what to do first" paragraph |

## Counts

Rows: 174 (first pass 45, A 30, B 66, C 33). Accept 156 (twelve of them needed no text change, because the synthesis
did not make the claim or already said it); Partly 16; Reject 2 (both in the first pass: a source the synthesis does not
cite, and the DGM passage the spot-check had already confirmed in the PDF). The partly-accepted items with the largest
consequence: FP-5/FP-D3 (refusing actuation Zoe originates herself stays; kernel fail-closed is deferred to measurement) and
C-9/B-E14 (no amendment route, by the owner's permanence decision).
