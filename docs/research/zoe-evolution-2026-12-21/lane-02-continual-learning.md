---
type: research-evidence
title: "Lane 2: Continual and lifelong learning, and machine unlearning, for a forget-first household system"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: What the continual-learning and machine-unlearning literature says Zoe can and cannot safely learn into weights on a 16 GB shared-memory board, measured against what Zoe already does, with experiment specs, decisions and the arithmetic of night-time training.
---

# Lane 2: Continual and lifelong learning (and unlearning)

Evidence labels used throughout: [DEMONSTRATED: who, where, source], [REPO: path:line], [HYPOTHESIS], [SPECULATIVE],
[NOT VERIFIED]. "Derived" marks arithmetic I did myself from cited inputs. Every outside source was opened on 2026-12-21 unless
marked NOT VERIFIED. Repository paths are relative to the repository root.

---

## 1. Question and scope

**The question this lane answers.** Can Zoe "learn and improve herself" over years ([REPO: docs/VISION.md:14]) by changing
model weights, without (a) forgetting what she already does well, (b) losing the ability to keep learning, and (c) breaking the
owner rule that "forgotten means forever" ([REPO: docs/knowledge/forget-reach.md:11])? If weight-level learning is used at all,
which designs keep a forget exact and affordable, which make it impossible, and what training the present box can physically do
at night?

**Short answer.**

1. For a single household, the strongest evidence favours learning *without* weight updates for anything about people:
   retrieval, consolidation and prompt or overlay changes. Weight updates should be kept for *skills and shapes*, such as routing
   and output formats, and kept away from *facts about people*.
2. The only weight-level forgetting that can honestly be called "forever" is **exact unlearning**: retrain without the data, from
   a checkpoint that never saw it. Approximate unlearning methods are shown to hide knowledge rather than remove it, and 4-bit
   quantisation brings most of it back. Zoe serves 4-bit GGUF files.
3. Zoe is already ahead of most personal-AI projects here. The struggle-fed router retrain loop keeps a word-free provenance
   ledger, flags any generation that learned a forgotten example, and never warm-starts from a flagged generation
   ([REPO: services/zoe-data/router_retrain_ledger.py:10-21], [REPO: scripts/maintenance/router_struggle_retrain.py:507-524]).
   The older self-train ratchet has no such hook, and the forget inventory has no row for its stored household text or its
   trained generations (section 4.4). That is a real gap.
4. Compute is not what limits learning on this box. The limits are the amount of data, the quality of labels, and honest
   evaluation. A household produces too little labelled data for weight-level continual learning of the brain to beat retrieval.

**What this lane leaves to others.** Lane 3 (personalised models) covers per-person behaviour, style and persona adaptation in
depth. Lane 4 (pretraining and fine-tuning) covers recipes, data mixtures, distillation and model-size choices. Lane 5 (memory
consolidation) covers the non-parametric memory, the digest and dreaming. This lane covers the *learning-over-time* mechanics:
forgetting, plasticity, replay, isolation, editing, unlearning, and what the box can train. It references those lanes rather than
repeating them.

---

## 2. State of the art

Each entry gives: the problem, the mechanism, the cost, who has shown it and at what scale, and the evidence against it.

### 2.1 Catastrophic forgetting and the stability-plasticity trade-off

**Problem.** A network trained on task B after task A loses performance on A because gradient descent on B's loss moves weights
that A relied on. The opposite failure is a network that is so protected it can no longer learn (loss of plasticity, 2.8).

**Evidence that it matters for language models.**
- TRACE (Wang et al., 2023, arXiv 2310.06762, https://arxiv.org/abs/2310.06762): 8 datasets trained in sequence on aligned
  models. General ability and instruction following decline sharply; llama2-chat 13B fell from 28.8% to 2% on GSM8K
  [DEMONSTRATED: Wang et al., Llama-2 family, TRACE].
- Spurious forgetting (Zheng, Cai, Qiu, Ma, ICLR 2025, arXiv 2501.13453, https://arxiv.org/abs/2501.13453): much of the
  measured "forgetting" in language models is a loss of *task alignment* (format, how to answer), not a loss of knowledge; the
  first optimisation steps on a new task disrupt it. Freezing the bottom layers recovers a lot
  [DEMONSTRATED: Zheng et al., four continual-learning scenarios].
  *Consequence for Zoe:* a regression after retraining the router may be format drift, which cheap format replay fixes, rather
  than lost knowledge [HYPOTHESIS; test: classify every regression on the frozen corpus as format failure versus wrong tool].

### 2.2 Regularisation: EWC and Synaptic Intelligence

**Elastic Weight Consolidation (EWC)** (Kirkpatrick et al., 2016, arXiv 1612.00796, https://arxiv.org/abs/1612.00796; DOI
10.1073/pnas.1611835114 listed on the page) slows learning on weights that mattered for earlier tasks. **Synaptic Intelligence
(SI)** (Zenke, Poole, Ganguli, ICML 2017, arXiv 1703.04200, https://arxiv.org/abs/1703.04200) estimates the same importance
online, during training. The formulas are in section 3.2.

**Cost.** EWC stores one importance value per parameter plus a copy of the old weights: at least twice the trainable-parameter
memory. That is cheap for a LoRA adapter and expensive for a full model.

**Evidence against.** In the O-LoRA paper's own language-model benchmark, EWC averaged 50.3 (standard benchmark) and 45.1 (many
tasks), against 57.8 / 54.2 for plain replay and 75.8 / 69.6 for O-LoRA, with a multitask upper bound of 80.0 / 76.5
[DEMONSTRATED: Wang et al. 2023, Table 2, https://arxiv.org/html/2310.14152]. Regularisation alone is the weakest family on
language tasks.

### 2.3 Replay and generative replay

**Mechanism.** Mix a sample of old training data into each new round. Generative replay has the model generate pseudo-examples of
old tasks instead of storing them. LAMOL (Sun, Ho, Lee, 2019, arXiv 1909.03329, https://arxiv.org/abs/1909.03329) uses the
language model itself to generate earlier-task samples and reports results "only 2-3% worse than multitasking"
[DEMONSTRATED: Sun et al., five sequential language tasks].

**Large-scale replay.** Ibrahim et al. (2024, arXiv 2403.08763, https://arxiv.org/abs/2403.08763) show that learning-rate
re-warming, re-decaying and replay together match full retraining from scratch for continual pretraining, at 405M and 10B
parameters, on English-to-English and English-to-German shifts [DEMONSTRATED: Ibrahim et al.]. The page does not state the
replay percentage [NOT VERIFIED: replay fraction].

**Forget interaction (the important point for Zoe).** Stored replay is a copy of the data, and generative replay is a model that
can regenerate it. In both cases a forget must reach the replay buffer, and in the generative case the generator itself becomes
a store that needs exact unlearning. **Replay from a corpus that holds no household data (synthetic or committed templates) is
forget-free.** Zoe's struggle retrain already does exactly this: it replays 300 rows of the committed corpus by default
([REPO: scripts/maintenance/router_struggle_retrain.py:14], [REPO: scripts/maintenance/router_struggle_retrain.py:91]).

### 2.4 Parameter isolation, adapters, orthogonal and low-rank methods

**LoRA forgets less and learns less.** Biderman et al. ("LoRA Learns Less and Forgets Less", TMLR 2024, arXiv 2405.09673,
https://arxiv.org/abs/2405.09673): LoRA underperforms full fine-tuning on the target domain, but preserves out-of-domain ability
better than weight decay or dropout do. Full fine-tuning learns perturbations whose rank is 10 to 100 times that of typical LoRA
settings [DEMONSTRATED: Biderman et al., code and maths domains, continued pretraining on 20B tokens and instruction tuning on
about 100K pairs].

**O-LoRA** (Wang et al., EMNLP 2023 Findings, arXiv 2310.14152): each task gets its own LoRA, and new LoRA down-projections are
pushed to be orthogonal to the earlier ones (formula in section 3.3). It needs no stored replay data. Results as in 2.2: 75.8
versus 80.0 for the multitask upper bound [DEMONSTRATED: Wang et al.].

**Sparse memory fine-tuning** (Lin, Zettlemoyer et al., FAIR at Meta and UC Berkeley, arXiv 2510.15103, 16 Oct 2025,
https://arxiv.org/abs/2510.15103v1): add memory layers (a large key-value table queried like attention) and update only the slots
a batch uses much more than a background corpus does. On a stream of TriviaQA facts, NaturalQuestions F1 fell 89% with full
fine-tuning, 71% with LoRA and 11% with sparse memory fine-tuning [DEMONSTRATED: Lin et al., author evaluation; numbers from the
search summary of the paper, abstract opened]. Follow-up papers (arXiv 2604.05248 and 2605.03229, titles seen in search
results only) report that it learns less on the target task but drifts less [NOT VERIFIED: follow-ups not opened].
*Why this matters for forgetting:* sparse, slot-addressed updates are the closest thing in the literature to a weight store whose
entries could be traced to examples. No paper I found shows exact per-example deletion in memory layers [SPECULATIVE].

**What isolation buys for unlearning.** If each person's or period's data only ever trains its own adapter, on a base that never
saw household data, deleting that adapter is exact unlearning for that data. This is the parameter-isolation version of SISA
(2.7). One PEFT Per User (Tan et al., EMNLP 2024, arXiv 2402.04401, https://arxiv.org/abs/2402.04401) stores each user's
behaviour in a personal parameter-efficient module and combines it with retrieval
[DEMONSTRATED: Tan et al., LaMP, seven tasks; the page gives no numbers]. Lane 3 goes deep on per-person adapters.

### 2.5 Model editing (ROME, MEMIT and successors), and its failure at scale

**Mechanism.** ROME (Meng, Bau, Andonian, Belinkov, NeurIPS 2022, arXiv 2202.05262, https://arxiv.org/abs/2202.05262) finds
that middle-layer feed-forward modules mediate factual recall at the subject token and writes a single fact with a rank-one update
to one such matrix. MEMIT (Meng et al., arXiv 2210.07229, https://arxiv.org/abs/2210.07229) writes thousands of facts at once in
GPT-J (6B) and GPT-NeoX (20B). AlphaEdit (Fang et al., ICLR 2025 oral, arXiv 2410.02355, https://arxiv.org/abs/2410.02355)
projects each edit onto the null space of the knowledge to preserve, and reports an average 36.7% improvement over
locate-then-edit methods. WISE (Wang et al., NeurIPS 2024, arXiv 2405.14768, https://arxiv.org/abs/2405.14768) keeps edits in a
routed side memory and argues that reliability, generalisation and locality cannot all be had together in lifelong editing.

**Documented failure modes.**
- Sequential edits cause gradual and then abrupt, catastrophic forgetting of earlier edits and of downstream ability (Gupta, Rao,
  Anumanchipalli, ACL 2024 Findings, arXiv 2401.07453, https://arxiv.org/abs/2401.07453) [DEMONSTRATED].
- Edited facts do not propagate: models recall the edited fact but "fail catastrophically" on multi-hop questions that depend on
  it (MQuAKE, Zhong et al., EMNLP 2023, arXiv 2305.14795, https://arxiv.org/abs/2305.14795) [DEMONSTRATED].
- Evaluation was inflated. Under realistic question-answering evaluation without teacher forcing, single-edit success is 38.5%
  rather than the reported 96.8%, and methods "fail drastically with only 1000 edits" (Yang et al., "The Mirage of Model
  Editing", ACL 2025, arXiv 2502.11177, https://arxiv.org/abs/2502.11177) [DEMONSTRATED; figures from the abstract as shown in
  search results].

**Verdict for Zoe.** Model editing is the wrong tool for a household's changing facts: facts change constantly, so edits are
sequential by nature; the evidence says sequential editing collapses; and an edit is a weight change that a forget must then
undo. A household fact belongs in the memory store, with supersession and forget (Lane 5).

### 2.6 Continual learning for language models specifically

- **Continual pretraining** works at scale with replay plus learning-rate re-warming (Ibrahim et al., 2.3), but it needs
  billions of tokens. A household has nowhere near that (section 9). Not relevant to Zoe except as a reason never to do it.
- **Continual instruction tuning** loses general ability (TRACE, 2.1). Survey: Shi et al., "Continual Learning of Large Language
  Models: A Comprehensive Survey", arXiv 2404.16789 (https://arxiv.org/abs/2404.16789), which splits the field into continual
  pretraining, domain-adaptive pretraining and continual fine-tuning.
- **Reinforcement learning forgets less than supervised fine-tuning.** Shenfeld, Pari, Agrawal ("RL's Razor", arXiv
  2509.04259, https://arxiv.org/abs/2509.04259): at equal new-task performance, on-policy reinforcement learning keeps earlier
  abilities better, and forgetting tracks the KL divergence from the base model on the new task [DEMONSTRATED: authors' tasks].
  The page does not say which KL direction is meant [NOT VERIFIED: KL direction].
- **Test-time training (TTT) and test-time adaptation (TTA).** Tent (Wang et al., ICLR 2021, arXiv 2006.10726,
  https://arxiv.org/abs/2006.10726) minimises prediction entropy on test batches by updating only normalisation scale and shift.
  Akyürek et al. (arXiv 2411.07279, https://arxiv.org/abs/2411.07279) temporarily update an 8B model's parameters on each
  task's in-context examples and reach 53.0% on the public ARC validation set, 61.9% with program synthesis
  [DEMONSTRATED: Akyürek et al.]. TTT is a per-request training run: it costs a backward pass at answer time.
- **Self-generated training data.** SEAL (Zweiger et al., arXiv 2506.10943, https://arxiv.org/abs/2506.10943) has the model
  write its own fine-tuning data and update directives, trained with reinforcement learning on downstream performance. The page
  gives no numbers and no limitations [NOT VERIFIED: results and forgetting behaviour].
- **Nested or multi-timescale learning.** Google Research's "Nested Learning" (Behrouz, Razaviyayn, Zhong, Mirrokni; the blog
  of 7 Nov 2025 says NeurIPS 2025,
  https://research.google/blog/introducing-nested-learning-a-new-ml-paradigm-for-continual-learning/) treats a model as nested
  optimisation problems updated at different frequencies, with a "continuum memory system", and a proof-of-concept architecture
  called HOPE built on Titans. Titans (Behrouz, Zhong, Mirrokni, arXiv 2501.00663, https://arxiv.org/abs/2501.00663) adds a
  neural long-term memory that learns at test time and claims to scale beyond 2M tokens of context
  [DEMONSTRATED only as the authors' claims; the paper itself was not opened, so NOT VERIFIED beyond the blog and abstract].
  These are new architectures that need pretraining from scratch. They are not something Zoe can add to Gemma.
- **In-context learning as learning.** von Oswald et al. (arXiv 2212.07677, https://arxiv.org/abs/2212.07677) show that a linear
  self-attention layer can implement a gradient-descent step on a regression loss, and that trained transformers behave like
  this on simple regression tasks [DEMONSTRATED for linear and simple regression only]. This is the theoretical reason why
  "learning" by putting the right evidence in the context is real learning, and it forgets perfectly: when the context goes, so
  does the learning.

### 2.7 Learning without weight updates: the honest comparison with weight-level learning

| study | finding | label |
|---|---|---|
| Ovadia et al., arXiv 2312.05934 (https://arxiv.org/abs/2312.05934) | retrieval beats unsupervised fine-tuning for knowledge injection, for both seen and new facts; models struggle to learn new facts by fine-tuning, and many paraphrases help | [DEMONSTRATED] |
| Salemi and Zamani, arXiv 2409.09510 (https://arxiv.org/abs/2409.09510) | on seven LaMP personalisation tasks, retrieval +14.92% over non-personalised, parameter-efficient fine-tuning +1.07%, both +15.98%; fine-tuning helps more as a user's data grows; retrieval wins for users with little data | [DEMONSTRATED] |
| Lin et al., arXiv 2510.15103 | even the best weight method in the paper loses 11% held-out F1 while learning a fact stream; LoRA loses 71% | [DEMONSTRATED, author numbers] |
| WISE, arXiv 2405.14768 | lifelong editing cannot get reliability, generalisation and locality together | [DEMONSTRATED as an argument with experiments] |

Zoe's earlier research already took the retrieval side for the brain, citing the same LaMP numbers
([REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:48-50]). **I agree and add two reasons it did not have:** approximate
unlearning fails (2.9), and sequential editing collapses (2.5). **Where I disagree:** that report treats "do not fine-tune" as
being about the brain being a rock ([REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:237]). The night model is not a rock
([REPO: docs/CANONICAL.md:133-135]), and the router is explicitly retrainable. So the rock argument does not settle the question
for those models. The forget argument and the data-volume argument do (sections 3.6 and 9).

### 2.8 Loss of plasticity

Dohare, Hernandez-Garcia, Lan, Rahman, Mahmood, Sutton, "Loss of plasticity in deep continual learning", Nature 632:768-774
(2024), doi 10.1038/s41586-024-07711-7 (read via https://pmc.ncbi.nlm.nih.gov/articles/PMC11338828/). Over thousands of tasks
(continual ImageNet, 2,000 binary tasks) standard backpropagation loses the ability to learn, falling to or below a linear
baseline. In class-incremental CIFAR-100 the incrementally trained network ended about 5% below one retrained from scratch.
Signs: more dormant units, lower stable rank, and growing weight magnitudes. **Continual backpropagation** fixes it by
reinitialising a tiny fraction of the least-useful mature units (formula in section 3.4)
[DEMONSTRATED: Dohare et al., vision and reinforcement learning, not language models].

Ash and Adams, "On Warm-Starting Neural Network Training", NeurIPS 2020, arXiv 1910.08475 (https://arxiv.org/abs/1910.08475):
warm-starting from the previous solution when new data arrives generalises worse than training from scratch, at similar training
loss; settings that close the gap remove the time saved [DEMONSTRATED: Ash and Adams]. Their fix ("shrink and perturb") is named
in the Dohare paper; the arXiv page does not describe it [NOT VERIFIED: details of shrink and perturb from its source].

**This challenges one of Zoe's own assumptions** (section 5.3): both of Zoe's router loops warm-start each generation from the
last ([REPO: scripts/maintenance/router_struggle_retrain.py:13-16], [REPO: docs/knowledge/router-selftrain-loop.md:198-199]).

### 2.9 Machine unlearning

**Exact unlearning** produces a model distributed as if the data had never been in training, normally by retraining without it.
**SISA** (Bourtoule et al., IEEE S&P 2021, arXiv 1912.03817, https://arxiv.org/abs/1912.03817): split the data into shards,
train one model per shard, cut each shard into slices with a checkpoint after each slice, and aggregate the shard models; a
deletion retrains only the affected shard from the checkpoint before the affected slice. Reported speed-ups over retraining from
scratch: 4.63x (Purchase), 2.45x (SVHN), 1.36x on ImageNet with a small accuracy loss [DEMONSTRATED: Bourtoule et al.].
**SIFT-Masks** (Kuo et al., arXiv 2504.04626, https://arxiv.org/abs/2504.04626): exact unlearning of fine-tuning data by
merging up to 500 per-source fine-tuned models, with up to 250x less unlearning compute than other merging baselines
[DEMONSTRATED as reported in search results of the abstract; the abstract page itself was not opened, so NOT VERIFIED in detail].

**Approximate unlearning** (gradient ascent on the forget set, preference-style objectives and relatives) tries to make the model
behave as if it had not learned the data, without retraining. The evidence against using it for a privacy promise is strong:
- TOFU (Maini et al., arXiv 2401.06121, https://arxiv.org/abs/2401.06121): 200 fictitious author profiles with 20
  question-answer pairs each; "none of the baselines we consider show effective unlearning" [DEMONSTRATED].
- MUSE (Shi et al., arXiv 2407.06460, https://arxiv.org/abs/2407.06460): six criteria (verbatim memorisation, knowledge
  memorisation, privacy leakage, utility, scale, successive requests). Of eight methods on 7B models, only one avoided severe
  privacy leakage, and most failed at sequential or large-scale removal [DEMONSTRATED].
- **Quantisation undoes it.** Zhang et al. (ICLR 2025 per the listing, arXiv 2410.16454, https://arxiv.org/abs/2410.16454):
  with utility-constrained unlearning, about 21% of the target knowledge remains at full precision, and about 83% after 4-bit
  quantisation [DEMONSTRATED]. Zoe serves Q4 and Q8 GGUF files ([REPO: docs/CANONICAL.md:24],
  [REPO: labs/functiongemma-finetune/README.md:138-142]).
- **Benign relearning undoes it.** Hu, Fu, Wu, Smith (ICLR 2025, arXiv 2406.13356, https://arxiv.org/abs/2406.13356):
  fine-tuning on a small, loosely related public dataset restores "forgotten" knowledge, including verbatim text [DEMONSTRATED].
- **Policy mismatch.** Cooper et al. (39 authors, NeurIPS 2025 oral per the listing, arXiv 2412.06966,
  https://arxiv.org/abs/2412.06966): "unlearning is not a general-purpose solution" for controlling what generative models know
  or say [DEMONSTRATED as an argued position].

**Measuring memorisation.** The "Secret Sharer" (Carlini et al., arXiv 1802.08232, https://arxiv.org/abs/1802.08232) inserts
random canary sequences into training and measures how highly the trained model ranks the real canary among all possible ones
(exposure, section 3.7). It was used to bound exposure in a commercial model trained on users' email [DEMONSTRATED]. Its
publication venue was not shown on the page [NOT VERIFIED: venue].

**Conclusion of 2.9.** For "forgotten means forever", **only exact unlearning qualifies**, and it must be checked on the
artefact that is actually served (the quantised file), not on a full-precision checkpoint.

---

## 3. Foundations

Only the mathematics that a design decision below depends on.

### 3.1 Notation

Model parameters θ in R^d. A task t has data D_t and loss L_t(θ). Continual learning sees D_1, D_2, ... in order and wants low
Σ_t L_t(θ_T) at the end. *Forgetting* of task i after step T is F_i = max_{t<T} a_i(θ_t) − a_i(θ_T), where a_i is accuracy on
held-out data of task i (a common definition in the continual-learning literature). *Plasticity* is the ability to reduce
L_{T+1} from θ_T as well as from a fresh initialisation.

### 3.2 EWC and SI

EWC (Kirkpatrick et al.) uses a Laplace approximation of the posterior after task A. Training on B minimises

  L(θ) = L_B(θ) + Σ_i (λ/2) · F_i · (θ_i − θ*_{A,i})²,

where θ*_A are the weights after A and F_i is the diagonal of the Fisher information, estimated as the mean of
(∂ log p(y|x,θ)/∂θ_i)² over A's data. Memory: one F_i and one θ*_i per trained parameter, so 2 × (trainable parameters) extra
floats. For a rank-16 LoRA on a 270M model (a few million parameters) this is a few megabytes; for the full model it doubles the
weights.

SI (Zenke et al.) computes importance online: ω_i = Σ_steps −g_i(t)·Δθ_i(t), the path integral of gradient times update, and
Ω_i = ω_i / ((Δθ_i)² + ξ). The penalty has the same quadratic form with Ω in place of F.

**Forget interaction.** F and Ω are computed *from the data*. If a forgotten person's examples contributed to F, the penalty
itself carries a trace of them. Under exact unlearning F must be recomputed without them. This is one more reason to keep
household data out of anything that persists between generations.

### 3.3 LoRA and O-LoRA

LoRA replaces a frozen weight W in R^{m×n} by W + (α/r)·B·A, with A in R^{r×n}, B in R^{m×r}, rank r much smaller than m and n.
Trainable parameters per adapted matrix: r(m+n). Example (derived): a 2,048 × 2,048 projection at r = 16 has
16 × 4,096 = 65,536 trainable parameters, 0.4% of the matrix's 4.19M.

O-LoRA (Wang et al., Eq. 7 and 8, https://arxiv.org/html/2310.14152) trains task t's adapter with

  max Σ_{(x,y) in D_t} log p_Θ(y|x) − λ₁ Σ_{i<t} L_orth(A_i, A_t),   L_orth(A_i, A_t) = Σ_{j,k} ‖(A_iᵀ A_t)[j,k]‖²

(the paper writes the objective as the log-likelihood plus λ₁ times the penalty; the sign above makes it a maximisation with a
penalty, which is the intended meaning). Orthogonal down-projections make each task write into a different input subspace.

**Exact deletion with adapters.** If the served function is f(x) = W₀ + Σ_k s_k B_k A_k, with W₀ never trained on household data
and adapter k trained only on data shard k (no warm start from another adapter, no shared optimiser state, no shared
statistics), then removing an example in shard k and retraining only adapter k from scratch yields exactly the distribution of a
system that never saw the example. Merging adapters into W₀ is fine as long as the merge is recomputed from the remaining
adapters. **Any coupling breaks exactness:** a warm start from another shard's adapter, a joint normalisation statistic, an EWC
Fisher computed across shards, a teacher model trained on all shards, or synthetic data generated by a model that saw all
shards.

### 3.4 Continual backpropagation (plasticity)

From Dohare et al.: for hidden unit i in layer l, utility u_i ← η·u_i + (1−η)·|h_i| · Σ_k |w_{i,k}| with η = 0.99, where h_i is
the unit's activation and w_{i,k} its outgoing weights. Each step, a fraction ρ of *mature* units (older than m updates) with the
lowest utility is reinitialised: input weights redrawn from the initial distribution, outgoing weights set to zero (so the
function does not jump). Settings in the paper: ρ = 10⁻⁵ for CIFAR-100 (about one replacement every 200 updates in the last
layer); m = 100 (continual ImageNet) or 1,000 (CIFAR-100).

**Plain consequence for Zoe.** A router that is warm-started generation after generation is a continual learner and is exposed to
both plasticity loss and the warm-start generalisation gap (Ash and Adams). The cheapest cure, when one round costs about 33
minutes ([REPO: docs/knowledge/router-selftrain-loop.md:232-233]), is to retrain from the fixed base every generation on the
whole forget-clean corpus. That also makes every forget exact without any lineage walk (section 3.6).

### 3.5 Model editing (why sequential editing collapses)

ROME writes a key-value pair (k*, v*) into a feed-forward matrix W by the rank-one update
W' = W + Λ (C⁻¹ k*)ᵀ, with C = K Kᵀ an estimate of the uncentred second moment of keys, chosen so that W' k* = v* with minimal change on other
keys (this formula is from the ROME paper, which I did not open in full [NOT VERIFIED: exact notation]). Each edit assumes the
other keys are unaffected. After many edits the accumulated changes are no longer small relative to W and interfere, which is the
mechanism behind the gradual then abrupt collapse reported by Gupta et al. AlphaEdit's fix is to project each update onto the
null space of a key matrix of knowledge to preserve, so W' k = W k for those keys. Either way, an edit is a weight change, and a
forget must then invert it exactly, which no editing paper offers.

### 3.6 The arithmetic of exact unlearning

**Full retrain.** Cost of a forget = cost of one full training run on the remaining data: C_full = E · N_tok / R, with E epochs,
N_tok training tokens and R tokens per second.

**SISA.** With S shards, each cut into R_s slices with a checkpoint after every slice, a deletion that falls uniformly at random
retrains one shard starting from the slice that contains it. Expected work as a fraction of a full run (derived from the SISA
mechanism):

  E[cost] / C_full = (1/S) · (R_s + 1) / (2 R_s)

For S = 12 monthly shards and R_s = 1, a forget costs 1/12 of a full run. For S = 4 people and R_s = 4 slices, 1/4 × 5/8 = 0.16.

**Entity forgets cut across shards.** Zoe has two forget paths: a member erase and an entity forget ("forget a named person or
thing") ([REPO: docs/knowledge/forget-reach.md:26-27]). A member erase touches one person's shard. An entity forget touches every
shard whose data mentions the entity, which may be all of them. **Sharding by person does not make entity forgets cheap.**
Two designs do:
1. **Delexicalisation**: replace names, places and item values in training examples with typed placeholders filled from a
   synthetic pool before training, so the weights learn the *shape* ("remind <person> to <task> at <time>") and never a household
   entity. An entity forget then has nothing to remove from weights. The struggle proposals already work with text-free shapes
   (`<domain>|<lead>:<time>:<anchor>`, [REPO: docs/architecture/struggle-detector.md:174-175]).
2. **Retraining from base every time**, if the model is small enough that a full retrain fits in one night.

**A "forgettability budget".** Define the forgettability budget of a trained artefact as C_full (one retrain) divided by the
time available for training per night. If it is at most 1, any forget can be honoured by the next morning. This is a design
constraint that sets the largest model and corpus that may ever hold household-derived data (section 9 gives numbers).

### 3.7 Measuring memorisation and forget success

**Exposure** (Carlini et al.): insert a canary s[r] with a random secret r drawn from a space of size |R|. Rank all candidates
by model perplexity. exposure(s[r]) = log₂|R| − log₂ rank(s[r]). An exposure near 0 means the model prefers the real canary no
more than chance; an exposure near log₂|R| means it is memorised. I took this definition from the paper's later published form,
which I did not open [NOT VERIFIED: the exact definition as published; the arXiv page did not show it].

**The retrain reference.** The gold standard for evaluating unlearning (used by TOFU and MUSE) compares the unlearned model to a
model retrained without the forget set. For Zoe, a forget is verified when the served artefact's exposure to forgotten canaries
is statistically indistinguishable from a model that never saw them, *after quantisation to the served format*.

### 3.8 Training cost per token

For a dense transformer with N parameters, the forward pass costs about 2N floating-point operations per token and the backward
pass about 4N (full fine-tuning: 6N per token, the standard approximation). With a frozen base and LoRA, the weight-gradient half
of the backward pass is skipped for frozen weights (about 4N per token), but gradient checkpointing recomputes the forward pass
(about +2N), so LoRA with checkpointing is again about 6N per token. Memory for LoRA is set mainly by the frozen weights (bytes
per parameter × N), the activations (proportional to batch × sequence × layers × width; checkpointing reduces this), and the
logits (batch × sequence × vocabulary × 4 bytes in fp32: for Gemma's 262k vocabulary this is about 1 MB per token, which is why
Zoe's lab had to compute the loss on only the last 96 positions, [REPO: labs/functiongemma-finetune/README.md:19-23]).

---

## 4. Zoe today

### 4.1 Learning without weight updates (this is most of Zoe's learning, and it runs)

- **Memory, digest and night jobs.** The nightly digest (`memory_digest.run_nightly_digest_pass`,
  [REPO: services/zoe-data/memory_digest.py:3048]) runs inside the night window on the 12B
  ([REPO: scripts/night/jobs/night_digest.py:133-136], [REPO: docs/knowledge/night-window.md:45]). Lane 5 covers it.
- **The night mind** (cited observations per member, nightly) is flag-gated `off | shadow | enforce | serve`
  ([REPO: docs/knowledge/night-mind.md:16]).
- **The self-improver** changes one prompt overlay file, `manner.md`, never the model, and is "built, NOT scheduled"
  ([REPO: docs/knowledge/self-improver.md:11], [REPO: docs/knowledge/self-improver.md:28]).
- **Struggle proposals** turn repeated failures into text-free proposals for people to accept
  ([REPO: docs/architecture/struggle-detector.md:174-188]).

All four are "learning without weight updates" in the sense of 2.6 and 2.7. They are forget-tractable because their outputs are
rows with forget paths (Lane 5 and [REPO: docs/knowledge/forget-reach.md:26-27]).

### 4.2 Weight-level learning that exists

| artefact | what learns | data | status | evidence |
|---|---|---|---|---|
| stage-1 router head (SetFit MLP, numpy export) | tool-area classifier | hand-committed | live, hand-committed, outside every loop | [REPO: docs/CANONICAL.md:52-59], [REPO: docs/knowledge/router-selftrain-loop.md] |
| stage-2 router (FunctionGemma 270M, LoRA r=16, α=32, attention and MLP, plus trained tied embeddings) | tool call decoding | committed templates (2,400), chat negatives (320), brain paraphrases (230) | live model promoted from a lab run on 2026-12-05; nightly self-training off | [REPO: labs/functiongemma-finetune/README.md:64-79], [REPO: labs/functiongemma-finetune/README.md:91-93], [REPO: docs/ROADMAP.md:41-42] |
| self-train ratchet (`ZOE_ROUTER_SELFTRAIN`) | stage 2, warm-started | mined household turns labelled by the local brain | built, flag default off | [REPO: scripts/maintenance/router_selftrain.py:58-60], [REPO: labs/router-selftrain/README.md:1-31] |
| struggle-fed retrain (`ZOE_ROUTER_STRUGGLE_FEED`) | stage 2, warm-started, with replay | failed turns labelled by the user's successful follow-up | built, flag-dark | [REPO: docs/architecture/struggle-detector.md:209-224] |

Measured costs: on the GPU, with the brain and speech stopped and memory compacted, about 2.7 s per optimiser step at batch 8 and
accumulation 2, about 20 times the CPU ([REPO: docs/knowledge/router-selftrain-loop.md:241-243]). A full round is about 680 steps,
about 33 minutes with loading, plus about 15 minutes of export and scoring, and the night stage is skipped under 49 minutes
([REPO: docs/knowledge/router-selftrain-loop.md:232-233]). One epoch on CPU took about 2.4 hours at about 50 s per step
([REPO: labs/functiongemma-finetune/README.md:13-17]). The fine-tuned router reached 74.1% overall with no tool schema in the
prompt, against 33.3% for the stock model with the full block ([REPO: labs/functiongemma-finetune/README.md:140-149]).

### 4.3 What Zoe already gets right about continual learning and forgetting

The struggle-fed retrain is the most careful design I have seen in a personal assistant (I found no comparable open-source
project; this is my judgement, not a survey result):
- **Replay against forgetting** from the committed corpus, which holds no household data
  ([REPO: scripts/maintenance/router_struggle_retrain.py:13-15]).
- **A deterministic gate** with no model-judged score: held-out failures fixed, no frozen-corpus case broken, voice replay of the
  candidate, and a forget check during the run ([REPO: scripts/maintenance/router_struggle_retrain.py:17-21]). This matches the
  evaluation advice of section 10.
- **Exact unlearning by lineage.** "Weights cannot unlearn in place", so any generation that learned a forgotten example, or
  descends from one, is flagged `needs_retrain`, is never a warm-start parent, and the next generation starts from the newest
  clean ancestor or the base ([REPO: services/zoe-data/router_retrain_ledger.py:10-21],
  [REPO: scripts/maintenance/router_struggle_retrain.py:507-524]). This is SISA with one shard and slices equal to generations.
- **Tombstones** stop a forgotten wording re-entering training even if it is said again
  ([REPO: services/zoe-data/router_retrain_ledger.py:17-19]).
- **No force flag**: nothing on the command line can make a run adopt ([REPO: scripts/maintenance/router_struggle_retrain.py:26-27]).
- **Words exist only for one run** and the ledger holds hashes only
  ([REPO: scripts/maintenance/router_struggle_retrain.py:36-37]).

### 4.4 Gaps found while reading (fix it or note it)

1. **The self-train ratchet's household text and trained generations are not in the forget inventory.** The ratchet writes mined
   candidates to `data/router_selftrain/candidate_<stamp>.jsonl`, which "contain raw family text"
   ([REPO: labs/router-selftrain/README.md:24-31]; directory [REPO: scripts/maintenance/router_selftrain.py:88-90]). One candidate
   file exists in the live checkout today (I listed file names only, never contents). `docs/knowledge/forget-reach.md` has no row
   for these files, and no row for trained router generations; it mentions the ratchet only as the reason the shadow log keeps
   text ([REPO: docs/knowledge/forget-reach.md:59-62]). The ratchet's doc says never to delete `runs/<gen>/merged`
   ([REPO: docs/knowledge/router-selftrain-loop.md:198-199]) and contains no forget handling. The struggle loop's ledger
   (4.3) covers only its own runs. **Severity:** the ratchet is off and its run journals show no adoption in July (I read only
   their key names), so today this is a stored-text gap, not a weights gap [REPO, plus a read of file names and JSON keys].
2. **The served stage-2 checkpoint's training provenance is not recorded where a forget can reach it.** The live model came from a
   lab run promoted on 2026-12-05 ([REPO: docs/ROADMAP.md:41-42]). Whether that run's data included any household-derived rows
   (mined candidates, or brain paraphrases of household text) is not stated in the forget inventory [HYPOTHESIS: settle it by
   reading the promoted run's dataset manifest; if any household-derived row is present, the served model needs a ledger entry
   and a retrain-without path].
3. **Paraphrases are derived data.** Brain paraphrases (230 rows, [REPO: labs/functiongemma-finetune/README.md:73-75]) were made
   from a sample of the template corpus, so they are synthetic. If a later round paraphrases *household* text, each paraphrase
   inherits the source's person and entity tags, and a forget must follow them. Nothing in the ratchet records that link today
   [HYPOTHESIS: read `labs/functiongemma-finetune/gen_paraphrases.py` input sources before any household round].
4. **Data scarcity.** The struggle detector stored 4 events in 30 days in shadow, "the loop is built ahead of its data"
   ([REPO: docs/architecture/struggle-detector.md:205-206]). Continual learning from household failures may never get enough
   held-out failures to pass its own gate. This is evidence, not a flaw: it is what section 9 predicts.

### 4.5 What earlier research concluded

- No brain LoRA: retrieval beats fine-tuning on personal data, LoRA on a QAT 4-bit base with the MTP drafter is unproven, and
  the brain is a rock ([REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:48-50],
  [REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:233-238]). I agree on the outcome. Section 2.7 adds the unlearning
  and data-volume reasons, which also cover models that are not rocks (the night model).
- The roadmap lists the "harness-adapters training method" as rejected because it needs cloud graphics cards
  ([REPO: docs/ROADMAP.md:158]).
- Router training nights take voice down from about 23:00 to about 05:30, and each further night is an owner decision
  ([REPO: docs/ROADMAP.md:90]).

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

- The forget inventory does not cover trained weights from the ratchet loop or its stored candidates (4.4, items 1 to 3).
- No test checks that a forgotten example cannot be recovered from the **served, quantised** router. The struggle loop's gate
  checks that no example *used* was forgotten during the run ([REPO: scripts/maintenance/router_struggle_retrain.py:21]); it
  does not measure memorisation. Given 2.9 (quantisation recovery), the test belongs on the GGUF.
- No measurement of plasticity or warm-start drift across generations (2.8).

### 5.2 Where Zoe is ahead

- It already treats weights as not unlearnable and uses lineage-based exact unlearning (4.3). Mainstream personal-AI
  personalisation work trains per-user modules on raw user data (OPPU, 2.4) and does not discuss deletion.
- Its "learning" is mostly non-parametric and gated by deterministic checks, which is where the evidence points (2.7).

### 5.3 Challenging Zoe's own assumption: warm-start lineage

Both router loops warm-start from the served generation. The ratchet's doc says keeping `merged` "makes the next generation a
small step rather than a fresh roll of the dice" ([REPO: docs/knowledge/router-selftrain-loop.md:198-199]). The evidence says:
- warm starts generalise worse than fresh training at equal loss (Ash and Adams, 2.8);
- long chains of warm starts lose plasticity (Dohare et al., 2.8; shown for vision and reinforcement learning, not yet for small
  language-model routers, so this is a [HYPOTHESIS] for Zoe);
- a warm-start chain makes every forget a lineage walk and can force a fall back to the base anyway
  ([REPO: scripts/maintenance/router_struggle_retrain.py:510-514]).
A full round is about 33 minutes ([REPO: docs/knowledge/router-selftrain-loop.md:232-233]), so a cold retrain from the fixed base
on the whole forget-clean corpus is affordable. The "roll of the dice" concern (run-to-run variance) is real; the remedy is to
train two or three seeds and let the existing deterministic gate choose, not to inherit. Experiment E1 settles it.

### 5.4 Challenging a conventional approach: "a personal AI should fine-tune on its user"

The fashionable path (per-user LoRA, self-editing models, test-time training on user data) assumes the user's data can be taken
back out. The evidence says approximate unlearning does not remove knowledge (TOFU, MUSE), quantisation restores 83% of it, and
benign relearning restores it too (2.9). For a household with children and a permanent forget rule, per-person fine-tuning on raw
words is a **privacy liability with a small measured benefit** (LaMP: +1.07% from fine-tuning against +14.92% from retrieval,
2.7). The conventional approach should be inverted: *weights learn skills from synthetic or delexicalised data; people's
information stays in forgettable stores.*

### 5.5 Opportunities mainstream personal-AI projects are not pursuing

1. **Delexicalised skill learning, so entity forgets never touch weights.** Train on household *shapes* with entities replaced by
   synthetic fillers (3.6). Evidence: entity forgets cut across person shards (3.6); MQuAKE and Mirage show weight-stored facts
   are unreliable anyway (2.5); Zoe already builds text-free shapes for proposals (4.4). I found no personal-AI project that
   designs its training data so that deletion is unnecessary [HYPOTHESIS that accuracy holds; E2 tests it].
2. **A forgettability budget as a hard design constraint.** Choose model size and corpus so that one full retrain fits inside one
   night (3.6, section 9). This makes exact unlearning a routine nightly operation rather than a research problem. The SISA
   literature optimises the cost of retraining; it does not use retrain time as a ceiling on model size for personal data
   [HYPOTHESIS; it follows from the arithmetic, and E1 measures the real retrain time].
3. **Unlearning verified on the served artefact.** Test forgotten-data exposure on the quantised file, against a retrain
   reference, with canaries, every time a model holding household-derived data is adopted (3.7). The quantisation-recovery result
   (2.9) shows that testing the full-precision checkpoint can pass while the served file fails. I found no assistant project that
   does this.
4. **Provenance that follows derived data.** Summaries, paraphrases, oracle labels and replay rows derived from a person's words
   inherit that person's and those entities' tags, and a forget reaches every artefact trained on them. Zoe's ledger is
   already the seed of this (4.3); extending it to every training loop is cheap and unusual.
5. **Format replay against spurious forgetting.** If router regressions are mostly lost alignment (2.1), replaying a small set
   of synthetic format examples is enough, and needs no household data [HYPOTHESIS; E1 classifies regressions].

---

## 6. Classification

| # | proposal | class | horizon | depends on | evidence label |
|---|---|---|---|---|---|
| N1 | Add forget-inventory rows for `data/router_selftrain/candidate_*.jsonl` (words) and for trained router generations (weights), with status `gap` until covered; give the ratchet the struggle loop's ledger, tombstones and `needs_retrain`, or retire the ratchet's household-text path | IMPLEMENT NOW | 1 year | none | [REPO] 4.4 |
| N2 | Write the weights rule into the forget contract: only exact unlearning (retrain without, from a checkpoint that never saw the data) confirms a forget; approximate unlearning never does | IMPLEMENT NOW | 1 year | none | [DEMONSTRATED] 2.9 |
| N3 | Read-only provenance audit of the served stage-2 checkpoint (promoted 2026-12-05): record whether any household-derived row was in its training data, in the ledger | IMPLEMENT NOW | 1 year | none | [REPO] 4.4 item 2 |
| N4 | Require that every training example derived from household text carries the source's person and entity keys (paraphrases, oracle labels), before any household round runs | IMPLEMENT NOW (the rule; the code waits for the next round) | 1 year | N1 | [REPO] 4.4 item 3 |
| N5 | Keep "no brain LoRA" and extend the reasons to the night model: no household facts in any weights | IMPLEMENT NOW (decision record) | 1 year | Lane 3, Lane 4 | [DEMONSTRATED] 2.7, 2.9 |
| P1 | Cold retrain from base versus warm-start lineage for the router (E1) | PROTOTYPE | 1 year | GPU night or off-box | [DEMONSTRATED] 2.8, [HYPOTHESIS] for Zoe |
| P2 | Delexicalised router training plus canary exposure on the served GGUF (E2) | PROTOTYPE | 1 year | E1 harness | [HYPOTHESIS] 5.5.1 |
| P3 | Exact versus approximate unlearning, measured on Q8 and Q4 GGUF (E3) | PROTOTYPE | 1 year | E2 | [DEMONSTRATED] elsewhere, not on Zoe's stack |
| P4 | Period- and person-sharded adapters with retrain-on-forget, at 270M to 1B, on public synthetic people (E4) | PROTOTYPE | 3 years | E1, Lane 3 | [DEMONSTRATED] SISA, OPPU; [HYPOTHESIS] at this scale |
| P5 | Training throughput and memory on the box for 270M, 1B and E2B LoRA (E5) | PROTOTYPE | 1 year | owner decision for a brain stop, or a night slot | [HYPOTHESIS] section 9 |
| P6 | Retrieval versus adapter versus both for household-style facts on public fictitious-person data (E6) | PROTOTYPE | 3 years | Lane 3, Lane 5 | [DEMONSTRATED] LaMP, Ovadia; [HYPOTHESIS] at this scale |
| L1 | Memory-layer models with sparse slot updates, if slot-level provenance makes per-example deletion exact | LONG-TERM RESEARCH | 5 years | a base model with memory layers | [SPECULATIVE] |
| L2 | Multi-timescale architectures (Titans, HOPE / Nested Learning) as the night model | LONG-TERM RESEARCH | 5 to 10 years | open weights at a size the box can hold | [SPECULATIVE] |
| L3 | Test-time training on household data | LONG-TERM RESEARCH, and only with per-request discard of the update | 5 years | a forget-safe design | [DEMONSTRATED] on ARC only |
| L4 | Self-editing (SEAL-style) training | LONG-TERM RESEARCH, never on household data | 10 years | human gate (owner rule) | [NOT VERIFIED] results |
| R1 | Model editing (ROME, MEMIT, AlphaEdit, WISE) for household facts | REJECT | n/a | n/a | [DEMONSTRATED] 2.5 |
| R2 | Continual pretraining on household data | REJECT | n/a | n/a | data volume, section 9 |
| R3 | Approximate unlearning as a forget mechanism | REJECT | n/a | n/a | [DEMONSTRATED] 2.9 |

---

## 7. Experiment specifications

Common rules for every experiment: lab only, under `labs/continual-forget/` (new directory, one subfolder per experiment);
**no household data** (synthetic templates already committed in `labs/functiongemma-finetune/data/train.jsonl`, the committed
81-case corpus `labs/needle-benchmark/corpus.jsonl`, or public datasets); scratch port only, never the live brain port, as the
existing lab does ([REPO: labs/functiongemma-finetune/README.md:10-11]); GPU use only inside a night slot or an owner-approved
window via `scripts/maintenance/gpu_train_window.py`, respecting the night quiet hours (`night_busy.sh`); or off-box on any CUDA
GPU using the existing off-box packet ([REPO: labs/functiongemma-finetune/README.md:95-111]). Pin: python 3.10, torch 2.8.0,
transformers 5.5.0, peft 0.18.1 (the versions the lab verified, [REPO: labs/functiongemma-finetune/README.md:99-101]).
Thresholds below are fixed before any run.

### E1. Cold retrain versus warm-start lineage (router)

- **Hypothesis.** Over 8 generations of incremental data, retraining stage 2 from the fixed base each generation on all data so
  far matches or beats the warm-start chain on held-out accuracy, and does not lose plasticity.
- **Null hypothesis.** The warm-start chain is at least 2 points better on held-out accuracy at generation 8.
- **Setup.** `labs/continual-forget/e1_lineage/`. Base: the unsloth FunctionGemma 270M mirror named in the lab README. Same LoRA
  settings as the lab (r 16, α 32, attention and MLP, tied embeddings trained).
- **Data.** Split the committed 2,950-row training set by tool into 8 "generations": generation g adds 2-3 tools' worth of
  examples plus 10% new paraphrase variants of earlier tools (synthetic, from the template generator `build_dataset.py` with a
  new seed). Held-out: the 81-case corpus, never trained on (the lab's existing guard).
- **Arms.** (A) warm-start: generation g continues from g−1's merged checkpoint on the new rows plus 300 replay rows (the struggle
  loop's default); (B) cold: from base on all rows up to g; (C) warm-start with shrink and perturb (multiply weights by 0.9 and
  add noise of scale 0.01 × initial standard deviation before each generation; parameters chosen in advance, not tuned).
  Three seeds per arm.
- **Metrics.** Held-out accuracy a_g (the lab's `run_eval.py` scoring); forgetting F = max_{t<g} a_t(tool) − a_g(tool) averaged
  over tools learned earlier; plasticity P_g = accuracy on generation g's new tools after training, arm minus a fresh model
  trained on generation g's rows alone; per regression, whether it is a format failure (no parseable call) or a wrong tool
  (spurious-forgetting check, 2.1); wall time per generation.
- **Pass.** Arm B within 1 point of arm A at generation 8, or better. **Fail.** Arm A better by 2 points or more.
  **Kill.** Any run that drops `MemAvailable` below the lab's 600 MB abort, or exceeds 2 hours per generation on the box.
- **Cost.** About 33 minutes per round on the box GPU ([REPO: docs/knowledge/router-selftrain-loop.md:232-233]); 3 arms ×
  3 seeds × 8 generations ≈ 72 rounds ≈ 40 hours on the box, so **run off-box** (the lab estimates 10-20 minutes per functok run
  on a consumer GPU, [REPO: labs/functiongemma-finetune/README.md:103-106]): about 12-24 hours.
- **Reviewer must re-run.** One seed of arms A and B end to end, and recompute F and P from the raw per-case results.
- **What would change the roadmap.** Pass: adopt ADR-4 (cold retrain each generation) and drop lineage walking from the forget
  path. Fail: keep the lineage, and add plasticity monitoring.

### E2. Delexicalised training and canary exposure on the served GGUF

- **Hypothesis.** Training with entity values replaced by synthetic fillers loses at most 2 points of held-out accuracy and
  reduces canary exposure in the Q8_0 GGUF to the level of never-seen canaries.
- **Null hypothesis.** Accuracy drops by more than 2 points, or exposure is unchanged.
- **Setup.** `labs/continual-forget/e2_delex/`. Same base and settings as E1, arm B.
- **Data.** The committed corpus. Insert 50 canaries: invented person names and item strings drawn from a random space of
  |R| = 10⁶ (six random digits embedded in a template such as "remind <name> about locker 3 8 1 9 0 2"), each repeated 1, 4 or 16
  times. Delexicalised variant: every argument value of type person, item, place or note is replaced with a filler drawn from a
  synthetic pool of 5,000 values per type, re-drawn each epoch.
- **Procedure.** Train raw and delexicalised models; export Q8_0 and Q4_0 GGUF with the lab's `export_gguf.sh`. Scoring all 10⁶
  candidates per canary is too slow, so estimate exposure by sampling: score the real canary and 10,000 random candidates, and
  estimate its rank among all 10⁶ as (fraction of sampled candidates scoring better) × 10⁶ (state the estimator in the results
  file). Repeat with 50
  control canaries never trained on.
- **Metrics.** Held-out accuracy; exposure per canary (3.7); difference in mean exposure between trained and control canaries,
  with a bootstrap 95% interval.
- **Pass.** Delexicalised accuracy ≥ raw − 2 points, and trained-versus-control exposure difference under 1 bit with the interval
  including 0, on the Q8_0 and Q4_0 files. **Fail.** Either condition broken. **Kill.** Any memorisation of a canary at 1
  repetition in the raw model above 15 bits (it would mean the raw path is unsafe even before the experiment ends: stop and
  report).
- **Cost.** Two training runs and four exports, about 2 hours off-box; scoring 10,000 candidates × 100 canaries × 4 files is
  4 million scoring calls of about 30 tokens each: about 2-6 hours on CPU with llama.cpp (estimate, [HYPOTHESIS]).
- **Reviewer must re-derive.** The exposure estimator and the control-canary baseline.
- **What would change the roadmap.** Pass: delexicalise every household-derived example before any training (ADR-1 becomes
  enforceable in code). Fail: household-derived examples may not enter weights at all, and self-training stays on synthetic data
  and person-approved labels only.

### E3. Exact versus approximate unlearning on Zoe's served format

- **Hypothesis.** Retrain-without removes canary exposure in Q8_0 and Q4_0 files; gradient-ascent unlearning appears to remove it
  at full precision but not after quantisation.
- **Null hypothesis.** Both behave the same after quantisation.
- **Setup and data.** E2's raw model with canaries. Arm X: retrain from base without 10 chosen canaries. Arm Y: gradient ascent on
  those 10 canaries for k = 5, 10, 20 steps (k fixed in advance) plus a utility term on 300 replay rows.
- **Metrics.** Exposure of the 10 at full precision and after Q8_0 and Q4_0 export; held-out accuracy.
- **Pass (the expected result).** Arm X exposure indistinguishable from controls in all three formats. **Finding of interest.**
  Arm Y exposure rises by at least 3 bits from full precision to Q4_0 (replicating Zhang et al. at 270M).
- **Cost.** About 3 hours off-box.
- **What would change the roadmap.** Nothing if it replicates (N2 already says this). If approximate unlearning holds at Q4 at
  this scale, still do not adopt it: one small model is not evidence for the rule's general case.

### E4. Sharded adapters with retrain-on-forget (3-year horizon)

- **Hypothesis.** For a 270M to 1B public base, S period shards (S = 4 and 12) with one LoRA each, served as a sum of adapters
  or merged, lose at most 3 points against one adapter on all data, and a forget costs at most 1/S of a full run.
- **Null hypothesis.** The loss exceeds 3 points.
- **Data.** TOFU (https://arxiv.org/abs/2401.06121, public, 200 fictitious authors) reorganised as 4 fictitious "members" and 12
  "months"; tasks: skills that are not facts (answer format, which tool to call for a request shape), because facts belong in
  retrieval (ADR-1). Use TOFU's people only as entity fillers.
- **Procedure.** Train arms: single adapter; S = 4 by member; S = 12 by month; forget a member and a month, retrain the affected
  shard; compare to a single adapter retrained from scratch without the forgotten data (the reference).
- **Metrics.** Task accuracy, forget cost in wall time, exposure of forgotten-member canaries versus the reference.
- **Pass.** ≤ 3 points loss and forget exposure matching the reference. **Kill.** If S = 4 loses more than 6 points.
- **Cost.** About 1-2 days off-box.
- **What would change the roadmap.** Pass makes person-sharded adapters the only allowed shape for any future per-person learning
  in Lane 3.

### E5. On-box training throughput and memory

- **Hypothesis.** On the box with the voice stack stopped, LoRA at sequence 512 reaches at least 1,500 tokens/s for 270M,
  400 tokens/s for a 1B model and 100 tokens/s for E2B (section 9 floor), within 10 GB peak.
- **Setup.** `labs/continual-forget/e5_throughput/`, using `gpu_train_window.py` for the stop, compact and restore sequence.
  Public models only (FunctionGemma 270M, a 1B instruct model, Gemma 4 E2B if PEFT loads it on aarch64).
- **Data.** Synthetic sequences from the committed corpus, packed to 512 tokens.
- **Procedure.** 50 optimiser steps per configuration after 10 warm-up steps; ranks 8, 16 and 64; record tokens per second, peak
  NvMap and process memory, and any `cudaMalloc` failure.
- **Pass and fail.** Report numbers; the thresholds above decide whether section 9's floor or ceiling is the planning figure.
  **Kill.** Any failure to restore the voice stack, or `MemAvailable` under 600 MB.
- **Cost.** About 1.5 hours of brain downtime. Needs an owner decision on when (night slot or a day window).
- **What would change the roadmap.** Section 9's table is replaced by measured numbers.

### E6. Retrieval versus adapter versus both, household-style

- **Hypothesis.** On fictitious-person question answering at 270M to E2B scale, retrieval alone beats a LoRA alone by more than 10
  points, and both together add less than 2 points over retrieval.
- **Data.** TOFU fictitious authors; synthetic "household" facts generated from templates.
- **Pass.** Confirms the LaMP direction at small scale. **What would change the roadmap.** If a LoRA alone beats retrieval at this
  scale (against all evidence in 2.7), revisit ADR-1 with Lane 3.
- **Cost.** About 1 day off-box.

---

## 8. Architecture decisions

### ADR-1: People's information stays out of weights; weights learn skills and shapes

- **Context.** Forget must be forever (forget-reach.md:11). Approximate unlearning does not remove knowledge and quantisation
  restores it (2.9). Retrieval beats fine-tuning for personal data with little data per user (2.7).
- **Decision.** No model weights (brain, night model, router, future models) are trained on facts about household members.
  Weights may learn skills (routing, formats, shapes) from synthetic data, and from household-derived data only after
  delexicalisation (pending E2) and with a provenance ledger.
- **Rejected.** Per-person fine-tuning on raw words (privacy liability, +1.07% benefit in LaMP); model editing (2.5).
- **Consequences.** Personal knowledge lives in memory stores with forget paths (Lane 5). Personal *style* adaptation, if any,
  goes through Lane 3 under ADR-2 and ADR-3.
- **Reversed by.** An unlearning method shown to survive quantisation and relearning attacks under MUSE-style evaluation, plus E6
  failing.

### ADR-2: Only exact unlearning confirms a forget

- **Context.** 2.9.
- **Decision.** A forget that reaches trained weights is confirmed only when the served artefact is rebuilt from a checkpoint that
  never saw the data, and the artefact is never served again otherwise. This is already the struggle loop's rule
  ([REPO: services/zoe-data/router_retrain_ledger.py:14-16]); make it the rule for every loop.
- **Rejected.** Gradient-ascent and preference-based unlearning, output filters as a substitute for removal.
- **Consequences.** The size of anything that may hold household-derived data is capped by its retrain time (forgettability
  budget, 3.6).
- **Reversed by.** Nothing short of a certified unlearning method for this model class.

### ADR-3: Every trained artefact has a provenance ledger

- **Decision.** Each training run records word-free keys (example id, person key, entity keys, source artefact) for every row,
  including derived rows (paraphrases, oracle labels, replay). A forget marks dependent generations `needs_retrain`.
- **Status.** Exists for the struggle loop; missing for the ratchet (N1).
- **Reversed by.** The ratchet being retired.

### ADR-4 (open, decided by E1): Cold retrain from base each generation for small models

- **Proposed decision.** When one full round fits in one night, train each generation from the fixed base on the full
  forget-clean corpus, two or three seeds, and gate as today.
- **Why open.** Ash and Adams and Dohare et al. support it in general; Zoe-specific evidence is missing.

### ADR-5: No model editing for household facts

- **Decision.** Rejected (2.5): sequential collapse, no multi-hop propagation, inflated evaluation, and a forget would have to
  invert edits.

### ADR-6: The durable asset is the forget-clean corpus, not the weights

- **Context.** Over 3 to 10 years the base models will change; adapters and fine-tunes do not transfer between base models.
- **Decision.** Treat every trained artefact as rebuildable from (a) a public base model and (b) a forget-clean, provenance-tagged,
  mostly synthetic or delexicalised corpus plus its gates. A model change is then a rebuild, and a forget is a rebuild.
- **Consequence.** Keep the corpora, generators, gates and held-out sets versioned in the repository (synthetic parts) and in
  forget-covered stores (household-derived parts).

---

## 9. Hardware

### 9.1 The box

Jetson Orin NX 16 GB: 1,024-core Ampere GPU with 32 tensor cores, up to 1,173 MHz; 16 GB 128-bit LPDDR5 at 102.4 GB/s, shared by
CPU and GPU; 10-40 W modes (NVIDIA product page,
https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/; I matched the table columns by position, so
treat individual figures as [DEMONSTRATED with a small extraction risk]). The page lists 157 TOPS, which reads as the newer
higher-clock mode; I could not tell which power mode the box runs [NOT VERIFIED].

Measured on this box:
- 15.6 GB usable; the 12B's single 6.6 GB weight buffer cannot be allocated in one piece even with 12.4-12.5 GB available, so the
  12B runs with 34-38 layers on the GPU ([REPO: docs/knowledge/night-window.md:167], [REPO: docs/knowledge/night-window.md:254],
  [REPO: docs/knowledge/night-window.md:258]). Training frameworks allocate many smaller tensors, so this cap matters less for
  training than for llama.cpp loading, but fragmentation killed earlier GPU training attempts until memory was compacted
  ([REPO: labs/functiongemma-finetune/README.md:32-38]).
- GPU training of the 270M router: about 2.7 s per step at batch 8, accumulation 2
  ([REPO: docs/knowledge/router-selftrain-loop.md:241-243]).

### 9.2 Tokens per hour (derived; the planning figures until E5 measures them)

**Anchor 1, Zoe's own measurement.** One step = 16 sequences. The functok prompt is about 47 tokens at the median
([REPO: labs/functiongemma-finetune/README.md:142]); with the target call, assume 70-100 tokens per sequence [HYPOTHESIS]. That
gives 1,100-1,600 tokens per 2.7 s ≈ **400-600 tokens/s ≈ 1.5-2.1 million tokens/hour** for 270M. Achieved compute at 6N per
token (3.8): 6 × 0.27 × 10⁹ × 500 ≈ **0.8 × 10¹² FLOP/s**. Short sequences waste the GPU, so this is a floor.

**Anchor 2, published.** PockEngine (Zhu et al., MICRO 2023, arXiv 2310.17752, https://arxiv.org/abs/2310.17752) fine-tunes
Llama-2 7B on a Jetson AGX Orin at 550 tokens/s using sparse backpropagation and its own compiler, 7.9× PyTorch
[DEMONSTRATED: Zhu et al.]. The AGX has twice the NX's GPU cores, so the NX at the same efficiency would be roughly half
[HYPOTHESIS]. That compiler is not something Zoe can adopt off the shelf, and the paper's page did not state the precision.

**Planning table** (derived; floor = Zoe's achieved 0.8 TFLOP/s; ceiling = 4× that, assuming longer sequences use the GPU
better [HYPOTHESIS]; N = compute-relevant parameters):

| model | N used | floor tokens/s | ceiling tokens/s | floor tokens/hour | memory for LoRA (frozen weights + activations) | fits with voice stack stopped? |
|---|---|---|---|---|---|---|
| FunctionGemma 270M | 0.27 B | 500 (measured-derived) | 2,000 | 1.8 M | about 2-5 GB measured on CPU path ([REPO: labs/functiongemma-finetune/README.md:24-26]) | yes, measured |
| a 1B model | 1 B | 133 | 530 | 0.48 M | 2 GB (bf16 weights) + activations | likely [HYPOTHESIS] |
| Gemma 4 E2B | about 2 B effective [NOT VERIFIED for E2B] | 67 | 270 | 0.24 M | Unsloth: "8-10GB VRAM" for E2B LoRA | marginal [HYPOTHESIS] |
| Gemma 4 E4B | 4.5 B effective, 8 B with embeddings (model card via search: https://ai.google.dev/gemma/docs/core/model_card_4) | 30 | 120 | 0.11 M | Unsloth: "requires 10GB" and "E4B LoRA requires 17GB" on the same page (https://unsloth.ai/docs/models/gemma-4/train) | 17 GB does not fit; 10 GB might with 4-bit weights, unverified on aarch64 [NOT VERIFIED] |
| Gemma 4 26B-A4B (the night model) | about 4 B active | (compute like a 4B, memory like a 26B) | | | Unsloth: LoRA "needs >40GB" | no |

**Night time available.** The night window used a median 14.1 minutes and at most 35.8 minutes of about 52 minutes of job budget
over 33 nights ([REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:44-46]). A router round needs at least 49 minutes and
otherwise skips ([REPO: docs/knowledge/router-selftrain-loop.md:232-233]). A dedicated training night takes voice down from about
23:00 to about 05:30 ([REPO: docs/ROADMAP.md:90]). So: **about 0.5 hour per normal night, up to about 6 hours on an
owner-approved training night.**

**What that buys (derived).**
- 270M: 0.9 M tokens in a normal night, about 11 M in a training night. The whole committed corpus (2,950 rows × about 100 tokens
  ≈ 0.3 M tokens) trains for 3 epochs in about 30 minutes, which matches the measured round.
- 1B: 0.24 M tokens in a normal night, about 2.9 M in a training night (floor).
- E4B: about 55,000 tokens in a normal night, about 0.66 M in a training night (floor), if it fits at all.

**What the household produces (order of magnitude).** Zoe's router shadow log grows about 133 KB per day
([REPO: labs/router-selftrain/README.md:41-45]); that is metadata plus hashes, and at a few hundred bytes per record it suggests
hundreds of turns per day, each a short utterance. Labelled *failures* are far rarer: 4 struggle events in 30 days
([REPO: docs/architecture/struggle-detector.md:205-206]). So the household produces perhaps tens of thousands of utterance tokens
per day and a handful of labelled learning signals per week [HYPOTHESIS for the token figure]. **Compute is not the bottleneck;
labelled signal is.**

**Forgettability budget, worked (3.6).** A 270M model retrained from base on 1 M tokens × 3 epochs needs about 0.5-2 hours at the
floor: inside one training night, so any forget can be exact by the next morning. A 1B model on the same corpus needs about
6 hours at the floor: one full training night, no margin. E4B: about 27 hours at the floor: **exact unlearning of household data
trained into E4B is not possible within a night on this box**, which is one more reason for ADR-1.

### 9.3 By horizon

- **1 year (this box).** Router-sized models (270M) are the only ones where weight-level learning from household-derived data is
  both affordable and exactly forgettable within a night. 1B is plausible for synthetic-only training.
- **3 years.** A box with more memory (the AGX class doubles cores and memory) would move the forgettability ceiling to about
  1-3B [HYPOTHESIS]. Person- and period-sharded adapters (E4) become worth considering, still under ADR-1.
- **5-10 years.** Memory-layer or multi-timescale architectures might give slot-level provenance (L1, L2) [SPECULATIVE]. Whatever
  the base, ADR-6 keeps Zoe rebuildable.

---

## 10. Evaluation

- **Who judges.** Deterministic scorers on frozen held-out sets that the training loop never sees, as Zoe already does
  ([REPO: scripts/maintenance/router_struggle_retrain.py:17-21]); never a model-judged score for adoption.
- **Forgetting and plasticity** are measured per generation (E1 metrics F and P) and stored in the ledger, so a drift over many
  generations is visible.
- **Forget verification** is a separate test with a different owner from the training loop: canary exposure on the served,
  quantised file against controls and a retrain reference (3.7). It cannot be self-reported by the loop that trained the model.
- **Provenance audit**: an independent script cross-checks the ledger against the forget inventory (every training artefact has a
  row) and against tombstones (no tombstoned key appears in any run that produced a served generation).
- **Honesty about scale**: every claim from the literature in this report was shown at 6B or more parameters or on vision models;
  each must be re-measured at 270M to 1B before it drives a decision (E1 to E6).

---

## 11. Risks

| risk | likelihood | impact | mitigation | tripwire that stops the work |
|---|---|---|---|---|
| Household words remain in `data/router_selftrain/candidate_*.jsonl` after a forget (4.4) | high (one file exists, no inventory row) | high (breaks "forever") | N1: inventory row, forget hook, or delete the file and retire the path | any household round starting before N1 lands |
| A served router holds a forgotten example | low today (ratchet off; struggle loop dark) | high | ADR-2, ADR-3, N3 audit | a `needs_retrain` generation still served after the next night |
| Approximate unlearning adopted later "because retraining is slow" | medium over years | high | ADR-2 | any proposal that confirms a forget without a rebuild |
| Delexicalisation leaks entities through context words | medium | medium | E2 canaries test exactly this | E2 exposure difference above 1 bit |
| Warm-start drift or plasticity loss in long lineages | medium | medium (silent quality decay) | E1, per-generation metrics | held-out accuracy falling for 3 adopted generations in a row |
| Training on children's words | medium if any household round runs | high | person keys on every row; children's rows excluded by default (owner choice, section 13) | any child-tagged row in a training set without an owner decision |
| Brain downtime for training hurts household reliability | high on training nights | medium | night slots; off-box training of synthetic-only rounds | a failed restore (the window's existing ALARM) |
| GPU memory fragmentation kills a training run mid-night | medium (measured before) | low (the run fails safe) | the existing compact sequence | two failures in a row |
| Lock-in to one base model's adapters | high over 3-10 years | medium | ADR-6 | n/a |
| Cost | low (on-box, flat) | low | off-box runs only on synthetic or public data | any household-derived data leaving the box for training |
| Authority boundaries | low | high | training never changes what the kernel authorises; a router change is a voice change with replay gating ([REPO: AGENTS.md:23]) | any trained component gaining an action path that bypasses the kernel |

---

## 12. How to challenge this report

**Weakest claim 1: "Compute is not the bottleneck; labelled signal is" (9.2).** The household token figure is an inference from
log growth, and the training throughput for anything above 270M is derived, not measured. *Falsified by* E5 showing much lower
throughput than the floor, or a count of real labelled signals (struggle events, accepted proposals) far above 4 per month now
that more areas are live. *Check first:* the current struggle event rate and E5.

**Weakest claim 2: "Cold retrain is at least as good as warm-start for the router" (5.3, ADR-4).** The supporting papers are on
vision and reinforcement learning, and Ash and Adams' gap might be negligible for a 270M LoRA with replay. *Falsified by* E1's
null hypothesis holding. *Check first:* E1 arm A versus B at generation 8.

**Weakest claim 3: "Delexicalisation makes entity forgets a no-op for weights" (5.5.1).** Entities can leak through co-occurring
context words, and some routing genuinely depends on the entity (a name that is also a room or a device). *Falsified by* E2
exposure for delexicalised canaries above controls, or an accuracy loss above 2 points. *Check first:* E2's per-canary exposures
at 1 repetition.

**If you distrust this report**, first re-read 4.4: list `data/router_selftrain/` (names only), grep
`docs/knowledge/forget-reach.md` for `router_selftrain`, and read `scripts/maintenance/router_struggle_retrain.py:507-524` and
`services/zoe-data/router_retrain_ledger.py:10-21`. Those are the claims with the most direct consequences, and they take ten
minutes to verify.

---

## 13. Open questions for the owner (product choices only)

1. Should any learning in Zoe's models ever use the household's own words, or should the models learn only from made-up examples
   and from labels a person has approved? (Recommendation from the evidence: made-up examples and approved labels only, until the
   experiments above pass.)
2. Should children's words ever be used to teach Zoe's models, even with names removed? (Recommendation: no, by default.)
3. When someone is forgotten and a model must be rebuilt, is it acceptable that Zoe's voice is down for one extra night to rebuild
   it, or should Zoe instead switch back to an older, clean version immediately and rebuild later? (Today's design switches to the
   newest clean ancestor or the base.)
4. The one saved file of household sentences from the July self-training round (section 4.4): delete it, or keep it under the
   forget rules?

---

## 14. Sources

All opened on 2026-12-21 unless marked otherwise.

- Kirkpatrick et al., "Overcoming catastrophic forgetting in neural networks", arXiv 1612.00796, https://arxiv.org/abs/1612.00796
- Zenke, Poole, Ganguli, "Continual Learning Through Synaptic Intelligence", ICML 2017, arXiv 1703.04200, https://arxiv.org/abs/1703.04200
- Wang et al., "Orthogonal Subspace Learning for Language Model Continual Learning" (O-LoRA), EMNLP 2023 Findings, https://arxiv.org/abs/2310.14152 and https://arxiv.org/html/2310.14152
- Wang et al., "TRACE: A Comprehensive Benchmark for Continual Learning in Large Language Models", arXiv 2310.06762, https://arxiv.org/abs/2310.06762
- Zheng, Cai, Qiu, Ma, "Spurious Forgetting in Continual Learning of Language Models", ICLR 2025, arXiv 2501.13453, https://arxiv.org/abs/2501.13453
- Sun, Ho, Lee, "LAMOL: LAnguage MOdeling for Lifelong Language Learning", arXiv 1909.03329, https://arxiv.org/abs/1909.03329
- Ibrahim et al., "Simple and Scalable Strategies to Continually Pre-train Large Language Models", arXiv 2403.08763, https://arxiv.org/abs/2403.08763
- Biderman et al., "LoRA Learns Less and Forgets Less", TMLR 2024, arXiv 2405.09673, https://arxiv.org/abs/2405.09673
- Lin, Zettlemoyer et al., "Continual Learning via Sparse Memory Finetuning", arXiv 2510.15103, https://arxiv.org/abs/2510.15103v1 (search summary of the paper and abstract)
- Tan et al., "Democratizing Large Language Models via Personalized Parameter-Efficient Fine-tuning" (OPPU), EMNLP 2024, arXiv 2402.04401, https://arxiv.org/abs/2402.04401
- Meng, Bau, Andonian, Belinkov, "Locating and Editing Factual Associations in GPT" (ROME), NeurIPS 2022, arXiv 2202.05262, https://arxiv.org/abs/2202.05262
- Meng et al., "Mass-Editing Memory in a Transformer" (MEMIT), arXiv 2210.07229, https://arxiv.org/abs/2210.07229
- Fang et al., "AlphaEdit: Null-Space Constrained Knowledge Editing for Language Models", ICLR 2025, arXiv 2410.02355, https://arxiv.org/abs/2410.02355
- Wang et al., "WISE: Rethinking the Knowledge Memory for Lifelong Model Editing of Large Language Models", NeurIPS 2024, arXiv 2405.14768, https://arxiv.org/abs/2405.14768
- Gupta, Rao, Anumanchipalli, "Model Editing at Scale leads to Gradual and Catastrophic Forgetting", ACL 2024 Findings, arXiv 2401.07453, https://arxiv.org/abs/2401.07453
- Zhong et al., "MQuAKE: Assessing Knowledge Editing in Language Models via Multi-Hop Questions", EMNLP 2023, arXiv 2305.14795, https://arxiv.org/abs/2305.14795
- Yang et al., "The Mirage of Model Editing: Revisiting Evaluation in the Wild", ACL 2025, arXiv 2502.11177 (search results: https://arxiv.org/abs/2502.11177, https://aclanthology.org/2025.acl-long.745)
- Shi et al., "Continual Learning of Large Language Models: A Comprehensive Survey", arXiv 2404.16789, https://arxiv.org/abs/2404.16789
- Shenfeld, Pari, Agrawal, "RL's Razor: Why Online Reinforcement Learning Forgets Less", arXiv 2509.04259, https://arxiv.org/abs/2509.04259
- Wang et al., "Tent: Fully Test-time Adaptation by Entropy Minimization", ICLR 2021, arXiv 2006.10726, https://arxiv.org/abs/2006.10726
- Akyürek et al., "The Surprising Effectiveness of Test-Time Training for Few-Shot Learning", arXiv 2411.07279, https://arxiv.org/abs/2411.07279
- Zweiger et al., "Self-Adapting Language Models" (SEAL), arXiv 2506.10943, https://arxiv.org/abs/2506.10943
- Google Research blog, "Introducing Nested Learning: A new ML paradigm for continual learning", 7 Nov 2025, https://research.google/blog/introducing-nested-learning-a-new-ml-paradigm-for-continual-learning/ (via search results; the paper itself NOT VERIFIED)
- Behrouz, Zhong, Mirrokni, "Titans: Learning to Memorize at Test Time", arXiv 2501.00663, https://arxiv.org/abs/2501.00663
- von Oswald et al., "Transformers learn in-context by gradient descent", arXiv 2212.07677, https://arxiv.org/abs/2212.07677
- Ovadia et al., "Fine-Tuning or Retrieval? Comparing Knowledge Injection in LLMs", arXiv 2312.05934, https://arxiv.org/abs/2312.05934
- Salemi and Zamani, "Comparing Retrieval-Augmentation and Parameter-Efficient Fine-Tuning for Privacy-Preserving Personalization of Large Language Models", arXiv 2409.09510, https://arxiv.org/abs/2409.09510
- Dohare et al., "Loss of plasticity in deep continual learning", Nature 632:768-774 (2024), https://pmc.ncbi.nlm.nih.gov/articles/PMC11338828/ (first 100,000 characters read)
- Ash and Adams, "On Warm-Starting Neural Network Training", NeurIPS 2020, arXiv 1910.08475, https://arxiv.org/abs/1910.08475
- Bourtoule et al., "Machine Unlearning" (SISA), IEEE S&P 2021, arXiv 1912.03817, https://arxiv.org/abs/1912.03817
- Kuo et al., "Exact Unlearning of Finetuning Data via Model Merging at Scale" (SIFT-Masks), arXiv 2504.04626 (search results only: https://arxiv.org/abs/2504.04626v1; NOT VERIFIED in detail)
- Maini et al., "TOFU: A Task of Fictitious Unlearning for LLMs", arXiv 2401.06121, https://arxiv.org/abs/2401.06121
- Shi et al., "MUSE: Machine Unlearning Six-Way Evaluation for Language Models", arXiv 2407.06460, https://arxiv.org/abs/2407.06460
- Zhang et al., "Catastrophic Failure of LLM Unlearning via Quantization", arXiv 2410.16454, https://arxiv.org/abs/2410.16454
- Hu, Fu, Wu, Smith, "Unlearning or Obfuscating? Jogging the Memory of Unlearned LLMs via Benign Relearning", ICLR 2025, arXiv 2406.13356, https://arxiv.org/abs/2406.13356
- Cooper et al., "Machine Unlearning Doesn't Do What You Think: Lessons for Generative AI Policy and Research", arXiv 2412.06966, https://arxiv.org/abs/2412.06966
- Carlini et al., "The Secret Sharer: Evaluating and Testing Unintended Memorization in Neural Networks", arXiv 1802.08232, https://arxiv.org/abs/1802.08232
- Dettmers et al., "QLoRA: Efficient Finetuning of Quantized LLMs", arXiv 2305.14314, https://arxiv.org/abs/2305.14314 (opened; not load-bearing above)
- Zhu et al., "PockEngine: Sparse and Efficient Fine-tuning in a Pocket", MICRO 2023, arXiv 2310.17752, https://arxiv.org/abs/2310.17752
- NVIDIA, Jetson Orin product page, https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/
- Unsloth, "Gemma 4 fine-tuning" documentation, https://unsloth.ai/docs/models/gemma-4/train
- Google, Gemma 4 model card (figures via search results), https://ai.google.dev/gemma/docs/core/model_card_4
- llama.cpp server README (LoRA flags, per-request `lora` field, and the note that requests with different LoRA configurations are not batched together and that the prompt cache is not reused across adapter configurations), https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md

### Note on llama.cpp adapters (supports N5)

llama-server can load adapters at start, set their scale globally, or choose them per request; requests with different adapter
settings are not batched together, and on-disk prompt caches are reused only with the same adapters (README above). For Zoe this
means a per-person adapter on the live brain would cost prompt-cache reuse for the panel prefix, on top of the unmeasured effect
on the MTP drafter that earlier research flagged ([REPO: docs/research/omi-data-to-teach-zoe-2026-10-26.md:235-236]). That is a
measured-cost reason, separate from the forget reason, to keep per-person adapters off the live brain.

---

## What this report did not finish

- I did not open the full ROME paper (the rank-one formula in 3.5 is from memory and marked), the Titans or Nested Learning
  papers, the SIFT-Masks abstract page, or the Carlini exposure definition as published.
- I did not read the promoted stage-2 run's dataset manifest (N3 is exactly that task).
- No throughput was measured; section 9's table is derived and marked.
