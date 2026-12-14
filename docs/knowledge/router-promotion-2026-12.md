---
type: Runbook
title: Router promotion 2026-12 (ZOE_ROUTER_POLICY=agree)
description: Switch-on and rollback for the gen4 stage-1 head + gen3-r5 stage-2 router behind ZOE_ROUTER_POLICY - two live steps, each followed by its own voice replay; what agree does, which tools hand back to the brain, the pinned artefacts and the served measurement.
tags: [router, functiongemma, rollout, voice, runbook]
timestamp: 2026-12-01T00:00:00Z
---

# Router promotion 2026-12 — `ZOE_ROUTER_POLICY=agree`

The owner decided (2026-12-01) to switch the new two-stage router on through **a reviewed pull request plus
a voice replay**. The PR ships everything dark: `ZOE_ROUTER_POLICY` defaults to `legacy`, which is main's
decision byte for byte (pinned by `services/zoe-data/tests/test_router_policy_agree.py` against a digest
computed on main). Nothing changes in the house until the steps below are run. Earlier stages of the same
router: [two-stage-router-rollout.md](two-stage-router-rollout.md).

## What `agree` is

`router_two_stage.decide()` under `ZOE_ROUTER_POLICY=agree` (`_decide_agree`), the lab rule
"P6, top-1, shortcut, c>=0.4" (`labs/functiongemma-finetune/e2e_sweep2.py` `World.evaluate`):

1. **Stage 1** — the gen4 head (`models/router_head_agree.{npz,json}`, 17 areas: the 13 old ones plus
   alarms, lookups, messages, routines) gives probabilities, calibrated as
   `softmax(log(clip(p, 1e-12, 1)) / T)` with `T`, per-area `floors` and `margin` from the head's JSON.
2. **Shortcut** — top area not chat, conf >= its floor, margin >= the calibration margin: act in that area;
   stage 2 picks among **that area's tools only** (grammar: one alternative per tool, routing token
   forced first, no chat escape).
3. **Agreement** — otherwise, top not chat and conf >= **0.4**: stage 2 chooses over **all 25 tools + chat**
   (grammar: chat or one alternative per tool, routing token forced first, so greedy decoding at
   temperature 0 is the argmax over the 26 routing tokens). It acts only if the choice is a tool whose area
   equals stage 1's top non-chat area.
4. Otherwise the turn goes to the brain.

Still ONE sidecar call per turn, inside the 1.5 s client timeout. The grammar forces each routing token
together with its own `call:NAME` (`build_agree_grammar`), and the code also hands back on a rendered
token that disagrees with the name (`token_mismatch`). `decide()` keeps its contract (never raises; `None` =
infrastructure failure; tool None + domain chat = the brain answers) and adds `policy`, `path`
(`shortcut | agree | handback`), `reason`, `head_margin` and, on a disagreement or a tool without an
executor, `candidate_tool`. Hand-back reasons: `chat_top`, `below_gate` (both `gated`, the same meaning the
Skybridge and keyword gates already read), `s2_chat`, `disagree`, `no_executor`, `malformed`,
`token_mismatch`, `retire_near` (see *Retire guard*). `head_conf` is the CALIBRATED probability under `agree` (not comparable with the legacy
0.5 / 0.70 raw-probability gates, which do not apply to `agree`).

**`head_verdict` (the keyword-lane gate) does not change under `agree`.** It stays on the legacy 13-class
head with its 0.5 gate and 0.70 floor: those gates were measured for keyword arbitration on that head
(`fast_tiers.intent_gate`, `_INTENT_ROUTER_DOMAINS`); the agree head's calibrated probabilities have no such
measurement, and its four new areas are names no keyword lane knows. It also keeps the replay attributable
to `decide()` alone. Moving it is a separate, measured change.

## Retire guard

A "that has changed / forget X" utterance acted on as a STORING memory tool stores the very fact being retired.
Under `agree`, when the winner's AREA is memory (`recall_memory`, `remember_fact`,
`remember_emotional_moment`; `AGREE_RETIRE_GUARDED`) and `memory_retire`'s first-token logit is within **4.0**
of the winner's (gap <= `AGREE_RETIRE_MARGIN`; a gap of exactly 4.0 hands back too, the safe side), the turn hands back (`reason: retire_near`, `candidate_tool`,
`retire_gap`; an acted memory decision also logs its `retire_gap`, and the shadow record carries both, so the
margin can be re-measured from real use). Both paths: the shortcut into the memory area and the agreement path.

**Why every memory-area winner, recall included.** The route dispatches by AREA, not by tool:
`semantic_router.route()` puts the decision's domain on the turn, `fast_tiers.resolve` hands it to
`expert_dispatch.dispatch("memory", …)` (fast_tiers.py:778), whose `_plan` maps memory to the `"expert"` kind
(expert_dispatch.py:427-428), which runs `store_fact` (expert_dispatch.py:248-253). `store_fact` re-reads the
words itself: a statement is STORED and a forget command runs `forget_last` (expert_dispatch.py:717-753),
whichever memory tool stage 2 picked. Pinned end to end in `tests/test_router_retire_guard_route.py` (a recall
pick near retire never enters the memory expert; the control does). The voice channel already defers the
memory domain to the brain (`fast_tiers.CHANNEL_PROFILES["voice"]["defer_domains"]`), so the exposure is chat,
Telegram and LiveKit. Guarding EVERY winner (any area) was measured and rejected: on select + dev it catches the
same retire row and hands back 23 correct rows instead of 4, because a shortcut in another area often has
`memory_retire` scoring above its correct winner.

**The scores cost a second, short call, made only for a memory-area winner.** The decode is exactly the
legacy request body (no logprobs). For a memory winner `_first_token_logprobs` then sends the same messages
with `max_tokens: 1, temperature: 0, logprobs: true, top_logprobs: 20` and NO grammar. llama.cpp b9733:
`logprobs` sets `n_probs = top_logprobs` (`tools/server/server-common.cpp` 1121-1127); with
`post_sampling_probs` unset (default false, `server-task.h:76`) the server keeps pre-sample logits
(`server-context.cpp:1623`) and `populate_token_probs` takes the `get_token_probabilities` branch
(`server-context.cpp:1823-1846`; `server-common.cpp:1242-1285`): a softmax over the RAW logits of the whole
vocabulary, which no grammar touches, so the second call needs none. `cache_prompt` defaults to true
(`server-task.h:53`, `common/common.h:609`; the live unit does not disable it) and the slot reuses the longest
common prefix (`server-context.cpp:2834-2836`), so with `--parallel 1` the second call re-evaluates only the
last prompt token. Entries carry token ids (`server-task.cpp:288-325`); `<unusedK>` is id K + 6
(`AGREE_TOKEN_ID_BASE`, in the manifest). The winner's token must be in the top 20, otherwise the answer is
unusable; `memory_retire` absent from the list is bounded by the lowest listed logprob.

**Timeout rule.** One client budget, `ZOE_ROUTER_TWO_STAGE_TIMEOUT_S` (1.5 s), started at the ENTRY of the agree
decision, so a first head load or a wait on its lock spends it too. The decode gets what is left (with 50 ms or
less left, `decide()` returns None, as a timed-out decode does: the caller's fallback); the retire guard's call gets
what is left after the decode. With 50 ms or less left there, a failed or timed-out second call, or an unusable
answer, the memory turn HANDS BACK (`reason: retire_unknown`, `retire_problem`): it fails safe toward the brain
and never acts unguarded. A budget that is not a positive finite number makes the agree decision return None.
(Legacy keeps main's shape exactly: its clock starts after the head load and the decode gets the full timeout.)

**Unusable scores never act.** `json` accepts NaN and Infinity, and a NaN gap passes no comparison, so the guard
requires a list of well-formed entries (dict, int id, finite number), the winner listed, and a finite gap;
anything else is `retire_unknown` (`no_logprobs`: nothing listed or the winner missing; `bad_logprobs`: a
malformed entry or a non-finite score/gap; `short_logprobs`: fewer entries than the 20 requested with
`memory_retire` absent, so the lowest entry is no bound on its score). Stage 1 too: a non-finite raw head output or probability hands back
`bad_scores` (gated) before any comparison, and a calibration with a non-finite number or a temperature <= 0 is
refused at load (agree disabled, None).

**Equivalence, measured on the lab server.** For all 120 storing-winner rows of the single-call logprobs run,
the second call's gap equals the recorded one: max |difference| 0.0 inside full `decide()` runs, 0.0005 in a
separate probe; no row's guard decision changes. The probe also sent the second call WITH the decode's grammar
and with a cold slot (another prompt in between): the same max |difference| 0.0005, and the winner's token was in
the top 20 on 120 of 120 rows. Second-call time: no grammar p50/p95 105/179 ms, with grammar 106/191 ms, cold
104/169 ms. The prompts are ~60 tokens, so the prompt cache is not where the time goes; no request field is
needed for it.

**Margin, chosen on eval_v2 SELECT + dev only, on the SERVED Q8 logprobs**; exam and eval_v3 are reported,
never used. Select + dev hold one retire row acted in the memory area; served, its gap is 3.52 (the bf16 dumps
said 2.94). 4.0 is the smallest round margin that catches it. With recall winners now guarded, select + dev show
4.0 is not wrong for them (one correct recall handed back):

| margin | select + dev: retire caught / correct `recall_memory` / correct `remember_*` handed back |
|---|---|
| 2.0 | 0 / 0 / 4 |
| 3.0 | 0 / 0 / 6 |
| **4.0** | **1 / 1 / 7** |
| 5.0 | 1 / 2 / 10 |
| 6.0 | 1 / 4 / 12 |

At 4.0 (served, the second-call build): retire rows acted in the memory area, before → after: eval_v3 1 → 0
(its retire row went to `recall_memory`; now caught), exam 1 → 0, select 1 → 0, dev 0 → 0. Correct rows newly
handed back: `recall_memory` eval_v3 1, select 1; `remember_fact` exam 4, select 4, dev 2;
`remember_emotional_moment` exam 1, dev 1 (the guard fired 3 / 6 / 8 / 3 times on eval_v3 / exam / select / dev; the rest were wrong or chat rows). No `retire_unknown` in 2,670 requests. The evidence is one retire row per half;
treat the margin as provisional and re-measure it from the logged `retire_gap` once real traffic exists.

## The five new tools: none can execute on this route yet

The route executes by AREA: `semantic_router.route()` hands the decision's domain to
`fast_tiers` → `expert_dispatch.dispatch(domain, …)`, whose `_plan` has no plan for alarms, lookups,
messages or routines, and whose memory plan stores or recalls (a forget command there runs forget-LAST,
the wrong row for "forget that X"). So under `agree` every one of these is a **hand-back to the brain**
(`reason: no_executor`, `candidate_tool` names it), never a silent no-op and never a confident "no tool".
The brain then handles the turn exactly as it does today.

| tool | area | executes on the router route today? | under `agree` |
|---|---|---|---|
| `alarm` | alarms | no — no alarms plan in `expert_dispatch` | hand back (shortcut into alarms skips the decode) |
| `memory_retire` | memory | no — the memory plan never retires a named fact | hand back |
| `web_search` | lookups | no — no lookups plan; the brain's web tool is flag-gated | hand back (shortcut skips the decode) |
| `send_message` | messages | no — no messages plan; no brain send tool yet | hand back (shortcut skips the decode) |
| `routine` | routines | no — no routines plan; no brain routine tool yet | hand back (shortcut skips the decode) |

The lab score counts these as wins; the house sees them only once an executor exists (wire it in
`AGREE_NO_EXECUTOR` / `TOOL_ARGS` together with the executor). Every area an `agree` decision can ACT in is
one of the 13 domains the callers already know (pinned in the tests).

## Pinned artefacts

`services/zoe-data/models/router_manifest.json` pins name, byte size and sha256 of the committed head files,
the agree GGUF and the r2 GGUF it replaces, plus the routing-token map and tool → area map (checked against
`router_two_stage`'s constants). Verify (read-only):

```bash
cd /home/zoe/assistant
python3 scripts/maintenance/verify_router_manifest.py
python3 scripts/maintenance/verify_router_manifest.py --gguf /home/zoe/models/lab/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf
python3 scripts/maintenance/verify_router_manifest.py --gguf /home/zoe/models/functiongemma-router/functiongemma-270m-zoe-functok-r2-Q8_0.gguf --role rollback
```

| artefact | file | bytes | sha256 |
|---|---|---|---|
| stage-2 GGUF (agree) | `functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf` (in `/home/zoe/models/lab/`, never committed) | 291557728 | `9b73c1cb60d85f366b7d9dc45da269fac04446049675fcb145650edcb8c057b3` |
| stage-2 GGUF (rollback, live today) | `functiongemma-270m-zoe-functok-r2-Q8_0.gguf` | 291557728 | `c0f3f20e0d412c9a27687c6294082f2e1be49c5240477f23c20f0c76d34fad68` |
| stage-1 head | `router_head_agree.npz` / `.json` / `.joblib` | see manifest | see manifest |

GGUF recipe: llama.cpp b9733 (`/home/zoe/llama.cpp`, the build the sidecar runs) `convert_hf_to_gguf.py
--outtype q8_0` on `labs/functiongemma-finetune/runs/gen3/r5/merged` (lab worktree, uncommitted). The merged
dir carries only `tokenizer.json`, which sends the converter down its BPE path and fails; the base
`functiongemma-270m-it-hf` tokenizer files (`tokenizer.model` etc.; the vocabulary is identical, only the
`<mask>` special flag differs) are placed beside the weights in a staging dir, as the r2 export had them.
Result: every GGUF metadata key (tokens, token types, chat template, special ids) equals r2's except
`general.name`; tensor names, types and shapes are identical. Stage-2 choice: **r5**, not r5b — in the lab
simulation r5b is worse on BOTH wrong actions (eval_v3 14 vs 13, exam 12 vs 8) and chat acted on (9/250 vs
8/250, 7/107 vs 5/107), so it was not converted.

Head export: `scripts/maintenance/export_router_heads.py --heads agree --calibration
agree=labs/setfit-router/artifacts_gen4/calibration.json` (parity with the joblib head 0.0 on 2,000 random
vectors; negative control 0.0015). The old heads are untouched.

## Measurement (served, not simulated)

`labs/router-90-campaign/measure_served.py` runs the real `decide()` against a real llama-server over the
synthetic eval sets (fresh `eval_v3`, 1,000; exam half of `eval_v2`, 672) with the lab's cached bge-small
embeddings, scored by the lab rule, and re-simulates the rule from the r5 score dump to show where the
served decision differs. Measured 2026-12-01 on the box: lab llama-server on :11446 with the
live unit's binary and flags (b9733, CPU, `--ctx-size 1024 --cache-ram 64 --parallel 1 --threads 4 --mlock
--jinja`, VmLck 278 MB, RSS ~600-720 MB) under the voice-harness lock, then stopped; the live sidecar
(:11436, r2) measured read-only with sequential requests.

| set | config | acted | right | wrong | handed back | right when acts | handled right | exact tool | chat acted on |
|---|---|---|---|---|---|---|---|---|---|
| eval_v3 (1,000) | **agree, served** (what the house gets) | 537 | 528 | 9 | 463 | **98.3%** | 70.4% | 97.2% | **7/250** |
| eval_v3 | agree, served, lab view (`no_executor` counted as acting) | 672 | 658 | 14 | 328 | 97.9% | 87.7% | 97.0% | 9/250 |
| eval_v3 | agree, lab simulation (bf16 r5 dump) | 671 | 658 | 13 | 329 | 98.1% | 87.7% | 97.2% | 8/250 |
| eval_v3 | legacy on the live r2 sidecar (today) | 567 | 475 | 92 | 433 | 83.8% | 63.3% | 78.8% | 16/250 |
| eval_v3 | legacy on the new r5 GGUF (step 1 state) | 492 | 462 | 30 | 508 | 93.9% | 61.6% | 92.7% | 5/250 |
| exam (672) | **agree, served** | 381 | 376 | 5 | 291 | **98.7%** | 66.6% | 95.3% | **3/107** |
| exam | agree, served, lab view | 473 | 465 | 8 | 199 | 98.3% | 82.3% | 94.7% | 5/107 |
| exam | agree, lab simulation | 473 | 465 | 8 | 199 | 98.3% | 82.3% | 94.7% | 5/107 |
| exam | legacy on the live r2 sidecar (today) | 400 | 331 | 69 | 272 | 82.8% | 58.6% | 75.5% | 8/107 |
| exam | legacy on the new r5 GGUF | 326 | 306 | 20 | 346 | 93.9% | 54.2% | 91.4% | 2/107 |

- **Served vs simulation:** the Q8_0 GGUF + grammar decoding acts differently from the bf16 argmax on
  1 of 1,000 eval_v3 cases and 2 of 672 exam cases, and never picks a different tool when both act.
  No `malformed` or `token_mismatch` output in 1,672 requests.
- **Where agree hands back** (eval_v3 / exam): `chat_top` 246 / 101, `no_executor` 135 / 92, `disagree`
  42 / 33, `s2_chat` 37 / 60, `below_gate` 3 / 5. Paths: shortcut 693, agreement 225, hand-back 754.
- **Per tool, served agree** (right / wrong / handed back): `recall_memory` eval_v3 24/1/5, exam 18/1/9
  (live r2: 17/6/7 and 22/3/3 — fewer wrong, more hand-backs on the exam half, as in the lab);
  `alarm`, `routine`, `send_message`, `web_search`: 0/0/all on both sets (no executor; the lab view shows
  them right 16-29 times each); `memory_retire` 1/0/29 and 1/0/22 (18 of each were `no_executor`; the one
  "right" is a retire statement acted on as another memory tool, right by the lab rule's AREA test).
- **Latency of `decide()`** (served, incl. the sidecar): agree p50 336 ms / p95 608 ms / max 1,041 ms;
  legacy on r2 (live) 327 / 583 / 1,312 ms; legacy on r5 (lab) 284 / 571 / 1,009 ms.
- **Legacy on the new GGUF is safe** (the step-1 claim): the legacy grammar can only emit `<unused0..20>`
  and the 20 legacy tools, and on the same sets it is wrong 30 / 20 times against r2's 92 / 69, with chat
  acted on 5 / 2 against 16 / 8. It hands back more (handled-right 61.6 / 54.2 vs 63.3 / 58.6).

**With the retire guard** (second-call build, margin 4.0; the no-guard comparison and the guarded run back to
back on one lab-server session, 2026-12-01 late evening, so box load is comparable):

| set | run | acted | right | wrong | handed back | right when acts | chat acted on | memory-area winners |
|---|---|---|---|---|---|---|---|---|
| eval_v3 | no guard | 536 | 527 | 9 | 464 | 98.3% | 7/250 | 6.7% |
| eval_v3 | **guard** | 534 | 526 | 8 | 466 | **98.5%** | **6/250** | 6.7% |
| exam | no guard | 381 | 376 | 5 | 291 | 98.7% | 3/107 | 7.7% |
| exam | guard | 375 | 370 | 5 | 297 | 98.7% | 3/107 | 7.7% |
| select | no guard | 392 | 385 | 7 | 292 | 98.2% | 4/107 | 8.3% |
| select | guard | 385 | 379 | 6 | 299 | 98.4% | 3/107 | 8.3% |
| dev | no guard | 213 | 213 | 0 | 101 | 100% | 0/27 | 8.0% |
| dev | guard | 210 | 210 | 0 | 104 | 100% | 0/27 | 8.0% |

The stop lines hold. Hand-back reasons, guarded eval_v3: `chat_top` 246, `no_executor` 141 (it now wins over `disagree`), `s2_chat` 37, `disagree` 36, `retire_near` 3, `below_gate` 3; exam 101 / 100 / 60 / 25 / 6 / 5. One `malformed` on select (a journal entry whose arguments ran past the 64-token cap).

Latency of `decide()` on turns that decode, p50 / p95 / max ms (no guard → guard):

| set | (a) winner not in memory, one call | (b) memory-area winner, guard = two calls |
|---|---|---|
| eval_v3 | 390/631/1,100 → 371/562/851 | 463/677/828 → 491/787/901 |
| exam | 385/622/988 → 380/594/967 | 456/811/989 → 554/857/1,120 |
| select | 387/649/1,063 → 379/611/1,138 | 457/797/868 → 539/891/971 |
| dev | 421/729/825 → 413/653/997 | 459/858/979 → 529/791/805 |

Group (a) is unchanged (no logprobs, the same single request); group (b), 7-8% of turns, pays the second call
(~105 ms p50 in isolation). Over all 2,670 requests: no guard p50/p95/max 365/641/1,540 ms, guard 356/630/1,138 ms.
One decode in the no-guard run took 1,540 ms, past the 1.5 s client timeout (that turn falls back, as on main).
The earlier single-call logprobs build (every decode paid a full-vocabulary softmax per token) measured
454/765 ms on decoded turns.

Re-run (lab worktree holds the data; the lab server under the harness lock):
`python3 labs/router-90-campaign/measure_served.py --policy agree --url http://127.0.0.1:11446
--data-root <labs dir> --sim-dump v3=<r5>/dump_v3.jsonl,exam=<r5>/dump_v2.jsonl --out <json>`.

## Switch-on — two live steps, each with its own voice replay

Preconditions: this PR merged and deployed (the live checkout has `router_head_agree.*`,
`router_manifest.json` and the policy code); `ZOE_ROUTER_HEAD=active` as today; the self-train loop off
(`ZOE_ROUTER_SELFTRAIN` unset/false — it warm-starts from the r2 lineage and swaps the file at the r2 path).
Its swap step now refuses on its own (`router_selftrain.deploy` → `swap_refusal`: `ABORT: refusing to
deploy` before any file is touched) unless zoe-data's `ZOE_ROUTER_POLICY` is legacy and the sidecar's `/props`
serves the r2-lineage file. The policy is read where zoe-data gets it, never from the self-train process's own
environment: the RUNNING zoe-data's `/proc/<MainPID>/environ`, and the unit's `Environment=` plus its
`EnvironmentFile` list in systemd's order (`systemctl --user show zoe-data.service -p EnvironmentFiles`; the
switch-on file comes from the `90-switch-on.conf` drop-in, loaded last). Unreadable everywhere, or the two
disagreeing (a change waiting for a restart), refuses; only the words legacy / not-legacy are ever logged. It
still trains for hours first, so keep it off. Respect the night window (`night_busy.sh deploy|voice`). Steps that restart a
live unit are the operator's.

### Step 1 — new GGUF on the sidecar, policy still `legacy`

Proves tools 0–20 behave in the house as they do today (the legacy grammar can only emit `<unused0..20>`
and the 20 legacy tools; indices 0–20 are identical in r5).

```bash
cp /home/zoe/models/lab/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf /home/zoe/models/functiongemma-router/
cd /home/zoe/assistant && python3 scripts/maintenance/verify_router_manifest.py \
  --gguf /home/zoe/models/functiongemma-router/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf
# repoint the INSTALLED unit (~/.config/systemd/user/functiongemma-router.service): the --model path AND
# the ExecStartPost /props name check, r2 -> gen3r5 (both lines; the template in the repo stays on r2)
# ALSO the memory-lock drop-in: 80-mlock.conf restates ExecStart WITH the model path, so changing only the unit starts the old
# file and fails the new /props check (found 2026-12-05). Its --model line only:
sed -i '/^ *--model /s/functiongemma-270m-zoe-functok-r2-Q8_0\.gguf/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf/; /^ExecStartPost=/s/functiongemma-270m-zoe-functok-r2-Q8_0\.gguf/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf/' \
  ~/.config/systemd/user/functiongemma-router.service
sed -i '/^ *--model /s/functiongemma-270m-zoe-functok-r2-Q8_0\.gguf/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf/' \
  ~/.config/systemd/user/functiongemma-router.service.d/80-mlock.conf
systemctl --user cat functiongemma-router.service | grep -c gen3r5      # expect 3 (unit --model, ExecStartPost, drop-in --model)
systemctl --user daemon-reload && systemctl --user restart functiongemma-router.service
curl -s localhost:11436/props | grep -o 'functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf' | head -1
grep VmLck /proc/$(systemctl --user show -p MainPID --value functiongemma-router.service)/status   # ~278 MB
ROLLOUT_EXPECTED_GGUF=functiongemma-270m-zoe-functok-gen3r5 scripts/maintenance/router_rollout.sh --preflight
```

Then a voice replay under `legacy` (the landing session's harness, `flock /tmp/zoe-voice-harness.lock`,
`scripts/maintenance/voice_regression_probe.py`). Pass = said-vs-did and speed hold against the baseline.

**First run, 2026-12-05:** 3 of 20 clips changed their ROUTER pick only (lane, tier and outcome unchanged): two hand back to the
brain (a memory question, a reminder) and one picks `people` where the provenance tier answers anyway, as the step-1 claim above
predicts. Owner decision: accept, re-baseline after step 1's own replay, and feed those three picks to the next retraining round.

**Rollback (step 1):** put the r2 name back in both lines, restart the sidecar, check `/props`:

```bash
sed -i 's/functiongemma-270m-zoe-functok-gen3r5-Q8_0\.gguf/functiongemma-270m-zoe-functok-r2-Q8_0.gguf/g' \
  ~/.config/systemd/user/functiongemma-router.service ~/.config/systemd/user/functiongemma-router.service.d/80-mlock.conf
systemctl --user daemon-reload && systemctl --user restart functiongemma-router.service
```

### Step 2 — only after step 1's replay passed: `ZOE_ROUTER_POLICY=agree`

```bash
# the switch-on env file (loaded LAST by the live drop-in zoe-data.service.d/90-switch-on.conf):
echo 'ZOE_ROUTER_POLICY=agree' >> ~/.config/zoe/switch-on.env
grep -c '^ZOE_ROUTER_POLICY=' ~/.config/zoe/switch-on.env   # expect 1 (count only, never print values)
systemctl --user restart zoe-data.service
```

Live proof: a few invented asks through `/api/chat/?stream=false` (as in `router_rollout.sh`), then the
shadow log (`data/router_head_shadow.jsonl`, hashes only) shows `two_stage_domain` decisions and the
zoe-data log shows `two_stage agree head loaded … 17 areas` once. Then the second voice replay. Watch the
probe's **router watch** line / the artifact's `router_watch` block (informational, never the status):

- `recall_memory handed back k/n` — clips whose expected router tool (owner label, else the baseline's
  recorded `router_tool`) was `recall_memory` and that now carry no router tool. The lab already shows
  `recall_memory` handing back more on the exam half; a hand-back is safe (the brain answers with recall),
  but a large k means memory questions got slower.
- `chat clips now acting k/n` — clips expected to be plain chat that now carry a router tool. This is the
  cardinal sin; any k > 0 needs reading clip by clip (`voice_clip_checks.py show`).

**Rollback (step 2), one line:** `sed -i 's/^ZOE_ROUTER_POLICY=agree$/ZOE_ROUTER_POLICY=legacy/'
~/.config/zoe/switch-on.env && systemctl --user restart zoe-data.service`. The new GGUF may stay: under
`legacy` it is the step-1 state. Optional second step: step 1's rollback (back to r2).

## Known gaps

- The five new tools hand back until executors exist (table above).
- `router_selftrain.py` still trains and evaluates the r2 lineage; its swap refuses under `agree` or on any
  other served file, but teaching it the gen3 lineage (and the agree grammar) is separate work.
- The retire guard rests on one select row; exam's retire-as-storing row (gap 3.5) is not caught.
- `labs/functiongemma-finetune/export_gguf.sh` assumes a `tokenizer.model` in the merged dir (see recipe).
- The Skybridge `router_unsure` floor compares the decision's `head_conf`, which is calibrated under `agree`.
