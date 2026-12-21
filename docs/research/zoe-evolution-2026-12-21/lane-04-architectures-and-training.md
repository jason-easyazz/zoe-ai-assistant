---
type: research-evidence
title: "Lane 4: model architectures, pretraining and fine-tuning for a household box (2026-12-21)"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: Where small open models are going (2023 to 2026), which architecture families matter for a 16 GB home box at 1, 3, 5 and 10 years, the realistic menu of training a household can do (with memory, time and data arithmetic), the honest verdict on "personal model from scratch" versus adaptation, licences and reproducibility, all evaluated against Zoe's router, brain, night models and lab training work.
---

# Lane 4: model architectures, pretraining and fine-tuning

Evidence labels used on every claim: [DEMONSTRATED: who, where, source], [REPO: path:line], [HYPOTHESIS] (with the test that settles it), [SPECULATIVE] (with what must become true), [NOT VERIFIED] (source not opened this session). Repository paths are relative to the repository root. Every outside source was opened on 2026-12-21 unless marked otherwise; the list is in section 14.

---

## 1. Question and scope

**This lane answers:**

1. Where are open-weight models of 1B to 30B parameters going, by architecture family (quantisation-aware training, small mixture-of-experts, nested/elastic models, native-audio and full-duplex speech models, state-space and hybrid models, recurrent-depth models, diffusion language models, tiny recursive reasoners), and which of them plausibly matter for a home box at 1, 3, 5 and 10 years?
2. What training can a household ever do itself, on the present box and on plausible future boxes, with the mathematics, the memory arithmetic and the time cost of each option?
3. "Train a personal model from scratch" versus "adapt a foundation model": what is the honest verdict, with numbers?
4. How much data does a household generate, and what can and cannot that data train?
5. Which licences govern the model families involved, and what does that permit (in particular, may a cloud model be used to teach the local one)?
6. How is a trained artefact made reproducible (weights, tokeniser, quantisation, inference build)?

**Deliberately left to other lanes** (referenced, not repeated):

- Lane 2: continual-learning theory and machine unlearning in depth. This lane uses only the minimum (lineage retraining, section 3.9) needed to say whether a training proposal can satisfy "forgotten means forever".
- Lane 3: personalisation design (what should be personal, per-person memory). This lane only says what weights can and cannot carry.
- Lane 7: inference efficiency (key/value cache, speculative decoding tuning, kernels). This lane only notes where training interacts with inference (the MTP drafter and the prompt cache).
- Lane 8: hardware roadmap. This lane states only the memory and throughput a training option needs.

**Present-day constraint honoured throughout:** the live voice models are fixed today (Gemma 4 E4B QAT + MTP brain, Moonshine v2 Medium speech-to-text, Kokoro text-to-speech) [REPO: docs/CANONICAL.md:17-40; docs/VISION.md:31-32]. Nothing here proposes swapping them now. "How does Zoe survive a model change" over 3 to 10 years is treated as a design question (ADR-2 and ADR-7, section 8).

---

## 2. State of the art

### 2.1 The trajectory of small open-weight models, 2023 to 2026

The verified points below are the ones this report depends on. Where a token count or date could not be confirmed from an opened page it is marked.

| Year | Model / work | Size | What changed | Evidence |
|---|---|---|---|---|
| 2023 | Llama 2 | 7B to 70B | open weights at useful quality became normal | [DEMONSTRATED: Touvron et al., arXiv 2307.09288, sizes from abstract; its 2T-token count NOT VERIFIED from the opened page] |
| 2023 | QLoRA | fine-tune a 65B model on one 48 GB GPU | 4-bit base + low-rank adapters made fine-tuning cheap | [DEMONSTRATED: Dettmers et al., arXiv 2305.14314] |
| 2023 | MatFormer | 850M decoder yielding 582M to 850M sub-models | nested feed-forward blocks: many sizes from one training run | [DEMONSTRATED: Devvrit et al., arXiv 2310.07707, NeurIPS 2024] |
| 2023 | Mamba | 3B | selective state-space layer, linear in sequence length, ~5x transformer throughput | [DEMONSTRATED: Gu and Dao, arXiv 2312.00752] |
| 2024 | Octopus v2 | ~2B | "functional tokens" for on-device tool calls, 95% shorter context | [DEMONSTRATED: Chen and Li, arXiv 2404.01744, abstract] |
| 2024 | OLMoE-1B-7B | 7B total / ~1B active | small fully open mixture-of-experts, 5T tokens, weights + data + code + logs released | [DEMONSTRATED: OLMoE, arXiv 2409.02060; author list not checked] |
| 2024 | Moshi | 7B temporal transformer + Mimi codec at 12.5 Hz, 1.1 kbps | first open full-duplex speech-to-speech model; 160 ms theoretical / ~200 ms practical latency on an L4 GPU; weights CC-BY 4.0; needs ~24 GB for unquantised PyTorch | [DEMONSTRATED: Défossez et al., arXiv 2410.00037; kyutai-labs/moshi README] |
| 2025 | SmolLM2 | 1.7B | ~11T training tokens: thousands of tokens per parameter | [DEMONSTRATED: SmolLM2, arXiv 2502.02737; author list not checked] |
| 2025 | LLaDA | 8B | masked diffusion language model competitive with an 8B autoregressive baseline | [DEMONSTRATED: Nie et al., arXiv 2502.09992] |
| 2025 | Recurrent-depth "Huginn" | 3.5B, 800B tokens | iterate one block at test time; reasoning gains at compute equivalent to ~50B parameters | [DEMONSTRATED: Geiping et al., arXiv 2502.05171] |
| 2025 | Gemma 3 QAT | 27B: 54 GB (bf16) to 14.1 GB (int4) weights | quantisation-aware training cut the Q4_0 perplexity drop by 54% | [DEMONSTRATED: Google Developers Blog, 18 Apr 2025] |
| 2025 | BitNet b1.58 2B4T | ~2B, 4T tokens | native ternary weights at 2B, claimed parity with same-size full-precision models | [DEMONSTRATED: BitNet b1.58 2B4T, arXiv 2504.12285, abstract; "work in progress"] |
| 2025 | Qwen3 | 0.6B to 235B incl. 30B-A3B mixture-of-experts | ~36T tokens; Apache 2.0; small models built by "strong-to-weak" distillation | [DEMONSTRATED: Qwen Team, arXiv 2505.09388] |
| 2025 | Gemma 3n | E2B / E4B | MatFormer nesting (E4B contains E2B), per-layer embeddings cacheable off-accelerator, audio input | [DEMONSTRATED: Google Gemma 3n documentation; release date not on the opened page, NOT VERIFIED] |
| 2025 | HRM | 27M, 1,000 examples | "hierarchical reasoning" on puzzles; independent re-check found the hierarchy contributes little | [DEMONSTRATED: Wang et al., arXiv 2506.21734; ARC Prize analysis, 15 Aug 2025] |
| 2025 | Qwen3-Omni | 30B-A3B | native speech in and out; 234 ms theoretical first-packet latency (cold start, authors' figure); Apache 2.0 | [DEMONSTRATED: Qwen Team, arXiv 2509.17765, via search summary; latency is theoretical] |
| 2025 | TRM | ~7M, 2 layers | tiny recursive model: 45% ARC-AGI-1, 8% ARC-AGI-2 (authors) | [DEMONSTRATED: Jolicoeur-Martineau, arXiv 2510.04871, abstract] |
| 2025 | IBM Granite 4.0-H | hybrid, ~9 Mamba-2 blocks per attention block | vendor claims >70% less RAM for long inputs and concurrent sessions | [DEMONSTRATED: IBM announcement; vendor figure, not independently checked] |
| 2025 | LFM2 | 350M to 2.6B dense, 8.3B-A1.5B MoE | hybrid gated short convolutions + few attention layers, found by on-device search; 10-12T tokens; decoupled top-K distillation; an audio variant for speech-to-speech | [DEMONSTRATED: Liquid AI, arXiv 2511.23404] |
| 2025 | FunctionGemma | 270M (Gemma 3 270M base), 6T tokens | a base meant to be fine-tuned into a narrow tool caller; 58% to 85% on a mobile-actions task after fine-tuning | [DEMONSTRATED: Google model card on Hugging Face; release date NOT VERIFIED] |
| 2026 | Gemma 4 | E2B, E4B (4.5B effective, 8B with embeddings, 42 layers), 12B, 26B-A4B (25.2B total, 3.8B active, 128 experts, 8 active + 1 shared), 31B | **Apache 2.0** (earlier Gemma generations used Google's own terms); audio input on E2B, E4B and 12B; per-layer embeddings on E2B/E4B; interleaved sliding-window and global attention | [DEMONSTRATED: google/gemma-4-E4B-it model card; release date 2 Apr 2026 from a search summary of the launch blog, not opened] |

**What the trajectory says, in five lines:**

1. **Small models are massively over-trained relative to "compute-optimal".** Chinchilla's rule was to scale parameters and tokens equally [DEMONSTRATED: Hoffmann et al., arXiv 2203.15556; the often-quoted "~20 tokens per parameter" ratio is NOT VERIFIED from the opened abstract]. SmolLM2 used ~6,500 tokens per parameter (11T / 1.7B) and Qwen3-0.6B ~60,000 (36T / 0.6B) [derived from the two sources above]. Deployment cost, not training cost, now sets small-model size. This matters for the data question (section 3.7): the unit of pretraining data is now tens of trillions of tokens.
2. **Small models are increasingly distilled from big ones.** Qwen3's small models [DEMONSTRATED: arXiv 2505.09388], LFM2 [DEMONSTRATED: arXiv 2511.23404] and FunctionGemma's base all come from a teacher pipeline. Distillation, not pretraining, is the technique a household could ever plausibly run.
3. **Quantisation moved into training.** QAT (Gemma 3, and Zoe's live brain is a QAT checkpoint [REPO: docs/CANONICAL.md:24]) and native low-bit training (BitNet) make 4-bit and below the expected serving format.
4. **"Effective size" became a design axis.** Per-layer embeddings (Gemma 3n, Gemma 4 E-series), nested sub-models (MatFormer) and small-active mixture-of-experts (26B-A4B, 30B-A3B, LFM2-8B-A1.5B) all decouple *stored* parameters from *computed* parameters. On a bandwidth-bound box (102.4 GB/s on the Orin NX 16 GB [DEMONSTRATED: NVIDIA Jetson Orin specification table]) that is the lever that matters.
5. **Licences loosened at the small end.** Gemma 4 (Apache 2.0), Qwen3 (Apache 2.0), Moshi weights (CC-BY 4.0), Smart Turn (BSD-2-Clause). FunctionGemma remains under the Gemma terms of use [DEMONSTRATED: Hugging Face model card]. See section 2.10.

### 2.2 Quantisation-aware training (QAT)

- **Problem:** post-training 4-bit quantisation loses quality, worst on small models.
- **Mechanism:** simulate the quantiser in the forward pass during (the last part of) training, with a straight-through gradient, so the weights settle where rounding hurts least.
- **Cost:** a training run by the model maker; free to the user.
- **Shown:** Gemma 3 QAT cut the llama.cpp perplexity drop at Q4_0 by 54% [DEMONSTRATED: Google Developers Blog 2025-04-18].
- **For Zoe:** already used. The live brain is `gemma-4-E4B-it-qat-UD-Q4_K_XL` [REPO: docs/CANONICAL.md:24]. **A subtle consequence for fine-tuning (section 3.4):** an adapter trained against a bf16 or NF4 copy of the base is applied, at serving time, to a *different* quantised base (a Q4_K "UD" mix). The mismatch is probably small and has never been measured for Zoe [HYPOTHESIS: settled by experiment P2, which trains against weights dequantised from the served GGUF and compares].

### 2.3 Mixture-of-experts at small scale

- **Problem:** quality grows with parameters; latency on a home box grows with parameters *read per token*.
- **Mechanism:** a router sends each token to k of E expert feed-forward blocks. Stored = all experts; computed and read = k experts.
- **Shown:** OLMoE-1B-7B beats models with similar active parameters [DEMONSTRATED: arXiv 2409.02060]; Gemma 4 26B-A4B has 128 experts, 8 active + 1 shared, 3.8B active of 25.2B [DEMONSTRATED: Gemma 4 model card].
- **For Zoe:** the night profile `26b-tuned` runs this model with experts of most layers on the CPU (`--n-cpu-moe 25`) [REPO: docs/knowledge/night-window.md:624]. Mixture-of-experts suits a unified-memory box where cold experts can live in page cache. **For training:** fine-tuning a mixture-of-experts with adapters is possible but the router can collapse onto few experts; QLoRA of the full 25.2B needs ~13 GB for 4-bit weights alone (section 3.4), so it is a future-box option, not a present one.

### 2.4 Matryoshka, nested and elastic models

- **Problem:** one device, varying load: sometimes you want the 2B, sometimes the 4B.
- **Mechanism:** MatFormer trains nested feed-forward widths jointly so any prefix of each block is a valid smaller model [DEMONSTRATED: arXiv 2310.07707]. Gemma 3n ships this (E4B contains E2B) plus per-layer-embedding caching [DEMONSTRATED: Gemma 3n documentation].
- **For Zoe:** the Gemma 4 E4B card, as opened, names per-layer embeddings but not MatFormer [DEMONSTRATED: Gemma 4 model card, by absence; NOT VERIFIED whether Gemma 4 E4B is MatFormer-nested]. If it were, a nested E2B could serve as a *same-family* drafter or a low-load brain without a second set of weights. Worth one check, not a project. **Elastic models also matter for "surviving a model change"**: a family that ships many sizes from one training run keeps tokenizer and behaviour aligned across sizes, which makes a night-teacher / day-student pair (section 2.8) cleaner.

### 2.5 Native-audio, speech-to-speech and full-duplex models

- **Problem:** a cascade (speech-to-text, language model, text-to-speech) adds latency at each hop and throws away prosody, and it cannot listen while speaking.
- **Mechanisms:**
  - *Audio-in language models:* an audio encoder (or, for Gemma 4 12B, direct projection of waveform patches) feeds the language model [DEMONSTRATED: Gemma 4 model card: audio on E2B, E4B and 12B].
  - *Full-duplex:* Moshi models the user's and its own audio as parallel token streams from a residual-quantised codec (Mimi: 12.5 Hz, 1.1 kbps, 80 ms frames), predicting time-aligned text first ("inner monologue"); there are no explicit turns [DEMONSTRATED: arXiv 2410.00037 and README].
  - *Thinker/talker:* Qwen3-Omni separates a reasoning "thinker" from a streaming "talker" that emits multi-codebook speech tokens [DEMONSTRATED: arXiv 2509.17765 via search summary].
- **Costs:** Moshi's 7B needs ~24 GB unquantised in PyTorch; int8 and int4 builds exist for other runtimes [DEMONSTRATED: README]. A full-duplex model must run continuously while anyone may speak, which collides with Zoe's rule of no always-on ambient capture (common brief) unless it runs only inside an opened turn.
- **For Zoe:** the brain rock (E4B) already accepts audio input, which nobody in the repository uses as far as this lane found [HYPOTHESIS: settled by a grep of the brain request builders for audio content parts; not done here because lane 7/voice owns that path]. A native speech-to-speech brain would replace three rocks at once, so it is a 5 to 10 year design question (L1, section 6), not a proposal.

### 2.6 State-space and hybrid architectures

- **Problem:** attention's key/value cache grows linearly with context; on a 16 GB box long household context is expensive.
- **Mechanism:** a selective state-space layer keeps a fixed-size state; hybrids keep a few attention layers for recall (Granite 4.0-H ~9:1 [DEMONSTRATED: IBM]; LFM2 short convolutions + few attention layers [DEMONSTRATED: arXiv 2511.23404]).
- **Strongest evidence against:** fixed-state models are provably and empirically worse at copying and retrieving from context; a two-layer transformer can copy exponentially long strings, a fixed-state model cannot [DEMONSTRATED: Jelassi et al., arXiv 2402.01032]. A household assistant's core job ("what did she say about Tuesday?") is retrieval, so pure state-space brains are the wrong shape; hybrids are the plausible form.
- **For Zoe:** Gemma 4 already gets most of the cache saving through interleaved sliding windows (512-token window on E4B) [DEMONSTRATED: Gemma 4 model card]. Hybrids matter at 3 to 5 years if a successor brain is chosen; they do not change anything today.

### 2.7 Recurrent-depth, looped and tiny recursive reasoners

- **Recurrent depth:** loop one block r times at test time; compute scales without more parameters or more output tokens. 3.5B trained on 800B tokens reached reasoning gains at compute equivalent to ~50B parameters [DEMONSTRATED: arXiv 2502.05171]. On a bandwidth-bound box this is attractive: looping re-reads the same weights, which may sit in cache [SPECULATIVE: needs a production-quality open model of this kind and a llama.cpp implementation].
- **HRM and TRM:** 27M and ~7M parameter models solving grid puzzles (Sudoku, mazes, ARC) by iterative refinement. **The strongest work against the fashion:** the ARC Prize team re-ran HRM: 32% (not the claimed 41%) on ARC-AGI-1 semi-private, 2% on ARC-AGI-2; a same-size transformer came within ~5 points; the outer refinement loop and heavy augmentation did the work; the model only handles puzzles whose identifier it saw in training [DEMONSTRATED: arcprize.org/blog/hrm-analysis, 15 Aug 2025]. TRM simplified this and scored higher (45% / 8%, authors) [DEMONSTRATED: arXiv 2510.04871 abstract].
- **For Zoe:** these are *task solvers trained per task family on augmented data*, not language models. A household has few fixed-grid problems; the nearest candidates are constraint problems (fitting chores into a week, a seating plan), which a classical solver already does exactly. Verdict: long-term curiosity, no action [SPECULATIVE].

### 2.8 Distillation: the one training idea that scales down to a household

- **Classic:** train a student on a teacher's softened outputs [DEMONSTRATED: Hinton, Vinyals and Dean, arXiv 1503.02531; the temperature detail is from the paper body, NOT VERIFIED from the opened abstract].
- **On-policy (GKD):** the student generates, the teacher scores the student's own tokens; fixes the train/inference mismatch of training on teacher text [DEMONSTRATED: Agarwal et al., arXiv 2306.13649, ICLR 2024].
- **Cost evidence:** for Qwen3-8B, on-policy distillation reached 74.4% on AIME'24 in ~1,800 GPU-hours versus 67.6% in 17,920 GPU-hours of reinforcement learning [DEMONSTRATED: Qwen3 report Table 21, arXiv 2505.09388; replicated by Thinking Machines Lab, 27 Oct 2025].
- **Personalisation evidence (the closest thing to Zoe's case):** Thinking Machines mid-trained Qwen3-8B on internal documents; instruction-following fell (IF-eval 79% with a 70/30 document/chat mix, 45% with documents only); on-policy distillation from the *original* model on unrelated chat prompts restored IF-eval to 83% while keeping most of the new knowledge (internal QA 18% to 41%) [DEMONSTRATED: thinkingmachines.ai/blog/on-policy-distillation]. This is direct evidence that "learn something new, then repair the damage with self-distillation" works at 8B.
- **Top-K distillation:** LFM2 uses a tempered, decoupled top-K objective, which matters because a local server exposes only the teacher's top-K log-probabilities [DEMONSTRATED: arXiv 2511.23404]. llama.cpp returns up to `top_logprobs` entries per position from the raw logits [REPO: docs/knowledge/router-promotion-2026-12.md:72-83].

### 2.9 Parameter-efficient adaptation

- **Prompt / soft-prompt tuning:** learn a few virtual-token embeddings, model frozen; matches full fine-tuning only above billions of parameters [DEMONSTRATED: Lester et al., arXiv 2104.08691, EMNLP 2021]. At 4B it is borderline; at 270M it is weak.
- **LoRA:** W' = W + (α/r)BA with rank r; 10,000x fewer trainable parameters and 3x less GPU memory than full fine-tuning of GPT-3, no added inference latency once merged [DEMONSTRATED: Hu et al., arXiv 2106.09685].
- **The strongest work against LoRA enthusiasm:** "LoRA learns less and forgets less": on code and mathematics LoRA substantially underperforms full fine-tuning; full fine-tuning learns perturbations of rank 10 to 100x typical LoRA ranks; but LoRA preserves the base model's other abilities better [DEMONSTRATED: Biderman et al., TMLR 2024, arXiv 2405.09673]. For a household, "forgets less" is the property that matters; "learns less" is acceptable because the target is narrow.
- **QLoRA:** frozen 4-bit NF4 base, double quantisation of constants, paged optimiser; 65B on one 48 GB GPU [DEMONSTRATED: arXiv 2305.14314].
- **Activated LoRA (aLoRA):** the adapter applies only to tokens after an invocation point, so the base model's key/value cache for the earlier conversation is reused [DEMONSTRATED: Greenewald et al., arXiv 2504.12397]. llama.cpp at Zoe's pinned tag b13004 implements this: a normal LoRA change clears the slot's cache, an all-aLoRA set keeps it (`tools/server/server-context.cpp` lines 1945-1961 of the b13004 tag, read from a local checkout) [DEMONSTRATED: llama.cpp source].
- **Generated adapters:** a hypernetwork that emits a LoRA from a text description in one forward pass, matching task-specific adapters on their tasks [DEMONSTRATED: Text-to-LoRA, Charakorn et al., ICML 2025, arXiv 2506.06105]. Long-term relevance only.

### 2.10 Synthetic data and collapse

- **Against:** recursively training on generated data erases the tails of the distribution ("model collapse") [DEMONSTRATED: Shumailov et al., arXiv 2305.17493; later published in Nature, NOT VERIFIED (page blocked)].
- **The counter-evidence:** collapse comes from *replacing* real data; *accumulating* synthetic data alongside the original real data keeps test error bounded at any number of iterations [DEMONSTRATED: Gerstgrasser et al., arXiv 2404.01413].
- **For Zoe:** the router's training data is template-built (labels correct by construction) plus local-brain paraphrases that keep every argument value verbatim [REPO: labs/functiongemma-finetune/README.md:64-79], and the struggle-fed retrain mixes a 300-row replay sample of the committed corpus [REPO: docs/architecture/struggle-detector.md:247]. That is the accumulate pattern, which is the right one.

### 2.11 Memorisation (why "train on the household's words" is a privacy act)

- Verbatim training sequences, including personal information, can be extracted from a language model even when a sequence appeared in only one training document, and larger models memorise more [DEMONSTRATED: Carlini et al., arXiv 2012.07805].
- Consequence: any weights or adapters trained on household words are a copy of those words for the purposes of "forgotten means forever". Section 3.9 and section 11 take this up.

### 2.12 Licences of the model families involved

| Family | Licence (as opened) | What it allows / restricts for Zoe |
|---|---|---|
| Gemma 4 (E4B brain, 12B and 26B night models) | Apache 2.0 [DEMONSTRATED: HF model card] | modification, fine-tuning, distillation and redistribution of derivatives with notice; the cleanest teacher and student available to Zoe |
| FunctionGemma 270M (router stage 2) | Gemma terms of use, accepted on download [DEMONSTRATED: HF model card] | fine-tuning permitted; derivatives carry Google's use restrictions; NOT VERIFIED which version of the terms applies |
| Qwen3 / Qwen3-Omni | Apache 2.0 [DEMONSTRATED] | possible future teachers or bases |
| Moshi | code MIT/Apache, weights CC-BY 4.0 [DEMONSTRATED: README] | attribution required |
| Smart Turn v3 | BSD-2-Clause; datasets and training script open [DEMONSTRATED: pipecat-ai/smart-turn README] | fine-tunable, including on public data |
| Consumer Claude subscription (the planned Zoe+ tier) | Anthropic consumer terms, effective 8 Oct 2025: may not use the services "to develop or train any artificial intelligence or machine learning algorithms or models" [DEMONSTRATED] | **distilling a Zoe+ Claude into the local Zoe is prohibited** |
| Consumer ChatGPT | OpenAI terms of use, effective 1 Jan 2026: may not "use Output to develop models that compete with OpenAI" [DEMONSTRATED] | distillation into a general assistant is at best a legal risk; treat as prohibited |
| Moonshine, Kokoro, bge-small (other live models) | not opened this session [NOT VERIFIED] | the licence register (N4) must record them |

---

## 3. Foundations

Notation: N = parameters that are computed per token, T = training tokens, L = layers, d = hidden width, V = vocabulary size, r = LoRA rank, s = sequence length.

### 3.1 Training compute

The standard approximation: one forward pass costs ~2N FLOPs per token, a backward pass ~4N, so training costs C ≈ 6NT [standard approximation from the scaling-law literature; NOT VERIFIED from a source opened this session]. With LoRA the weight gradients of the frozen base are skipped, but activation gradients must still flow through every layer, so the backward pass still costs ~2N to 4N; with gradient checkpointing a second forward is added. **C ≈ 6NT is a fair planning number for LoRA too.**

Worked numbers (N for Gemma 4 E4B = 4.5B effective [DEMONSTRATED: model card]):

| run | T | C = 6NT |
|---|---|---|
| E4B adapter, 1,000 examples x 300 tokens | 3 x 10^5 | 8.1 x 10^15 FLOP |
| E4B adapter, 1M tokens | 10^6 | 2.7 x 10^16 FLOP |
| router (270M), one ratchet round | see 3.5 | measured, not computed |

### 3.2 Why full fine-tuning is out of reach on 16 GB

Mixed-precision Adam holds per trainable parameter: 2 bytes bf16 weight + 2 bytes gradient + 4 bytes fp32 master + 8 bytes for two fp32 moments = **16 bytes per parameter**, before activations.

- E4B (4.5B effective): 72 GB. Impossible.
- FunctionGemma 270M: 4.3 GB. Possible only with everything else stopped, and the repository measured that even then the vocabulary dominates (section 3.4).

### 3.3 LoRA, exactly

For a frozen matrix W in R^{d_out x d_in}: h = Wx + (α/r) B(Ax), A in R^{r x d_in} (random init), B in R^{d_out x r} (zero init, so training starts at the base model). Trainable parameters per matrix: r(d_in + d_out).

Gemma 4 E4B's hidden width is not on the opened card [NOT VERIFIED]. Taking d = 2560 as an illustrative value and a feed-forward width of 4d, adapting the four attention projections (~2d each side) and the three feed-forward projections (d + 4d each) gives per layer ~r(8d + 15d) = 23rd. With r = 16, L = 42: 23 x 16 x 2560 x 42 ≈ **40M trainable parameters** (~0.9% of 4.5B). Optimiser state at 16 bytes each: **~0.64 GB**. The adapter file itself in bf16: ~80 MB. [HYPOTHESIS: arithmetic on an assumed width; P2 records the real count.]

### 3.4 QLoRA memory on the present box (Gemma 4 E4B)

| component | arithmetic | estimate |
|---|---|---|
| frozen trunk, 4-bit | 4.5 x 10^9 x ~0.53 bytes (4 bits + quantisation constants) | ~2.4 GB |
| per-layer embedding tables (8B total − 4.5B effective ≈ 3.5B params) | must stay frozen and quantised, or be read row-by-row from storage as Gemma 3n does | 0 to 1.8 GB on the accelerator |
| adapter + Adam | section 3.3 | ~0.7 GB |
| logits | s x V x 4 bytes = 1,024 x 262,144 x 4 | **1.07 GB per sequence** unless the loss is chunked |
| checkpointed activations | L x s x d x 2 bytes = 42 x 1,024 x 2,560 x 2 | ~0.22 GB |
| one layer's recompute peak + CUDA/PyTorch context | not measured on this box | 0.7 to 1.5 GB [HYPOTHESIS] |
| **total** | | **~5 to 7.5 GB** |

Consequences, each tied to a measurement already in the repository:

- **The vocabulary is the trap, not the model.** Gemma's 262,144-token vocabulary makes full-sequence fp32 logits ~2.5 GB per 2.3k-token example; the lab only made 270M training fit with a windowed loss (`logits_to_keep=96`) and gradient checkpointing [REPO: labs/functiongemma-finetune/README.md:18-24]. The same fix (chunked or windowed loss) is mandatory for E4B.
- **It does not fit beside the live voice stack.** With the voice stack up the box sits at 0.7 to 2.1 GB available [REPO: docs/knowledge/ram-audit-voice-2026-11.md:104-106; docs/architecture/struggle-detector.md:298-301]. After the night window's stops ~12.6 GB is available [REPO: docs/knowledge/night-window.md:496]. **E4B training can only ever run inside a stopped-stack window.**
- **Fragmentation, not size, killed earlier GPU training.** The NvMap out-of-memory deaths were memory fragmentation; GPU training works after stopping the brain and Kokoro and compacting memory [REPO: labs/functiongemma-finetune/README.md:32-38]. The box also refuses single CUDA allocations somewhere between 3.2 GB and 6.6 GB [REPO: docs/knowledge/night-window.md:167, 258]; PyTorch allocates per tensor, so training is less exposed than llama.cpp's single weight buffer, but a fused 2.4 GB quantised trunk buffer would be close to the edge [HYPOTHESIS: P2 records the largest allocation].
- **Tooling on ARM64 is thin.** Unsloth has no aarch64 wheels [REPO: labs/functiongemma-finetune/README.md:100-102]; bf16 on the ARM CPU is emulated and pathologically slow [REPO: labs/functiongemma-finetune/README.md:39-40]. Whether a 4-bit NF4 library runs on this JetPack was not verified [NOT VERIFIED]. llama.cpp's own fine-tuning is "technically functional (for FP32 models and limited hardware setups) ... very much WIP", needs ~24 GB for a 1B model, and disables flash attention [DEMONSTRATED: llama.cpp b13004 `examples/training/README.md`, local checkout]. **The practical present-day path is plain PyTorch + PEFT LoRA over a frozen base dequantised from the served GGUF**, not NF4, which also removes the train/serve quantisation mismatch of section 2.2.

### 3.5 Time cost, from Zoe's own measurements

Measured on this box (router, FunctionGemma 270M, functional-token variant, prompts ~50 tokens):

- CPU: ~45-55 s per optimiser step; GPU (stack stopped, memory compacted): **~2.7 s per step** at batch 8, accumulation 2 [REPO: docs/knowledge/router-selftrain-loop.md:241].
- A full ratchet round is ~680 steps, ~33 min including load, plus ~15 min export and scoring; the night window skips it with under 49 minutes left [REPO: docs/knowledge/router-selftrain-loop.md:232].

Throughput derived from that: 16 sequences x ~75 tokens ≈ 1,200 tokens per 2.7 s ≈ **~450 training tokens/s** at 270M. The 270M model is dominated by its 262k-row embedding/head, so per-token compute for E4B is roughly 15-20x larger. Extrapolated: **~25-30 training tokens/s for E4B LoRA, i.e. ~100k tokens per hour** [HYPOTHESIS: extrapolation from one measured model; P2 measures it]. A 60-minute night slot therefore trains on the order of **300 to 500 examples of 200-300 tokens**. That is enough for a narrow format or routing behaviour; it is nowhere near enough to teach knowledge.

### 3.6 Distillation, exactly

Forward KL (classic, mode-covering): L_fwd = Σ_t KL(p_T(·|y<t) ‖ p_S(·|y<t)) on teacher-generated or fixed data.
On-policy reverse KL (GKD-style, mode-seeking): sample y ~ p_S, then L_rev = E_y Σ_t [log p_S(y_t|y<t) − log p_T(y_t|y<t)]; the per-token negative of the bracket is the "advantage" in the Thinking Machines formulation [DEMONSTRATED: blog, discount factor zero].

With a llama.cpp teacher that exposes only top-K log-probabilities (K = 20 used in Zoe [REPO: docs/knowledge/router-promotion-2026-12.md:72-83]), the reverse-KL term needs only log p_T at the *sampled* token, which the teacher can return exactly by scoring the student's sequence (prefill with log-probabilities). So on-policy distillation from a local llama.cpp teacher is implementable without access to full teacher logits [HYPOTHESIS: needs one check that the b13004 server returns the log-probability of a forced (not sampled) token; if not, a top-K bound like section "Unusable scores" in router-promotion is the fallback].

Teacher cost on the box: scoring is prefill. The 12B prefills at ~116-201 tokens/s [REPO: docs/knowledge/night-window.md:167, 242]; the 26B's prefill is slower and unmeasured in the docs read [REPO: docs/knowledge/night-window.md:641 "the 26B's slower prefill is not in it"]. At ~100 tokens/s, scoring 100k student tokens takes ~17 minutes. **The teacher is affordable; the student training (3.5) is the bottleneck.**

### 3.7 The data question: what a household generates

| quantity | arithmetic | tokens per year | evidence |
|---|---|---|---|
| everything a household of four says, waking hours (FORBIDDEN to capture: no ambient capture) | 4 x ~16,000 words/day x ~1.3 tokens/word x 365 | ~30M | words/day from Mehl et al., Science 2007 (16,215 women, 15,669 men; later work ~13,000 by 2018) [DEMONSTRATED via search summary of the paper and follow-up; NOT opened in full] |
| what is said *to Zoe* (assumed 50-300 turns/day, ~12 tokens each) plus her replies (~40 tokens) | (50 to 300) x 52 x 365 | ~1M to 6M | [HYPOTHESIS: turn counts assumed; the router shadow log grows ~133 KB/day [REPO: labs/router-selftrain/README.md:41-45], which a row-size measurement would convert to turns] |
| labelled failures (the useful training signal) | 4 struggle events in 30 days | ~50 per year | [REPO: docs/architecture/struggle-detector.md:298] |

Against these, pretraining corpora: FunctionGemma's base 6T tokens [DEMONSTRATED], SmolLM2 11T, Qwen3 36T. **Ten years of everything a household says (the forbidden ambient bound) is ~300M tokens, about 0.001% of Qwen3's corpus.** Ten years of what is said to Zoe is 10-60M tokens.

What that data **can** train:
- Classifiers and heads with 10^2 to 10^4 labelled examples (router stage 1, should-I-speak, end-of-turn calibration).
- A narrow adapter (format, routing, register) with 10^2 to 10^3 curated examples.

What it **cannot** train:
- A language model from scratch (at Chinchilla-style ratios 6M tokens/year would be compute-optimal for a model of a few hundred thousand parameters, which cannot hold a conversation; see ADR-1).
- Reliable *knowledge* in weights: facts said once are both under-learned (LoRA learns less) and, when learned, memorised verbatim (Carlini). Facts belong in the memory system, which can forget them (ADR-3).

### 3.8 Collapse arithmetic for Zoe's loops

The accumulate result [DEMONSTRATED: arXiv 2404.01413] gives a design rule: **every retraining round's dataset = the frozen, real-or-by-construction anchor set + all previously accepted synthetic rows + the new rows, never new rows alone.** Zoe's router lineage warm-starts each generation and mixes a replay sample [REPO: docs/architecture/struggle-detector.md:247]. The risk that remains is *evaluation* collapse: if the teacher that writes training paraphrases also writes the evaluation paraphrases, the student learns the teacher's style and the score rises without the household being served better. The repo's synthetic `eval_v3` (1,000) and `eval_v2` exam half (672) [REPO: docs/knowledge/router-promotion-2026-12.md:185] are generated; which model wrote them matters for P1.

### 3.9 Forgetting what weights learned

- There is no verified way to remove one example's influence from trained weights in place; approximate unlearning is lane 2's subject.
- **Exact unlearning by lineage retraining** is SISA without the sharding: keep a ledger of which examples each generation saw, and on a forget, retrain from the newest ancestor that never saw them [DEMONSTRATED: Bourtoule et al., "Machine Unlearning", IEEE S&P 2021, arXiv 1912.03817: sharded retraining unlearns 4.63x (Purchase) and 2.45x (SVHN) faster than retraining from scratch].
- Zoe already does this for the struggle-fed router retrain: a forget tombstones the example, flags any served generation that learned it (itself or through an ancestor) `needs_retrain`, and the next warm start skips flagged lineages [REPO: services/zoe-data/router_retrain_ledger.py:9-21; docs/architecture/struggle-detector.md:276-285]. **This is ahead of every personal-AI project this lane knows of.**
- Cost of the remedy scales with model size: a router retrain is ~33 minutes (3.5); an E4B adapter retrain on 500 examples is ~1 hour at the extrapolated rate. Both fit one night, so **"retrain the same night, serve nothing that learned the forgotten example after that night" is achievable** for adapters of this size [HYPOTHESIS: P2 measures the time].

### 3.10 Reproducibility: the tuple to pin

A trained artefact is reproducible only if all of these are pinned: base weights (sha256 of the exact file), tokeniser and chat template (hash), quantisation type and recipe, inference build (commit), adapter (sha256), training-data manifest (hash of the ordered example-id list, never the text), seed, and library versions. GPU training is not bit-deterministic, so reproduction means "re-trains to within the evaluation's noise band", judged on a frozen set.

Zoe already pins: the llama.cpp build b13004 at commit a105b19 for the brain [REPO: docs/CANONICAL.md:108-113]; the 26B profile refuses any binary that does not print the expected build [REPO: docs/knowledge/night-window.md:628]; the router ratchet records the incumbent's sha256 [REPO: docs/knowledge/router-selftrain-loop.md:360]; the lab records library versions (torch 2.8.0, transformers 5.5.0, peft 0.18.1) [REPO: labs/functiongemma-finetune/README.md:99-100]. What is missing is one manifest per served model that carries all of them plus the licence (N2).

---

## 4. Zoe today

### 4.1 What exists and runs

| item | status | evidence |
|---|---|---|
| Brain: Gemma 4 E4B QAT Q4_K_XL + MTP drafter, llama.cpp b13004 | live, fixed | [REPO: docs/CANONICAL.md:24, 108-113] |
| MTP drafter: a 4-block transformer on n_embd 256 that reads the target's embeddings and hidden state; acceptance ~55% live; ~28-35 tok/s decode | live | [REPO: docs/knowledge/mtp-draft-vocab-trim-2026-10-10.md:19-21, 55-56; docs/knowledge/brain-flags-tuning-2026-09.md:158] |
| Two-stage router: SetFit MLP shortlist (bge-small embeddings) then a fine-tuned FunctionGemma-270M decoding under a grammar | live; "a rock that is allowed to improve" | [REPO: docs/CANONICAL.md:41-67, 102-105] |
| Router fine-tune lineage: functional tokens mapped onto Gemma's reserved `<unusedK>` rows (no tokenizer resize, GGUF-safe), LoRA r16/α32, embeddings trained | built in lab, its product serves | [REPO: labs/functiongemma-finetune/README.md:54-62, 91-93] |
| Router accuracy ladder on the 81-case frozen corpus: 61.7% (old baseline) to 90.1% at 0% chat false positives, 424 ms p50 | measured | [REPO: labs/router-90-campaign/README.md:15, 27] |
| Night window: 12B QAT nightly; 26B-A4B `26b-tuned` profile built, default `12b` | 12B live; 26B switch exists, owner wants it on | [REPO: docs/CANONICAL.md:133-135; docs/knowledge/night-window.md:617-641] |
| Night model speeds: 12B ~6-7 tok/s decode, ~116-201 tok/s prefill, partial GPU offload | measured | [REPO: docs/knowledge/night-window.md:167, 242] |
| Smart Turn v3.2 end-of-turn scorer | wired on the LiveKit lane behind a flag; NOT in the panel daemon (offline verdict: cuts the speaker off 1.3-3x as often) | [REPO: docs/knowledge/voice-pipeline.md:2295-2310] |

### 4.2 Merged but off (exists, does not run)

| item | flag / state | evidence |
|---|---|---|
| Router self-train loop (mine shadow log, train, ratchet, deploy), with a night-window stage | `ZOE_ROUTER_SELFTRAIN` default off | [REPO: services/zoe-data/flag_registry.py:952; docs/knowledge/router-selftrain-loop.md:225-232] |
| Struggle-fed router retrain with a forget ledger | timer templates not installed; first shadow run stopped at "not enough evidence: 0 held-out < 10" | [REPO: docs/architecture/struggle-detector.md:293-301] |
| Self-improver (prompt-overlay optimiser, not weights) | built, not scheduled | [REPO: docs/knowledge/self-improver.md:14-16] |
| MTP draft-vocabulary trim | built, A/B inconclusive | [REPO: docs/knowledge/mtp-draft-vocab-trim-2026-10-10.md:4] |

### 4.3 Planned or pinned only

- "Fine-tune the end-of-turn model on Zoe's own turns" [REPO: docs/IDEAS.md:38].
- "Learned should-I-speak head" once ~200 rows exist [REPO: docs/IDEAS.md:154].
- No adapter, LoRA or distillation work on the brain exists anywhere in the repository (search of docs/research, docs/knowledge, labs READMEs for distill/LoRA/fine-tune). An earlier report concluded fine-tuning a warmer register "is off the table for the locked Gemma rock" [REPO: docs/research/person-likeness-2026-10-09.md:431]. Section 5.3 challenges that framing.

### 4.4 What earlier research concluded that this lane builds on

- The function-calling gap at 270M is tool *selection*, which is exactly what fine-tuning fixes (33.3% stock full-block to 74.1% after one CPU epoch, then 90.1% two-stage) [REPO: labs/functiongemma-finetune/README.md:1-8, 142; labs/router-90-campaign/README.md:27].
- Grammar constraints are worth ~0-1.5 points; the remaining gap is sibling discrimination, "a training-data problem" [REPO: labs/router-90-campaign/README.md "Verdict of the grammar lever"].
- Rig noise (load on the box) swings frozen-corpus accuracy ~16 points, so candidate and incumbent are measured back-to-back on one rig [REPO: docs/knowledge/router-selftrain-loop.md:62-72]. This lane agrees and adds a sampling-noise point (5.1).

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

1. **A forget gap in the shadow-log self-train lineage (blocks turning it on).** The struggle-fed retrain has a ledger, tombstones and `needs_retrain` [REPO: services/zoe-data/router_retrain_ledger.py:9-21]. The other loop, `scripts/maintenance/router_selftrain.py`, trains on candidates mined from the shadow log; its miner removes turns said before a member's erase watermark at *mining* time [REPO: labs/router-selftrain/mine_candidates.py:229-244], but the trainer itself contains no reference to a ledger, tombstone, erase or forget (a search of its 1,776 lines for those words finds only an unrelated comment at line 1622) [REPO: scripts/maintenance/router_selftrain.py]. A member forget *after* a generation was trained therefore flags nothing, and the mined candidate files (raw text, git-ignored under `data/router_selftrain/`) and the generations trained from them are not rows in the forget inventory [REPO: docs/knowledge/forget-reach.md, searched for router_selftrain / GGUF / weights: only line 59 mentions the miner]. The loop is off, so nothing is leaking today; it must not be switched on in this state.
2. **Trained weights are not a category in the forget inventory at all.** The inventory reaches logs, tables, caches and backups [REPO: docs/knowledge/forget-reach.md:26-27, 296-306], but has no row type for "model weights / adapters / heads trained on household words". Stage-1 heads are hand-committed to git and covered only by the voice replay gate [REPO: docs/CANONICAL.md:65-67].
3. **Real utterances committed to a public repository as training data.** `labs/setfit-router/data/misses.jsonl` is described as "hand-committed REAL misroutes" and is read by stage-1 training [REPO: labs/setfit-router/README.md:134-135]; it has 71 rows. This lane did not inspect whether they carry personal content. Git history cannot honour a forget; the policy should be that real utterances enter training only through on-box ledgered stores [HYPOTHESIS: an audit of those 71 rows settles whether any is personal].
4. **The promotion ratchet decides on a sample too small to see the effects it ratchets.** The ratchet scores the frozen 81-case corpus and promotes on a tie [REPO: scripts/maintenance/router_selftrain.py:30, 105; docs/knowledge/router-selftrain-loop.md:45]. At 73/81 (90.1%) the 95% Wilson interval is about 81.7% to 94.9%: one case is 1.23 points, and the 85.2% versus 90.1% step that defined the "ship config" is inside the noise. The larger synthetic sets (`eval_v3`, 1,000) already exist [REPO: docs/knowledge/router-promotion-2026-12.md:185]; the ratchet should use a paired test on them, with the 81 as a no-regression guard.
5. **No measured path for brain adapters at all**, so every brain-behaviour fix today must be prompt engineering (the manner overlay, the self-improver), which costs prompt tokens on every turn.

### 5.2 Where Zoe is ahead

1. **Lineage-based exact unlearning for a deployed model** (section 3.9). Mainstream personal assistants that fine-tune on user data do not publish anything like it.
2. **A ratchet with no override** ("There is no `--force-promote`, and there must never be one"), a tripwire test, same-rig measurement and a voice replay gate [REPO: docs/knowledge/router-selftrain-loop.md:39-58].
3. **The Octopus functional-token trick done GGUF-safe** on reserved vocabulary rows, removing a 2,235-token schema prompt [REPO: labs/functiongemma-finetune/README.md:54-62].
4. **A nightly window where a larger, Apache-licensed teacher is already loaded** and the live stack is already stopped [REPO: docs/knowledge/night-window.md:617-641]. That is exactly the setting distillation needs, and it is paid for.

### 5.3 Opportunities mainstream personal-AI projects are not pursuing (argued from evidence)

**O1. "Sleep consolidation" as on-policy distillation from the night model.** Every night Zoe loads a 12B or 26B Gemma 4 model of the *same family and tokenizer* as the day brain. On-policy distillation is ~10x cheaper than reinforcement learning at 8B and repairs fine-tuning damage [DEMONSTRATED: Qwen3 report; Thinking Machines]. The teacher's prefill cost on the box is affordable (3.6). The licence is clean (Apache 2.0 both ends). Mainstream assistants either run in the cloud or do not train at all; nobody uses a home device's idle night to distil a bigger local model into the live one. The realistic first target is not "be smarter" but **narrow, measurable skills that today cost prompt tokens** (structured memory extraction, a reply-register rule, refusal-to-act-on-chat). [HYPOTHESIS: P3.]

**O2. Weights as a cache of a forget-clean dataset.** Generalise Zoe's router ledger into a rule for every trained artefact: no example enters training except through a ledger; any forget makes the affected lineage un-servable after the next night's retrain. This turns "forgotten means forever" from a barrier to learning into a protocol for it, and it is also the answer to "surviving a model change": when the base model changes, every adapter is re-derived from the same ledgered dataset on the new base (ADR-2, ADR-7). [DEMONSTRATED in part: Zoe's struggle ledger; SISA.]

**O3. Tiny task models, not big personal models, are where household data pays.** The data arithmetic (3.7) says a household produces enough labelled signal for heads and small classifiers, not for language models. Zoe's own history agrees: the largest measured quality jump in the repository is a 270M fine-tune (33% to 90%) [REPO]. The next candidates are an end-of-turn model fine-tuned on *public* turn-taking data plus synthetic pauses (P4: Smart Turn is BSD-2 with open data and script), and should-I-speak and memory-retire heads. Mainstream projects keep scaling the main model; this lane argues the opposite allocation.

**O4. Activated adapters ("intrinsics") on the brain instead of more router stages.** aLoRA reuses the conversation's key/value cache, and Zoe's pinned llama.cpp build already keeps the cache for aLoRA while clearing it for an ordinary LoRA change [DEMONSTRATED: arXiv 2504.12397; llama.cpp b13004 server-context.cpp 1945-1961]. A retire-or-store memory decision, for instance, is today a second router call with a logit-gap guard [REPO: docs/knowledge/router-promotion-2026-12.md:50-70]; an intrinsic on the brain would judge it with the whole conversation in view. [HYPOTHESIS: P5.]

### 5.4 Challenging a conventional approach

**Convention: "a personal AI should fine-tune on your data."** The evidence says that for a household it should mostly not. (a) Volume: 1-6M tokens a year said to the assistant, ~50 labelled failures a year (3.7). (b) LoRA learns little from small data [DEMONSTRATED: Biderman et al.], and what it does learn from single occurrences can be extracted verbatim [DEMONSTRATED: Carlini et al.]. (c) Every weight trained on a person's words is a store that "forgotten means forever" must reach (3.9). The defensible use of household data in weights is *routing, format and turn-taking*, learned from synthetic or teacher-generated data that the household's failures only *point at*. Facts, preferences and relationships belong in memory, which can be read, corrected and erased.

### 5.5 Challenging one of Zoe's own assumptions

**Assumption: "fine-tuning is off the table for the locked Gemma rock"** [REPO: docs/research/person-likeness-2026-10-09.md:431]. An adapter loaded with `--lora` does not change the rock's weights file; it is a separate, removable file applied at serve time. What the rock rule protects (one known, measured brain) is better protected by requiring any adapter to pass the same voice replay gate. There are, however, two real technical costs that the earlier report did not name, both visible in the pinned llama.cpp source:

1. **Prompt-cache loss.** Changing the active LoRA set clears the slot's cache unless every adapter is an aLoRA (server-context.cpp 1945-1957, b13004). Zoe's speed depends heavily on prefix-cache reuse [REPO: docs/knowledge/ram-audit-voice-2026-11.md:36-47]; per-person or per-request ordinary adapters would throw that away.
2. **MTP drafter mismatch.** The adapter is applied to the target context only (`common_set_adapter_lora(ctx_tgt, ...)`, server-context.cpp line 3615, b13004), while the MTP drafter reads the target's hidden state and was trained against the un-adapted trunk [REPO: docs/knowledge/mtp-draft-vocab-trim-2026-10-10.md:19-21]. Correctness is unaffected (the target verifies every drafted token [REPO: same file, lines 22-26]), but acceptance (~55% today) may fall and decode speed with it [HYPOTHESIS: P2 measures acceptance with and without an adapter].

So the honest restatement is: "adapters on the rock are allowed in principle, and are blocked today by forget coverage, MTP acceptance and prefix-cache cost, each of which is measurable."

**A second assumption worth challenging: that real traffic is the best training signal for the router.** At ~50 labelled failures a year, real traffic is too slow to train on and too small to evaluate on. Real failures are most valuable as *pointers*: each one names a sibling confusion, and a licence-clean teacher (the night 26B) can write a hundred correct, varied, synthetic examples around it without the household's words ever entering weights (P1). That also removes most of the forget burden.

---

## 6. Classification of proposals

| id | proposal | class | horizon | depends on | evidence label |
|---|---|---|---|---|---|
| N1 | Close the forget gap before `ZOE_ROUTER_SELFTRAIN` is ever turned on: give `router_selftrain.py` the struggle ledger's tombstones and `needs_retrain`, list mined candidate files and every trained generation in the forget inventory, and add a row type "weights / adapters / heads trained on household words" | IMPLEMENT NOW | 1 | lane 2 (unlearning policy) | [REPO: 5.1 items 1-2] |
| N2 | One provenance manifest per served model (sha256 of weights, tokenizer/template hash, quant recipe, llama.cpp commit, adapter sha, data-manifest hash, licence), checked by a test | IMPLEMENT NOW | 1 | none | [REPO: 3.10] |
| N3 | Ratchet on a paired comparison over the 1,000-case set, report 95% intervals; keep the 81-case corpus as a no-regression guard; no promotion on ties within noise | IMPLEMENT NOW | 1 | none | [REPO: 5.1 item 4; arithmetic] |
| N4 | A model licence register (every family in use) and a written rule: no model trained from Zoe+ consumer cloud outputs | IMPLEMENT NOW | 1 | Zoe+ rules | [DEMONSTRATED: 2.12] |
| N5 | Audit the 71 committed "real misroutes"; move real utterances out of git into an on-box ledgered store | IMPLEMENT NOW | 1 | N1 | [REPO: 5.1 item 3] |
| P1 | Night-teacher synthetic data for the router: the 26B writes sibling-discriminating examples around each real failure; household words never enter weights | PROTOTYPE | 1 | 26B profile on; N3 | [HYPOTHESIS] |
| P2 | E4B adapter feasibility on the box: memory, time, quantisation mismatch, MTP acceptance and prompt-cache effects, on public data | PROTOTYPE | 1 | night window or GPU window | [HYPOTHESIS] |
| P3 | Sleep-consolidation distillation: on-policy 26B to E4B adapter for one narrow skill now done by prompt | PROTOTYPE | 1-3 | P2, N1, N2 | [DEMONSTRATED elsewhere; HYPOTHESIS here] |
| P4 | Smart Turn fine-tune on public data + synthetic pauses voiced by Kokoro stock voices | PROTOTYPE | 1 | existing offline harness | [DEMONSTRATED: open data and script; HYPOTHESIS here] |
| P5 | An aLoRA "intrinsic" on the brain for one classification (memory retire vs store) versus the current router guard | PROTOTYPE | 1-3 | P2 | [DEMONSTRATED: aLoRA; HYPOTHESIS here] |
| L1 | A native speech-to-speech, full-duplex brain (Moshi / Omni class) | LONG-TERM | 5-10 | owner rock decision; lane 8 hardware (≥24 GB class); ambient-capture rule | [SPECULATIVE] |
| L2 | Hybrid state-space/attention successor brain for long household context | LONG-TERM | 3-5 | a licence-clean hybrid of quality ≥ E4B; llama.cpp support | [SPECULATIVE; DEMONSTRATED counter-evidence on copying] |
| L3 | Recurrent-depth / adaptive-compute brain | LONG-TERM | 3-5 | production-grade open model + runtime | [SPECULATIVE] |
| L4 | Diffusion language model for low-latency replies | LONG-TERM | 5+ | small, tool-capable, licence-clean diffusion model with llama.cpp-class runtime | [SPECULATIVE] |
| L5 | Tiny recursive reasoners (HRM/TRM) for household constraint problems | LONG-TERM | 5-10 | a problem a classical solver cannot do | [SPECULATIVE; DEMONSTRATED limits] |
| L6 | Per-person adapters on the brain | LONG-TERM | 3 | N1, P2, P5 (cache cost), lane 3 | [HYPOTHESIS] |
| L7 | Model-change survival: re-derive every adapter and head from the ledgered dataset on a new base, gated by the same frozen evaluations | LONG-TERM (design now, ADR-7) | 3-10 | N1, N2 | [HYPOTHESIS] |
| L8 | Native low-bit (ternary) models on the box | LONG-TERM | 3-5 | Jetson kernels; quality parity at ≥4B | [SPECULATIVE] |
| X1 | Pretrain a personal language model from scratch on household data | REJECTED | never | - | [DEMONSTRATED: 3.7 arithmetic] |
| X2 | Distil from a Zoe+ consumer cloud subscription | REJECTED | while terms stand | - | [DEMONSTRATED: 2.12] |

---

## 7. Experiment specifications

All experiments live under `labs/`, use public or synthetic data only, never household data, never run beside the live brain, and obey the night gate (`night_busy.sh voice|deploy|test` and the measured night window [REPO: AGENTS.md "Landings keep clear of the night window"]). None changes a live service. Each records the provenance tuple of N2.

### P1. Night-teacher synthetic data for the router (`labs/router-teacher-data/`)

- **Hypothesis H1:** Router stage-2 trained with sibling-discriminating examples written by the Gemma 4 26B-A4B night model beats the incumbent trained with E4B paraphrases, on a held-out set written by neither.
- **Null H0:** no difference beyond the paired noise band.
- **Setup:** base `unsloth/functiongemma-270m-it` (pin sha256); `labs/functiongemma-finetune/train_lora.py --variant functok` unchanged; teacher = the 26B QAT UD-Q4_K_XL GGUF already on the box (pin sha256) served by the pinned b13004 build on a lab port, inside a GPU window opened by `scripts/maintenance/gpu_train_window.py`; tool map = the one the incumbent uses.
- **Data:** (a) failure *descriptions*, not utterances: for each sibling pair in the error attribution table of `labs/router-90-campaign/README.md`, a one-line description ("set_timer confused with add_calendar_event"). (b) The 26B generates 100 varied utterances per pair with the gold tool and arguments, constrained by a JSON schema; arguments must be verbatim substrings, as in the existing paraphrase filter. (c) **Evaluation set written by a third source:** hand-written templates by a human or a different model family (Apache-licensed Qwen3, used offline), 1,000 cases, frozen before training.
- **Procedure:** 1. Freeze the evaluation set and its hash. 2. Generate teacher data; drop any row whose normalised text appears in either evaluation set (reuse the held-out guard). 3. Train arm A (incumbent recipe + E4B paraphrases, same row count) and arm B (incumbent recipe + 26B rows), same seed set {1,2,3}, same steps. 4. Score both and the incumbent on one scratch rig, back-to-back, box quiet (reuse the rig-validity check). 5. Repeat scoring twice to estimate rig noise.
- **Metrics:** tool accuracy; chat false-positive rate; paired difference Δ = acc_B − acc_A per seed; McNemar test on discordant pairs; p50 latency.
- **Thresholds (fixed now):** PASS if mean Δ ≥ +2.0 points with McNemar p < 0.05 on all three seeds' pooled discordant pairs, chat false positives = 0, p50 < 600 ms. FAIL if |Δ| < 1.0. KILL if the 26B rows raise chat false positives above 0 or if more than 5% of generated rows fail the verbatim-argument filter (teacher unreliable).
- **Cost:** generation ~2 h of 26B decode at ~4 tok/s (10,000 rows x ~15 tokens ≈ 150k tokens ≈ 10 h: therefore generate across 3 nights, or cap at 3,000 rows); training 2 arms x 3 seeds x ~33 min ≈ 3.3 h GPU; memory ≤ the existing router round.
- **Independent reviewer must:** re-derive the evaluation-set hash; re-run scoring of the three GGUFs; check no evaluation text appears in training data.
- **Would change the roadmap:** PASS makes the night teacher the default data source for router retrains and downgrades shadow-log text mining (lower forget burden). FAIL keeps the current recipe.

### P2. E4B adapter feasibility (`labs/brain-adapter-feasibility/`)

- **Hypothesis H2:** A rank-16 LoRA on Gemma 4 E4B can be trained inside a ≤ 60-minute stopped-stack window within 9 GB peak, and served by llama.cpp b13004 with MTP decode speed within 5% of no adapter.
- **Null H0:** it does not fit, or it fits but MTP decode drops by more than 5% or prefix-cache reuse is lost.
- **Setup:** base = weights dequantised from the served E4B GGUF (pin sha256) into bf16 for the frozen trunk; PEFT version pinned; plain PyTorch on the Jetson GPU; chunked cross-entropy (window ≤ 128 positions) as in `labs/functiongemma-finetune`; GPU window via `scripts/maintenance/gpu_train_window.py`. Second arm: same adapter trained against an NF4 base if a working ARM64 4-bit library exists (record if not).
- **Data:** a public instruction dataset slice with a narrow, scoreable format (for example 1,000 rows rewritten by the night 12B into a fixed JSON schema); no household text.
- **Procedure:** 1. Record MemAvailable after stops. 2. Train 300 steps, recording peak RSS, peak CUDA allocation, largest single allocation, tokens/s. 3. Export adapter to GGUF with the pinned llama.cpp converter. 4. On a lab port, with the MTP drafter, run the repository's spec bench prompts three ways: no adapter, `--lora` scale 1, `--lora-init-without-apply` with scale 0; record decode tok/s, drafted and accepted counts, and prompt-cache hit tokens for a two-turn conversation where turn 2 changes the adapter. 5. Score format accuracy on 200 held-out rows against the bf16-trained and GGUF-served adapter (quantisation-mismatch measurement).
- **Metrics:** peak memory; training tokens/s; acceptance = accepted / drafted; decode tok/s ratio adapter/no-adapter; cached tokens reused on turn 2; format accuracy served vs trained.
- **Thresholds:** PASS if peak ≤ 9 GB, ≥ 20 training tokens/s, decode ratio ≥ 0.95, format accuracy served ≥ trained − 2 points. KILL if any run drives MemAvailable below 700 MB (the repository's floor) or any NvMap error occurs twice.
- **Cost:** ~3 windows of 60-90 minutes; no live impact outside the windows.
- **Reviewer must:** re-run step 4 on the published adapter; recompute acceptance from server counters.
- **Would change the roadmap:** PASS opens P3 and P5; a decode ratio < 0.95 makes "adapter on the voice path" contingent on retraining the MTP drafter too (a lane 7 question); a lost prefix cache makes ordinary LoRA unacceptable on the voice path and aLoRA the only form.

### P3. Sleep-consolidation distillation (`labs/night-distill/`)

- **Hypothesis H3:** On-policy distillation from the 26B into an E4B LoRA improves one narrow prompted skill on its frozen evaluation without regressing the general bars.
- **Null H0:** no gain beyond noise, or collateral regression.
- **Skill choice:** one that already has a frozen scorer in the repository, so the judge is not new; candidates are the manner cells scored by `scripts/perf/manner_block_ab.py` (held-out split) [REPO: docs/knowledge/self-improver.md:24-25] or memory-extraction format. Choose before the run and record.
- **Data:** synthetic prompts only (generated by the 12B from public topic lists); student samples from E4B; teacher scores via prefill log-probabilities.
- **Procedure:** 1. Baseline the skill and the collateral bars (`scripts/perf/bar_reliability.py` aggregate) with no adapter. 2. Daytime idle, lab port: E4B generates 4 samples per prompt for 500 prompts. 3. Night: 26B scores the samples (log p_T of each sampled token). 4. GPU window: train the adapter on reverse-KL advantages (P2 recipe). 5. Re-score skill and collateral bars with adapter, same rig.
- **Metrics:** skill pass^k as defined by the existing rig; collateral damage by `bar_reliability.py compare`; decode ratio as in P2.
- **Thresholds:** PASS if skill improves by the rig's own significance rule and collateral damage is zero; KILL on any collateral failure or decode ratio < 0.95.
- **Cost:** 2-3 nights; memory within P2's envelope.
- **Reviewer must:** re-score with the published adapter; confirm no household data in any input (inputs are generated from public topic lists, logged with hashes).
- **Would change the roadmap:** PASS makes "move a prompt rule into an adapter" a standard option and frees prompt tokens; it does not authorise serving until N1 and the voice replay gate are satisfied.

### P4. Smart Turn fine-tune on public and synthetic data (`labs/smart-turn-tune/`)

- **Hypothesis H4:** Fine-tuning Smart Turn v3.2 on its public training set plus synthetic mid-utterance pauses (rendered with Kokoro's stock voices) reduces early cut-offs at equal lag.
- **Null H0:** no change in the cut-off rate at the lag the live tail achieves.
- **Setup:** pipecat-ai/smart-turn training script and the public datasets `smart-turn-data-v3.2-train` / `-test` (pin revisions); BSD-2-Clause; train in a GPU window; export ONNX int8; parity checked against `services/zoe-data/voice_turn.py`'s numpy features.
- **Data:** public set + synthetic: Kokoro stock voices reading public-domain sentences with inserted 0.6-2.0 s pauses at clause boundaries (label incomplete) and after full sentences (label complete). No voice cloning, no household audio.
- **Procedure:** train; evaluate on the public test set; then hand the model to the repository's existing offline harness (`scripts/perf/smart_turn_offline_eval.py`), whose acceptance run on the owner's corpus is the existing gate and is run by the owner's existing process, not by this experiment.
- **Thresholds:** public test accuracy ≥ stock; in the existing harness the pass rule already written in `docs/knowledge/smart-turn-offline-eval-2026-11-04.md` (≥ 90% correct end-of-turn and ≥ 300 ms shorter median tail, without more cut-offs than the live tail).
- **Cost:** model is ~8M parameters; hours, not nights.
- **Would change the roadmap:** a PASS would be the first evidence that a tiny task model trained without household data fixes a Samantha-bar gap.

### P5. An activated-adapter intrinsic for memory retire versus store (`labs/brain-intrinsic/`)

- **Hypothesis H5:** An aLoRA on E4B that answers "retire / store / neither" after the conversation is more accurate than the router's retire guard on synthetic multi-turn cases, at under 150 ms added latency with the conversation's cache reused.
- **Null H0:** not more accurate, or cache not reused.
- **Setup:** P2 base; aLoRA training via PEFT (pin version); serving with llama.cpp b13004 aLoRA support.
- **Data:** synthetic multi-turn dialogues written by the 26B where a later turn corrects or retires an earlier fact; frozen test set written by a different model family.
- **Metrics:** accuracy, false-store rate (a retire acted as store), added latency, cached tokens reused.
- **Thresholds:** PASS if false-store rate is below the router guard's on the same set and cache reuse ≥ 95% of the prior context.
- **Would change the roadmap:** PASS argues for moving judgement-shaped decisions from extra router stages to brain intrinsics.

---

## 8. Architecture decisions

**ADR-1. Adapt; never pretrain a personal language model.**
Context: household data is 1-6M tokens a year spoken to Zoe (3.7); modern small models train on 6-36T. Decision: Zoe's language ability always comes from a foundation model; household-specific learning is confined to adapters, heads and tiny task models. Rejected: from-scratch personal LM (data short by 6 orders of magnitude); continued pretraining on household text (memorisation, forget cost, LoRA learns little from it). Consequences: the foundation model's licence and lifecycle matter more than any training recipe. Reverse if: a credible method shows a useful conversational model trained on ≤ 10^8 tokens.

**ADR-2. Trained weights are a cache of a ledgered, forget-clean dataset.**
Context: weights cannot unlearn in place; Zoe's struggle ledger already implements lineage retraining (3.9). Decision: every trained artefact that served a household (router generations, heads, any future adapter) must have a training ledger (ids and hashes, no words), tombstones, and a `needs_retrain` flag; nothing that learned a forgotten example serves past the next night's retrain. Rejected: approximate unlearning as the guarantee (lane 2); "words never enter weights" as the only rule (too restrictive for routing). Consequences: N1 before any loop is switched on; training time must fit a nightly retrain. Reverse if: a verified unlearning method with a certificate becomes practical (lane 2).

**ADR-3. Facts live in memory, not in weights.**
Context: single-occurrence memorisation is extractable (Carlini); LoRA learns little from small data (Biderman). Decision: weights learn routing, format, turn-taking and register; facts, preferences and relationships stay in the memory system. Consequence: training data for adapters is synthetic or teacher-written; household failures are pointers, not training text, wherever possible.

**ADR-4. Teachers must be licence-clean and local.**
Context: Gemma 4 is Apache 2.0; consumer Claude terms forbid training models on outputs; OpenAI forbids competing models. Decision: the night models are the only teachers; Zoe+ outputs never enter any training set. Reverse if: the household supplies an API agreement that permits it and the owner decides so.

**ADR-5. Training runs only in a stopped-stack window.**
Context: the box has 0.7-2.1 GB free with the voice stack up and ~12.6 GB after stops; earlier on-box training swap-thrashed the box [REPO: labs/functiongemma-finetune/README.md:23-27]. Decision: all training uses `scripts/maintenance/gpu_train_window.py` or the night window, never beside the live brain. Reverse if: hardware with dedicated training memory (lane 8).

**ADR-6. Any brain adapter must be measured for MTP acceptance and prompt-cache cost before voice use; only activated adapters may switch mid-conversation.**
Context: section 5.5. Decision: an ordinary LoRA, if ever served, is global and fixed for the process; per-request switching is limited to aLoRA. Reverse if: P2 shows ordinary switching costs nothing measurable.

**ADR-7. Design for the base model to change.**
Context: over 3-10 years the rocks will change. Decision: the durable assets are (a) the ledgered datasets, (b) the frozen evaluations and replay corpora, (c) the contracts (tool grammar, overlay files); every adapter and head is rebuilt per base and re-gated. Consequence: N2's manifest records which base an artefact belongs to; an adapter never loads against another base's hash.

**Open (not decided by this evidence):** per-person adapters (L6); whether to use the E4B's native audio input; whether a native speech-to-speech brain (L1) is ever compatible with the no-ambient-capture rule.

---

## 9. Hardware

**Present box (Jetson Orin NX 16 GB, 102.4 GB/s [DEMONSTRATED: NVIDIA]):**
- Possible: router (270M) LoRA rounds of ~33 min [REPO]; tiny task models (8M Smart Turn) in minutes; E4B LoRA of a few hundred examples per hour, only in a stopped-stack window [HYPOTHESIS: P2]; 26B as teacher by prefill scoring [REPO speeds; HYPOTHESIS for the 26B].
- Not possible: full fine-tuning of anything ≥ 1B; QLoRA of the 12B or 26B (12B: 11.95B x ~0.53 B ≈ 6.3 GB 4-bit weights plus ~3 GB training overheads, against a box that fails single allocations above ~6.6 GB and has ~12.6 GB total after stops; borderline at best [HYPOTHESIS]); any training beside the voice stack.

**Plausible 3-year box (32-64 GB unified memory; lane 8 owns the choice):**
- E4B LoRA with a bf16 base: 4.5B x 2 bytes ≈ 9 GB + ~3 GB overheads ≈ 12 GB, i.e. without quantisation mismatch, beside a running brain on a 64 GB box.
- QLoRA of the 26B-A4B: 25.2B x ~0.53 B ≈ 13.4 GB + ~4 GB ≈ 17-18 GB: a night job on a 32 GB box.
- Training throughput scales with tensor compute, not bandwidth; no source opened here quantifies the next Jetson generation's training throughput [NOT VERIFIED].

**10-year:** a native speech-to-speech brain of Moshi's 7B class needs ~24 GB unquantised today [DEMONSTRATED: README] and would need to run full-duplex inside opened turns; whether that is desirable is a product decision before it is a hardware one.

---

## 10. Evaluation

- **Judges are frozen and external to the trained model.** Router: frozen corpora with hashes, scored by the production router code on a scratch rig [REPO: docs/knowledge/router-selftrain-loop.md]; adapters: the existing manner and bar rigs (`scripts/perf/manner_block_ab.py`, `scripts/perf/bar_reliability.py`) with held-out splits; voice: the replay gate on the owner's corpus [REPO: AGENTS.md "Replay-gate every voice change"].
- **The teacher never writes the test.** Any experiment that uses the 26B to write training data uses a test written by a human or a different model family (P1, P3, P5). The held-out guard (normalised-text exclusion) runs on every training set [REPO: docs/knowledge/router-selftrain-loop.md:137].
- **Report intervals, decide on paired tests.** Every accuracy is published with its n and 95% interval; promotions use paired tests on ≥ 1,000 cases (N3).
- **What cannot be self-reported:** a model's own confidence, a model's grading of its own outputs, and any severity a model assigns to its own failures (consistent with AGENTS.md "no AI-assigned severity as a gate input").
- **Forget-cleanliness is a gate, not a metric:** a candidate is promotable only if its ledger shows no tombstoned example (the struggle loop's gate (d) [REPO: docs/architecture/struggle-detector.md:263]).

---

## 11. Risks

| risk | likelihood | impact | mitigation | tripwire that stops the work |
|---|---|---|---|---|
| Household words in weights outlive a forget | high if self-train is switched on today (5.1) | breaks "forgotten means forever" | N1; ADR-2; prefer teacher data (P1) | any trained artefact without a ledger found serving |
| Memorised personal text extractable from an adapter | medium | privacy breach, especially of children | ADR-3; synthetic data; no adapters trained on household text before N1 | any verbatim household string reproduced by a canary probe |
| Children's speech in training sets | medium | heightened duty of care | exclude guest/child-tagged turns from any training ledger unless the owner decides otherwise; teacher-written data only | a child-tagged example appears in a ledger |
| Adapter shifts tone or safety behaviour (emotional safety note) | medium | harm in vulnerable conversations | collateral bars + replay gate; adapters only for narrow skills | any collateral failure in P3 |
| Training destabilises the live box | medium | voice outage | ADR-5; memory floors (700 MB); existing guards in `gpu_train_window.py` | MemAvailable < 700 MB or two NvMap errors |
| Evaluation contamination by the teacher | medium | false promotions | teacher never writes tests; held-out guard | a test case found in any training set |
| Licence breach by distillation from cloud | low once N4 exists | legal | ADR-4 | any Zoe+ output in a training manifest |
| Lock-in to one base model's adapters | high over 3-10 years | rework on every model change | ADR-7: datasets and evals are the asset | an adapter loaded against a different base hash |
| Cost of night time | medium | other night jobs squeezed | training only when the window has spare time (the router stage already skips under 49 min [REPO]) | night jobs failing their caps because of training |
| Authority boundary | low | a trained router could route around the kernel | routers only choose tools; the kernel still authorises consequential actions (lane owning the kernel) | any trained component gaining a path that skips the kernel's authorisation |

---

## 12. How to challenge this report

**Weakest claim 1: "E4B LoRA runs at ~25-30 training tokens/s on the box (~100k tokens/hour)."** It is an extrapolation from one 270M measurement whose compute is dominated by the vocabulary head. Falsified by P2 step 2. If the real figure is 5x lower, P3 does not fit a night and the "sleep consolidation" opportunity moves to the 3-year box.

**Weakest claim 2: "An adapter will lower MTP acceptance."** It rests on the drafter reading an adapted hidden state it was not trained on (source facts verified), but the size of the effect is unmeasured and could be negligible for a small-rank adapter. Falsified by P2 step 4 showing acceptance within noise.

**Weakest claim 3: "Teacher-written data beats real-traffic data for the router."** Distillation evidence comes from reasoning tasks at 8B, not from 270M tool routing; real traffic may carry phrasing a teacher never invents. Falsified by P1 failing (|Δ| < 1 point) or by real-traffic rounds (once N1 makes them safe) beating it.

**What to check first if you distrust this report:** (1) grep `scripts/maintenance/router_selftrain.py` for any forget/tombstone/ledger handling (this report says there is none); (2) open llama.cpp b13004 `tools/server/server-context.cpp` around lines 1945-1961 and 3615 to confirm the cache-clearing and target-only adapter claims; (3) re-derive the Wilson interval for 73/81.

---

## 13. Open questions for the owner (product choices only)

1. Should Zoe ever learn from what the household says to her in a way that changes her model (not just her memory), if a forget by anyone means that learning is rebuilt overnight without their words? Or should her model only ever learn from examples Zoe writes herself?
2. The attached cloud AI (Zoe+) may not be used to teach the local Zoe under the consumer terms. Is "the local Zoe only ever learns from local models" acceptable as a permanent rule?
3. Would you trade some night-window time (for example 30-60 minutes a night) for Zoe practising and improving a skill, if it means some other night job runs less often?
4. Should children's and guests' conversations ever be used, even indirectly, to improve how Zoe routes requests, or be excluded entirely?

---

## 14. Sources (all opened 2026-12-21 unless marked)

Outside sources:
- Gemma 4 E4B model card (licence, sizes, audio, architecture): https://huggingface.co/google/gemma-4-E4B-it
- Gemma 4 launch blog (date 2 Apr 2026, via search result): https://blog.google/innovation-and-ai/technology/developers-tools/gemma-4/ (seen in search results; not opened)
- FunctionGemma 270M model card: https://huggingface.co/google/functiongemma-270m-it
- Gemma 3n documentation: https://gemma.ai/models/gemma-3n/
- Gemma 3 QAT blog (2025-04-18, via search summary): https://developers.googleblog.com/en/gemma-3-quantized-aware-trained-state-of-the-art-ai-to-consumer-gpus/
- Dettmers et al., QLoRA, arXiv 2305.14314: https://arxiv.org/abs/2305.14314
- Hu et al., LoRA, arXiv 2106.09685: https://arxiv.org/abs/2106.09685
- Biderman et al., LoRA Learns Less and Forgets Less, TMLR 2024, arXiv 2405.09673: https://arxiv.org/abs/2405.09673
- Lester et al., Prompt Tuning, EMNLP 2021, arXiv 2104.08691: https://arxiv.org/abs/2104.08691
- Greenewald et al., Activated LoRA, arXiv 2504.12397: https://arxiv.org/abs/2504.12397
- Charakorn et al., Text-to-LoRA, ICML 2025, arXiv 2506.06105: https://arxiv.org/abs/2506.06105
- Hinton, Vinyals, Dean, Distilling the Knowledge in a Neural Network, arXiv 1503.02531: https://arxiv.org/abs/1503.02531
- Agarwal et al., On-Policy Distillation (GKD), ICLR 2024, arXiv 2306.13649: https://arxiv.org/abs/2306.13649
- Thinking Machines Lab, On-Policy Distillation (27 Oct 2025): https://thinkingmachines.ai/blog/on-policy-distillation/
- Qwen Team, Qwen3 Technical Report, arXiv 2505.09388 (abstract and HTML): https://arxiv.org/abs/2505.09388 , https://arxiv.org/html/2505.09388
- Qwen3-Omni Technical Report, arXiv 2509.17765 (search summary only; not opened): https://arxiv.org/abs/2509.17765
- Liquid AI, LFM2 Technical Report, arXiv 2511.23404: https://arxiv.org/abs/2511.23404
- SmolLM2, arXiv 2502.02737: https://arxiv.org/abs/2502.02737
- Touvron et al., Llama 2, arXiv 2307.09288: https://arxiv.org/abs/2307.09288
- Hoffmann et al., Chinchilla, arXiv 2203.15556: https://arxiv.org/abs/2203.15556
- OLMoE, arXiv 2409.02060: https://arxiv.org/abs/2409.02060
- BitNet b1.58 2B4T, arXiv 2504.12285: https://arxiv.org/abs/2504.12285
- Devvrit et al., MatFormer, arXiv 2310.07707: https://arxiv.org/abs/2310.07707
- Gu and Dao, Mamba, arXiv 2312.00752: https://arxiv.org/abs/2312.00752
- Jelassi et al., Repeat After Me, arXiv 2402.01032: https://arxiv.org/abs/2402.01032
- IBM Granite 4.0 announcement (via search summary): https://www.ibm.com/new/announcements/ibm-granite-4-0-hyper-efficient-high-performance-hybrid-models
- Geiping et al., Recurrent Depth, arXiv 2502.05171: https://arxiv.org/abs/2502.05171
- Wang et al., Hierarchical Reasoning Model, arXiv 2506.21734: https://arxiv.org/abs/2506.21734
- ARC Prize, The Hidden Drivers of HRM's Performance on ARC-AGI (15 Aug 2025): https://arcprize.org/blog/hrm-analysis
- Jolicoeur-Martineau, Tiny Recursive Models, arXiv 2510.04871 (abstract via search summary): https://arxiv.org/abs/2510.04871
- Nie et al., LLaDA, arXiv 2502.09992: https://arxiv.org/abs/2502.09992
- Défossez et al., Moshi, arXiv 2410.00037: https://arxiv.org/abs/2410.00037
- kyutai-labs/moshi README: https://github.com/kyutai-labs/moshi
- Chen and Li, Octopus v2, arXiv 2404.01744: https://arxiv.org/abs/2404.01744
- pipecat-ai/smart-turn README: https://github.com/pipecat-ai/smart-turn
- Shumailov et al., The Curse of Recursion, arXiv 2305.17493: https://arxiv.org/abs/2305.17493 (Nature version not opened: blocked)
- Gerstgrasser et al., Is Model Collapse Inevitable?, arXiv 2404.01413: https://arxiv.org/abs/2404.01413
- Carlini et al., Extracting Training Data from Large Language Models, arXiv 2012.07805: https://arxiv.org/abs/2012.07805
- Bourtoule et al., Machine Unlearning, IEEE S&P 2021, arXiv 1912.03817: https://arxiv.org/abs/1912.03817
- Mehl et al., Are Women Really More Talkative Than Men?, Science 2007 (via search summary, not opened in full): https://news.utexas.edu/2007/07/05/do-women-really-talk-more-than-men-research-refutes-popular-beliefs
- NVIDIA Jetson Orin specifications (102.4 GB/s for Orin NX 16 GB, via search summary): https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/
- Anthropic Consumer Terms of Service (effective 8 Oct 2025): https://www.anthropic.com/legal/consumer-terms
- OpenAI Terms of Use (effective 1 Jan 2026): https://openai.com/policies/row-terms-of-use/
- llama.cpp tag b13004, read from a local checkout of that tag: `tools/server/README.md` (LoRA options, `/lora-adapters`, per-request `lora`), `tools/server/server-context.cpp` (lines 1945-1961, 3615), `examples/training/README.md`.

Repository sources (read 2026-12-21): docs/VISION.md; docs/CANONICAL.md; docs/IDEAS.md; docs/knowledge/night-window.md; docs/knowledge/router-selftrain-loop.md; docs/knowledge/router-promotion-2026-12.md; docs/knowledge/forget-reach.md; docs/knowledge/mtp-draft-vocab-trim-2026-10-10.md; docs/knowledge/brain-flags-tuning-2026-09.md; docs/knowledge/ram-audit-voice-2026-11.md; docs/knowledge/voice-pipeline.md; docs/knowledge/smart-turn-offline-eval-2026-11-04.md; docs/knowledge/self-improver.md; docs/knowledge/zoe-plus-rules.md; docs/architecture/struggle-detector.md; docs/research/person-likeness-2026-10-09.md; docs/research/architecture-deep-dive-2026-10-18/lane-C-brain-ops-roadmap.md; labs/functiongemma-finetune/README.md; labs/router-90-campaign/README.md; labs/router-selftrain/README.md and mine_candidates.py; labs/setfit-router/README.md; scripts/maintenance/router_selftrain.py; services/zoe-data/router_retrain_ledger.py; services/zoe-data/flag_registry.py.

**Not finished in this lane:** Gemma 4 E4B's hidden width and whether it is MatFormer-nested (both affect 3.3 and 2.4); the licences of Moonshine, Kokoro and bge-small; whether an ARM64 4-bit training library runs on this JetPack; the 26B's prefill speed on the box; whether llama.cpp b13004 returns log-probabilities for forced tokens (needed for P3); the content audit of the 71 committed misroutes. Each is named where it matters above.
