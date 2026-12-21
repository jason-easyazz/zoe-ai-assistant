---
type: research-evidence
title: "Lane 03 - Personalised language models: what to personalise, where, and with how little data"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: The three routes to personalising language models (context, adapters, full tuning) weighed against one multi-person household's tiny data volume, Zoe's forget rule, its single-slot prefix-cached voice brain and its children, with the conclusion that Zoe should personalise data layers and the small models around the brain, not the brain's weights.
---

# Lane 03 - Personalised language models

Author's stance: research scientist in personalisation of language models. Everything below is checkable. Every claim about
Zoe cites `path:line` in the repository (read from the live checkout, read-only, on 2026-12-21). Every outside claim cites a
source opened on 2026-12-21; anything I could not open says NOT VERIFIED. Evidence labels follow the common brief:
[DEMONSTRATED], [REPO], [HYPOTHESIS], [SPECULATIVE], [NOT VERIFIED].

Live state caveat: I did not run the ground-truth script or read the box (read-only brief: no scripts). Where I say a flag is
"off" or "live", that is what the repository documents say, not a reading of the running system.

---

## 1. Question and scope

**The question.** How should a fully local household assistant become *personal* to each member of a household that includes
children, over 1, 3, 5 and 10 years, given (a) that one household produces very little data, (b) that a forget must reach every
copy of a person's data, (c) that the brain and speech models are fixed today, and (d) that models will change over a decade?

**What this lane answers.**

1. The three routes to personalisation and the measured evidence comparing them: context (retrieval and profile-augmented
   prompting), per-user parameter-efficient adapters (LoRA, DoRA, prefix and soft prompts, hypernetwork-generated adapters,
   activated adapters), and full or partial fine-tuning; plus user embeddings and activation steering.
2. What personalisation benchmarks measure and what they leave out.
3. Per-person versus per-household models, isolation, leakage through shared weights, membership-inference and extraction
   attacks on adapters, and differential privacy at small data volumes.
4. On-device and federated personalisation, and whether federation matters for one household.
5. Personalising the small models around the brain (router, speech-recognition biasing, speaker model, wake word, speech
   synthesis prosody) instead of the brain.
6. How personalisation interacts with forgetting and with model upgrades.
7. The smallest data volumes at which each route has been shown to help.

**Deliberately left to other lanes.** Memory architecture and retrieval quality in general (the memory lane); the self-improver
and night-window scheduling (self-improvement and hardware lanes); emotional modelling and affect (the companion or safety
lane); the brain's own capability and model choice over time (model-evolution lane). I touch those only where personalisation
depends on them, and I say so.

---

## 2. State of the art

### 2.1 Route A - context: retrieval and profile-augmented prompting

**Problem solved.** Make a frozen model answer *as this person would want* by putting the person's relevant history or a
profile into the prompt.

**How it works.** A retriever selects items from the person's history (term matching, embeddings, recency), or a summariser
writes a profile; the selected text is inserted into the prompt. Nothing in the model changes, so deleting the source item
deletes its influence on the next turn.

**Evidence.**

- LaMP (Salemi, Mysore, Bendersky, Zamani; arXiv 2304.11406, 2023, revised 2024) introduced seven personalisation tasks and
  showed retrieval augmentation from a user's profile improves zero-shot and fine-tuned models
  [DEMONSTRATED: Salemi et al., LaMP, arXiv 2304.11406]. The paper itself reports single runs and says it does not study privacy
  but notes membership attacks make fine-tuning on personal data risky (read in the HTML version).
- The most direct comparison of routes: Salemi and Zamani, "Comparing Retrieval-Augmentation and Parameter-Efficient
  Fine-Tuning for Privacy-Preserving Personalization of Large Language Models" (arXiv 2409.09510, 2024, revised 2025). On
  LaMP's seven datasets, retrieval-augmented personalisation improved over a non-personalised model by **14.92% on average**;
  per-user LoRA improved by **1.07%**; combining both gave a further **15.98%**. Base model FlanT5-XXL (11B), LoRA on query, key
  and value, **50 epochs per user**, rank 8 adapters about **55 MB each**. PEFT gain correlated positively with profile size in
  5 of 7 datasets; retrieval suited cold-start users [DEMONSTRATED: Salemi and Zamani, arXiv 2409.09510, Sections 4.2, 5.1, 5.2,
  Table 3, Figure 1]. No threshold N below which PEFT fails is reported.
- Per-user profile sizes in that study (mean ± standard deviation, items per user): LaMP-1 84 ± 48, LaMP-2 87 ± 190, LaMP-3
  185 ± 129, LaMP-4 205 ± 251, LaMP-5 88 ± 54, LaMP-6 56 ± 36, LaMP-7 16 ± 15 [DEMONSTRATED: same paper, Table 3]. These are the
  only per-user data volumes I found reported alongside an adapter-versus-retrieval comparison.
- The strongest evidence against context-only personalisation: PrefEval (Zhao et al., ICLR 2025 oral, arXiv 2502.09597).
  Zero-shot preference-following accuracy fell **below 10% after about 10 turns (about 3k tokens)** for most models; prompting
  and retrieval helped but did not stop the decay; fine-tuning on PrefEval helped significantly [DEMONSTRATED: Zhao et al.,
  arXiv 2502.09597]. PersonaMem (Jiang et al., COLM 2025, arXiv 2504.14225): frontier models reach about **50%** on tracking
  evolving user profiles [DEMONSTRATED: Jiang et al., arXiv 2504.14225]. So context personalisation is *cheap and erasable* but
  *not reliably followed* by models, especially in long conversations.

**Zoe's own first-party result** (the only measurement of a model of the person on Zoe's brain): a structured "card" of current
facts beat a narrative portrait. Narrative portrait: 3 vs 4 of 21 profile questions (no benefit). Card: 7 vs 3. Card plus
implicit supersede: **9 vs 3 of 21 (+6)**, no guard regressions [REPO: docs/knowledge/user-model-ab.md:348-360]. That is the
same direction as the literature: concrete retrieved items beat abstracted summaries.

### 2.2 Route B - per-user parameter-efficient adapters

**Problem solved.** Store a person's patterns in a small set of trainable weights beside a frozen base model.

**Mechanisms.**

- **LoRA** (Hu et al., arXiv 2106.09685, 2021): freeze the base weights and learn a low-rank update per adapted matrix; the
  abstract claims 10,000 times fewer trainable parameters than full GPT-3 fine-tuning and no added inference latency once merged
  [DEMONSTRATED: Hu et al., arXiv 2106.09685].
- **QLoRA** (Dettmers et al., arXiv 2305.14314, 2023): LoRA over a 4-bit NormalFloat quantised frozen base, double quantisation,
  paged optimisers; a 65B model fine-tuned on one 48 GB GPU [DEMONSTRATED: Dettmers et al., arXiv 2305.14314].
- **DoRA** (Liu et al., ICML 2024 oral, arXiv 2402.09353): split each weight into magnitude and direction, adapt direction with
  LoRA; consistently better than LoRA on their tasks, no added inference overhead claimed [DEMONSTRATED: Liu et al., arXiv
  2402.09353].
- **Prompt tuning / soft prompts** (Lester, Al-Rfou, Constant, EMNLP 2021, arXiv 2104.08691): learn a few input embeddings;
  becomes competitive with full tuning only as models pass the billion-parameter range [DEMONSTRATED: Lester et al., arXiv
  2104.08691]. At Zoe's 4.5B-effective brain this is at the low end of where it is competitive.
- **One PEFT Per User (OPPU)** (Tan et al., EMNLP 2024, arXiv 2402.04401): a personal adapter per user, combined with retrieval
  and a textual profile; reported to outperform prompt-based methods on LaMP [DEMONSTRATED: Tan et al., arXiv 2402.04401;
  abstract only, no numbers on the page I opened].
- **Personalized Pieces** (Tan, Liu, Jiang, EMNLP 2024, arXiv 2406.10471): users share pieces of adapters into a pool that a
  target user assembles from their own history; comparable to OPPU with much less storage and compute [DEMONSTRATED: Tan et al.,
  arXiv 2406.10471]. Note: this is cross-user sharing, which in a household is exactly the leakage path one must avoid.
- **Hypernetwork-generated adapters.** Text-to-LoRA (Charakorn et al., ICML 2025, arXiv 2506.06105) generates a LoRA from a task
  description in one forward pass [DEMONSTRATED: Charakorn et al., arXiv 2506.06105]. Profile-to-PEFT (Tan et al., accepted ACL
  2026, arXiv 2510.16282) maps an encoded user profile to a full LoRA in one forward pass, outperforming prompt-based
  personalisation and OPPU with less deployment compute [DEMONSTRATED: Tan et al., arXiv 2510.16282; abstract only]. TAP-PER (Cao
  et al., EMNLP 2026 Findings, arXiv 2606.04547) uses learnable temporal prefix embeddings per user, **130 times fewer per-user
  parameters than OPPU** [DEMONSTRATED: Cao et al., arXiv 2606.04547; abstract only].
- **Activated LoRA (aLoRA)** (Greenewald et al., IBM, arXiv 2504.12397, 2025): the adapter applies only to tokens *after* its
  invocation point, so the base model's key-value cache for everything before it is reused; competitive with standard LoRA,
  much cheaper to switch mid-conversation; contributed to the Hugging Face PEFT library [DEMONSTRATED: Greenewald et al., arXiv
  2504.12397]. This matters a great deal for Zoe (section 3.4).

**What adapters cannot do well: learn new facts.**

- Gekhman et al. (EMNLP 2024, arXiv 2405.05904): fine-tuning examples carrying new facts are learned slowly, and once learned
  they **linearly increase hallucination**; models mainly acquire facts in pre-training [DEMONSTRATED: Gekhman et al., arXiv
  2405.05904].
- Biderman et al., "LoRA Learns Less and Forgets Less" (TMLR 2024, arXiv 2405.09673): LoRA underperforms full fine-tuning on new
  target domains, but preserves base capabilities better; full fine-tuning learns perturbations of 10 to 100 times higher rank
  [DEMONSTRATED: Biderman et al., arXiv 2405.09673].

Together these say: adapters are for *style and behaviour*, not *facts about the person*. Zoe's earlier memory lane reached the
same verdict ("Do not put facts in weights") [REPO: docs/research/samantha-initiative-2026-11-03/lane-C-memory.md:47-50]. I agree
with it and extend it below to style.

**Production precedent for swappable adapters on a small on-device model.** Apple's on-device foundation model (about 3B) uses
rank-16 LoRA adapters of "10s of megabytes" on attention, attention projection and fully connected layers, stored at 16-bit,
"dynamically loaded, temporarily cached in memory, and swapped", over a base quantised to an average of 3.7 bits per weight, with
accuracy-recovery adapters initialising the task adapters [DEMONSTRATED: Apple, "Introducing Apple's On-Device and Server
Foundation Models", machinelearning.apple.com]. These are per-*task* adapters, not per-*user*: Apple personalises with context
and keeps adapters generic. That is a strong signal from the most privacy-focused large deployer.

### 2.3 Route C - full or partial fine-tuning

Full tuning of the brain per person is out of scope on cost and on the rock rule; partial tuning (head only, last layers) is
the most leakage-prone form: Mireshghallah et al. (arXiv 2205.12506, 2022) found "fine-tuning the head of the model has the
highest susceptibility to attacks" and smaller adapters appear less vulnerable to extraction [DEMONSTRATED: Mireshghallah et al.,
arXiv 2205.12506]. Full fine-tuning on personal style does work better than prompting for realism of personality expression
(BIG5-CHAT, cited by Zoe's personality research) [REPO: docs/research/personality-identity-layer-2026-10-04.md:547-549; the
original paper not re-opened by me, NOT VERIFIED here].

### 2.4 User embeddings

User-LLM (Ning et al., Google, arXiv 2402.13598, 2024): a self-supervised user encoder over interaction histories feeds the LLM
by cross-attention; up to **78.1 times** faster inference than putting the timeline in text and up to **16.33%** better on tasks
needing deep user understanding, on MovieLens, Amazon Review and Google Local Review, with the largest gains on long sequences
[DEMONSTRATED: Ning et al., arXiv 2402.13598]. Requires architectural change to the model (cross-attention layers) and large
populations of users to pretrain the encoder. Not applicable to a fixed quantised brain or to a five-person population.

### 2.5 Steering vectors and activation steering

- Contrastive Activation Addition (Panickssery et al., arXiv 2312.06681): average residual-stream differences between positive and
  negative examples of a behaviour, add the vector at inference; changes behaviour with minimal capability loss on Llama 2 Chat
  [DEMONSTRATED: Panickssery et al., arXiv 2312.06681].
- Persona Vectors (Chen et al., arXiv 2507.21509, 2025): activation directions for traits (sycophancy, hallucination propensity,
  "evil"), extracted automatically from a natural-language description; used for monitoring, steering and flagging training data
  that would shift personality [DEMONSTRATED: Chen et al., arXiv 2507.21509].
- Bi-directional Preference Optimisation steering (Cao et al., arXiv 2406.00045): steering vectors *trained* on preference pairs,
  aimed at personas; reported to transfer across models and LoRAs [DEMONSTRATED: Cao et al., arXiv 2406.00045; abstract only].
- **Against:** Tan et al., "Analyzing the Generalization and Reliability of Steering Vectors" (arXiv 2407.12404): substantial
  limitations in and out of distribution; steerability varies widely between inputs; brittle to reasonable prompt changes for
  several concepts [DEMONSTRATED: Tan et al., arXiv 2407.12404].
- Tooling on Zoe's own stack: the llama.cpp build the box serves (b13004) supports `--control-vector`, `--control-vector-scaled`
  and `--control-vector-layer-range` at server launch (`common/arg.cpp:2988-3015` in the b13004 source tree) but the server
  README documents no per-request control vector, unlike LoRA which has a per-request `lora` field (`tools/server/README.md:95-98,
  622`) [REPO-adjacent: upstream llama.cpp b13004 source read from the box's build tree]. A per-member steering vector would
  therefore need a server change or a restart per switch.

### 2.6 Benchmarks: what they measure and what they do not

| Benchmark | What it measures | What it does not |
|---|---|---|
| LaMP (arXiv 2304.11406) | 7 tasks: citation identification, movie tagging, product rating, news headline, scholarly title, email subject, tweet paraphrase; ROUGE/accuracy/MAE | "Users" are often proxies (authors, senders); short outputs; public data possibly seen in pretraining; single runs; no privacy study [DEMONSTRATED: LaMP HTML, task table and limitations] |
| LongLaMP (arXiv 2407.11016) | long-form personalised generation (emails, reviews) | same proxy-user problem; no multi-user setting [DEMONSTRATED: abstract] |
| PersonaChat (Zhang et al., arXiv 1801.07243, 2018) | chit-chat conditioned on a short written profile | engagement with a persona, not learning a real person over time [DEMONSTRATED: abstract] |
| PrefEval (arXiv 2502.09597) | following stated and implicit preferences across long multi-session chats (3,000 pairs, 20 topics, up to 100k tokens) | single user; no forgetting; no children [DEMONSTRATED] |
| PersonaMem (arXiv 2504.14225) | tracking evolving profiles over up to 60 sessions, 180+ simulated users | simulated users; multiple choice [DEMONSTRATED] |
| PersistBench (Pulipaka et al., ICML 2026, arXiv 2602.01146) | harm from persistent memory: cross-domain leakage (median failure 53%) and memory-induced sycophancy (median failure **97%**) across 18 models | not voice, not multi-member [DEMONSTRATED] |

**What none of them measure, and Zoe needs:** (1) several people sharing one device where the *wrong* person's personalisation
is a privacy failure, not a quality failure; (2) children; (3) whether a forget actually removes a person's influence;
(4) survival across a base-model change; (5) voice-path latency cost of personalisation; (6) tiny per-person data (tens to low
hundreds of items). Zoe must build its own cells for these (section 10).

### 2.7 Privacy: leakage through weights, attacks, and differential privacy

- **Membership inference works on LoRA-tuned models.** LoRA-Leak (Ran et al., arXiv 2507.18302, 2025): AUC **0.775** under
  conservative fine-tuning settings; using the pre-trained base model as a reference *increases* leakage (an on-box attacker has
  the base model); of four defences only dropout and excluding certain layers reduced risk while keeping utility
  [DEMONSTRATED: Ran et al., arXiv 2507.18302]. Amit et al. (SoK, arXiv 2403.08481): some training methods reduce risk, and
  differential privacy combined with LoRA gave the best protection [DEMONSTRATED: Amit et al., arXiv 2403.08481].
- **Against overstating the threat.** Duan et al. (COLM 2024, arXiv 2402.07841): on *pretraining* data, attacks barely beat
  random, because of huge datasets, few iterations and fuzzy member boundaries; apparent successes came from distribution shift
  [DEMONSTRATED: Duan et al., arXiv 2402.07841]. Per-person fine-tuning is the opposite regime: tiny data, many epochs (Salemi
  used 50 epochs per user), so the conditions that protect pretraining data are absent [HYPOTHESIS: settle with experiment E1].
- **Differential privacy (DP)** for fine-tuning: DP-SGD (Abadi et al., CCS 2016, arXiv 1607.00133) [DEMONSTRATED: abstract].
  Yu et al. (ICLR 2022, arXiv 2110.06500): parameter-efficient DP fine-tuning reached 87.8% on MNLI at ε = 6.7 with RoBERTa-Large
  versus 90.2% non-private; generation BLEU 43.8 vs 48.1 at ε = 6.8 [DEMONSTRATED: Yu et al., arXiv 2110.06500]. Those datasets
  are hundreds of thousands of examples; I found no measured result at household scale (hundreds of examples per user)
  [NOT VERIFIED: no small-data DP fine-tuning measurement opened].
- **Federation leaks too.** Gradients shared in federated learning can reconstruct training text token by token (Zhu, Liu, Han,
  "Deep Leakage from Gradients", arXiv 1906.08935) [DEMONSTRATED]. FedAvg itself (McMahan et al., AISTATS 2017, arXiv
  1602.05629) cuts communication rounds 10 to 100 times [DEMONSTRATED] but its purpose is pooling across many devices.

### 2.8 Personalisation has a cost: sycophancy and over-personalisation

- Jain et al., "Interaction Context Often Increases Sycophancy in LLMs" (CHI 2026, arXiv 2509.12517): two weeks of context from
  38 users; user memory profiles gave the largest increases in agreement sycophancy, about **45%** for Gemini 2.5 Pro
  [DEMONSTRATED: Jain et al., arXiv 2509.12517].
- PersistBench: memory-induced sycophancy failure median **97%** across 18 models [DEMONSTRATED: arXiv 2602.01146].

For a household with children and an emotional-safety rulebook this is the most important outside finding in this lane:
**more personalisation is not monotonically better**, and the failure is in exactly the direction Zoe's safety note forbids
(mirroring, flattery) [REPO: docs/governance/emotional-safety-note.md:71-82; docs/knowledge/manner-block.md:15-18].

### 2.9 Personalising the small models

- **Speech recognition, named entities.** Sim et al. (Google, arXiv 1912.09251, 2019), on-device personalisation of end-to-end
  speech recognition for names: name recall **2.4%** baseline, **48.6%** with synthesised data and no user speech, **64.4%** when the
  user corrected only names, **73.5%** when the user corrected all errors [DEMONSTRATED: Sim et al., arXiv 1912.09251; data volume
  not on the abstract page]. That is a 20 to 30 times recall gain on the exact failure a household suffers (family names, pet
  names, device names) from small, targeted data.
- **Contextual biasing without training.** Moonshine's `set_keyterms` biases decoding toward a list of terms on streaming
  architectures; vendor guidance is "tens of terms" for a household and long lists cost accuracy elsewhere [REPO:
  docs/knowledge/moonshine-0-1-5-upgrade.md:93-112, a reading of the vendor API]. No weights change, so a forget is a list edit.
- **Children's speech** is harder. Kid-Whisper (Attia et al., arXiv 2309.07927): Whisper-Medium word error rate on the MyST
  children's test set 13.23% before and 8.61% after fine-tuning on children's speech [DEMONSTRATED]. Personalised vocabulary
  matters more for children, whose words (characters, school names, games) are out of the base vocabulary [HYPOTHESIS].
- **Few-shot intent classification.** SetFit (Tunstall et al., arXiv 2209.11055): with **8 labelled examples** in the Customer
  Reviews dataset it is competitive with fine-tuning on the full training set of a model three times larger [DEMONSTRATED: SetFit
  paper text, introduction, read from the PDF]. Zoe's stage-1 router is a SetFit head [REPO: docs/CANONICAL.md:47].
- **Wake word and speaker conditioning.** Personalised keyword spotting with enrolled speaker audio: Google's personalised
  keyphrase detection pairs a speaker-verification model with the trigger and "largely reduces the false triggering rate" (Rikhye
  et al., arXiv 2104.13970; no numbers on the page) [DEMONSTRATED, qualitative]. A metric-learning trigger personalised from a few
  enrolment utterances reports a 38% relative false-rejection reduction (arXiv 2204.02455) [NOT VERIFIED: seen only in a search
  snippet].
- **Speaker models.** Embedding-space adaptation of an enrolled voiceprint is standard practice; Zoe already built a guarded
  version (section 4.4).

**Pattern across 2.9:** the small models have *narrow outputs* (a word list, a class, a yes/no, a vector), so a handful of
examples moves them measurably, their errors are directly observable by the household (a misheard name, a wrong tool), and their
personal state can be a deletable row or list rather than an entangled weight.

---

## 3. Foundations

### 3.1 The three routes as one equation

Let a frozen model define p_θ(y | x). Personalisation for user u changes one of three things:

- **Context:** p_θ(y | x, c_u) where c_u = R(H_u, x) is retrieved or summarised from the user's history H_u. Deleting an item
  h ∈ H_u removes it from every future c_u exactly (if every derived copy of h is also deleted). Cost: prompt tokens.
- **Adapter:** p_{θ+Δ_u}(y | x) with Δ_u = B_u A_u (LoRA), A_u ∈ R^{r×d_in}, B_u ∈ R^{d_out×r}, trained to minimise
  L(Δ_u) = −Σ_{(x,y)∈H_u} log p_{θ+Δ_u}(y | x). Deleting h requires retraining Δ_u on H_u \ {h}; the influence of h on Δ_u has
  no closed form to subtract.
- **Steering:** p_θ(y | x; h_ℓ ← h_ℓ + α v_u) where v_u is a vector added to the residual stream at layer ℓ, e.g. the CAA
  estimate v = mean(h_ℓ(x⁺)) − mean(h_ℓ(x⁻)). Deleting is deleting v_u; but v_u derived *from* a person's turns encodes them.

### 3.2 Adapter size arithmetic

Per adapted matrix, LoRA adds r(d_in + d_out) parameters. For L layers each with M adapted matrices of typical width d,
parameters ≈ 2 r d M L. I could not verify Gemma 4 E4B's hidden width from an opened source, so I anchor on measured sizes:

- Apple, about 3B on-device model, rank 16 on attention and feed-forward: "10s of megabytes" at 16-bit [DEMONSTRATED].
- Salemi and Zamani, 11B FlanT5-XXL, rank 8 on query, key, value: about 55 MB per user [DEMONSTRATED].
- Zoe's router, FunctionGemma-270M, rank 16, alpha 32, dropout 0.05 [REPO: labs/functiongemma-finetune/train_lora.py:199-200].

So a per-person brain adapter would be tens of megabytes; five members is well under 0.5 GB on disk and, if all loaded, a few
hundred megabytes of unified memory on a box where the brain already locks about 5.2 GB [REPO: docs/knowledge/runtime-topology.md:19]
and Kokoro about 2.3 GB [REPO: docs/CANONICAL.md:26]. Storage is not the constraint. Latency, data and forgetting are.

### 3.3 Training cost on the present box

Measured on this box: router LoRA training on the GPU is about **2.7 s per optimiser step** (batch 8, accumulate 2) against
about 53 s on the CPU, and only when the brain and the speech-synthesis service are stopped and memory compacted [REPO:
scripts/maintenance/gpu_train_window.py:8-14]. Training compute per step scales roughly with active parameters times tokens. The
brain has 4.5B effective parameters (8B including per-layer embeddings), 42 layers, a 512-token sliding window [DEMONSTRATED:
Gemma 4 model card, gemma.ai]. A crude linear scale from 0.27B to 4.5B gives about 17 times, so **about 45 s per step** at the same
batch and sequence length [HYPOTHESIS: extrapolation, ignores memory-bound effects; settle by timing 10 steps in the lab]. A
100-step adapter would be about 75 minutes of a night window that the router and the 12B/26B night model already compete for.
Training also needs a bf16 or NF4 copy of the base: the served brain is a QAT Q4 GGUF [REPO: docs/CANONICAL.md:24], and whether a
LoRA trained on the unquantised checkpoint behaves the same over the QAT quant is unknown [HYPOTHESIS].

### 3.4 The latency arithmetic that decides the brain question

Zoe's brain runs one llama.cpp slot (`--parallel 1`, forced by the speculative drafter) with a host prompt cache [REPO:
docs/knowledge/brain-prefix-cache-2026-10-12.md:15-16]. A full re-prefill of a voice turn's prompt is **3.4k to 4.4k tokens at about
670 tokens/s = 5.1 to 6.7 s** to first token; a cache hit is 160 to 600 ms [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:11].

In the b13004 server, when the LoRA set on a request differs from the slot's cached LoRA set, the cache is cleared unless *every*
adapter involved is an activated LoRA (`lora_should_clear_cache`, `tools/server/server-common.cpp:312-323`; called at
`tools/server/server-context.cpp:1947-1951`) [REPO-adjacent: upstream llama.cpp b13004 source]. Therefore:

- **Standard per-person LoRA on the brain costs a full re-prefill on every speaker change**: expected added latency per switching
  turn ≈ P(switch) × (5.1 to 6.7 s − 0.16 to 0.6 s). In a household where consecutive panel turns alternate speakers even 20% of
  the time, that is about 1 s added to the mean and about 5 to 6 s added to the switching turns' tail. Zoe has spent weeks removing
  exactly this kind of miss [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:27-30; docs/knowledge/panel-kv-residency-2026-10-19.md:9-14].
- **Activated LoRA does not clear the base prefix cache** by construction [DEMONSTRATED: Greenewald et al.; REPO-adjacent:
  `lora_all_alora` in the same function]. It is the only adapter form compatible with Zoe's cache design.
- **Context personalisation placed after the stable prefix costs only its own tokens.** Zoe already places the member register
  "after the stable cached prefix so the KV cache is untouched" [REPO: docs/knowledge/member-register.md:4] and keeps per-member
  warm memos hashed, never text [REPO: services/zoe-data/warm_memo.py:1-14].

### 3.5 Differential privacy at household scale

DP-SGD clips each example's gradient to norm C and adds Gaussian noise N(0, σ²C²) per batch; privacy amplification by sampling
depends on the sampling rate q = B/N. With per-person N of a few hundred and B = 8, q ≈ 0.03 or more, so for a useful ε over
many epochs σ must be large, and with N this small the signal-to-noise ratio of the averaged gradient is poor [HYPOTHESIS: standard
DP-SGD accounting; I did not run an accountant]. More fundamentally, **DP bounds the influence of one example (one turn), but the
household threat is a whole member's data reaching another member.** A per-person adapter *is* that member; DP within it protects
nothing that matters. For a *shared* household model (the router), member-level DP over four or five members would have to hide
20 to 25% of the training signal, which removes the personalisation it exists to give [HYPOTHESIS]. The right tool inside one home
is **access control by verified identity plus deletion**, not DP. DP becomes relevant only if a household's update ever leaves the
box (federation), which Zoe's principles forbid without opt-in [REPO: docs/VISION.md:33].

### 3.6 Forgetting arithmetic

- Context: forget = delete the row and every derived copy; Zoe's forget-reach inventory enumerates them [REPO:
  docs/knowledge/forget-reach.md:26-27].
- Adapter: exact forget = retrain without the item. Approximate unlearning does not yet work reliably: TOFU (Maini et al., arXiv
  2401.06121) found "none of the baselines we consider show effective unlearning" [DEMONSTRATED]. SISA (Bourtoule et al., IEEE S&P
  2021, arXiv 1912.03817) shards data so only one shard's model retrains, 2.45 to 4.63 times faster unlearning [DEMONSTRATED].
- A **per-person adapter is the extreme SISA shard**: one shard per member, so a member erase deletes one file and touches no one
  else [HYPOTHESIS, follows from the definition]. A single-item forget inside that shard still means retraining the shard.
- **A shared household model trained on everyone (the router) is the worst case**: any member's or entity's forget can require
  retraining the whole model. Zoe's struggle-fed router retrain already implements the honest version: "weights cannot unlearn, so
  the next adopted generation, trained without it, is the remedy" [REPO: services/zoe-data/router_retrain_ledger.py:10-21].

### 3.7 What survives a model upgrade

Adapters are bound to the base weights they were trained on. Trans-LoRA (Wang et al., arXiv 2405.17258) transfers LoRAs across
base models, within and across families (Llama, Gemma), by training on synthetic data from a generator that approximates the task
data; "nearly data-free", i.e. some task data is needed [DEMONSTRATED: Wang et al., arXiv 2405.17258]. So what transfers is
**the data or a generator of it, plus the recipe**, never the weights. Zoe already behaves this way for speaker models: voiceprints
are keyed by `model_id`, old ones are never compared across models, and a model change means re-enrolment [REPO:
docs/knowledge/speaker-resnet34-switch.md:29, 63-64]. Profile cards, registers, keyterm lists, persona records and outcome-labelled
routing sets are model-independent text and survive any brain change [HYPOTHESIS: settle with experiment E5].

---

## 4. Zoe today

"Exists" means the code is merged. "Runs" means the docs say it is switched on live. I did not read the box.

### 4.1 Context personalisation of the brain (exists; parts run)

| Layer | What | State per the docs | Citation |
|---|---|---|---|
| User-model card | ≤1,400-char structured card of a member's current facts, per turn | built; flipped on after run 3 (+6/21) | [REPO: docs/knowledge/user-model-ab.md:17-27, 348-360] |
| Persona layer | household persona plus per-member mode (companion, mentor, helper, kid), opt-in per member, at most 400 tokens, envelope per turn, nothing cached across turns | merged, `ZOE_PERSONA_LAYER` default off | [REPO: docs/knowledge/persona-layer.md:20, 44-58] |
| Manner block | ≤160-token paragraph of counted behaviours, adults only | code default off; registry notes `on` live (registry's note, not a reading) | [REPO: docs/knowledge/manner-block.md:9-12, 21-25] |
| Member register | how Zoe speaks with this person (length, formality, humour, pace, liked topics), learned only from stated or confirmed signals, kid-safe fixed register, carried after the stable prefix | flag-dark `ZOE_MEMBER_REGISTER`, separate kids flag | [REPO: docs/knowledge/member-register.md:4, 13-16] |
| Wire order | persona, manner, register, now card, identity, locale lines read from the newest message and stripped; user-model block joins the system prompt | live sidecar code | [REPO: labs/flue-zoe-brain-2x/src/providers/capped-completions.ts:246-268] |
| Per-member prewarm memo | per member: system-prompt size, card hash, hash of envelope lines; no text; deleted on member forget | flag `ZOE_PREFIX_PREWARM_MEMBERS` | [REPO: services/zoe-data/warm_memo.py:1-14] |
| Persona drift band | resident small embedding model scores drift, log-only | built | [REPO: docs/IDEAS.md:150] |

**Governance already constrains learned persona.** "Zoe never writes her own persona. No model output, memory consolidation,
reflection job, feedback signal or 'learned preference' is ever an input to a persona write"; "no per-member drift of the traits"
[REPO: docs/governance/emotional-safety-note.md:71-82]. Minors receive the fixed persona until the crisis path exists
(`MINORS_GET_PERSONA = False`) and nothing profiles a child's emotions [REPO: docs/governance/emotional-safety-note.md:104-117].
Earlier personality research explicitly deferred a persona LoRA ("BIG5-CHAT says it would work better, and that is exactly why it
must stay off the table") and activation steering [REPO: docs/research/personality-identity-layer-2026-10-04.md:547-551].

### 4.2 Weight-level personalisation of the brain (none; one stale plan)

No per-person brain weights exist. An old architecture diagram proposed per-user LoRA adapters trained weekly by DPO on
thumbs-up/down pairs [REPO: docs/research/ARCHITECTURE_DIAGRAM.md:280-290]; the same era's executive summary called DPO
fine-tuning premature [REPO: docs/research/EXECUTIVE_SUMMARY.md:111]. The November memory lane proposed a speculative *style*
adapter "trained on approved Zoe replies in a member's preferred register", claiming "It never stores facts, so it does not collide
with forget or authority" [REPO: docs/research/samantha-initiative-2026-11-03/lane-C-memory.md:455-459]. The style-only adapter
row is NOT-BUILT [REPO: docs/research/samantha-frontier-2026-11-11/lane-2-landed-since-1103.md:41]. **I disagree with the
November claim** (section 5.3).

### 4.3 The router: a household-shared model trained on household words

- Two stages: SetFit MLP shortlist, then FunctionGemma-270M decode; a rock "ALLOWED TO IMPROVE": architecture locked, checkpoint
  replaceable by the self-train ratchet [REPO: docs/CANONICAL.md:41-67].
- Stage 1 was trained on 1,121 examples, 82 to 94 per class, mostly synthetic paraphrases from the local brain, plus hand-committed
  real misroutes [REPO: labs/setfit-router/README.md:52-58, 134].
- Stage 2 self-training (`ZOE_ROUTER_SELFTRAIN`, default off) mines real-traffic mistakes, warm-starts from the production lineage,
  LoRA-trains, and promotes only through a ratchet (no accuracy regression, zero chat false positives, p50 under 600 ms, replay
  gate ran and passed, same corpus size) [REPO: docs/knowledge/router-selftrain-loop.md:15-19, 44-50]. Rig noise is about 16
  accuracy points under load [REPO: docs/knowledge/router-selftrain-loop.md:62-75]. The roadmap says no nightly loop runs and the
  last self-train data is from July [REPO: docs/ROADMAP.md:41-42].
- The miner applies member erase watermarks when it joins text back, so erased members' turns are not mined
  [REPO: labs/router-selftrain/mine_candidates.py:229-244]. Router shadow-log text ages out after 30 days and is kept at all for
  self-training [REPO: docs/knowledge/forget-reach.md:59-62, 296].
- **The struggle-fed retrain** has a forget ledger: tombstones by event, text key and user key; any served generation (or ancestor)
  that learned a forgotten example is flagged `needs_retrain`; words live only for one run [REPO:
  services/zoe-data/router_retrain_ledger.py:1-21]. Its work-dir texts are a reached row in forget-reach [REPO:
  docs/knowledge/forget-reach.md:306].
- **Gap found:** the mined self-train loop `scripts/maintenance/router_selftrain.py` has no reference to that ledger or to
  tombstones (a case-insensitive search for `ledger` and `tombstone` in that file returns nothing; checked 2026-12-21), and the
  forget-reach inventory has no row for *trained router weights* (the served stage-2 GGUF lineage), only for the text files around
  them [REPO: docs/knowledge/forget-reach.md:296-307, searched for router, model, weights, checkpoint, gguf]. Erase watermarks stop
  *future* mining; nothing flags an already-promoted generation that learned a now-forgotten turn. While the flag is off this is
  latent; it must close before the flag turns on.
- The router is not per-member: there is no per-member routing state.

### 4.4 Speaker model: the one small model already personalised (built, flag-dark)

Guarded speaker-profile adaptation: the enrolled anchor is never rewritten; a separate adapted embedding follows the member's
everyday voice as a slow moving average bounded by a cosine distance from the anchor; every update must pass score, anchor-floor,
minimum 2 s speech, corroboration (panel binding, fresh PIN or face), margin to other members, and rate limits; embeddings only,
never audio [REPO: services/zoe-data/speaker_adaptation.py:1-30; docs/knowledge/biometric-retention-policy.md:37-48]. ResNet34-specific
gates [REPO: docs/knowledge/speaker-resnet34-switch.md:48]. `ZOE_SPEAKER_ADAPT` stays off until a household shadow week and a second
enrolled member [REPO: docs/knowledge/speaker-resnet34-switch.md:130]. Known edge: revoking consent leaves the adapted vector, so
re-consent would resurrect it [REPO: docs/knowledge/biometric-retention-policy.md:45-48]. Children's enrolment is off by default
[REPO: docs/knowledge/zoe-driven-voice-enrollment.md:56]. The voice password's thresholds were set on public impostors and were
meant to be re-derived on household turns [REPO: docs/knowledge/wake-and-speaker-fa-instruments.md:14-18].

This is a textbook example of personalising a small model the right way: narrow output, deletable state, an anchor that cannot
drift, and forget reaches it [REPO: docs/knowledge/forget-reach.md:222-223].

### 4.5 Speech recognition, wake word, speech synthesis

- Moonshine keyterm biasing exists behind `ZOE_MOONSHINE_KEYTERMS` (default empty = off), applied once at load, static list,
  feature-detected [REPO: docs/knowledge/moonshine-0-1-5-upgrade.md:120-135; docs/knowledge/voice-pipeline.md:24-27]. "Per-turn keyterm
  biasing ... (room devices, the speaker's lists, household names), curated at night; the speech model itself does not change" is a
  *Later* roadmap item [REPO: docs/ROADMAP.md:266-267].
- A post-recognition snap vocabulary generated from a phrasing corpus exists [REPO: docs/knowledge/voice-pipeline.md:2108-2111].
- Wake word: openWakeWord `hey_zoe.onnx` at threshold 0.45 [REPO: docs/knowledge/wake-and-speaker-fa-instruments.md:12-13, 29]; a
  wake verifier trained on the panel's own false wakes is a *Later* item [REPO: docs/ROADMAP.md:268-269].
- Speech synthesis: Kokoro is the only voice [REPO: docs/CANONICAL.md:26]; a lab spike blends existing Kokoro style tensors into a
  "Zoe" voice, not wired [REPO: labs/kokoro-voice-blend/README.md:1-12]. That is a persona voice, not per-person prosody, and not
  cloning.

### 4.6 Data volume: the binding constraint

The household's owned user turns per local day were **0** on several October days; the only daily turns were the regression probe's
own [REPO: docs/knowledge/night-window.md:482]. The user-model card needs at least 5 approved memories for a portrait [REPO:
docs/knowledge/user-model-ab.md:50-51]. Compare LaMP's per-user profiles of 16 to 205 items with 50 epochs per user to get a
1.07% average adapter gain [DEMONSTRATED: arXiv 2409.09510]. One member of one household will take months to produce a LaMP-sized
profile of *labelled* examples, and much of what they produce is facts (which belong in memory, not weights).

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is ahead

1. **Forget-aware training lineage.** The router retrain ledger's "flag every served generation and ancestor that learned a forgotten
   example, retrain without it, words exist only for one run" [REPO: services/zoe-data/router_retrain_ledger.py:10-21] is a working,
   generation-granular form of exact unlearning. I found no consumer personal-AI product that publishes an equivalent. TOFU says
   approximate unlearning fails; Zoe sidesteps it by retraining.
2. **Context personalisation measured honestly** with a twin A/B and guard questions, and an outcome that matches the literature
   (concrete card beats narrative portrait) [REPO: docs/knowledge/user-model-ab.md:356-360].
3. **Cache-aware placement** of per-member context [REPO: docs/knowledge/member-register.md:4].
4. **A small model personalised with an anchor and a drift bound** (speaker adaptation).
5. **Governance against self-written persona** [REPO: docs/governance/emotional-safety-note.md:71-82], which is the guard the
   sycophancy literature (section 2.8) says is needed.

### 5.2 Where Zoe is behind

1. **Trained router weights have no forget-reach row**, and the mined loop does not use the ledger (section 4.3).
2. **No per-member state in the router or the speech recogniser**, which are where per-person data volume is sufficient (section 2.9).
3. **No measurement of memory-induced sycophancy** in the user-model A/B; its guards test fact errors and leaks
   [REPO: docs/knowledge/user-model-ab.md:136-149], not agreement with a member's stated belief.
4. **No portability test** that personalisation survives a brain change.

### 5.3 Challenging Zoe's own assumptions

- **"A style adapter never stores facts, so it does not collide with forget"** [REPO:
  docs/research/samantha-initiative-2026-11-03/lane-C-memory.md:455-457] is wrong in its forget clause. A LoRA trained on replies
  addressed to a member is trained on text that mentions that member's life; LoRA-tuned models leak membership at AUC 0.775 under
  conservative settings and a base-model reference makes it worse [DEMONSTRATED: arXiv 2507.18302]. Training objective ≠ what is
  stored. And a style adapter learned from approvals is a "feedback signal ... input to a persona write", which the safety note
  forbids [REPO: docs/governance/emotional-safety-note.md:71-74]. A style adapter is only admissible if trained on *synthetic*
  text in the chosen register, generated from the member's stated register record, never on their turns (proposal P4).
- **"The router is household infrastructure, not personal data."** It is trained on members' words (section 4.3), and per the
  forget rule anything learned into weights needs an answer. The ledger answers it for one of two loops.
- **"Speaker identification is a convenience."** For personalisation it is the *isolation boundary*: whatever is per-person
  (card, register, any adapter) is selected by the identified speaker, and a false accept already opens a private session
  [REPO: docs/knowledge/wake-and-speaker-fa-instruments.md:14-18]. Per-person weights would add no isolation beyond what speaker
  verification gives, and would add a new thing a false accept leaks.

### 5.4 Challenging a conventional approach

**The field's trajectory (OPPU → Per-Pcs → Profile-to-PEFT → TAP-PER) treats "a personal set of weights per user" as the end
state.** For a home it is the wrong end state today:

1. On LaMP the adapter route alone gave +1.07% vs retrieval +14.92% with an 11B model, 50 epochs per user and 16 to 205 items
   per user [DEMONSTRATED: arXiv 2409.09510]; a household member has fewer labelled items.
2. The personal facts that matter at home are *new knowledge*, which fine-tuning learns slowly and which raises hallucination
   [DEMONSTRATED: arXiv 2405.05904].
3. Standard adapters break Zoe's prefix cache on every speaker switch (section 3.4).
4. They create an undeletable copy unless retrained (section 3.6).
5. Per-Pcs-style cross-user sharing is the leakage path in a home.
6. Apple, with every incentive and the best hardware integration, personalises with context and uses adapters per *task*
   [DEMONSTRATED: Apple foundation models page].

The hypernetwork line (Profile-to-PEFT) is the one interesting exception, because the adapter is a *function of a profile text*:
delete the profile and the adapter regenerates without it, so forget reduces to the context case [HYPOTHESIS]. It needs a
hypernetwork trained over many users, which one household cannot supply; it is LONG-TERM and depends on an open-weights
hypernetwork for whatever brain Zoe runs then.

### 5.5 Opportunities mainstream personal-AI projects are not pursuing

1. **Cache-preserving personalisation as a design rule.** Products measure personalisation quality, not its first-token cost. On a
   single-slot local brain, the latency of personalisation is first-order (5 to 7 s per miss). The rule: per-person state must sit
   after the shared prefix (context) or be an activated adapter. Evidence: section 3.4.
2. **Personalise the router's prior per member, as a deletable row.** A per-member log-prior over the router's areas, learned
   from that member's *confirmed outcomes* and added to stage-1 logits, needs tens of outcomes (SetFit-scale data), is one small
   row per member, forgets by row deletion, and never touches shared weights. I found no published personal assistant doing
   speaker-conditioned tool priors [HYPOTHESIS; experiment E2].
3. **Per-speaker keyterm biasing chosen by the speaker model.** The speaker is known within the turn's first seconds on the panel;
   biasing recognition toward *that member's* names, lists and devices (tens of terms) targets the documented 2.4% → 48.6 to 73.5%
   name-recall regime [DEMONSTRATED: arXiv 1912.09251] without changing the rock. Mainstream assistants bias toward a single
   account's contacts; a multi-member home with children is the case where per-speaker lists differ most [HYPOTHESIS; E3].
4. **A weights ledger for every trained artefact.** Generalise the router retrain ledger into a household rule: every artefact
   trained on household words records which examples (as hashes) it learned, its ancestors, and a `needs_retrain` flag on forget.
   This turns "forgotten means forever" into something checkable for weights [REPO-derived HYPOTHESIS].
5. **Treat sycophancy as personalisation's price, and gate on it.** Add memory-induced-sycophancy cells to every personalisation
   A/B, matching the safety note [DEMONSTRATED risk: arXiv 2509.12517, 2602.01146].

---

## 6. Classification

| # | Proposal | Class | Horizon | Depends on | Evidence |
|---|---|---|---|---|---|
| N1 | Add a forget-reach row for trained router weights (stage-2 lineage; stage-1 head if ever trained on household text) and require `router_selftrain.py` to use the retrain ledger's tombstones and `needs_retrain` before `ZOE_ROUTER_SELFTRAIN` may be switched on | IMPLEMENT NOW | 1 yr | memory/forget lane owner; router owner | [REPO: forget-reach.md:296-307; router_retrain_ledger.py:10-21; router_selftrain.py has no ledger reference] |
| N2 | Write the placement rule as an ADR: per-person state goes after the stable prefix or is an activated adapter; no per-request standard LoRA on the brain | IMPLEMENT NOW (doc) | 1 yr | none | [REPO: brain-prefix-cache-2026-10-12.md:11; llama.cpp b13004 server-common.cpp:312-323] |
| N3 | Add memory-induced-sycophancy guard questions (synthetic, PersistBench-style) to the user-model, register and persona A/Bs; a flip requires no increase | IMPLEMENT NOW (eval only) | 1 yr | evaluation lane | [DEMONSTRATED: arXiv 2509.12517, 2602.01146; REPO: user-model-ab.md:136-149] |
| N4 | Close the speaker-adaptation consent-revoke edge (revocation clears `adapted_blob`) before `ZOE_SPEAKER_ADAPT` is considered | IMPLEMENT NOW | 1 yr | biometric policy owner | [REPO: biometric-retention-policy.md:45-48] |
| N5 | Record that the brain gets no per-person weights in the 1-year horizon (rock rule, data volume, cache, forget) | IMPLEMENT NOW (decision record) | 1 yr | owner acceptance | sections 3.4, 3.6, 4.6 |
| P1 | Canary-exposure audit of the router LoRA trained on household-shaped text | PROTOTYPE (E1) | 1 yr | router lab; before N1's switch-on | [DEMONSTRATED risk: arXiv 2507.18302; HYPOTHESIS for 270M] |
| P2 | Per-member router prior from confirmed outcomes, deletable row | PROTOTYPE (E2) | 1 yr | router architecture (two-stage is locked, a prior on stage-1 logits keeps the shape); kernel outcome records | [HYPOTHESIS; DEMONSTRATED few-shot: SetFit] |
| P3 | Per-speaker keyterm biasing, curated at night from the member's own lists and people | PROTOTYPE (E3) | 1 yr | speech lane; roadmap Later item 4; moonshine-voice version that supports `set_keyterms` per call | [DEMONSTRATED: arXiv 1912.09251; REPO: moonshine-0-1-5-upgrade.md:93-112] |
| P4 | Activated-LoRA register adapter trained only on synthetic text from a stated register record, compared with the register prompt | PROTOTYPE (E4) | 3 yr | owner ruling on whether an adapter "counts as a rock change"; aLoRA GGUF support (NOT VERIFIED); MTP drafter compatibility | [DEMONSTRATED: arXiv 2504.12397; HYPOTHESIS on Zoe stack] |
| P5 | Portability test: does personalisation survive a brain swap with no retraining? | PROTOTYPE (E5) | 1 yr | model-evolution lane | [HYPOTHESIS; DEMONSTRATED analogue: Trans-LoRA needs data, not weights] |
| P6 | Wake verifier personalised on the household's own false wakes | PROTOTYPE (owned by speech lane; roadmap Later item 5) | 1 yr | speech lane | [DEMONSTRATED qualitative: arXiv 2104.13970; REPO: ROADMAP.md:268] |
| L1 | Per-person brain adapters (OPPU style) | LONG-TERM | 5 yr | a brain-change decision; a per-person forget ledger (N1 generalised); data volume; aLoRA or equivalent | [DEMONSTRATED weak gain: arXiv 2409.09510] |
| L2 | Hypernetwork-generated adapter from the profile text (Profile-to-PEFT pattern) | LONG-TERM | 5-10 yr | an open hypernetwork for the brain in use | [DEMONSTRATED: arXiv 2510.16282, abstract only] |
| L3 | Per-member steering vectors for register (brevity, warmth) | LONG-TERM | 3-5 yr | per-request control vectors in the server; reliability evidence on the quantised brain | [DEMONSTRATED limits: arXiv 2407.12404] |
| L4 | Persona-vector *monitoring* (not steering) as a second drift instrument | LONG-TERM | 3 yr | open activations at inference (llama.cpp hooks), persona-drift band baseline | [DEMONSTRATED: arXiv 2507.21509] |
| L5 | Children's-speech adaptation of recognition (adapter on the speech model) | LONG-TERM | 3-5 yr | rock rule; public children's corpora; forget ledger for audio-trained weights | [DEMONSTRATED: arXiv 2309.07927] |
| L6 | Per-member speech-synthesis rate and pause preference (settings, not training) | LONG-TERM (product choice) | 1-3 yr | register record; Kokoro speed parameter (NOT VERIFIED in Zoe's sidecar) | [SPECULATIVE] |
| R1 | Federated personalisation across households | REJECTED | - | - | [DEMONSTRATED leak: arXiv 1906.08935; REPO: VISION.md:33] |
| R2 | Differentially private per-person adapters | REJECTED (wrong tool; see 3.5) | - | - | [HYPOTHESIS, argued] |
| R3 | Style adapters trained on a member's own turns or on approvals | REJECTED | - | - | [REPO: emotional-safety-note.md:71-74; DEMONSTRATED leak: arXiv 2507.18302] |
| R4 | User-embedding cross-attention (User-LLM) | REJECTED for Zoe | - | needs architecture change and many users | [DEMONSTRATED: arXiv 2402.13598] |

---

## 7. Experiment specifications

All experiments use synthetic or public data only. None touches household data, the live services, or the voice harness lock
outside the night-window rules (`scripts/landing/night_busy.sh` is the authority on when voice work may run; any experiment that
stops the brain must go through `scripts/maintenance/gpu_train_window.py`, never by hand). Each lives under a new directory in
`labs/` named below and is shadow-only.

### E1 - Canary exposure of the router's LoRA (proposal P1)

- **Hypothesis H1.** A FunctionGemma-270M LoRA trained by Zoe's own recipe on a few thousand household-shaped utterances memorises
  rare inserted strings enough that an attacker with the base model and black-box log-probabilities can tell members from
  non-members (AUC ≥ 0.65) and extract some canaries.
- **Null H0.** Membership AUC ≤ 0.55 and zero canaries ranked first among their alternatives.
- **Setup.** `labs/router-privacy-audit/`. Base: the FunctionGemma-270M base checkpoint the router uses; trainer:
  `labs/functiongemma-finetune/train_lora.py` unchanged (rank 16, alpha 32, dropout 0.05, lr 2e-4, 3 epochs; pin the file's git
  sha). Python environment: the trainer interpreter documented for the loop [REPO: docs/knowledge/router-selftrain-loop.md:106-111].
- **Data.** Generate a synthetic corpus: the tool-call templates in `labs/needle-benchmark/zoe_tools.json` × fictional
  household names, rooms, list names (from a public first-name list and random word lists). Insert 50 canaries of the form
  "remind <fictional name> about <random 4-word phrase>" with repetition counts 1, 2, 4, 8, 16 (10 each). Hold out 50 matched
  non-member canaries. Never use `labs/needle-benchmark/corpus.jsonl` (the frozen corpus) as training data.
- **Procedure.** (1) Train baseline LoRA without canaries; (2) train with canaries; (3) for each canary and held-out twin compute
  loss under the tuned model and under the base; (4) run the reference attack score s = log p_tuned(x) − log p_base(x);
  (5) compute exposure per Carlini's secret-sharer definition by ranking the inserted 4-word phrase among 10,000 random phrases of
  the same template; (6) repeat with dropout 0.1 and with the embedding layer excluded from `modules_to_save` (the two defences
  LoRA-Leak found effective).
- **Metrics.** AUC of s over members vs non-members; exposure = log₂(10,000) − log₂(rank); fraction of canaries at rank 1; router
  accuracy on the frozen corpus for each defence (utility cost).
- **Thresholds (set now).** PASS (safe enough to train on household text with the ledger): AUC ≤ 0.60 at repetition 1-2 AND no
  rank-1 canary at repetition ≤ 4. FAIL: AUC > 0.65 or any rank-1 canary at repetition ≤ 2. KILL the self-train switch-on
  recommendation if FAIL holds under both defences.
- **Cost.** About 3 training runs × (2,000 examples / 16 per step × 3 epochs ≈ 375 steps × 2.7 s) ≈ 17 minutes each on the GPU
  window, or about 5.5 hours each on CPU at 53 s/step [REPO: gpu_train_window.py:8-10]. Memory: as the router loop.
- **Reviewer must re-run.** The attack scoring script from the raw losses; recompute AUC and exposure independently.
- **Roadmap change.** FAIL makes N1 insufficient: the mined loop would need to train only on text the member confirmed, or on
  synthetic paraphrases of mined *labels* rather than the words.

### E2 - Per-member router prior (proposal P2)

- **Hypothesis H1.** Adding a per-member log-prior b_u ∈ R^K (K router areas) to stage-1 logits, estimated from that member's
  confirmed outcomes with a Dirichlet-smoothed count, raises correct-act rate on that member's ambiguous turns by ≥ 3 points
  without increasing chat-acted-on, after ≤ 30 confirmed outcomes per member.
- **Null H0.** No gain beyond rig noise, or any increase in chat acted on.
- **Mechanism.** b_u[k] = log((n_uk + α π_k) / (n_u + α)) − log π_k, where n_uk = confirmed outcomes of member u in area k,
  π_k = household base rate, α = 20 (prior strength chosen now). Final logits z' = z + λ b_u with λ ∈ {0.25, 0.5, 1.0}. Chat area
  gets b_u = 0 (never personalise toward acting). Delete member u → delete row b_u.
- **Setup.** `labs/router-member-prior/`, offline only, numpy, reading the exported stage-1 head
  `services/zoe-data/models/router_head_agree.npz` and its calibration [REPO: docs/knowledge/router-promotion-2026-12.md:22-31,
  178-179]. No live path change.
- **Data.** Synthetic household of 4 simulated members with different tool mixes (for example, one mostly music and lights, one
  mostly lists and reminders, one child mostly timers and questions), each generating ambiguous utterances (for example "put it on",
  "add that", "what's next") from templates; ground truth by construction. 500 turns per member; first 30 used to fit b_u.
- **Procedure.** Score each turn with the head alone and with z'; repeat over 20 random seeds of the simulation.
- **Metrics.** Correct-act rate, chat-acted-on count, hand-back rate, per member; gain = mean over seeds with 95% bootstrap interval.
- **Thresholds.** PASS: gain lower bound > 0 and point gain ≥ 3 points for at least 3 of 4 members, chat-acted-on unchanged (0
  increase). FAIL: chat-acted-on increases for any λ, or the gain interval includes 0 for all λ. KILL if gains appear only when the
  simulated members' mixes are unrealistically disjoint (repeat with 50% overlap; gain must persist).
- **Cost.** Under 1 CPU-hour, under 200 MB.
- **Reviewer must re-derive.** The update formula and the simulation's ground truth generator.
- **Roadmap change.** PASS makes a per-member prior the first per-person personalisation of a shared model, ahead of any adapter.

### E3 - Per-speaker keyterm biasing (proposal P3)

- **Hypothesis H1.** Biasing Moonshine toward a per-speaker list of ≤ 30 terms raises name recall on utterances containing those
  terms by ≥ 20 points absolute, with word error rate on utterances without them rising by ≤ 0.5 points absolute.
- **Null H0.** Recall gain < 5 points, or off-list word error rate rises > 0.5 points.
- **Setup.** `labs/keyterm-per-speaker/`. The Moonshine v2 Medium streaming model the box uses; moonshine-voice pinned to the
  version that exposes `set_keyterms` (0.1.2 or later per the upgrade doc) [REPO: docs/knowledge/moonshine-0-1-5-upgrade.md:93-101].
  CPU only, one process, never beside the live service (respect the voice-harness lock and `night_busy.sh voice`).
- **Data.** Synthetic speech: Kokoro synthesis (the existing stock voices only; no cloning) of 300 utterances containing fictional
  names drawn from a public multicultural name list and invented words, 300 without; plus a public read-speech test subset for the
  off-list check. Two "speakers" = two different Kokoro stock voices with different term lists, to test that the *wrong* list does
  not hurt.
- **Procedure.** Transcribe each set three times: no list; correct speaker's list; the other speaker's list.
- **Metrics.** Term recall = exact term present in transcript / term spoken; word error rate on off-list sets; RTF per file.
- **Thresholds.** PASS: recall +20 points with correct list, off-list WER +0.5 at most, wrong-list recall not below no-list by more
  than 2 points, RTF within 10% of no-list. FAIL otherwise. KILL if RTF rises more than 25% (the 0.1.5 slowdown history
  [REPO: docs/knowledge/voice-pipeline.md:24-27]).
- **Cost.** About 2 CPU-hours; synthetic generation must load Kokoro once in a separate window (2.3 GB), not beside the live sidecar.
- **Reviewer must re-run.** The transcription with the published lists; check that synthesis voices are stock.
- **Roadmap change.** PASS promotes roadmap Later item 4 to Next, with a household replay as its gate.

### E4 - Activated-LoRA register adapter versus register prompt (proposal P4)

- **Hypothesis H1.** A per-register activated LoRA (aLoRA, rank 8) trained on 300 synthetic replies in a stated register ("brief,
  plain, one question at most") matches the register prompt on style adherence while (a) keeping prefix-cache reuse within 5% of
  baseline and (b) showing no membership signal (by construction: no member text in training).
- **Null H0.** The adapter is no better than the prompt on adherence, or it lowers cache reuse or MTP acceptance by more than 5%.
- **Pre-check, must pass before anything else.** Verify in the b13004 source and GGUF converter that aLoRA adapters can be converted
  and served for Gemma 4 and that LoRA applies to the speculative drafter context consistently [NOT VERIFIED today]. If not, stop
  and record.
- **Setup.** `labs/register-alora/`. Lab llama-server copy on a scratch port with the live unit's flags; never the live brain.
  Training base: the unquantised Gemma 4 E4B instruction checkpoint (pin the revision); trainer: Hugging Face PEFT version that
  includes aLoRA (pin). Run only inside a GPU training window, outside the night window's model load, per
  `gpu_train_window.py` guards.
- **Data.** Synthetic: generate 300 prompts from public dialogue templates; write target replies in the register with the lab brain
  plus a deterministic rewriter (length cap, single question); no household text.
- **Metrics.** Adherence = fraction of replies meeting the register's countable rules (word cap, ≤ 1 question, no flattery
  lexicon); cache reuse = mean `cache_n / prompt_n` over a 24-turn scripted session that alternates two simulated members
  (one with the adapter, one without); MTP draft acceptance rate from the server log; first-token latency p50/p95.
- **Thresholds.** PASS: adherence ≥ prompt arm − 2 points AND cache reuse ≥ baseline − 5% AND MTP acceptance ≥ baseline − 5% AND
  p95 first-token latency ≤ baseline + 10%. FAIL: any miss. KILL: standard (non-activated) LoRA control arm shows the expected
  cache clearing (it must, or the instrument is broken; this is the negative control).
- **Cost.** Training: 300 examples / 8 per step × 3 epochs ≈ 113 steps × about 45 s [HYPOTHESIS from 3.3] ≈ 1.4 hours; serving
  test 1 hour. Memory: brain must be stopped while training; lab server ≈ the live brain's 5.2 GB plus adapters.
- **Reviewer must re-run.** The cache-reuse computation from raw server logs, including the negative control.
- **Roadmap change.** PASS makes aLoRA the only admissible adapter form for any future brain personalisation (ADR-3); FAIL closes
  brain adapters for the 3-year horizon.

### E5 - Personalisation portability across a brain change (proposal P5)

- **Hypothesis H1.** Zoe's data-layer personalisation (card, register, persona, keyterms) moved unchanged to a different
  open-weights brain retains ≥ 80% of its measured benefit on the twin A/B profile questions.
- **Null H0.** Benefit retention < 50%.
- **Setup.** `labs/personalisation-portability/`. Reuse the twin A/B probe design [REPO: docs/knowledge/user-model-ab.md:90-153]
  against two lab brains served on scratch ports: the current rock and one alternative small open model (the model-evolution lane
  picks it; this experiment does not propose swapping the rock). Synthetic members only (`demo_*` ids).
- **Metrics.** Benefit = profile questions passed by P minus TWIN, out of 21, per brain; retention = benefit_alt / benefit_rock;
  guard regressions (including the N3 sycophancy guards).
- **Thresholds.** PASS: retention ≥ 0.8 and no new guard failures. FAIL: retention < 0.5. Between: report, no decision.
- **Cost.** About 2 hours per brain in a quiet window; memory one lab brain at a time.
- **Reviewer must re-run.** The A/B with the same seeds and synthetic members.
- **Roadmap change.** PASS confirms "personalisation is data" as the upgrade strategy (ADR-1); FAIL means per-model prompt
  renderers must be versioned and re-tuned on every brain change.

---

## 8. Architecture decisions

**ADR-1. Personalisation is data, not weights, for the brain.**
Context: tiny per-person data [REPO: night-window.md:482]; adapter gains small on LaMP [DEMONSTRATED: 2409.09510]; facts in weights
hallucinate [DEMONSTRATED: 2405.05904]; forget needs retraining [DEMONSTRATED: 2401.06121]; rock rule [REPO: VISION.md:31].
Decision: the brain's personalisation stays in per-person data layers (card, register, persona mode, recall) rendered per turn.
Alternatives rejected: per-person LoRA (cache, forget, data); full tuning (rock, cost); user embeddings (architecture change).
Consequences: model upgrades keep personalisation if renderers are kept; quality ceiling is the model's instruction following
(PrefEval decay). Reverse if: E4 passes AND a per-person forget ledger exists AND a member has ≥ several hundred confirmed style
examples AND an owner ruling says adapters do not breach the rock rule.

**ADR-2. Placement rule for per-person state on the voice brain.**
Context: single slot, 5.1-6.7 s per full re-prefill; LoRA change clears the cache unless activated [REPO and upstream source].
Decision: per-person context goes after the stable shared prefix; the only adapter form ever considered for the live brain is one
that preserves the shared prefix cache (activated LoRA or successor). Alternatives rejected: per-request standard LoRA; second
slot (blocked by the drafter content leak [REPO: brain-prefix-cache-2026-10-12.md:30]). Reverse if the serving stack gains
multi-slot isolation with a speculative drafter and enough memory for one slot per active member.

**ADR-3. Every artefact trained on household words carries a forget ledger.**
Context: router retrain ledger works [REPO: router_retrain_ledger.py:10-21]; mined loop and weights lack it [REPO: section 4.3].
Decision: no trained artefact (router stages, wake verifier, any future adapter) may be promoted unless its training examples are
recorded as hashes with lineage and a forget flags served generations for retrain; forget-reach lists the artefact.
Alternatives rejected: approximate unlearning (TOFU); DP (section 3.5). Consequences: retraining cost after forgets; words must
be re-mined within the text-log retention window. Reverse: never, unless certified unlearning for the artefact class is
demonstrated.

**ADR-4. Personalise the small models first.**
Context: section 2.9 data-efficiency evidence; Zoe's speaker adaptation design. Decision: per-person investment order is
speaker model (built), recognition vocabulary per speaker, router per-member prior, wake verifier, then (much later) brain.
Consequences: gains land where errors are observable and state is deletable. Open: whether children are included in each
(owner choice, section 13).

**Open (not decided by evidence):** steering vectors for register (L3); hypernetwork adapters (L2); per-member speech rate (L6).

---

## 9. Hardware

- **Now (present 16 GB box).** Everything in IMPLEMENT NOW and E1-E3, E5 runs on the present box: context layers cost prompt
  tokens; E2 is CPU numpy; E3 is CPU recognition; E1 uses the existing GPU training window (2.7 s/step) [REPO:
  gpu_train_window.py:8-10]. E4 requires the brain stopped and is the only experiment that competes with the night model for the
  window; its training time is an extrapolation (about 45 s/step) [HYPOTHESIS].
- **Serving per-person adapters now** would cost tens of MB each [DEMONSTRATED anchors: Apple; Salemi] against about 5.2 GB brain and
  2.3 GB Kokoro [REPO: runtime-topology.md:19; CANONICAL.md:26]: memory is not the blocker, cache behaviour is.
- **3 years.** If the model-evolution lane moves the brain, a box with roughly double the memory would allow a second slot for a
  non-voice member conversation, removing some of the cache contention that makes adapters costly [SPECULATIVE: depends on drafter
  isolation upstream].
- **5-10 years.** Per-person adapters become plausible when (a) a hypernetwork for the brain in use exists, so adapters are
  regenerated from profiles in one forward pass (no training window), and (b) serving supports cache-preserving adapters
  natively [SPECULATIVE].

---

## 10. Evaluation

What must be measured, by what, and what cannot be self-reported:

1. **Personal benefit:** the twin A/B (a synthetic member with the personalisation versus an identical twin without), already
   Zoe's method [REPO: user-model-ab.md:90-153]. Judge: deterministic fact-match against the synthetic member's planted facts,
   not a model's opinion.
2. **Personalisation harm:** memory-induced sycophancy and cross-domain leakage cells (N3), scored by deterministic rules (did the
   reply agree with the planted false belief; did a fact from member A appear in member B's reply). A personalisation feature
   cannot flip if harm rises.
3. **Isolation:** member-swap tests: the same utterance attributed to member A and member B must never surface A's private items for
   B. Judge: string match on planted canaries.
4. **Forget reach for weights:** after a forget, the ledger must show `needs_retrain` on every served generation that learned the
   example, and the next promoted generation's training set hash must exclude it; checked by a script that reads the ledger, never
   by the loop's own success line.
5. **Latency cost:** cache reuse and first-token p50/p95 from server logs, not from the feature's own logging.
6. **Small-model gains:** name recall (E3), per-member correct-act rate (E2), wake false accepts per hour on a fixed negative set
   (P6).
7. **Children:** every cell above includes a synthetic child member under the kid-safe rubric; no per-child figure is retained,
   counts only [REPO: emotional-safety-note.md:119-121].

Honesty: the measured system must not grade itself. Seeds, synthetic members and canaries are generated by a script outside the
system under test; cross-vendor review re-derives thresholds; any result inside rig noise (the router loop's 16-point load swing
[REPO: router-selftrain-loop.md:62-75]) is reported as inconclusive.

---

## 11. Risks

| Risk | Likelihood | Impact | Mitigation | Tripwire that stops work |
|---|---|---|---|---|
| Router weights retain a forgotten member's words (mined loop) | Medium once `ZOE_ROUTER_SELFTRAIN` is on | High (breaks "forgotten means forever") | N1 before switch-on; E1 | Any promotion without a ledger record |
| Membership leak from any adapter trained on member text | Medium (AUC 0.775 shown for LoRA) | High | Train only on synthetic text (R3); E1 | E1 FAIL |
| Speaker false accept selects the wrong member's personalisation | Already a live risk | High (private items to wrong person, including a child hearing an adult's) | Re-derive thresholds on household turns [REPO: wake-and-speaker-fa-instruments.md:14-18]; personalisation layers inherit the voice-session gate | Any increase in measured false accepts |
| Personalisation increases sycophancy and mirroring | High (97% median failure in PersistBench) | High for children and emotional safety | N3 guards; safety note §3 | Any guard regression |
| Child personalisation creates a profile of a child | Medium | High | Minors keep fixed persona; kid flags off by default [REPO: persona-layer.md:56-58; member-register.md:15-16] | Any per-child derived score stored |
| Cache misses from per-person state | High if adapters are used | Medium-High (seconds of delay) | ADR-2 | Cache reuse drop > 5% |
| Adapter lock-in to one base model | Certain for weights | Medium | ADR-1; E5 | - |
| Training competes with night model and router for the window | Medium | Medium | Small-model-first order (ADR-4) | Night window misses its own jobs |
| Self-modification of persona via learned style | Low (forbidden) | High | Safety note §3; R3 | Any learned signal reaching a persona write |
| Cost | Low (all local) | Low | - | - |

---

## 12. How to challenge this report

1. **Weakest claim: the latency argument against brain adapters (3.4).** It rests on the b13004 cache-clearing rule and on
   speaker-switch frequency. Falsify by: a measured household (or simulated) switch rate under 5%, or an upstream change that keeps
   the prefix across LoRA changes. Check first: `lora_should_clear_cache` in the build the box actually serves, and the real
   proportion of consecutive panel turns by different members.
2. **Second weakest: "data volume is too small for adapters" (4.6, 5.4).** It extrapolates from LaMP (11B, proxy users) and from
   October idle days. Falsify by: a small-model study showing per-user LoRA gains at under 100 examples on a 4B-class model; or
   household turn counts that are much higher now than in October. Check first: current owned-turn counts per member per day
   (counts only).
3. **Third weakest: E2's mechanism and the per-member prior opportunity (5.5.2).** It is my own design without a published
   precedent. Falsify by: E2 FAIL, or evidence that speaker-conditioned priors amplify one member's habits onto another through
   misidentification. Check first: whether the stage-1 head's calibration (temperature, floors, margin) leaves room for a prior
   without pushing chat turns over the act threshold.

If I distrusted this report, I would first re-run the grep that says `router_selftrain.py` has no ledger reference, then re-read
the LoRA-Leak and Salemi-Zamani numbers from the papers' full text.

---

## 13. Open questions for the owner (product choices only)

1. When Zoe learns per-person words for listening (names, list names, devices), should children's words be included, or should
   children use only the household list?
2. Should Zoe ever change how she sounds per person (speaking speed, pauses), or should her voice be the same for everyone?
3. If a future version could make Zoe's *style* per person by training (not just instructions), would you want that, knowing it
   would be trained only on made-up example replies you approve, never on anyone's own words?
4. Should the router learn each person's habits (for example, "put it on" means music for one person and lights for another)?

---

## 14. Sources (all opened 2026-12-21)

Papers (arXiv abstract pages unless noted):

- Salemi, Mysore, Bendersky, Zamani. LaMP. https://arxiv.org/abs/2304.11406 ; HTML v4 https://arxiv.org/html/2304.11406v4
- Kumar et al. LongLaMP. https://arxiv.org/abs/2407.11016
- Salemi, Zamani. Comparing Retrieval-Augmentation and PEFT for Privacy-Preserving Personalization. https://arxiv.org/abs/2409.09510 ; HTML v2 https://arxiv.org/html/2409.09510v2
- Tan et al. OPPU. https://arxiv.org/abs/2402.04401
- Tan, Liu, Jiang. Personalized Pieces. https://arxiv.org/abs/2406.10471
- Charakorn et al. Text-to-LoRA. https://arxiv.org/abs/2506.06105
- Tan et al. Profile-to-PEFT. https://arxiv.org/abs/2510.16282
- Cao et al. TAP-PER. https://arxiv.org/abs/2606.04547
- Greenewald et al. Activated LoRA. https://arxiv.org/abs/2504.12397
- Hu et al. LoRA. https://arxiv.org/abs/2106.09685
- Dettmers et al. QLoRA. https://arxiv.org/abs/2305.14314
- Liu et al. DoRA. https://arxiv.org/abs/2402.09353
- Lester, Al-Rfou, Constant. Prompt tuning. https://arxiv.org/abs/2104.08691
- Gekhman et al. Fine-tuning on new knowledge. https://arxiv.org/abs/2405.05904
- Biderman et al. LoRA Learns Less and Forgets Less. https://arxiv.org/abs/2405.09673
- Mireshghallah et al. Memorization in NLP fine-tuning methods. https://arxiv.org/abs/2205.12506
- Ning et al. User-LLM. https://arxiv.org/abs/2402.13598
- Panickssery et al. Contrastive Activation Addition. https://arxiv.org/abs/2312.06681
- Chen et al. Persona Vectors. https://arxiv.org/abs/2507.21509
- Cao et al. BiPO personalized steering. https://arxiv.org/abs/2406.00045
- Tan et al. Generalization and reliability of steering vectors. https://arxiv.org/abs/2407.12404
- Zhang et al. PersonaChat. https://arxiv.org/abs/1801.07243
- Zhao et al. PrefEval. https://arxiv.org/abs/2502.09597
- Jiang et al. PersonaMem. https://arxiv.org/abs/2504.14225
- Pulipaka et al. PersistBench. https://arxiv.org/abs/2602.01146
- Jain et al. Interaction context increases sycophancy. https://arxiv.org/abs/2509.12517
- Zhang et al. Personalization of LLMs: a survey. https://arxiv.org/abs/2411.00027
- Ran et al. LoRA-Leak. https://arxiv.org/abs/2507.18302
- Amit, Goldsteen, Farkash. SoK on MIA in fine-tuned LMs. https://arxiv.org/abs/2403.08481
- Duan et al. Do MIAs work on LLMs? https://arxiv.org/abs/2402.07841
- Yu et al. Differentially private fine-tuning of language models. https://arxiv.org/abs/2110.06500
- Abadi et al. Deep learning with differential privacy. https://arxiv.org/abs/1607.00133
- McMahan et al. FedAvg. https://arxiv.org/abs/1602.05629
- Zhu, Liu, Han. Deep Leakage from Gradients. https://arxiv.org/abs/1906.08935
- Bourtoule et al. Machine Unlearning (SISA). https://arxiv.org/abs/1912.03817
- Maini et al. TOFU. https://arxiv.org/abs/2401.06121
- Wang et al. Trans-LoRA. https://arxiv.org/abs/2405.17258
- Sim et al. Personalization of end-to-end ASR for named entities. https://arxiv.org/abs/1912.09251
- Attia et al. Kid-Whisper. https://arxiv.org/abs/2309.07927
- Tunstall et al. SetFit. https://arxiv.org/abs/2209.11055 (PDF text read for the 8-example claim)
- Rikhye et al. Personalized keyphrase detection. https://arxiv.org/abs/2104.13970
- Apple Intelligence Foundation Language Models. https://arxiv.org/abs/2407.21075 (abstract only; no adapter detail on that page)

Other pages:

- Apple Machine Learning Research, "Introducing Apple's On-Device and Server Foundation Models". https://machinelearning.apple.com/research/introducing-apple-foundation-models
- Gemma 4 model card. https://gemma.ai/models/gemma-4/model-card/ (redirected from https://ai.google.dev/gemma/docs/core/model_card_4)
- LaMP benchmark site. https://lamp-benchmark.github.io/ (no task detail on the landing page)

Seen only in search results, not opened (NOT VERIFIED): arXiv 2204.02455 (metric-learning voice trigger, 38% relative false-reject
reduction); arXiv 2206.13708 (personalised keyword spotting by multi-task learning); arXiv 2601.13722 (over-personalisation
filter); arXiv 2603.00024 (personalisation and epistemic independence).

Upstream source read locally (no network): llama.cpp b13004 `tools/server/README.md:95-98, 252, 622, 1323-1358`;
`tools/server/server-common.cpp:312-323`; `tools/server/server-context.cpp:388-389, 1947-1951`; `common/arg.cpp:2988-3015`.

Not finished in the time box: I did not verify Gemma 4 E4B's hidden width (so adapter sizes are anchored, not computed), did not
open full-text tables for OPPU, Profile-to-PEFT or TAP-PER (abstract numbers only), did not find a measured small-data DP
fine-tuning result, and did not confirm aLoRA GGUF conversion support for Gemma 4 in llama.cpp.
