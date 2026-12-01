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
Under `agree`, when the chosen tool is `remember_fact` or `remember_emotional_moment` and `memory_retire`'s
first-token logit is within **4.0** of the chosen tool's (`AGREE_RETIRE_MARGIN`), the turn hands back
(`reason: retire_near`, `candidate_tool`, `retire_gap`; an acted storing decision also logs its `retire_gap`
so the margin can be re-measured). Both paths: the shortcut into the memory area and the agreement path.
`recall_memory` is not guarded: a read is harmless and no retire row was acted as a recall on select + dev.
Guarding every winner, not only storing tools, was measured too and rejected: on select + dev (bf16 dumps,
margin 3.0) it catches the same one retire row and hands back 23 correct rows instead of 4, because a
shortcut inside another area often has `memory_retire` scoring above its (correct) winner.

Mechanism, ONE call: the agree request adds `logprobs: true, top_logprobs: 20` (legacy sends the old body,
pinned). llama.cpp b9733: `logprobs` sets `n_probs = top_logprobs` (`tools/server/server-common.cpp`
1121-1127); with `post_sampling_probs` unset (default false, `server-task.h:76`) the server keeps pre-sample
logits (`server-context.cpp:1623`, `need_pre_sample_logits`) and `populate_token_probs` takes the
`get_token_probabilities` branch (`server-context.cpp:1823-1846`; `server-common.cpp:1242-1285`): a softmax
over the RAW logits of the whole vocabulary, before any grammar. So the shortcut grammar never hides
`memory_retire` and does not have to change. Entries carry the token `id` (`server-task.cpp:288-325`);
special-token text is not rendered (`--special` off), so the code matches by id: `<unusedK>` is id K + 6
(`AGREE_TOKEN_ID_BASE`, in the manifest), and the first generated token's id must be the chosen tool's or the
turn hands back `token_mismatch`. Logprob differences equal logit differences; `memory_retire` absent from
the top 20 is bounded by the lowest listed logprob; missing logprobs hand back.

**Margin, chosen on eval_v2 SELECT + dev only, on the SERVED Q8 logprobs** (lab server, the gap recorded on
every storing decision; exam and eval_v3 only reported). Select + dev hold one retire row acted as a storing
tool; served, its gap is 3.52 (the bf16 dumps said 2.94, so a margin picked on the dumps, 3.0, caught nothing
when served). 4.0 is the smallest round margin that catches it:

| margin | select + dev: retire caught / correct storing rows handed back | exam (reported) | eval_v3 (reported) |
|---|---|---|---|
| 2.0 | 0 / 4 | 0 / 0 | 0 / 0 |
| 3.0 | 0 / 6 | 0 / 4 | 0 / 0 |
| **4.0** | **1 / 7** | **1 / 4** | 0 / 0 |
| 5.0 | 1 / 10 | 1 / 6 | 0 / 0 |
| 8.0 | 1 / 21 | 1 / 9 | 0 / 2 |

At 4.0, retire rows acted as a storing tool, before → after: select 1 → 0, dev 0 → 0, exam 1 → 0, eval_v3
0 → 0 (eval_v3's one retire row acted on goes to `recall_memory`, unguarded). Correct rows newly handed back:
`remember_fact` select 4, dev 2, exam 4, eval_v3 0; `remember_emotional_moment` dev 1, exam 1; `recall_memory`
0 everywhere. The evidence is one row per half; treat the margin as provisional and re-measure from the logged
`retire_gap` once real traffic exists.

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

**With the retire guard** (`logprobs` on, margin 4.0; second lab-server run over all four sets; the guard
applied to each decision's recorded gap):

| set | acted | right | wrong | handed back | right when acts | chat acted on |
|---|---|---|---|---|---|---|
| eval_v3 (1,000) | 536 | 527 | 9 | 464 | **98.3%** | **7/250** |
| exam (672) | 374 | 369 | 5 | 298 | 98.7% | 3/107 |
| select (684) | 384 | 377 | 7 | 300 | 98.2% | 4/107 |
| dev (314) | 204 | 204 | 0 | 110 | 100% | 0/27 |

The stop lines hold. Hand-back reasons now put `no_executor` before `disagree` (a new tool chosen outside the
top area reports `no_executor`): eval_v3 `chat_top` 246, `no_executor` 141, `disagree` 36, `s2_chat` 37,
`below_gate` 3; exam 101 / 100 / 25 / 60 / 5 plus `retire_near` 6. One `malformed` on select (a journal entry
whose arguments ran past the 64-token cap). The logprobs run acted on one exam case fewer than the first run
(381 → 380 before the guard): with `n_probs` set the server disables backend sampling, a different numeric path.

Latency with logprobs: `decide()` over all four sets p50 403 ms / p95 728 ms / max 1,558 ms (the max is past the
1.5 s client timeout: such a turn falls back, as on main). On the turns that decode, p50/p95 rose from 400/645 ms
(first run, no logprobs) to 454/765 ms: llama-server computes a full-vocabulary softmax for EVERY generated token
once `n_probs` is set (there is no first-token-only option), plus box load between the runs. The legacy request
carries no logprobs and is unaffected.

Re-run (lab worktree holds the data; the lab server under the harness lock):
`python3 labs/router-90-campaign/measure_served.py --policy agree --url http://127.0.0.1:11446
--data-root <labs dir> --sim-dump v3=<r5>/dump_v3.jsonl,exam=<r5>/dump_v2.jsonl --out <json>`.

## Switch-on — two live steps, each with its own voice replay

Preconditions: this PR merged and deployed (the live checkout has `router_head_agree.*`,
`router_manifest.json` and the policy code); `ZOE_ROUTER_HEAD=active` as today; the self-train loop off
(`ZOE_ROUTER_SELFTRAIN` unset/false — it warm-starts from the r2 lineage and swaps the file at the r2 path).
Its swap step now refuses on its own (`router_selftrain.deploy` → `swap_refusal`: `ABORT: refusing to
deploy` before any file is touched) when `ZOE_ROUTER_POLICY` is not legacy or the sidecar's `/props` does
not serve the r2-lineage file; it still trains for hours first, so keep it off. Respect the night window (`night_busy.sh deploy|voice`). Steps that restart a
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
sed -i 's/functiongemma-270m-zoe-functok-r2-Q8_0\.gguf/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf/g' \
  ~/.config/systemd/user/functiongemma-router.service
grep -c gen3r5 ~/.config/systemd/user/functiongemma-router.service      # expect 2
systemctl --user daemon-reload && systemctl --user restart functiongemma-router.service
curl -s localhost:11436/props | grep -o 'functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf' | head -1
grep VmLck /proc/$(systemctl --user show -p MainPID --value functiongemma-router.service)/status   # ~278 MB
ROLLOUT_EXPECTED_GGUF=functiongemma-270m-zoe-functok-gen3r5 scripts/maintenance/router_rollout.sh --preflight
```

Then a voice replay under `legacy` (the landing session's harness, `flock /tmp/zoe-voice-harness.lock`,
`scripts/maintenance/voice_regression_probe.py`). Pass = said-vs-did and speed hold against the baseline.

**Rollback (step 1):** put the r2 name back in both lines, restart the sidecar, check `/props`:

```bash
sed -i 's/functiongemma-270m-zoe-functok-gen3r5-Q8_0\.gguf/functiongemma-270m-zoe-functok-r2-Q8_0.gguf/g' \
  ~/.config/systemd/user/functiongemma-router.service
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
