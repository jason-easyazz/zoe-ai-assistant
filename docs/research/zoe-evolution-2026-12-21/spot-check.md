---
type: research-evidence
title: Zoe long-term evolution 2026-12-21 - adversarial spot-check of the ten lane reports
date: 2026-12-21
status: adversarial spot-check of the ten lane reports; sample-based, not exhaustive
description: A sample of each lane's load-bearing repository claims, outside sources and calculations was re-opened and re-derived to find what is wrong before the synthesis is written.
---

# Adversarial spot-check of the ten lane reports

## Method and sample sizes

- **Who did the checking.** One coordinator and six helper checkers, each working read-only on two lanes. The helpers used the same brief and evidence labels as the lanes. I re-checked every WRONG verdict and the most consequential findings myself before writing this file. Where I overturned a helper's verdict, the table says so.
- **Repository.** Claims were checked against the research worktree, which is a copy of `main` as of today. Nothing was executed, no tests were run, git was not used and the live box was not read. Two calculations were redone with plain arithmetic.
- **Untracked working notes.** Several lanes cite planning notes that are not in the repository: the 26B run sheet of 2026-12-07, the night-window deep dive of 2026-12-13 and the night plan of 2026-12-13. These are untracked files in the coordinator's worktree. I read them only for the 26B figures and call them "working notes" below.
- **Sample per lane.**
  - Repository claims: 10 to 13 per lane, 119 in total. The brief asked for six; the checkers took more where a claim carried a recommendation.
  - Outside sources: 6 to 9 per lane, 75 in total.
  - Calculations: 2 to 8 per lane.
  - Every lane also got a label-honesty pass and a live-state pass.
- **Verdicts.**
  - CONFIRMED: the claim is true as stated.
  - WRONG: the claim is false.
  - STALE LINE: the claim is true but the cited line number has moved.
  - OVERSTATED: the claim is true in part.
  - For sources: MISQUOTED, NOT IN SOURCE, SOURCE NOT FOUND (the reference itself does not resolve) and ABSTRACT-ONLY.
  - For calculations: REPRODUCED or DIFFERENT.
- **Overall result.**
  - SOURCE NOT FOUND: none. No arXiv id that was opened pointed to a different paper than the one named.
  - WRONG repository claims: four, plus one wrong detail.
  - MISQUOTED: two, both mild.
  - Most problems are of three kinds: stale evidence presented as current, numbers lifted from untracked working notes, and DEMONSTRATED labels on sources that were never opened.

## Lane 01: cognitive architecture and metacognition

Counts: 13 repository claims (9 CONFIRMED, 2 OVERSTATED, 1 STALE LINE, 1 WRONG). 7 sources (7 CONFIRMED, all at abstract depth except the Nature paper). Calculations: 4 REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| Legacy router head right only 60-77% in its 0.80-0.95 confidence band | docs/IDEAS.md:130 | CONFIRMED | "the 0.80-0.95 band is only 60-77 % right". This is a September figure for the legacy head, and the lane says so. |
| The self-model is shadow-only; listed under "Exists, shadow or log-only" | lane 445, 484 | WRONG (per the docs) | docs/knowledge/index.md:35 says "`ZOE_SELF_MODEL=enforce` LIVE as of 2026-10-18". `shadow` is only the code default. I re-checked this myself. Whether it is enforced on the box today is not verified. |
| The night mind's output was unread "for weeks" | docs/knowledge/night-mind.md:115-119 | OVERSTATED | The cited text covers 2026-10-13 to 2026-10-18, about five days. |
| "One household's week of 51 brain turns" | docs/research/samantha-frontier-2026-11-11.md:30 | OVERSTATED | The source says "51 real household brain turns" and gives no period. The lane's night-audit budget of about 7 per night rests on the assumed week. |
| 0 of 42 night-mind threads raised; memory used in 2 of 32 member replies | samantha-frontier-2026-11-11.md:18 | CONFIRMED | Quoted exactly. |
| 29 `answered = ...` call sites in `_resolve_tiers`, first match wins | services/zoe-data/fast_tiers.py:1258-1450 | CONFIRMED with a caveat | The count is right (29). The finding calls them "29 deterministic tiers", but call sites are not tiers. The lane itself admits this ("not a semantic count"). |
| Temperature-scaled calibration lives in router_two_stage.py:440-475 | lane 42-45 | STALE LINE | Lines 440-475 are the lazy loader. The formula is at 484-492. The default policy is `legacy`, as stated. |
| Bare 4B fails three of four honesty cells | docs/knowledge/self-model.md:122-132 | CONFIRMED | S28, S30 and S31 fail 3/3; all cells pass with `enforce`. |

| Source | Verdict | Note |
|---|---|---|
| Farquhar et al., Nature 630 (semantic entropy) | CONFIRMED | AUROC 0.790 vs 0.691, 30 combinations, ten generations. |
| Lindsey, Anthropic 2025 (introspection) | CONFIRMED | "about 20% of the time". |
| Lin et al., arXiv 2504.13171 (sleep-time compute) | CONFIRMED (abstract) | 5x less compute; 13% and 18%; 2.5x. |
| Lu et al., arXiv 2410.12361 (ProactiveBench) | CONFIRMED (abstract) | F1 66.47%. The lane reads F1 as "wrong one time in three". That is not what F1 means, and it is the lane's own interpretation. |
| Kapoor et al., arXiv 2406.08391 | CONFIRMED | About 1,000 graded examples, LoRA. |

**Calculations (all REPRODUCED).**
- Wilson lower bounds: 40/40 gives 0.912 and 38/40 gives 0.835.
- Certification counts: 149 decisions with zero errors and 236 with one error, for a 2% bound at 95%.
- Night-audit cost: 7.5 to 12 minutes.

**Label honesty.**
- Four sources the lane could not open carry a DEMONSTRATED bracket: the Common Model of Cognition, LIDA, Pezzulo et al. and Voice Activity Projection. The lane's own source list marks them NOT VERIFIED.
- Four "no mainstream project does X" claims carry no search record.

## Lane 02: continual learning and unlearning

Counts: 13 repository claims (11 CONFIRMED, 2 OVERSTATED). 8 sources (8 CONFIRMED, two with minor overreach). Calculations: 1 DIFFERENT, the rest REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| The struggle-fed retrain ledger tombstones forgotten examples and flags `needs_retrain` | services/zoe-data/router_retrain_ledger.py:9-21 | CONFIRMED | "weights cannot unlearn ... flagged `needs_retrain`". I re-read it. |
| A flagged generation is never a warm-start parent | scripts/maintenance/router_struggle_retrain.py:507-524 | CONFIRMED | |
| The self-train ratchet's stored text and trained generations have no forget-inventory row | docs/knowledge/forget-reach.md:59 | CONFIRMED | Negative control (mine): zero hits for forget, ledger or tombstone in `labs/router-selftrain/`, and no weights row in forget-reach.md. |
| The replay corpus "holds no household data" | router_struggle_retrain.py:13-15 | OVERSTATED | labs/functiongemma-finetune/README.md:70-71 seeds the chat negatives from the setfit corpus. labs/setfit-router/README.md:134 says that corpus includes "hand-committed REAL misroutes". The lane did not trace where those rows came from. |
| "4 struggle events in 30 days": the loop is built ahead of its data | docs/architecture/struggle-detector.md:205 | OVERSTATED (stale) | This is an October measurement, used in December as if current. |
| The self-improver is "built, NOT scheduled" | docs/knowledge/self-improver.md:11 | CONFIRMED (dated 2026-11-05) | |

| Source | Verdict | Note |
|---|---|---|
| Zhang et al., arXiv 2410.16454 (unlearning undone by quantisation) | CONFIRMED (abstract) | 21% and 83%, ICLR 2025. This carries the lane's ADR-2. |
| Lin et al., arXiv 2510.15103 (sparse memory finetuning) | CONFIRMED | 89%, 71% and 11% forgetting. |
| Yang et al., arXiv 2502.11177 (model editing) | CONFIRMED | 38.5% vs 96.8%. |
| Salemi and Zamani, arXiv 2409.09510 | CONFIRMED (abstract) | +14.92% and +1.07%. The +15.98% baseline is not stated on the page. |
| Ibrahim et al., arXiv 2403.08763 | OVERSTATED (slightly) | At 10B only the English-to-English shift was tested. |

**Calculations.**
- **LoRA trainable fraction: DIFFERENT.**
  - Rank 16 on a 2,048 x 2,048 matrix trains 16 x (2,048 + 2,048) = 65,536 parameters.
  - 65,536 / 4,194,304 = 1.56%. The lane says 0.4%.
  - No recommendation depends on this number.
- **Training-budget arithmetic: REPRODUCED.** The input it rests on does not hold. The "0.5 hour per normal night" conflicts with the lane's own repository fact that a router round is skipped when less than 49 minutes is left.

## Lane 03: personalised models

Counts: 10 repository claims (9 CONFIRMED, one of them on stale evidence; 1 OVERSTATED). 9 sources (9 CONFIRMED, three partly abstract-only). Calculations: 5 REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| A full re-prefill is 3.4-4.4k tokens at about 670 tok/s, 5.1-6.7 s; one server slot | docs/knowledge/brain-prefix-cache-2026-10-12.md:11,15 | CONFIRMED | This was measured on build b11194. The lane applies it to b13004 without saying so. |
| A LoRA change clears the slot cache unless every adapter is an activated LoRA | llama.cpp b13004 server source | CONFIRMED | The checker read the source lines. |
| `router_selftrain.py` never uses the retrain ledger; no forget row for trained router weights | scripts/maintenance/router_selftrain.py; forget-reach.md | CONFIRMED | This is the lane's strongest finding. The checker's negative control and mine both return zero hits. |
| Governance forbids mirroring and flattery (emotional-safety-note.md:71-82) | lane 220-222 | OVERSTATED | Lines 71-82 are about who may write the persona. Only manner-block.md:15-17 and :23 support the claim. |
| Owned user turns were 0 on several days, so data volume is the binding constraint | docs/knowledge/night-window.md:482 | CONFIRMED but STALE | October evidence, used as if it describes today. |
| Revoking speaker consent leaves the adapted vector | biometric-retention-policy.md:45-48 | CONFIRMED | |

| Source | Verdict | Note |
|---|---|---|
| PersistBench, arXiv 2602.01146 | CONFIRMED | 18 models; leakage median 53%, sycophancy median 97%. |
| Jain et al., arXiv 2509.12517 | CONFIRMED | 38 users, +45%. |
| LoRA-Leak, arXiv 2507.18302 | CONFIRMED (abstract) | AUC 0.775. The "base model as reference" detail is not on the abstract page. |
| aLoRA, arXiv 2504.12397 | CONFIRMED | |
| Cao et al., arXiv 2606.04547 | CONFIRMED (abstract) | "130 times fewer" parameters. |

**Calculations.** All five REPRODUCED:
- Per-person LoRA latency: about 1 s on average, 4.5 to 6.5 s on a switch.
- E1 cost: 375 steps, 17 minutes on the GPU.
- E4 cost: about 1.4 hours. This may be up to twice as high if gradient accumulation is assumed.

## Lane 04: architectures and training

Counts: 12 repository claims (9 CONFIRMED, 1 wrong detail, 1 STALE LINE, 1 OVERSTATED). 7 sources (7 CONFIRMED). Calculations: 8 REPRODUCED, with one internally inconsistent cost line.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| A search of `router_selftrain.py` "finds only an unrelated comment at line 1622" | lane 307 | WRONG in detail; conclusion holds | The search returns nothing at all. Line 1622 contains none of the searched words. |
| The forget inventory has no row type for trained weights | forget-reach.md | CONFIRMED | |
| GPU about 2.7 s per step vs about 53 s on the CPU; a round is about 680 steps and 33 minutes, skipped under 49 minutes | docs/knowledge/router-selftrain-loop.md:230-241 | CONFIRMED | |
| 71 hand-committed real misroutes feed stage-1 training | labs/setfit-router/README.md:134 | CONFIRMED | A good catch, which lane 02 missed. |
| Self-improver "built, not scheduled" at self-improver.md:14-16 | lane 286 | STALE LINE | The statement is at line 11 and is dated 2026-11-05. |
| The 26B decodes about 4 tok/s; this figure drives the P1 cost | lane 387 | OVERSTATED | The only source is the run sheet's planning assumption ("At 4 tok/s ... Not measured"). See the cross-lane section for measured figures. |

| Source | Verdict | Note |
|---|---|---|
| Thinking Machines, on-policy distillation | CONFIRMED | The lane omits that the original model scored 85% on IF-eval, so distillation to 83% did not fully restore it. |
| Qwen3 report, arXiv 2505.09388, Table 21 | CONFIRMED | 67.6 / 17,920 and 74.4 / 1,800. |
| ARC Prize analysis of HRM | CONFIRMED | 41% was on the public evaluation set and 32% on the semi-private set. The lane implies they were the same set. |
| Gemma 4 model card | CONFIRMED | 25.2B total, 3.8B active, 128 experts. |
| Anthropic consumer terms (training clause) | CONFIRMED (quote) | The lane's bold "distillation is prohibited" is a legal interpretation, not a fact. |

**Calculations.**
- Wilson interval for 73/81: 81.7% to 94.9%. REPRODUCED.
- QLoRA memory: 5.1 to 7.7 GB. REPRODUCED.
- P1 cost: 150,000 tokens / 4 tok/s = 10.4 hours. REPRODUCED. The same bullet also says "~2 h", which should be deleted. The 4 tok/s input is itself unmeasured.

**Label honesty.** Five DEMONSTRATED tags rest on sources the lane's own source list says it saw only in a search summary:
- Qwen3-Omni
- Granite 4.0-H
- Gemma 3 QAT 54%
- NVIDIA 102.4 GB/s
- Mehl et al. words per day, which is the base of the lane's tokens-per-year arithmetic

## Lane 05: memory consolidation

Counts: 12 repository claims (7 CONFIRMED, 3 OVERSTATED, 1 WRONG, 1 unverifiable). 7 sources (4 CONFIRMED, 1 OVERSTATED, 2 ABSTRACT-ONLY). Calculations: REPRODUCED, except one input that conflicts with lane 07.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| Experiment E2 runs the 12B, 26B and 4B "through llama.cpp b13004 as served" | lane 801 | WRONG | docs/knowledge/night-window.md:628 makes the 26B fall back to the 12B unless the binary "is the b11194 build". The night path is pinned to b11194. I re-checked this myself. |
| N3: dropping the REM pass's `tick_access` call stops access-count inflation | services/zoe-data/memory_digest.py:3198 | OVERSTATED (the fix would not work) | The neighbour fetch just above uses `svc.search`, and `search` already schedules a tick on every hit (memory_service.py:3044). |
| Hindsight's 32k reflection "failed the precision veto" | memory-bakeoff-decision-2026-10-08.md:82-88 | OVERSTATED | The record calls the VETOED label "an instrument outcome, not proof". |
| The 4B searched memory in 36 of 100 turns and retired a changed fact 0 of 10 times | bake-off record :75-77 | OVERSTATED | True for two arms. For the third arm, the 0/10 measures the write path, not the brain. |
| Nothing in production calls the structured-claims module | services/zoe-data/memory_claims.py:1-2 | CONFIRMED | Negative control: no production importer. |
| Forget inventory: 147 stores, 82 reached, 33 gaps | forget-reach.md:181 | CONFIRMED | |
| Flag defaults cited to flag-inventory.md | lane section 4.6 | UNVERIFIABLE | That file is a gitignored build product. services/zoe-data/flag_registry.py is the citable source. |

| Source | Verdict | Note |
|---|---|---|
| MemoryAgentBench, arXiv 2507.05257 | CONFIRMED | Multi-hop at most 28%. |
| ConvoMem, arXiv 2511.10523 | OVERSTATED | "150" is a "viable up to" boundary, not a transition. The 70-82% and 30-45% ranges come from different test conditions. |
| Mem0, arXiv 2504.19413 | ABSTRACT-ONLY | Direction confirmed. The full-context 72.90 was not seen. |
| LightMem, arXiv 2510.18866 | CONFIRMED | |
| Lynch et al., arXiv 2402.16835 | CONFIRMED | |

**Calculations.**
- Ranking example: REPRODUCED.
- Ten-year vector store size: REPRODUCED.
- **Prefill cost: DIFFERENT.** The lane says an uncached 2,000-token memory block costs 7.4 s, from the 272 tok/s median in the b13004 A/B.
  - That median comes from short probe prompts.
  - On long prompts the measured rate is about 670 tok/s (brain-prefix-cache-2026-10-12.md:11), and lane 07's fit over 15,174 requests gives 55.9 ms + 1.48 ms per token.
  - Either way, 2,000 tokens cost about **3.0 s**, not 7.4 s.
  - The lane's conclusion survives: 3 s is still too slow for a voice turn.

**Label honesty.** The BED-LLM papers are "NOT VERIFIED beyond abstracts" in section 3.5 but "DEMONSTRATED" in the P4 row.

## Lane 06: bounded self-improvement

Counts: 13 repository claims (9 CONFIRMED, 3 OVERSTATED or STALE LINE, 1 not contradicted). 9 sources (7 CONFIRMED, 2 mildly MISQUOTED). Calculations: REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| Stop rule: 10 wins in 14 measured nights; a fifth loss stops | scripts/perf/self_improver.py:104, 935 | CONFIRMED | `STOP_NIGHTS, STOP_WINS = 14, 10`. |
| A night win is the best of 2 candidates strictly above the best of the seed and 2 re-runs | self_improver.py:893-931 | CONFIRMED | |
| Cloud caps are 40,000 tokens and $0.40 a night, charged before each call | self-improver.md:68-74 | CONFIRMED | |
| "Two dry-run nights" | self-improver.md:11-13 | OVERSTATED | The doc says one. The second rests on the lane's own reading of the box. |
| A tie promotes in the router ratchet | scripts/maintenance/router_selftrain.py:237-257 | CONFIRMED | "(>=, so a tie promotes". |
| The router's 1,000- and 672-case sets can guard the ratchet | router-promotion-2026-12.md:109, 122-125 | STALE LINE and OVERSTATED | The sets are described at :185. Line 109 says they are "reported, never used". Using them as gates would burn held-out sets. |
| A lane-B bar of "3 of 14 nights" is noise-level | earlier lane-B report :184 | OVERSTATED | The lane ignores lane B's Wilson-bound and control-arm conditions. |

| Source | Verdict | Note |
|---|---|---|
| Darwin Gödel Machine, arXiv 2505.22954: 20.0 to 50.0, 14.2 to 30.7, about USD 22,000 | CONFIRMED | |
| Darwin Gödel Machine "objective hacking": node 114 perfect 2.0, node 96 1.67, more frequent when the checks are not hidden | CONFIRMED (by me) | The helper could not find this passage in the HTML. I extracted the PDF text and found it in the hallucination case study: "objective hacking ... occurs more frequently when these functions are not hidden", "node 114, which achieves a perfect score of 2.0", "removed the logging of special tokens". |
| METR reward-hacking post | MISQUOTED (mild) | The counts 39/128 and 8/1,087 are right. The prompt table has five rows, not four; the missing one is a research-framing prompt at 70%. |
| gepa README | MISQUOTED (mild) | "100-500 evaluations" is stated as cost versus GRPO, not as "typical". |
| Harness^2, arXiv 2610.14224 | CONFIRMED | |

**Calculations.**
- Canary power table (Poisson, baseline 2 a day): thresholds 11, 21 and 38; powers 0.29/0.65, 0.53/0.93 and 0.75/0.99. REPRODUCED.
- Stop-rule false pass: see Arithmetic re-derivations below.

## Lane 07: inference and orchestration

Counts: 8 repository claims (5 CONFIRMED, 2 OVERSTATED, 1 STALE LINE). 6 sources (5 CONFIRMED, 1 ABSTRACT-ONLY). Calculations: 1 REPRODUCED within 10%, 1 DIFFERENT in method.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| Brain at 23.4 tok/s with MTP, 43.2% acceptance, 99 ms first token, 3.26 GB | docs/knowledge/llama-cpp-bump-b13004-ab.md:34,40 | CONFIRMED | |
| The llama.cpp kernel uses 45% of bandwidth; Little Gemma reaches 84% | docs/knowledge/little-gemma-deep-dive-2026-10-10.md:17,26 | CONFIRMED | |
| Decode headroom is "at most about 1.6x" | lane 306 | OVERSTATED | 84/45 is 1.87x. The 1.6x is 38.1/23.4, and the 38.1 figure was greedy with speculation. |
| Fragmentation is cited at night_window.py:465-466 | lane 140 | STALE LINE | The text is at 773-778. |
| The 26B profile keeps the experts of 25 of 30 layers memory-mapped | night-window.md:624 | CONFIRMED | |
| The `26b-tuned` profile was "never run through this code on the box" | lane 467 | OVERSTATED (from docs only) | The untracked night plan of 2026-12-13 reports 56 of 56 successful 26B loads in day windows, with per-job speeds. The lane read the repository only. |

| Source | Verdict | Note |
|---|---|---|
| Jung et al., arXiv 2610.07641 | CONFIRMED | 5.79 s to 4.60 s, which is 21%. |
| llama.cpp PR 27794 | CONFIRMED | -8 to -11% decode, Mac only. |
| Unsloth 26B QAT listing, UD-Q4_K_XL 14.2 GB | CONFIRMED | |
| NVIDIA Orin NX 16 GB, 102.4 GB/s | CONFIRMED | |
| Google MTP blog | CONFIRMED | The 2.2x batch figure is for Apple Silicon and A100, not Jetson. |

**Calculations.**
- **26B decode ceiling: REPRODUCED within about 10%.** The lane gets 48 tok/s; the tensor table gives 43.
- **Cold-expert share behind "storage-streaming at 4-8 tok/s": DIFFERENT in method.**
  - The lane compares the whole 14.2 GB file with free memory.
  - Only about 10.2 GB of experts is memory-mapped.
  - The cold share is between 14% and 45% depending on which free-memory reading is used, not "a third".
  - The lane's 4-8 tok/s is therefore not derived. The lane's own N3 instrument (page faults and NVMe bytes) is the right test.

## Lane 08: hardware

Counts: 8 repository claims (4 CONFIRMED, 2 OVERSTATED, 1 WRONG, 1 not checked). 6 sources (6 CONFIRMED, one in part). Calculations: 3 REPRODUCED, 1 DIFFERENT.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| The `26b-tuned` profile file is 13,770 MiB with 12,251 MiB of experts | lane 340; the run sheet :39-40 | WRONG | Those figures belong to a different Q4_0 file, `gemma-4-26B_q4_0-it.gguf`. The profile loads the UD-Q4_K_XL file (night-window.md:624). Also, 13,770 MiB is 14.4 GB, not the lane's "13.8 GB". I re-checked both. |
| The 26B is "a capacity problem (13.8 GB of weights on a 16 GB box)"; the gap is "storage and CPU" | lane 344-346 | OVERSTATED, contradicted by the working notes | The night plan of 2026-12-13 reports 56/56 loads, MemAvailable 5.7-7.8 GB after load, and about 3.4 GB resident. Nothing measures storage or CPU as the cause. |
| JetPack 7.2 is the named lever for full offload | night-window.md:256-258 | CONFIRMED | |
| The night job window is about 52 minutes | night-window.md:430 | OVERSTATED | That is the old planning figure. The same file says the window was measured finishing between 02:52 and 03:10, and the lane also quotes an 82-minute slot. |
| 12B night speed 6.5-6.9 tok/s | night-window.md:427 | CONFIRMED | |

| Source | Verdict | Note |
|---|---|---|
| llama.cpp discussion 4167 (Apple scoreboard) | CONFIRMED | |
| Apple Mac mini specs: 16 GB at 153 GB/s, 24/32 GB at 170 GB/s | CONFIRMED | |
| Li, Qi, Chen, arXiv 2605.27435 (NPUs) | CONFIRMED | |
| llama.cpp DGX Spark bench page | CONFIRMED | |
| visorcraft Strix Halo README | CONFIRMED in part | The "32% slower distributed" comparison mixes backend and host. Idle power is not in this source. |

**Calculations.**
- **E4B ceiling: DIFFERENT.**
  - The lane uses W = 2.22 GB of transformer blocks and gets 46 tok/s.
  - The tied embedding (0.38 GB) doubles as the output head and is read every token, so W is about 2.6 GB.
  - That gives a ceiling of about 39 tok/s, or 25 tok/s at 65% efficiency.
  - This weakens the lane's "not purely bandwidth-bound" reading.
- Efficiency table: REPRODUCED.
- 12B efficiency of 0.46: REPRODUCED.
- 26B ceiling of about 30 tok/s at 65%: REPRODUCED.

**Label honesty.**
- The ServeTheHome idle-power figure is labelled DEMONSTRATED but was not opened.
- Efficiency 0.14 is derived from working-note figures the lane says it did not trace.

## Lane 09: identity and continuity

Counts: 12 repository claims (9 CONFIRMED, 2 OVERSTATED, 1 STALE LINE). 7 sources (7 CONFIRMED). Calculations: REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| The identity doctrine names the current model vendor | labs/flue-zoe-brain-2x/src/doctrines.ts:203 | CONFIRMED | |
| The drift instrument's embedder is bge-small | services/zoe-data/persona_drift.py:17-18 | OVERSTATED | The default is a hashed bag-of-words. bge-small is used only with `--embedder bge`. |
| `MIN_SAMPLE` is at persona_drift.py:55 | lane 3.2 | STALE LINE | It is at :54. |
| "Learned weights have no forget row" | lane 391, 662 | OVERSTATED | True for the mined self-train lineage. But router_retrain_ledger.py and forget_reach.py:283 already tombstone and flag the struggle-fed retrain path. Lanes 02, 03 and 04 make this distinction; lane 09 does not. |
| The self-model's model names are a hand-kept list that no test ties to the rocks | services/zoe-data/self_model.py:617 | CONFIRMED | Negative control: no test reads the list. |
| The Samantha bar's judge is the live brain | samantha-bar.md:308 | CONFIRMED | |
| The forget ledger comes back with a restore; off-box backup is not installed | offbox-backup.md:88; ROADMAP.md:192 | CONFIRMED (docs) | |

| Source | Verdict | Note |
|---|---|---|
| Han et al., arXiv 2509.03730 | CONFIRMED | 18 models, in the body. |
| MUSCLE, arXiv 2407.09435 | CONFIRMED | Up to 40% fewer negative flips. |
| De Freitas et al., arXiv 2412.14190 | CONFIRMED | |
| Lu et al., arXiv 2601.10387 (Assistant Axis) | CONFIRMED | "Activation capping" is quoted, but the phrase is not in the abstract. |
| Maiya et al., arXiv 2511.01689 | CONFIRMED in part | The model names are not on the abstract page. |

**Calculations.**
- Rule of three: 9.5%, 2.95% and 0.99%. REPRODUCED.
- Re-embedding the ten-year store: 12 minutes to 4.9 hours. REPRODUCED.
- The stage-2 gate "flip rate at most 1% with N of at least 300" only holds with zero observed flips. The lane does not say so.

## Lane 10: independent evaluation

Counts: 10 repository claims (8 CONFIRMED, 2 box-only and not checked). 6 sources (6 CONFIRMED). Calculations: REPRODUCED.

| Claim | Where | Verdict | Note |
|---|---|---|---|
| The 44 held-out asks are 11 prompts x 4 samples | self_improver.py:772-773; manner_block_ab.py:130 | CONFIRMED | Effective n is about 12 to 16. |
| The privacy guard filters held-out ids, not content | self_improver.py:456-461 | CONFIRMED | |
| The bar's judge is the brain, at temperature 0 | samantha-bar.md:308 | CONFIRMED | |
| The replay corpus does not traverse live audio transport | voice_gate_check.py:391-399 | CONFIRMED | |
| Baselines can be re-pinned with `--update-baseline` | voice_regression_probe.py:24 | CONFIRMED | |
| Samantha bar last run 2026-10-09; weekly timer not installed | box read | NOT CHECKED | The lane flags this as its weakest claim. |

| Source | Verdict | Note |
|---|---|---|
| GSM1k, arXiv 2405.00332 | CONFIRMED | |
| Roesner and Kohno, arXiv 2609.17817 | CONFIRMED | |
| Leaderboard Illusion, arXiv 2504.20879 | CONFIRMED | 27 private variants. |
| Wang et al., arXiv 2305.17926 | CONFIRMED | 66 of 80. |
| Thakur et al., arXiv 2406.12624 | CONFIRMED | |

**Calculations.** All REPRODUCED:
- Sign-test thresholds.
- Rule-of-three table.
- Non-inferiority margins.
- Power rows, within 0.03. The +5-point row rises to 0.29 if the number of discordant pairs is allowed to vary.

**Label honesty.** The Darwin Gödel Machine "hallucination hack" is labelled DEMONSTRATED but described as second-hand. The passage does exist in the paper (see lane 06).

## Cross-lane disagreements

1. **The self-improver stop rule's false-pass rate (lane 06 vs lane 10). Resolved: both are right.**
   - Lane 06 models every arm as Binomial(44, 0.70). It gets a per-night false win of 0.34 and a Phase-1 false pass of 0.5%.
   - Lane 10 gives a distribution-free upper bound: at most 2/5 per night, so at most 1.75% for the phase. It gives 9.0% as a what-if at 0.5 per night.
   - The exact figures are 0.3424 per night and 0.00505 for the phase, which sit under the bound.
   - Both lanes assume nights are independent. The same 11 prompts are reused every night, so the real rate could be higher than either figure.
   - The synthesis should quote all three numbers with that caveat.
2. **How many held-out asks there really are.**
   - Lane 06's detectable-effect table treats the 44 asks as independent.
   - Lane 10 shows they are 11 prompts, an effective n of about 12 to 16.
   - Lane 10 is better supported (confirmed in code). Lane 06's detectable effect of 16.8 points is optimistic by roughly a factor of two.
3. **The 26B's speed and memory.**
   - The figures on offer:
     - Lane 04: about 4 tok/s, from an unmeasured planning assumption.
     - Lane 07: 4-8 tok/s, "storage-streaming", by derivation.
     - Lane 08: 5.9-6.8 tok/s from a working note, efficiency 0.14, "a capacity problem", and the wrong file size.
   - The fullest record is the untracked night plan of 2026-12-13, which summarises 56 night reports:
     - median decode 7.1 tok/s (range 4.7 to 8.4), against 6.1 for the 12B;
     - prefill median 49 tok/s;
     - 56 of 56 loads succeeded;
     - 5.7 to 7.8 GB available after load.
   - On the same 132 real job calls, the 26B was only about 1.2x slower without thinking and about 9x slower with thinking on (59.7 s against 6.8 s per call).
   - My call: lane 08's speed figure is closest, but its capacity diagnosis is not supported. No lane identified that the binding cost is thinking tokens.
   - This is unresolved on repository evidence. The synthesis should cite the night reports, not any lane.
4. **Uncached prefill cost (lane 05 vs lanes 03 and 07).**
   - For a 2,000-token block, lane 05 gives 7.4 s and lanes 03 and 07 imply about 3 s.
   - Lanes 03 and 07 are better supported; lane 05 used a short-prompt median.
   - All three agree an uncached per-person block is too slow for voice.
5. **E4B bytes read per token (lane 07 vs lane 08).**
   - Lane 07 uses 2.7 GB (ceiling 38 tok/s); lane 08 uses 2.22 GB (ceiling 46).
   - The correct figure is about 2.6 GB including the tied output head, a ceiling of 39 tok/s.
   - Lane 07 is closer.
6. **Ceiling for a 273-307 GB/s box.**
   - Lane 07 gives 130-145 tok/s at full efficiency. Lane 08 gives 75-80 at 65%.
   - These are not a real disagreement: they use different efficiency bases, and neither lane says so.
7. **A second machine.**
   - Lane 08: buy only on measured need; 32 GB is the floor for the 26B plus voice; long-term.
   - Lane 10: a second small box as an independent evaluator at 3 years (HYPOTHESIS).
   - Lane 09: a second machine to run a candidate by day.
   - Lane 02: an off-box GPU for synthetic-only training.
   - Lane 05: says a second box is "planned elsewhere in the repo" but cites no line.
   - Lane 01: the first use of any second slot is a monitor.
   - Unresolved. The purposes differ (independence, capacity, training) and no lane has a measured need. Lane 08's buy-on-measured-need rule is the best supported. Lane 05's "planned elsewhere" should be dropped.
8. **Adapters.**
   - All lanes that take a position agree: no per-person adapters now, because forget cannot reach weights.
   - Lane 04 puts per-person adapters at a 3-year horizon and narrow adapters as prototypes. Lane 03 says 5 years.
   - Lane 03 is better supported: retrieval +14.92% against adapters +1.07% in Salemi and Zamani. The horizon is a judgement call.
9. **Memory items in the prompt.** These are not contradictory, but they are on different bases:
   - Lane 01: a fixed 8,192-token packet with a worst case of 6,487.
   - Lane 03: per-person state after the cached prefix (card, persona, manner).
   - Lane 05: only a prefix-stable per-member block.
   - Lane 09: identity doctrine in the prompt; memory stays as rows.
   - Together they support one rule: stable identity text in the cached prefix, per-person state after it, and no bulk facts.
10. **The router-weights forget gap.**
    - Lane 09 says "no forget row" for learned weights.
    - Lanes 02, 03 and 04 correctly limit the gap to the mined self-train lineage, since the struggle-fed retrain has a ledger.
    - The narrower statement is correct.

## Independently repeated findings

These were reached by two or more lanes. I checked that they do not all copy the same wrong reading.

1. **The mined router self-train lineage has no forget ledger, and forget-reach has no row for trained weights.** Reached by lanes 02, 03, 04 and 09. Confirmed by my own negative control: zero hits in `labs/router-selftrain/` and no weights row in forget-reach.md or forget_reach.py. Lane 09's broader wording is wrong; the others are right.
2. **Personal facts belong in memory, not weights, while forget cannot reach weights.** Reached by lanes 02, 03, 04, 05 and 09. Supported by sources confirmed here: Zhang et al. (unlearning undone by quantisation) and Lynch et al. This is a design consensus resting on confirmed evidence.
3. **The self-improver is built but has never had a live night, and its timer is not installed.** Reached by lanes 02, 04, 06 and 10. The repository doc is dated 2026-11-05 and says one dry run. Lanes 06 and 10 add their own box reads, which I did not verify.
4. **The Samantha bar's judge is the brain being judged.** Reached by lanes 09 and 10. Confirmed at samantha-bar.md:308.
5. **The 26B profile exists, defaults to the 12B and is not switched on.** Reached by lanes 01, 02, 04, 05, 07, 08 and 09. CANONICAL.md:133-135 confirms the switch state. Lane 07's stronger "never run" is contradicted by the working notes' 56 day-window loads.
6. **Per-person state must sit after a stable cached prefix.** Reached by lanes 03, 05 and 07. Confirmed by the source reading of the cache behaviour and the prefix-cache doc.
7. **About 32 GB of unified memory is the floor for the 26B beside the voice stack.** Reached by lanes 07 and 08. The arithmetic is reproduced. It is a planning figure.
8. **Household data volume is tiny (4 struggle events in 30 days; 0 owned turns on some days).** Reached by lanes 02, 03 and 04. **This one is a shared stale reading.** All three use October figures as if current, so the agreement adds no independent strength.

## Arithmetic re-derivations

1. **Self-improver Phase-1 false pass.**
   - Null: all five arms are independent Binomial(44, 0.70).
   - Per-night win: w = P(max of 2 > max of 3) = 0.3424, computed by summing over x of P(max2 = x) x F(x-1)^3.
   - Phase pass = P(at least 10 of 14) = sum for j = 10 to 14 of C(14, j) w^j (1-w)^(14-j) = 0.00504.
   - At w = 0.4: 0.0175. At w = 0.5: 0.0898.
   - REPRODUCED for both lanes. The power at +5 points is about 0.28 (lane 06), also REPRODUCED.
2. **Bandwidth ceilings on 102.4 GB/s.**
   - 26B: 102.4 / 2.38 = 43.0 tok/s, or 28.0 at 65% efficiency. Lane 07 says 48 and lane 08 says 30: REPRODUCED within about 10%.
   - E4B: 102.4 / 2.6 = 39.4 tok/s, against lane 08's 102.4 / 2.22 = 46.1. DIFFERENT for lane 08.
3. **LoRA fraction (lane 02).** 16 x 4,096 / 2,048² = 1.56%, not 0.4%. DIFFERENT.
4. **Prefill cost of 2,000 tokens.**
   - With lane 07's fit: 55.9 ms + 2,000 x 1.48 ms = 3.0 s.
   - At 670 tok/s: 3.0 s.
   - Lane 05's 7.4 s comes from 2,000 / 272. DIFFERENT.
5. **File size unit (lane 08).** 13,770 MiB x 1.048576 = 14.44 GB, not 13.8 GB. DIFFERENT, and it is the wrong file anyway.
6. **Wilson interval for 73/81 (lane 04).** 81.7% to 94.9%. REPRODUCED.

## What the synthesis must NOT rely on

- That the self-model is shadow-only (lane 01). The docs say `enforce` has been live since 2026-10-18.
- Any 26B speed or memory figure taken from a lane. This includes:
  - lane 04's "about 4 tok/s";
  - lane 07's "storage-streaming at 4-8 tok/s" and its "never run on the box";
  - lane 08's 13,770 MiB, "13.8 GB" and "capacity problem".
  
  Use the night reports, and note that thinking tokens, not decode speed, drive the 26B's cost.
- Lane 05's experiment E2 as written. The 26B must run on build b11194, not b13004.
- Lane 05's N3 fix (dropping the REM tick). It would not stop the access-count inflation, because `search` already ticks every hit.
- Lane 05's 7.4 s uncached-prefill figure. Use about 3 s.
- Lane 08's 46 tok/s E4B ceiling and the "not bandwidth-bound" reading built on it. Use about 39 tok/s.
- Lane 06's 44-ask detectable effect (16.8 points) as if the asks were independent. The effective n is about 12 to 16.
- A single self-improver false-pass number without the per-night 0.34, and without the caveat that the nights share prompts.
- "Learned weights have no forget row" in lane 09's broad form. Limit it to the mined self-train lineage.
- October data-volume figures presented as current (struggle events, owned turns, MTP acceptance of 55%).
- Lane 02's claim that the committed replay corpus holds no household data. It includes 71 hand-committed real misroutes.
- Lane 04's flat legal conclusion that distilling a Zoe+ cloud model is "prohibited". The quoted clause is real; the reading is an interpretation.
- Lane 01's "51 brain turns a week" rate and "unread for weeks".
- Lane 06's use of the router's 1,000- and 672-case sets as gates. The repository reserves them for reporting.
- ConvoMem's "transition at about 150 interactions" (lane 05).
- Any DEMONSTRATED label on a source the lane only saw in a search summary. The worst cases are:
  - lane 01: four cognitive-architecture sources;
  - lane 04: five sources, including Mehl's words per day behind the tokens-per-year arithmetic;
  - lane 05: the neuroscience items;
  - lane 08: the idle-power figures.
- Every "what runs live" claim in every lane, unless the synthesis has its own execution evidence. All flag states, timer states and run counts in the lanes come from docs or code defaults, or from the lanes' own unverified box reads (lanes 06, 08 and 10).
- "No mainstream project does X" claims. None of the lanes recorded a search behind them.

## What I did not check

- The other 5 to 15 sources per lane, including:
  - most abstract-level papers in lanes 01, 02, 05 and 07;
  - Biderman, TOFU, SISA, OPPU, Moshi, EAGLE-3, FrugalGPT and RouteLLM;
  - the price and idle-power pages in lane 08.
- Every lane claim based on a live box read. These include:
  - lane 06's measured nights and probe results;
  - lane 08's disk use and free memory;
  - lane 10's 1,570 trend rows and its "twelve baseline variants".
- The night reports behind the working notes' 26B figures. I read only the notes' summaries.
- Lanes' sections 7 to 13 (experiment specifications, architecture decisions, risks, owner questions) beyond the items named above. The kill and pass thresholds of most experiments were not re-derived.
- Whether the docs' "`ZOE_SELF_MODEL=enforce` live" is true on the box today.
