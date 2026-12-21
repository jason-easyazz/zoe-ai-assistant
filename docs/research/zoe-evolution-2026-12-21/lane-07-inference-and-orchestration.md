---
type: research-evidence
title: "Lane 7: efficient inference and specialist model orchestration"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: Where the seconds and the gigabytes go on Zoe's single 16 GB shared-memory box, what the literature says can still be won, how Zoe should orchestrate a router, a brain, a night model and an optional household cloud model, and which of these are to implement now, prototype, or leave as research.
---

# Lane 7: efficient inference and specialist model orchestration

Evidence labels used throughout: [DEMONSTRATED: who, where, source], [REPO: path:line], [HYPOTHESIS], [SPECULATIVE], [NOT VERIFIED].
"Opened" for an external source means the page or abstract was fetched and read on 2026-12-21; "abstract via search" means
only a search engine's rendering of the abstract was read, and the number is quoted from that rendering.
Every path is relative to the repository root. All Zoe numbers come from records in the repository; nothing was measured
for this report (the brief forbids running anything on the box).

---

## 1. Question and scope

**The question.** On one Jetson Orin NX 16 GB, whose CPU and GPU share one pool of LPDDR5 memory, what limits the speed
and the intelligence of Zoe's models today, what of that can still be won on this hardware, and how should Zoe divide work
between several models (a two-stage tool router, the Gemma 4 E4B brain, a bigger night model, and an optional
household-owned cloud model, "Zoe+") so that each turn gets the cheapest model that is good enough, and an escalation is
provably worth what it costs?

**In scope.** Inference mechanisms (quantisation, KV cache, prefix caching, speculative and multi-token decoding, early
exit, mixture-of-experts offload, memory mapping, batching, constrained decoding, context compression, attention kernels,
runtime choice); the end-to-end latency budget of a voice turn; routing, cascades and escalation; co-residency of models
under a memory ceiling; scheduling of background thinking around the live assistant; the memory and throughput arithmetic
of the present box.

**Left to other lanes.** Which hardware to buy (lane 8; this report only states what needs more memory or bandwidth).
Memory and forgetting architecture, continual learning into weights, self-improvement governance, voice persona and
turn-taking social design, and safety of children are other lanes; this report touches them only where an inference
decision creates a new copy of a person's data or changes what a model can be asked to do.

**Fixed constraints honoured.** The live models are rocks: Gemma 4 E4B-QAT with its MTP drafter as the brain, Moonshine v2
Medium for speech-to-text, Kokoro for speech, and the two-stage router's architecture
[REPO: docs/CANONICAL.md:17-68]. The engine build and flags may change; the rock may not
[REPO: docs/CANONICAL.md:117-118]. Nothing below proposes swapping a rock as a present-day action.

---

## 2. State of the art

Each idea: the problem it solves, how it works, what it costs, who showed it and at what scale, and how it bears on a
single-user box with shared memory.

### 2.1 Quantisation and quantisation-aware training

- **Problem.** Decoding one token reads every active weight once; at batch size 1 decode speed is close to
  `memory bandwidth / bytes of active weights`. Fewer bits per weight means fewer bytes read and less memory held.
- **Mechanism.** Post-training quantisation (GPTQ, AWQ, llama.cpp's k-quants) rounds trained weights into 4- to 8-bit
  blocks with per-block scales. Quantisation-aware training (QAT) continues training while simulating the low-precision
  forward pass, so the model learns weights that survive rounding.
- **Evidence.** Google's Gemma 3 QAT models: about 5,000 QAT steps with the full-precision model's probabilities as
  targets "reduce the perplexity drop by 54%" when quantising to Q4_0, and the 27B's weight footprint falls from 54 GB
  (BF16) to 14.1 GB (int4) [DEMONSTRATED: Google, llama.cpp perplexity evaluation, Gemma 3 QAT blog, abstract via search].
  Zoe already runs the QAT checkpoint of Gemma 4 E4B in Unsloth's UD-Q4_K_XL GGUF [REPO: docs/CANONICAL.md:24] and the
  night 12B as QAT Q4_0 [REPO: scripts/night/night_window.py:170].
- **Bearing on Zoe.** This lever is spent. Lower than 4 bits on the brain would be a different checkpoint (a rock change);
  the night model's file choice is already arithmetic-driven [REPO: docs/knowledge/night-window.md:69].

### 2.2 KV-cache quantisation and reuse

- **Problem.** The key/value cache grows with context and, for many models, dominates memory at long context.
- **Mechanism.** Store K and V in 8, 4 or 2 bits. KIVI showed that keys quantise best per channel and values per token,
  keeping a small recent window in full precision, reaching 2 bits with "almost the same quality" and 2.6x less peak
  memory including weights on Llama, Falcon and Mistral [DEMONSTRATED: Liu et al., ICML 2024, arXiv 2402.02750, abstract via search].
- **Bearing on Zoe.** Small, and this is a finding worth stating plainly: on Gemma 4 E4B the KV cache is already tiny
  because 18 of 42 layers borrow another layer's KV and 20 of the remaining 24 are 512-token sliding-window layers
  [REPO: docs/research/brain-slot-isolation-2026-10-29.md:71]. One full 8,192-token slot at q8_0 is 238 MiB even with
  the sliding-window layers sized for the whole context (`--swa-full`) [REPO: same line]. Going to q4_0 would save about
  112 MiB; 2-bit schemes are not in llama.cpp. KV quantisation is not where Zoe's memory goes (section 3.1).

### 2.3 Prompt and prefix caching

- **Problem.** A conversational assistant re-sends a long, mostly identical prompt (instructions, tool definitions,
  history) every turn. Re-computing it ("prefill") costs time proportional to its length.
- **Mechanism.** Keep the KV state of a previous prompt and only compute the new suffix. vLLM's PagedAttention stores KV
  in pages so prefixes can be shared; SGLang's RadixAttention keeps all prompts' KV in a radix tree with LRU eviction and a
  cache-aware scheduler, reporting up to 6.4x throughput over other systems [DEMONSTRATED: Zheng et al., NeurIPS 2024,
  arXiv 2312.07104, abstract via search]. llama.cpp keeps one prompt per slot plus a host-RAM cache of prior prompts
  (`--cache-ram`).
- **Bearing on Zoe.** This is the single largest latency lever on the box, larger than any kernel change (section 3.3).
  Zoe has studied it in unusual depth: the sliding-window layers mean a prompt that leaves the slot comes back from the
  host cache with only its last 512 sliding-window positions, so a later divergence deeper than about 510 tokens forces a
  full re-prefill [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:16].

### 2.4 Speculative and assisted decoding

- **Problem.** At batch 1 the accelerator is idle most of a decode step, waiting for weights from memory.
- **Mechanism.** A cheap drafter proposes k tokens; the target model verifies all k in one forward pass and accepts the
  longest prefix consistent with its own distribution, so the output distribution is unchanged. Leviathan, Kalman and
  Matias report 2-3x on T5-XXL with identical outputs [DEMONSTRATED: ICML 2023, arXiv 2211.17192, abstract via search].
  EAGLE-3 drafts from fused multi-layer features and reports up to 6.5x [DEMONSTRATED: Li et al., NeurIPS 2025, arXiv
  2503.01840, abstract via search]. Speculative cascades (Narasimhan et al., ICLR 2025, arXiv 2405.19261) merge the
  cascade's deferral rule into speculative verification [DEMONSTRATED: Gemma and T5 benchmarks, abstract via search].
- **Strongest work against the fashionable view.** Acceptance collapses with sampling temperature and with domain shift.
  Zoe's own sweep: at temperature 0.7, 55% of drafted tokens were accepted (586 drafted, 320 accepted), falling sharply by
  draft position (150 / 92 / 51 / 27) [REPO: docs/knowledge/brain-flags-tuning-2026-09.md:158-159]; deeper drafts were
  slower [REPO: docs/knowledge/brain-flags-tuning-2026-09.md:20]. A third-party engine on the same board saw acceptance
  fall from 77% greedy to 28-46% with sampling [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:29].

### 2.5 Multi-token prediction heads

- **Mechanism.** The model is trained with extra heads that predict tokens t+2, t+3, ...; at inference those heads are the
  drafter. Google's Gemma 4 MTP drafters (released 2026-05-05, Apache 2.0) reuse the target's activations and share its KV
  cache; for E2B and E4B "a clustering technique in the embedder" attacks the final-logit bottleneck; the headline is "up
  to 3x", with no E4B-specific figure [DEMONSTRATED: Google blog, opened]. For the 26B mixture-of-experts model the post
  says batch 1 is hard ("routing challenges") and that batch sizes of 4 to 8 unlock "up to ~2.2x" locally [same source].
- **Bearing on Zoe.** Live: draft depth 4, confidence floor 0.6 [REPO: scripts/setup/systemd/llama-server.service:156-158].
  On llama.cpp b13004, MTP acceptance 43.2% and decode 23.4 tokens/s [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:31-36].
  A 35-line patch to trim the drafter's output vocabulary to Zoe's 16k most-used tokens projects +4-5% decode, inside the
  noise band, never A/B-tested end to end because the brain windows hit CUDA out-of-memory
  [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:46].

### 2.6 Early exit and layer skipping

- **Mechanism.** Train with layer dropout and an early-exit loss so intermediate layers produce usable predictions; at
  inference exit early on easy tokens, or draft with the first layers and verify with the rest (self-speculation).
  LayerSkip reports 1.34-2.16x depending on task [DEMONSTRATED: Elhoushi et al., ACL 2024, arXiv 2404.16710, abstract via search].
- **Bearing on Zoe.** Requires a model trained for it; Gemma 4 is not, and its MTP drafter already fills the
  self-speculation role. Long-term only.

### 2.7 Mixture-of-experts with experts kept off the accelerator

- **Mechanism.** A mixture-of-experts (MoE) layer routes each token to k of N expert feed-forward blocks, so only "active"
  parameters are read per token. llama.cpp's `--n-cpu-moe N` keeps the expert weights of the first N layers in system memory
  while attention and shared weights sit on the GPU (community guides; flag confirmed in Zoe's own night profile
  [REPO: scripts/night/night_window.py:244]). "LLM in a flash" streams weights from flash storage on demand with windowing
  and row-column bundling, running models up to twice the DRAM size [DEMONSTRATED: Alizadeh et al., ACL 2024,
  arXiv 2312.11514, abstract via search].
- **Gemma 4 26B-A4B facts.** 25.2B total parameters, 3.8B active, 30 layers, 128 experts with 8 active plus 1 shared,
  1,024-token sliding window [DEMONSTRATED: Gemma 4 model card, opened]. The Unsloth UD-Q4_K_XL file is 14.2 GB
  [DEMONSTRATED: Hugging Face file listing, opened].
- **The point that discrete-GPU guides miss.** On a discrete GPU, putting experts "on the CPU" trades scarce video memory for
  slower PCIe-free CPU reads. On a Jetson, CPU and GPU read the **same** LPDDR5, so `--n-cpu-moe` buys nothing in bandwidth.
  What it buys is (a) avoiding a single huge CUDA allocation, which fragmentation refuses on this box
  [REPO: scripts/night/night_window.py:465-466, 773-778], and (b) letting expert pages live in the page cache, where the
  kernel can evict cold ones. Section 3.5 shows that the 26B on this box therefore runs partly from the NVMe drive.

### 2.8 Memory mapping and paging

- **Mechanism.** llama.cpp memory-maps the GGUF file; tensors used on the CPU are served from file pages, which the kernel
  may evict under pressure and re-read later. `mlock` pins them.
- **Zoe evidence.** The router's 278 MB model, unlocked, showed 0 kB resident and 7.7 million refaults, with p50/p90 of
  293/450 ms after short gaps and 427/638 ms after long ones; `--mlock` fixed it
  [REPO: docs/knowledge/two-stage-router-rollout.md:320]. A cold brain restart can fail with NvMap error 12 when the page
  cache is full [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:52-55].
- **Lazy per-layer embeddings.** Gemma 4 E4B has a per-layer embedding table (PLE): each decoder layer gets its own small
  per-token embedding [DEMONSTRATED: Gemma 4 model card, opened]. llama.cpp PR #27794 ("add TENSOR_READ_LAZY", merged
  2026-08-27) reads such tables from the mapping on demand; on an Apple M5 Max with E4B Q4_K_M (4.96 GB file, PLE tensor
  1.94 GB) peak RSS fell from 7.37 to 6.16 GB while decode fell 8-11% (105.8 to 94.2-97.3 tokens/s)
  [DEMONSTRATED: PR author, opened]. Zoe's record says the flag was later renamed `--lazy-mode` and that a follow-up PR
  adds prefetch for Gemma 4 [REPO: docs/research/inference-speech-stack-2026-10-03.md:217-222] [NOT VERIFIED upstream by me].
  No Jetson numbers are published [same record].

### 2.9 Batching and continuous batching

- **Mechanism.** At batch 1 decode is bandwidth-bound; serving B sequences at once reads the weights once per step for all
  B, so aggregate tokens/s rises nearly linearly until compute saturates. Continuous batching admits new sequences at
  token granularity.
- **Bearing on Zoe.** Irrelevant to the single live conversation; highly relevant to the night window, which runs
  independent jobs serially at `--parallel 1` [REPO: docs/knowledge/night-window.md:69]. That setting is justified there by
  a draft-model bug, but the 12B night model has no draft model (section 5).

### 2.10 Grammar-constrained decoding and its cost

- **Mechanism.** At each step, mask tokens the grammar forbids. XGrammar precomputes context-independent tokens and overlaps
  grammar work with GPU work, reporting "near-zero overhead" in end-to-end serving [DEMONSTRATED: Dong et al., MLSys 2025,
  arXiv 2411.15100, abstract via search].
- **Against.** Tam et al. find that format restrictions degrade reasoning, more so the stricter they are, and propose
  answering in free text then converting [DEMONSTRATED: EMNLP 2024 Industry, arXiv 2408.02442, abstract via search].
- **Zoe evidence.** For the router, grammar cost is measured as nil: second-call p50/p95 105/179 ms without grammar and
  106/191 ms with it [REPO: docs/knowledge/router-promotion-2026-12.md:105-106]. The router's job is to pick a tool, not to
  reason, so the Tam et al. penalty does not apply to it. Zoe also found that the served quantised model with grammar acts
  differently from the full-precision simulation [REPO: docs/knowledge/router-promotion-2026-12.md:194-205], which is why
  measuring the served path matters.

### 2.11 Context compression

- **Mechanism.** Drop low-information tokens with a small model (LLMLingua reports up to 20x with a 1.5-point drop on its
  benchmarks) [DEMONSTRATED: Jiang et al., EMNLP 2023, arXiv 2310.05736, abstract via search], or learn compressed "gist"
  tokens.
- **Against, for Zoe specifically.** Compression rewrites the prompt each time, which destroys prefix-cache hits. On a
  workload where the median turn re-prefills only 16 new tokens (section 3.3), compressing the cached part saves nothing
  and turns every hit into a miss. Compression is useful only for the uncached tail (for example a recall block), and only
  at night for long documents.

### 2.12 Attention kernels and runtimes

- **FlashAttention** computes attention in tiles without materialising the score matrix. It is live
  [REPO: scripts/setup/systemd/llama-server.service:170].
- **llama.cpp** (live, b13004): first token 99 ms, decode 23.4 tokens/s, prefill 272 tokens/s on Zoe's prompts, nvmap
  3.26 GB [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:31-40]. Its strength for Zoe is features: GBNF grammars, MTP,
  host prompt cache, per-request sampling, metrics.
- **Little Gemma** (C/CUDA, MIT): Nsight shows llama.cpp's quantised matrix-vector kernel uses only about 45% of the Orin's
  bandwidth, Little Gemma's wide int8 loads 84% [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:26]. Zoe's
  head-to-head: decode +27% with MTP, but first-token time identical and no tools, grammar or HTTP, so rejected as a swap
  [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:42].
- **TensorRT Edge-LLM** (NVIDIA): lists Jetson Orin NX 16 GB as a benchmark platform, Orin rows generally batch 1, INT4
  with externalised weights; its API index includes a Gemma 4 MTP decoder [DEMONSTRATED: NVIDIA docs, opened]; the numbers
  sit in an interactive explorer I could not read [NOT VERIFIED]. Workflow needs an x86 host for ONNX export (search
  rendering of NVIDIA and Seeed guides) [NOT VERIFIED in full].
- **LiteRT-LM** (Google, Apache-2.0): Android, iOS, web, desktop, IoT; GPU and NPU; Gemma 4 E4B with MTP and a speculative
  flag; tool calling via LLGuidance [DEMONSTRATED: GitHub README, opened]. Linux arm64 with CUDA is not mentioned, and
  cross-request prefix caching is not stated [same source].
- **MLC LLM, ExecuTorch, vLLM-class servers.** Forum reports claim MLC decodes faster and prefills slower than llama.cpp on
  other Jetsons [NOT VERIFIED]. vLLM is built for throughput with pre-allocated KV pools, a poor fit for a 16 GB box shared
  with speech models; no Orin NX Gemma 4 measurements were found [NOT VERIFIED]. ExecuTorch targets mobile NPUs [NOT VERIFIED
  on Jetson].

### 2.13 The voice-turn latency research

- **Turn-end detection.** Smart Turn v3: about 8M parameters (Whisper-Tiny encoder plus a classifier), int8 ONNX, 12.6 ms
  on a server CPU, 94.31% English accuracy on its test set [DEMONSTRATED: Daily, 2025-09-11, opened].
- **Speculative response.** PredGen starts generating while the user is still speaking and reports about 2x lower latency
  in simulation [DEMONSTRATED: Li and Grover, arXiv 2506.15556, opened]. Speculative tool execution predicts tool calls
  from partial transcripts on an on-device cascaded agent and cuts median time-to-first-audio from 5.79 to 4.60 s
  [DEMONSTRATED: Jung et al., arXiv 2610.07641, 2026-10-06, opened; hardware not given in the abstract].
- **Full duplex.** Moshi models user and system speech as parallel token streams: 160 ms theoretical, about 200 ms in
  practice on an L4 GPU [DEMONSTRATED: Défossez et al., arXiv 2410.00037, abstract via search]. It replaces the cascade
  (speech-to-text, text model, text-to-speech) with one speech model, which conflicts with Zoe's rocks today.

### 2.14 Routing, cascades and ensembles

- **FrugalGPT** (Chen, Zaharia, Zou, arXiv 2305.05176): prompt adaptation, model approximation and cascades; "up to 98%
  cost reduction" at GPT-4 accuracy, or +4% accuracy at equal cost [DEMONSTRATED: opened]. A learned scorer decides
  whether a cheap answer is good enough.
- **RouteLLM** (Ong et al., arXiv 2406.18665): routers trained on human preference data, "over 2 times" cost reduction in
  some cases without quality loss [DEMONSTRATED: opened].
- **Hybrid LLM** (Ding et al., ICLR 2024, arXiv 2404.14618): predicted query difficulty with a tunable quality threshold,
  "up to 40% fewer calls to the large model" [DEMONSTRATED: Microsoft summary via search].
- **Against ensembles.** Self-MoA (Li, Lin, Xia, Jin, arXiv 2502.00674): ensembling samples of the single best model beats
  mixing different models, +6.6% on AlpacaEval 2.0 and +3.8% on average across MMLU, CRUX and MATH, because mixing weaker
  models lowers average quality [DEMONSTRATED: opened].

### 2.15 Small models and tool calling

- **FunctionGemma** (Gemma 3 270M base, Google): built as a base for specialised function-calling models; fine-tuning on
  Mobile Actions raised accuracy from 58% to 85% [DEMONSTRATED: Google blog, via search].
- **TinyAgent** (Erdogan et al., EMNLP 2024 demos, arXiv 2409.00608): 1.1B and 7B models fine-tuned on a curated
  function-calling set, plus tool retrieval to shorten prompts, reported above GPT-4-Turbo on their task
  [DEMONSTRATED: abstract via search].
- **Zoe evidence, which is stronger than either for its own domain.** The served two-stage router under the `agree`
  policy is right on 98.3% of the turns it acts on (528 of 537, eval_v3) and hands back 46% to the brain
  [REPO: docs/knowledge/router-promotion-2026-12.md:194]; the generalist brain picks the right tool on 55-57% of a 25-ask
  tool benchmark [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:46].

### 2.16 Privacy-filtered escalation to a cloud model

- **PAPILLON** (Li et al., NAACL 2025, arXiv 2410.17127): a trusted local model acts as a proxy that uses the cloud model as
  a tool; best pipeline keeps high quality on 85.5% of queries with 7.5% privacy leakage [DEMONSTRATED: opened]. 7.5% leakage
  is an important warning: an LLM redactor is not a guarantee.

### 2.17 Background thinking

- **Sleep-time compute** (Lin et al., arXiv 2504.13171): pre-compute on the context while idle; about 5x less test-time
  compute at equal accuracy, up to 13-18% higher accuracy, 2.5x lower cost per query when shared; works best when the
  user's query is predictable [DEMONSTRATED: opened]. This is the research name for Zoe's night window and prefix keeper.

---

## 3. Foundations

Only the arithmetic a design decision depends on. All box numbers are cited; derived numbers say how they were derived.

### 3.1 Memory budget of the present box (daytime, voice stack up)

| holder | memory | source |
|---|---|---|
| total usable | about 15.6 GB | [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:30] |
| brain `llama-server` (E4B QAT + MTP), cgroup | about 6.6 GB | [REPO: docs/knowledge/ram-audit-voice-2026-11.md:74] |
| of which CUDA (nvmap) | 3.26 GB | [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:40] |
| model file + drafter | 4.22 GB + 60 MB | [REPO: docs/research/inference-speech-stack-2026-10-03.md:110] |
| Kokoro sidecar (CUDA) | 2.1-2.25 GB plateau | [REPO: docs/knowledge/ram-audit-voice-2026-11.md:82-84] |
| router sidecar (FunctionGemma 270M Q8, CPU) | about 0.6-0.69 GB | [REPO: docs/knowledge/voice-pipeline.md:51]; [REPO: docs/knowledge/ram-audit-nonvoice-2026-11.md:48] |
| zoe-data | 1.0-1.4 GB | [REPO: docs/knowledge/night-window.md:45] |
| MemAvailable while Kokoro serves | 0.7-1.6 GB | [REPO: docs/knowledge/ram-audit-voice-2026-11.md:105] |

The remaining ~4 GB is the operating system, the Flue brain sidecar, the database, the vector store, home automation and
agents; this report does not itemise it.

**What the brain's 6.6 GB is made of** [derived, HYPOTHESIS until checked]. The CUDA side (3.26 GB) is GPU-resident weights
(about 2.7 GB, see 3.2) plus a 238 MiB KV slot plus compute buffers. The file side is 4.22 GB mapped with
`--load-mode mmap+mlock` [REPO: scripts/setup/systemd/llama-server.service:176]. The PLE table (about 1.5 GiB in Zoe's file
[REPO: docs/research/inference-speech-stack-2026-10-03.md:220]) and the token embedding are legitimately CPU-side. The open
question is whether the mlocked file pages of tensors that were already copied into CUDA buffers stay resident. Zoe's
own night window states that with mmap+mlock "the model file is mapped, locked in RAM AND copied into the CUDA buffer, so
loading needs about twice the file size" [REPO: scripts/night/night_window.py:769-771]. If that duplication persists after
load for the 4B, up to about 2.5 GB of the box is dead weight. A read-only check settles it (proposal N4).

### 3.2 Decode speed bound

At batch 1, `tokens/s <= B / W`, where B is memory bandwidth and W the bytes read per token (active weights plus the KV
read for the current context).

- B = 102.4 GB/s for the Orin NX 16 GB (128-bit LPDDR5) [DEMONSTRATED: NVIDIA Jetson module table, via search; also
  REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:49].
- E4B: 4.5B effective parameters (8B with embeddings, the PLE rows are looked up, not multiplied)
  [DEMONSTRATED: Gemma 4 model card, opened]. At about 4.5-5 bits per weight, W is about 2.5-2.8 GB; the CUDA weights
  derived above (~2.7 GB) agree. Ceiling: 102.4 / 2.7 = **about 38 tokens/s**.
- Measured: Little Gemma 38.1 tokens/s greedy on this board [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:17];
  llama.cpp b13004 23.4 tokens/s at temperature 0.7 with MTP [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:34].
- **Conclusion.** Decode headroom on this hardware is at most about 1.6x, and only from kernels (bandwidth utilisation
  45% to ~84%) [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:26]. MTP gains are capped by 43% acceptance at
  temperature 0.7.

**What decode speed buys in first sound.** The first speakable unit is at least 12 characters and, without the clause
lever, is cut at a clause break only after 60 characters [REPO: services/zoe-data/routers/voice_tts.py:1233-1235]. 60
characters is about 13-15 tokens; at 23.4 tokens/s that is 0.56-0.64 s; at 35 tokens/s 0.37-0.43 s. A 1.5x faster decoder
therefore buys about 0.2 s of first sound. Cutting the first unit to the first clause (about 24 characters, 6 tokens)
buys more (about 0.35 s of decode, measured -0.77 s paired on chat turns because the unit also closes sooner)
[REPO: docs/knowledge/first-sound-latency-2026-10-09.md:27, 35].

### 3.3 Prefill and the cache

Fitted over 15,174 live requests: prefill time = 55.9 ms + 1.48 ms per new token; median new tokens per request 16
[REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:43]. Hence:

- cache hit (median): 55.9 + 16 x 1.48 = **about 80 ms**;
- cold miss of the ~3.3k-token prefix: 55.9 + 3,300 x 1.48 = **about 4.9 s** (measured 4.2-5.8 s on cold wakes
  [REPO: services/zoe-data/brain_prefix_keeper.py:3-4]).

The ratio is about 60:1. A 30% faster prefill kernel (b13004 gave 29% on long inputs
[REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:39]) saves 1.4 s on a miss and 25 ms on a hit; keeping the prefix
resident saves 4.8 s. Live state: 85.3% of prompt tokens served from cache, 8.9% of tasks re-prefilling 1,000 tokens or more
[REPO: docs/knowledge/ram-audit-voice-2026-11.md:31-33]; household panel misses 48 in 27 days (26 first-of-day, 22 warm)
[REPO: docs/ROADMAP.md:206].

**Why the misses happen** (the sliding-window constraint). Gemma 4 E4B has a 512-token sliding window and 35 of 42 layers
use it; a prompt evicted to the host cache keeps only the last 512 sliding-window positions, so it can resume only if the
next prompt diverges in its last ~510 tokens [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:16]. Zoe puts the
member's manner block and user-model card into the system prompt **ahead of** the tool block, which put about 520 tokens
after the member-specific divergence point, beyond the resume window, so a guest-identity warm did not help a member's
first turn [REPO: services/zoe-data/zoe_flue_client.py:2683-2690]. Section 5 turns this into a proposal.

### 3.4 KV arithmetic for the brain

From the GGUF metadata [REPO: docs/research/brain-slot-isolation-2026-10-29.md:71]: 24 layers own KV; 4 global layers with
2 KV heads x (512 K + 512 V) = 2,048 elements per token each; 20 sliding-window layers with 2 x (256 + 256) = 1,024 each.

- With `--swa-full` (live): (4 x 2,048 + 20 x 1,024) = 28,672 elements/token x 1.0625 bytes (q8_0) = 30,464 bytes/token;
  8,192 tokens = **238 MiB**.
- Without it: globals 8,192 elements/token x 8,192 tokens x 1.0625 = 68 MiB, plus sliding windows fixed at
  20 x 1,024 x 512 x 1.0625 = 10.6 MiB: **about 79 MiB**. So `--swa-full` costs about 159 MiB. It buys reuse of the
  in-slot prompt at any divergence depth [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:16]. That is worth 159 MiB.
- Disagreement with an earlier repository document: a 2026-12-05 strategy note says "never set" `--swa-full`
  [REPO: docs/strategy/zoe-replicate-muse-abilities-and-optimisation-2026-12-05.md:187]. Its reasoning (KV multiplies at
  high context) is right for long contexts, wrong for 8k on E4B, where the measured slot-reuse benefit dominates. The
  repository contradicts itself and should say which applies when.

### 3.5 The night window's arithmetic

The window chooses the first lever set that fits [REPO: scripts/night/night_window.py:375-401]:

`need = model file + KV + compute 600 + floor 1,200 (+ 700 for job processes)`, all MiB, with
`KV = (8,192 x ctx + 189,000,000) x bytes per element` [REPO: scripts/night/night_window.py:155-159, 384-385].

Worked: 12B QAT q4_0 (6,653 MiB) at ctx 8,192, q8_0: KV = (67,108,864 + 189,000,000) x 1.0625 / 1,048,576 = **259.5 MiB**;
need = 6,653 + 259.5 + 600 + 1,200 = 8,712.5; with jobs 9,412.5 MiB. Measured MemAvailable after the stops:
12,220-12,383 MiB [REPO: docs/knowledge/night-window.md:83]. Margin about 2,800-2,970 MiB.

But the binding constraint is not total memory. A full offload of the 12B needs one 6,638 MiB CUDA allocation, which failed
with 12.4-12.5 GB of MemAvailable [REPO: docs/knowledge/night-window.md:208-211] because free blocks of 2 MB and up were only
6.0-7.1 GB after compaction [REPO: scripts/night/night_window.py:773-778]. So the 12B runs with 34 of 48 layers on the GPU at
about 6.1 tokens/s; 38 layers gave 6.89 [same lines]. Bandwidth ceiling for 6,653 MiB of weights: 102.4 / 6.98 GB =
**14.7 tokens/s**. The night model runs at 42-47% of its ceiling because of **allocator fragmentation**, not bandwidth.

**The 26B-A4B on this box** [derived, HYPOTHESIS]. The `26b-tuned` profile keeps every layer on the GPU but the experts of
the first 25 of 30 layers in memory-mapped page cache [REPO: scripts/night/night_window.py:242-246;
docs/knowledge/night-window.md:624]. The file is 14.2 GB. After the stops about 12.3 GB is available; minus the 1.2 GB floor
and 0.7 GB for jobs, about 10.4 GB is left for weights, KV and compute. So at least about 4 GB of expert weights cannot be
resident at once; tokens routed to cold experts read them from the NVMe drive. Per token the active parameters are 3.8B;
at about 4.5 bits per parameter (14.2 GB / 25.2B), that is about 2.1 GB read per token, a bandwidth ceiling near 48
tokens/s if everything were resident. With roughly a third of the routed-expert bytes cold, about 0.2-0.25 GB per token may
come from storage; at an assumed 1-2 GB/s NVMe read rate [NOT VERIFIED for this box] that alone limits decode to about 4-8
tokens/s. Zoe's own night code expects a decode "3 to 4" on its speed scale for the 26B
[REPO: docs/knowledge/night-window.md:595], which by `ceil(1.5 x 11.4 / tps)` [REPO: scripts/night/night_window.py:692-696]
means about 4.3-8.5 tokens/s, and its proxy floors the 26B at 4.0 tokens/s [REPO: scripts/night/night_llm_proxy.py:39].
The two estimates agree: **the 26B at night is a storage-streaming model**, its speed will vary with routing locality and
page-cache pressure, and thinking at 768 tokens multiplies that cost by about 9 per call
[REPO: docs/knowledge/night-window.md:633].

### 3.6 Cascade economics

Let `a` be the share of turns the fast tier answers, `T_r` the router's decision time, `T_f` the fast reply time,
`T_b` the brain path time and `e` the router's error rate when it acts, with `C_e` the cost of an error (a wrong action,
then a correction turn). Expected time-to-reply:

`E[T] = T_r + a x T_f + (1 - a) x T_b`; the router pays off when `a x (T_b - T_f) > T_r + a x e x C_e`.

With `T_r` = 0.336 s (served p50 under `agree`) [REPO: docs/knowledge/router-promotion-2026-12.md:215], `T_b` about 1.0-1.5 s
to the first speakable unit [REPO: docs/knowledge/first-sound-latency-2026-10-09.md:23], `T_f` about 0.1 s, break-even is
`a` about 0.25-0.35 before errors. At `a` = 0.54 and `e` = 1.7% (9/537) the expected saving is about 0.3-0.4 s per turn,
plus avoided brain-slot use. The router's real value is also accuracy: 98.3% right when it acts against 55-57% for the
brain choosing among all tools (section 2.15). Note `T_r` is **serial** today, paid even on the 46% of turns handed back;
overlapping it with the brain's prefill (proposal P4) removes most of that tax.

### 3.7 The voice-turn latency budget (brain turns, measured)

| stage | today median | source | built but dark | source |
|---|---|---|---|---|
| end of speech to recording closed (tail) | about 0.85 s (config 0.64 deep quiet / 0.80) | [REPO: docs/knowledge/panel-ttfa-breakdown-2026-09-28.md:118] | Smart Turn: wins on lag, 1.3-3x more cut-offs, "NOT YET" | [REPO: docs/knowledge/smart-turn-offline-eval-2026-11-04.md:4] |
| upload | 0.10 s | [REPO: same, :120] | | |
| speech-to-text of the whole clip | 0.56-0.88 s (0.25 s per second of audio) | [REPO: docs/knowledge/first-sound-latency-2026-10-09.md:19; panel-ttfa:121] | streaming under speech: post-speech 0.746 to 0.265 s, 15 of 16 faster | [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:43] |
| router + tiers | 0.30-0.35 s on tool-ish turns | [REPO: first-sound:20] | | |
| dispatch to first speakable unit | 0.98-1.50 s | [REPO: first-sound:23] | clause cut -0.77 s on chat; tool acknowledgement -1.1 s on memory turns | [REPO: first-sound:27-28] |
| first speech chunk synthesis | 0.30-0.45 s | [REPO: first-sound:24] | | |
| deliver + sink | about 0.16 s | [REPO: first-sound:14] | | |
| **end of speech to first sound** | **2.78-3.39 s** | [REPO: first-sound:26] | **2.04-2.46 s** with clause + acknowledgement | [REPO: first-sound:29] |

Additional dark lever: speculative turn start (B1.1, start the pipeline at the first end-of-turn guess, hold all audio and
side effects until commit), about -320 ms median [REPO: docs/knowledge/open-problems.md:697;
services/zoe-data/voice_speculation.py:1-27].

**Where the remaining seconds are, if every built lever were on** [HYPOTHESIS: savings are not strictly additive]:
2.04-2.46 s, minus streaming speech-to-text (0.3-0.6 s), minus router overlap on handed-back turns (up to 0.3 s), minus
speculative start (about 0.3 s) gives roughly **1.1-1.5 s**. This agrees with the repository's whole-system audit: "a floor
near 1.5 s without changing the models, and under 1 s only with the panel's own sound, a fast path for common commands, or
end-of-turn prediction" [REPO: docs/ROADMAP.md:205]. Under 1 s for a generated (not canned) reply needs either a faster
first clause than this hardware decodes or a speech-native model; both are lane-8 or long-term.

---

## 4. Zoe today

### 4.1 Exists and runs

- **Engine and flags.** llama.cpp b13004, `--spec-type draft-mtp --spec-draft-n-max 4 --spec-draft-p-min 0.6
  --ctx-size 8192 --parallel 1 --cache-type-k/v q8_0 --cache-ram 512 --n-gpu-layers 99 --flash-attn on --swa-full
  --load-mode mmap+mlock --reasoning off` [REPO: scripts/setup/systemd/llama-server.service:153-178]. The repository's own
  rule is that the running process's arguments are the authority [REPO: docs/CANONICAL.md:116-117]; this report did not read
  the running process.
- **Cascade front.** `fast_tiers.resolve` runs conversation tiers, a regex read shortcut, the embedding/two-stage router and
  domain experts, returning `None` to fall through to the brain and never raising [REPO: services/zoe-data/fast_tiers.py:1-17,
  826-982]; the intent-first router pattern-matches common requests to in-process executors
  [REPO: services/zoe-data/intent_router.py:1-10]; Skybridge resolves data cards server-side
  [REPO: services/zoe-data/skybridge_service.py:1]. The two-stage router (SetFit MLP shortlist, then FunctionGemma 270M
  GBNF decode on a CPU sidecar with a 1.5 s timeout) is live, with about 14.8% of turns falling through to the brain under the
  older policy [REPO: docs/knowledge/voice-pipeline.md:48-54].
- **Brain lanes.** Flue sidecar is the configured lane; `zoe_core_client` runs one warm Pi process per (user, session) with
  LRU eviction [REPO: services/zoe-data/zoe_core_client.py:1-23; docs/CANONICAL.md:74-100].
- **Cache residency machinery.** `brain_slot_guard` defers background brain calls until a turn has been quiet 180 s
  [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:29]; the wake word warms the member's prefix
  [REPO: services/zoe-data/zoe_flue_client.py:2987]; `brain_prefix_keeper` re-warms a displaced prefix, at most 8 times an
  hour [REPO: services/zoe-data/brain_prefix_keeper.py:1-22, 52-56]. Measured effect of the guard in a live-shape bench: miss
  rate 34.8% to 0%, time-to-first-token p50 1,058 to 160 ms [REPO: docs/knowledge/brain-prefix-cache-2026-10-12.md:40-41].
- **Night window.** Stops zoe-data, router, Kokoro and the brain, loads the 12B (or a profile), runs digest, dreaming,
  night mind, self-review, struggle proposals, then restores in a fixed order with health checks
  [REPO: docs/knowledge/night-window.md:30-45]. Down-times per unit 31-67 s [REPO: same, :39].
- **Instruments.** Per-turn `VOICE TIMING` with pre-brain, brain first-token, first-audio and slot occupancy fields
  [REPO: docs/knowledge/voice-pipeline.md:800-842]; the panel's `FIRST_SOUND` line on the panel's own clock
  [REPO: docs/knowledge/voice-pipeline.md:1686-1760]; the replay regression gate; engine and tool-use benches
  (`scripts/perf/engine_bench.py`, `tool_use_bench.py`) [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:26-27].

### 4.2 Merged but off (code default off; the live environment was not read)

- First-sound clause cut and tool acknowledgement (`ZOE_FIRST_SOUND_*`) [REPO: docs/knowledge/first-sound-latency-2026-10-09.md:33-36].
- Streaming speech-to-text under speech [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:51].
- Speculative turn start (`ZOE_SPECULATIVE_TURN`) [REPO: services/zoe-data/voice_speculation.py:1; docs/knowledge/open-problems.md:697].
- Router `agree` policy [REPO: docs/knowledge/router-promotion-2026-12.md:11-14] (switch-on steps exist; whether it is live
  was not checked).
- The panel "reflex" sound: `on` is blocked in code until a safety gate exists [REPO: docs/knowledge/voice-reflex.md:4].
- `26b-tuned` night profile: built, default `12b`, never run through this code on the box
  [REPO: docs/CANONICAL.md:133-135; docs/knowledge/night-window.md:641].

### 4.3 Planned only

- Lazy PLE plus a second pinned slot, lab-first [REPO: docs/research/brain-slot-isolation-2026-10-29.md:20-23].
- Zoe+ (household cloud tier): rules decided 2026-12-11, nothing built, scrubber and send-log undecided
  [REPO: docs/knowledge/zoe-plus-rules.md:11, 48-53].

### 4.4 What earlier research concluded, and where this lane disagrees

- Prefill under speech: rejected, ceiling about 25 ms because the cache already restores prefixes
  [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:43]. **Agree.** PredGen-style full speculative generation is a
  different thing (it generates the reply, not just the prefill) and is only worth it once speculative start exists.
- Engine swap to Little Gemma: rejected [REPO: same, :42]. **Agree**, but the kernel gap is real and is the only decode
  headroom left on this box; a second engine candidate (TensorRT Edge-LLM) deserves the same bench.
- Two slots plus lazy PLE as a package [REPO: docs/research/brain-slot-isolation-2026-10-29.md:23]. **Agree**, with the
  added warning that the only lazy-mode numbers are on a Mac (-8 to -11% decode) and that lazy pages are evictable, so a
  turn can take a major fault mid-decode; p99 under memory pressure must be in the gate.
- `--swa-full` "never set it" [REPO: docs/strategy/zoe-replicate-muse-abilities-and-optimisation-2026-12-05.md:187].
  **Disagree** for the live 8k brain (3.4).
- `--parallel 1` "forced" by upstream #28286: the issue was closed by a stale bot as not planned and was never shown to affect
  Gemma [REPO: docs/knowledge/open-problems.md:700]; the Gemma 4 drafter has no KV of its own
  [REPO: docs/research/brain-slot-isolation-2026-10-29.md:18]. **The assumption is weaker than the documentation states.**

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

1. **First sound.** 2.8-3.4 s measured against about 1.5 s achievable with built levers [REPO: first-sound:26; ROADMAP:205].
   Most of the gap is levers already built and left dark.
2. **Kernel efficiency.** 45% of bandwidth on the matrix-vector path (3.2).
3. **The night model.** Runs at under half of its bandwidth ceiling (fragmentation) and serially (no batching).
4. **Zoe+.** No escalation path, no measure of escalation worth, no scrubber.
5. **Memory accounting.** Possible duplicate weight residency in the brain (3.1) never checked.

### 5.2 Where Zoe is ahead

- Measured, served (not simulated) router evaluation with calibrated hand-back [REPO: router-promotion:182-216]. Most
  personal-assistant projects route by asking a large model to pick a tool, which on Zoe's own bench is right about 55% of
  the time.
- A per-turn timing schema that splits pre-brain, first token, first sentence, first audio and slot occupancy, joined to
  the panel's own clock. No other Jetson assistant found publishes comparable measurement
  [REPO: docs/knowledge/little-gemma-deep-dive-2026-10-10.md:11].
- A source-level understanding of the sliding-window cache failure mode, with a fix that took the miss rate from 34.8% to
  0% in a live-shape bench.
- A night window with arithmetic-chosen levers, refusal before stopping anything, breakers per profile and same-night
  fallbacks.

### 5.3 Opportunities mainstream projects are not pursuing

**O1. Prompt layout as cache design: a member-independent shared prefix.** Everyone treats prefix caching as an engine
feature. On a sliding-window model the *order* of prompt sections decides whether any reuse survives a host-cache round
trip (3.3). Zoe places per-member content (manner block, user-model card) before the tool block. Moving per-member content
after the shared block (into a leading user or developer turn) makes the first ~3k tokens identical for every member and for
guests: one warm serves everyone, the host cache holds one shared entry instead of one per member, and the shared entry
contains no person's data (which also shrinks the "known limit" of the host cache under forget
[REPO: services/zoe-data/forget_reach.py:332-335]). Cost: the model may weight per-member instructions differently when
they come after the tools; that is the hypothesis to test. [HYPOTHESIS; experiment P1.]

**O2. The night as a throughput machine.** Assistants that "think while you sleep" run that thinking as serial chat calls.
The night jobs are many independent calls (digest extractions, per-day reviews, cells). Batch decode reads the weights once
for B sequences; the 12B has no draft model, so the `--parallel 1` rule's reason does not apply to it. Four 8k slots cost
about +778 MiB of KV on the 12B (four sequences: globals 268,435,456 elements plus four sliding-window parts of
189,000,000, times 1.0625, is 1,037 MiB, against 259.5 MiB for one) and the measured margin is about 2,800 MiB (3.5).
The same night could do two to three times more thinking on the same hardware. [HYPOTHESIS; experiment P3.]

**O3. Speculative read-tool prefetch under speech.** Combine three things Zoe already has: streaming speech-to-text under
speech (dark), the speculation gate that holds side effects until commit (dark) and a calibrated router. When the partial
transcript is already a confident read intent (calendar, weather, list read), run the read before the user stops speaking.
The 2026 on-device study cut median time-to-first-audio 21% this way [DEMONSTRATED: arXiv 2610.07641, opened]. Writes are
never prefetched; reads are idempotent. [HYPOTHESIS; experiment P5.]

**O4. Escalation regret, measured locally.** Cloud-routing research measures cost against quality on benchmarks. A
household tier needs the opposite question answered per household: how often would the local answer have been good
enough? Zoe can log, as counts only, every time it would have offered Zoe+ and then, on a synthetic evaluation set, measure
"escalation regret" (the share of escalations where a blind judge rates the local answer as good as the cloud's). That
makes "Zoe+ is worth it" a number rather than a feeling. [HYPOTHESIS; experiment P8.]

**O5. Using a calibrated small specialist as a confidence gate for the brain's own tool calls.** The router already
computes calibrated area probabilities. When the brain (on a handed-back turn) emits a tool call that the router scored very
low, that disagreement is a cheap signal to ask one clarifying question instead of acting. This turns two weak signals into
a stronger one without a bigger model. [HYPOTHESIS; would be measured with `tool_use_bench.py` on synthetic asks.]

### 5.4 Challenging a conventional approach

**"Bigger model at night is better."** On this box the 26B is storage-streaming at an estimated 4-8 tokens/s, with
thinking about 9x slower per call. Self-MoA shows that several samples of one model, aggregated, beat mixing models
[DEMONSTRATED: arXiv 2502.00674, opened]; batching makes several 12B samples cheap (O2). The fair comparison is quality per
night-hour: best-of-n (or sample-and-aggregate) on a batched 12B versus single calls on the 26B. Until that is measured,
"the 26B is the upgrade" is an assumption [HYPOTHESIS; experiment P7]. This is not an argument against switching the 26B on
(the owner has decided that); it is an argument for measuring it against the right baseline.

**"Context compression saves latency."** Not on a cache-hit workload (2.11).

**"KV quantisation is the memory lever."** Not on E4B at 8k (2.2); duplicated weights and the PLE table are (3.1).

### 5.5 Challenging Zoe's own assumptions

1. **"The single slot is forced by an upstream bug."** It is not established for Gemma 4 (4.4). The single slot is why
   background helpers must wait 180 s and why the prefix keeper exists. If two slots are safe on a current build, a whole
   class of machinery shrinks.
2. **"Decode speed does not matter for first sound."** It matters for the first clause (3.2): about 0.2 s at 1.5x decode. Not
   the top lever, but not zero.
3. **"The night must stop the whole voice stack."** True today for memory. It stops being true with about 32 GB (lane 8),
   which is the strongest single reason for more memory: the household loses its assistant every night.

---

## 6. Classification

| id | proposal | class | horizon | depends on | evidence label |
|---|---|---|---|---|---|
| N1 | Switch on the already-measured dark first-sound levers (clause cut, tool acknowledgement, streaming speech-to-text, speculative turn start), each through the existing ear check and voice replay gate, one at a time | IMPLEMENT NOW | 1 year (weeks) | owner flag decisions; replay gate | [REPO: first-sound:27-29; little-gemma:43; open-problems:697] |
| N2 | Correct the documentation contradictions: `--swa-full` guidance by context length; #28286 "closed stale, unproven for Gemma" in the unit header, `brain_slot_guard.py` and the unit-flag test docstrings | IMPLEMENT NOW | 1 year | voice-path landing for the code docstrings | [REPO: open-problems:700; strategy:187] |
| N3 | Night report instruments: per job decode and prefill tokens/s, major page faults of the night server, and NVMe read bytes, so the 26B's storage-bound behaviour is measured, not guessed | IMPLEMENT NOW | 1 year | night window | [HYPOTHESIS for the cause; instrument is low risk] |
| N4 | Read-only memory accounting of the brain: smaps resident and locked bytes of the GGUF mapping versus nvmap, to settle duplicate residency | IMPLEMENT NOW (measurement only) | 1 year | none | [HYPOTHESIS; REPO: night_window.py:769-771] |
| N5 | An interference budget report: daily share of turns whose `slot` field is not `idle`, and the sum of `slot_wait_ms` | IMPLEMENT NOW (reporting only, if not already in the felt scorecard) | 1 year | none | [REPO: voice-pipeline.md:820-830] |
| N6 | A counts-only "would offer Zoe+" shadow counter (no text, no names) to size the tier before it is built | IMPLEMENT NOW | 1 year | Zoe+ rules | [REPO: zoe-plus-rules.md:24] |
| P1 | Member-independent shared prefix (O1) | PROTOTYPE | 1 year | Flue sidecar prompt assembly; replay gate | [HYPOTHESIS] |
| P2 | Lazy PLE + second pinned slot on a current build, as one package | PROTOTYPE | 1 year | brain-stop lab window | [REPO: brain-slot-isolation:20-23; DEMONSTRATED on Mac only] |
| P3 | Night batching on the 12B (O2) | PROTOTYPE | 1 year | night window | [HYPOTHESIS] |
| P4 | Overlap router decision with brain prefill on voice turns; cancel the brain on a fast-path act | PROTOTYPE | 1 year | brain slot semantics | [HYPOTHESIS; partial precedent REPO: voice_tts.py:6142] |
| P5 | Speculative read-tool prefetch from partial transcripts (O3) | PROTOTYPE | 1-3 years | N1 (streaming STT, speculation gate) | [DEMONSTRATED elsewhere: 2610.07641] |
| P6 | Engine bench of TensorRT Edge-LLM (and the next llama.cpp tag) for E4B + MTP on this board with Zoe's prompts | PROTOTYPE | 1-3 years | brain-stop window; x86 export host | [NOT VERIFIED performance] |
| P7 | Night quality per hour: 26B single calls vs batched 12B with sample-and-aggregate | PROTOTYPE | 1 year | P3, N3, a judge (lane 10) | [HYPOTHESIS] |
| P8 | Zoe+ escalation worth and leakage on synthetic data (O4) | PROTOTYPE | 1-3 years | Zoe+ build, scrubber | [DEMONSTRATED elsewhere: PAPILLON] |
| P9 | Smart Turn as the speculative-start trigger only, with the fixed tail still committing | PROTOTYPE | 1 year | N1 speculative start | [REPO: smart-turn eval:4; voice_speculation.py:1-27] |
| P10 | Night allocator fix: get the 12B to full GPU offload (contiguous memory at window start, or split weight buffers) | PROTOTYPE | 1-3 years | night window; JetPack behaviour | [HYPOTHESIS; REPO: night_window.py:773-785] |
| L1 | Learned router over local specialists, brain and Zoe+ trained on Zoe's own outcome logs (RouteLLM-style) | LONG-TERM | 3 years | outcome capture with forget path (memory lane), P8 | [DEMONSTRATED elsewhere; HYPOTHESIS here] |
| L2 | Speech-native brain (Gemma 4 E4B accepts audio) replacing the speech-to-text stage | LONG-TERM | 5 years | a rock change by owner decision; household-speech evaluation | [SPECULATIVE] |
| L3 | Full-duplex speech model (Moshi-class) for overlap, backchannels, sub-300 ms replies | LONG-TERM | 5-10 years | lane 8 hardware; rocks | [SPECULATIVE] |
| L4 | Early-exit or self-speculative models | LONG-TERM | 3-5 years | model vendors | [DEMONSTRATED elsewhere, not for Gemma 4] |
| L5 | Day and night models co-resident (no nightly outage), MoE as day brain | LONG-TERM | 3 years | lane 8: about 32 GB or more | [HYPOTHESIS] |
| L6 | Model-change survival contract (ADR-7) | LONG-TERM design, start now | 3-10 years | replay corpus, router ratchet | [REPO: CANONICAL rocks block] |

---

## 7. Experiment specifications

Common rules for every experiment: synthetic or public data only, never household audio, text or names; run under the
repository's locks (`flock /tmp/zoe-voice-harness.lock` for voice harnesses, the brain-window lock for brain stops) and
outside the night quiet hours enforced by `night_busy.sh` [REPO: AGENTS.md "Landings keep clear of the night window"]; every
lab artefact lives under `labs/<name>/` with its own `AGENTS.md`; nothing is switched on live without the voice replay gate.
"Pin" means the exact llama.cpp tag, model file hash and Python package versions are written into the lab's README before
the run.

### P1. Member-independent shared prefix

- **Hypothesis.** Moving per-member content after the shared system and tool block makes the first-turn-after-idle
  re-prefill fall to under 100 tokens for members, without changing tool choice or persona quality.
- **Null.** Cold-turn re-prefill and quality are unchanged, or quality drops.
- **Setup.** `labs/shared-prefix/`. A copy of the Flue sidecar prompt assembly with a single change: the manner block and
  user-model card rendered as a leading user (or developer) message after the tool block. llama.cpp at the live tag, live
  flags, a lab port, the live model files (hash pinned).
- **Data.** Synthetic members (`demo_*`), each with a generated manner block and user-model card of the live sizes (use
  `/tokenize` to match ~520 tokens of member content); 60 synthetic conversations of 6 turns, 1 in 3 turns a recall-shaped
  turn, two tool-block growths, three helper calls per turn, replayed with idle gaps, reusing the shape of
  `scripts/perf/measure_brain_prefix_cache.py`.
- **Procedure.** (1) Control: current layout. (2) Candidate: new layout. Interleave control / candidate / control. (3) For
  each first turn after a helper burst, record `first_prompt_n`, `first_cache_n`, time to first token. (4) Run
  `scripts/perf/tool_use_bench.py` (25 asks x 3 samples) and the persona/register checks
  (`scripts/perf/register_consistency.py`, `persona_drift.py`) on both layouts with demo identities.
- **Metrics.** Cold-turn miss rate = share of first turns with `first_prompt_n > 500`; TTFT p50/p95; right-tool rate;
  register-consistency score.
- **Thresholds (set before the run).** Pass: miss rate falls by at least half and TTFT p95 by at least 1 s, right-tool rate
  not lower by more than 3 points (the observed round-to-round spread is wider, so use at least four rounds), register
  scores within the control's spread. Kill: any persona or safety-register regression outside the control spread, or
  right-tool down more than 5 points.
- **Cost.** About 3 hours, one brain-stop window if run on the live model at a lab port (the box cannot hold a second E4B
  while voice serves [REPO: docs/knowledge/mtp-draft-vocab-trim-2026-10-10.md:129]).
- **Reviewer re-derives.** The ~510-token resume rule from llama.cpp source at the pinned tag; the token count of the member
  block.
- **Roadmap change.** A pass makes the prefix keeper and wake warm member-independent (simpler) and removes member data from
  the host cache's long-lived entry.

### P2. Lazy PLE + second pinned slot

- **Hypothesis.** `--lazy-mode on` frees at least 1.0 GB of brain residency on this board, paying for a second 8k slot
  (+238 MiB), with first-token p99 under memory pressure no worse than today and decode no more than 10% slower.
- **Null.** Savings under 0.5 GB, or p99 first token worse because evicted PLE pages fault from NVMe mid-turn.
- **Setup.** `labs/brain-two-slot/`, the record's plan [REPO: docs/research/brain-slot-isolation-2026-10-29.md:23], the
  current llama.cpp tag (pinned), live model files.
- **Data.** The existing synthetic live-shape workload (P1) plus a memory-pressure phase: a throwaway process that allocates
  and touches memory until MemAvailable is 0.7 GB (the low end observed while Kokoro serves).
- **Procedure.** Arms: today's flags; `--lazy-mode on`; `--lazy-mode on --parallel 2` with slot 0 pinned for conversation and
  slot 1 for helpers. For each arm: cgroup `memory.current`, smaps of the GGUF mapping, nvmap, first token p50/p95/p99, decode
  tokens/s, MTP acceptance, and a cross-slot contamination check (greedy output of slot 0 identical with and without
  concurrent slot-1 traffic, 30 prompts).
- **Thresholds.** Pass: residency down at least 1.0 GB, p99 first token not worse by more than 10%, decode within -10%, zero
  contamination diffs. Kill: any contamination diff, or p99 worse by more than 25% under pressure.
- **Cost.** About 3 hours of brain-stop; no extra memory beyond the brain itself.
- **Reviewer re-runs.** The contamination check with a different seed set.
- **Roadmap change.** A pass ends the 180 s helper deferral and the slot guard's preemption logic becomes a fallback.

### P3. Night batching on the 12B

- **Hypothesis.** With `--parallel 4` and continuous batching, aggregate night decode on the 12B rises at least 2x with
  per-sequence decode at least 0.6x of today.
- **Null.** Aggregate gain under 1.5x (the CPU-resident layers or compute saturate).
- **Setup.** `labs/night-batch/`; `scripts/night/night_window.sh --speed-sweep`-style transient server on port 11500 at the
  window's lever defaults (ngl 34, ctx 8192 per slot, KV q8_0, b512/ub128, unified memory on)
  [REPO: scripts/night/night_window.py:756-785], adding `--parallel` 1, 2, 4 and ctx = 8192 x parallel.
- **Data.** 200 synthetic digest-shaped prompts (3-8k tokens, generated text about fictional households with fictional
  names), 256-token outputs, greedy.
- **Procedure.** Load once per arm; send N concurrent streams; record server timings; check that each sequence's greedy
  output equals its single-stream output (batching should not change greedy text beyond kernel numerics; count diffs).
- **Metrics.** Aggregate tokens/s = total generated tokens / wall time; per-sequence tokens/s; MemAvailable low; load success.
- **Thresholds.** Pass: aggregate at least 2.0x at parallel 4 and MemAvailable low at least 1,200 MiB. Kill: a load failure
  on two consecutive tries at parallel 2.
- **Cost.** One daytime rehearsal slot of about 45 minutes with the voice stack stopped (the window's own rehearsal rules
  apply [REPO: scripts/night/night_window.py:710]).
- **Roadmap change.** A pass lets the night jobs be restructured as a work queue served by a batched server, roughly doubling
  night thinking.

### P4. Router and brain overlap

- **Hypothesis.** Dispatching the brain request in parallel with the router's decision, and cancelling it when the fast path
  acts, cuts first sound on handed-back turns by at least 0.2 s median without raising brain-cache misses.
- **Null.** No gain, or the cancelled requests displace the slot and raise misses.
- **Setup.** In a lab copy of the voice turn path (voice-path change: lab only), with the replay harness
  (`scripts/perf/measure_first_sound.py`) and the synthetic prompt set it already uses.
- **Procedure.** Paired runs, every prompt under both conditions, order rotated. Record first audible time, `first_prompt_n`
  of the next turn, and slot-wait.
- **Thresholds.** Pass: handed-back turns at least 0.2 s faster median, fast-path turns no slower than +30 ms, next-turn miss
  rate not higher. Kill: any said-versus-did regression in the replay gate.
- **Cost.** About 2 hours of harness time.

### P5. Speculative read-tool prefetch

- **Hypothesis.** For read intents (calendar, weather, list reads), running the tool on a confident partial transcript saves
  at least 0.3 s median on those turns, with fewer than 10% of prefetches wasted.
- **Null.** Partial transcripts are rarely confident before the end, or wasted prefetches exceed 30%.
- **Setup.** Offline first: replay synthetic utterances (generated with Kokoro voices, never household audio) through the
  streaming speech-to-text, record partial transcripts with timestamps, run the router on each partial.
- **Metrics.** Lead time = end of speech minus the first partial where the router's decision equals the final decision with
  confidence above the shortcut floor; waste = prefetches whose intent differs from the final.
- **Thresholds.** Pass: median lead time at least 0.3 s on read intents and waste under 10%. Kill: waste over 30%.
- **Cost.** About 4 hours, CPU only. A live prototype is allowed only after the speculation gate (N1) is live.

### P6. Engine bench: TensorRT Edge-LLM

- **Hypothesis.** A vendor runtime decodes E4B + MTP on this board at least 1.3x llama.cpp at temperature 0.7 with
  equal first-token time on Zoe-shaped prompts.
- **Null.** Under 1.15x, or missing features (grammar, prefix reuse across requests, per-request sampling) that cost more
  than the gain.
- **Setup.** `labs/engine-bench-trt/`; export on an x86 host (pin the TensorRT Edge-LLM release and JetPack); run with
  `scripts/perf/engine_bench.py` (its candidate-arm interface) in one brain-stop window.
- **Data.** The bench's existing synthetic workload (Zoe's real system prompt and 9 synthetic conversations).
- **Thresholds.** Pass: decode at least 1.3x, first token no worse, tool use (via `tool_use_bench.py`) no worse. Kill: no
  cross-request prefix reuse (section 3.3 makes this disqualifying for the live brain; it could still serve the night).
- **Cost.** About 1 day including export; memory as the live brain.

### P7. Night quality per hour

- **Hypothesis.** On night-mind and digest tasks, the 26B's output quality per wall-clock hour is lower than a batched 12B
  doing sample-and-aggregate.
- **Null.** The 26B wins per hour.
- **Setup.** `labs/night-quality/`; synthetic household histories (fictional people), the night jobs' own prompts and cells
  (`zoe-night-mind.py --cells`) [REPO: scripts/night/night_window.py:7].
- **Judge.** Not the brain and not either candidate: a cross-vendor judge or human raters, blind to arm, with a pinned rubric
  (lane 10 owns judge design).
- **Metrics.** Judged score per task; tasks completed per hour; score x tasks per hour.
- **Thresholds.** Pre-register: the 26B must beat the batched 12B on score x throughput by at least 10% to be preferred.
- **Cost.** Two rehearsal slots.

### P8. Zoe+ escalation worth and leakage

- **Hypothesis.** On synthetic household-shaped requests, a local-first policy escalates under 15% of requests, of which at
  least 70% are judged clearly better from the cloud, with zero rule-4 to rule-6 leaks under the deterministic scrubber.
- **Setup.** `labs/zoe-plus-eval/`; synthetic requests with planted fictional names, addresses, schedules and secrets
  (generated, then labelled by construction, PUPA-style); local brain answers; the scrubber; a cloud model only in a lab with
  the owner's explicit consent and test data only.
- **Metrics.** Escalation rate; escalation regret = share of escalations where a blind judge rates local as good as cloud;
  leak rate = share of sent payloads containing any planted household fact (exact and fuzzy match).
- **Thresholds.** Kill: any secret or planted household fact in a sent payload. Pass: regret under 30% and leak rate 0.
- **Cost.** About 1 day; subscription tokens from the household's own account only, with consent.

### P9. Smart Turn as speculative trigger only

- **Hypothesis.** Using Smart Turn's early verdict to start the pipeline (audio and side effects held by the speculation
  gate) and the fixed tail to commit saves at least 0.3 s median with no added cut-offs, because a wrong early verdict costs
  only wasted compute.
- **Setup.** Offline over the synthetic or already-approved replay corpus with the existing evaluation
  (`scripts/perf/smart_turn_offline_eval.py`), adding a "speculative" scoring mode.
- **Metrics.** Lead = commit time minus speculative start; waste = share of speculative starts cancelled.
- **Thresholds.** Pass: median lead at least 0.3 s and waste under 25%. Kill: any change in committed cut-offs (by
  construction there should be none).

### P10. Night allocator

- **Hypothesis.** Loading the 12B immediately after the stops into a freshly compacted region, or with weights split across
  several CUDA buffers, reaches 42 or more GPU layers and at least 9 tokens/s.
- **Setup.** `scripts/night/speed_sweep.py` grid extension; record `/proc/buddyinfo` order-9 free memory before each load.
- **Thresholds.** Pass: 9 tokens/s with a reproducible load (3 of 3). Kill: any failed restore of the voice stack.

---

## 8. Architecture decisions

**ADR-L7-1. Latency work is ordered by first-sound composition: cache residency, then pipeline overlap, then first-clause
size, then decode speed.**
Context: a cache miss costs about 60x a hit (3.3); overlap and clause size are measured levers (3.7); decode headroom is at
most 1.6x and buys about 0.2 s (3.2). Decision: no engine or kernel work is prioritised above a measured residency or
overlap lever. Rejected: "faster engine first" (Little Gemma record). Consequence: P6 runs only after N1 and P1/P2.
Reverse if: a runtime shows at least 1.5x decode with full feature parity.

**ADR-L7-2. Specialist first, generalist as fallback, measured on the served path.**
Context: the served router is right 98.3% of the time it acts; the brain picks the right tool 55-57% of the time
(2.15). Decision: every tool-shaped turn meets a calibrated specialist first; any new specialist must beat the brain on its
domain in a served measurement and hand back below its calibrated floor. Rejected: a single generalist with all tools;
mixture-of-agents (Self-MoA evidence, and the box cannot hold several brains). Reverse if: a future brain beats the
specialist on served tool choice at equal latency.

**ADR-L7-3. Day is latency mode, night is throughput mode.**
Context: one conversation by day; many independent jobs by night (2.9). Decision: night servers may batch and use several
slots when no draft model is loaded; the day brain stays single-slot until P2 passes. Reverse if: P3 shows less than 1.5x.

**ADR-L7-4. No daytime model swapping; a fixed co-residency set.**
Context: units take 31-67 s to come back [REPO: docs/knowledge/night-window.md:39]; restarts can fail with NvMap error 12
[REPO: llama-cpp-bump-b13004-ab.md:52]; MemAvailable 0.7-1.6 GB. Decision: by day the resident set is brain, router,
speech-to-text, Kokoro; anything else runs at night or through Zoe+. Rejected: on-demand loading of a second model by day.
Reverse if: lane 8 hardware gives at least 32 GB.

**ADR-L7-5. Escalation is local-first, counted, scrubbed deterministically, and judged by regret.**
Context: Zoe+ rules [REPO: docs/knowledge/zoe-plus-rules.md:22-34]; an LLM redactor still leaked 7.5% in PAPILLON. Decision:
the scrubber enforcing rules 4-6 is deterministic (allow-list of device-fact fields, neutral label mapping), an LLM may only
propose a request that the deterministic layer then filters; escalation worth is reported as regret (P8). Rejected: LLM-only
redaction. Reverse if: never for secrets; the regret target is an owner product choice.

**ADR-L7-6 (open). Engine.** llama.cpp stays. Open until P6.

**ADR-L7-7. Model-change survival is a contract, not a hope.**
Context: over 3-10 years the rocks will change. Decision: every capability the brain serves is pinned by a replayable
synthetic test (tool choice, register, refusal, latency stage budget); a candidate model is a measured event passing the
same contract, like the router's ratchet and the llama.cpp A/B method (control / candidate / control)
[REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:20-25]. Prompt layout, cache arithmetic (3.4) and night arithmetic (3.5)
are recomputed from the new model's GGUF metadata, never copied. Consequence: the arithmetic constants in
`night_window.py` become functions of model metadata (they are already read from the GGUF header for the 26B
[REPO: docs/knowledge/night-window.md:627]).

---

## 9. Hardware

**Present box (Orin NX 16 GB, 102.4 GB/s).** Still winnable here, in rough order of size:

| lever | gain | basis |
|---|---|---|
| built first-sound levers (N1) | about 0.8-1.6 s off end-of-speech to first sound | measured, section 3.7 |
| lazy PLE (P2) | about 1.2-1.45 GB of memory | Mac measurement and Zoe record; Jetson unmeasured |
| duplicate weights, if real (N4) | up to about 2.5 GB | HYPOTHESIS |
| night batching (P3) | about 2x night thinking | HYPOTHESIS |
| night full offload (P10) | 12B from about 6 to 9-14 tokens/s | bandwidth ceiling 14.7 |
| kernels (P6) | up to about 1.6x decode, about 0.2 s first sound | 45% vs 84% bandwidth |

**What needs lane 8.**
- Keeping the 26B fully resident: file 14.2 GB plus KV and floor needs about 17 GB free for the model alone; with the voice
  stack co-resident (about 10.6 GB in section 3.1) about 28 GB, so 32 GB of unified memory is the practical floor for "no
  nightly outage" [derived].
- Decode of a 26B-A4B at about 2.1 GB per token on 102.4 GB/s tops out near 48 tokens/s even if resident; on about 273-307
  GB/s machines the ceiling is about 130-145 tokens/s [derived from the bandwidths in REPO:
  docs/research/scout-setups-inference-hardware-2026-10-07.md:96-102]. A daytime MoE brain becomes plausible only there.
- Full-duplex speech models (Moshi's 200 ms is on a data-centre L4 GPU) are not credible on this box.

**What stays possible on the present box indefinitely.** A sub-1.5 s cascaded voice loop, a calibrated specialist cascade, a
nightly bigger model, and escalation to Zoe+.

---

## 10. Evaluation

- **Latency is measured on the panel's clock.** `FIRST_SOUND server_first_ms` is stamped by the panel, not the server
  [REPO: docs/knowledge/voice-pipeline.md:1686-1760]; the server cannot flatter itself. The harness numbers are relative only
  [REPO: docs/knowledge/voice-pipeline.md:745-748].
- **Correctness is said-versus-did on a fixed corpus, compared with a baseline** (the replay gate), which no change can
  self-report.
- **Tool choice** on the served path with synthetic sets that were never used for tuning (`eval_v3` and the exam half)
  [REPO: docs/knowledge/router-promotion-2026-12.md:184-190].
- **Quality judgments** (night output, Zoe+ regret) must not be judged by the model being measured: the brain-as-judge
  pattern used in some repository harnesses is not acceptable here; use a cross-vendor judge with a pinned rubric plus a
  human-rated sample, blind to arm, with a negative control (a deliberately degraded arm the judge must rank last).
- **Interference** between background thinking and conversation is the `slot` and `slot_wait_ms` fields (N5): it cannot be
  self-reported because it is read from llama-server's own state.
- **Cannot be self-reported:** speed claims without control / candidate / control interleaving; memory claims without cgroup
  and nvmap readings; privacy claims without planted-fact tests.

---

## 11. Risks

| risk | likelihood | impact | mitigation | tripwire |
|---|---|---|---|---|
| Privacy: Zoe+ sends household facts | medium without a deterministic scrubber | high | ADR-L7-5; planted-fact tests; counts-only logs | any planted fact in a payload stops P8 |
| Forget: prompt caches hold KV of a person's turns | certain today (known, accepted limit) | medium | P1 removes member data from the long-lived shared entry; slot erase on forget already exists [REPO: forget_reach.py:332-335] | a forget whose member still appears in a warmed prefix |
| Forget: batched night jobs or prefetch create new caches | low | medium | no new store; prefetch results live only for the turn | any new file or table without a forget entry fails review |
| Children and emotional safety: faster first clause cuts a careful reply short | low-medium | high | clause cut stays behind the ear check; reflex `on` stays blocked until its safety gate [REPO: voice-reflex.md:4] | any safety-register regression in the replay or register checks |
| Authority: speculative prefetch performs an action | low if reads only | high | speculation gate holds all writes until commit [REPO: voice_speculation.py:16-24]; prefetch list is reads only | any write observed before commit |
| Reliability: lazy pages fault during a turn | medium | medium | P2's pressure phase; p99 gate | p99 first token worse by 25% |
| Reliability: two slots leak content | unknown | high | contamination check | one diff |
| Reliability: 26B pages from NVMe, nights overrun | medium | medium | N3 instruments; caps follow measured speed [REPO: night-window.md:641]; fallbacks | two nights over cap |
| Lock-in: vendor runtime (P6) | medium | medium | GGUF and llama.cpp stay the fallback; benches are engine-neutral | a feature only one runtime has becomes load-bearing |
| Cost: Zoe+ subscription use | low | low | household's own account; ask-first default | owner's choice |

---

## 12. How to challenge this report

1. **Weakest claim: "the 26B at night is storage-streaming at about 4-8 tokens/s."** It rests on an estimated expert-byte
   share and an assumed NVMe rate. Falsified by: a night with N3's instruments showing few major faults and decode above 10
   tokens/s. Check first: major page faults of the night server during one 26B job.
2. **"The brain may hold its GPU weights twice."** Falsified by: smaps showing the GGUF mapping's locked resident bytes near
   the PLE plus token-embedding size (about 1.5-2 GB), not about 4.2 GB.
3. **"Night batching roughly doubles night thinking."** The 12B runs 14 of 48 layers on the CPU; CPU compute could saturate.
   Falsified by: P3 below 1.5x.

If I distrusted this report I would first re-derive section 3.3 from llama.cpp source at the live tag (the 512-position
resume rule) and then read `brain_cache_report.py` output for the cold-turn share; most of the latency argument hangs on
those two facts.

---

## 13. Open questions for the owner

1. Is a quieter, faster reply worth a slightly different rhythm (the clause cut changes where the first pause falls)?
2. For Zoe+, what share of "the cloud would have done no better" escalations would you accept before Zoe stops offering it?
3. Would you rather the night bring more thinking from the 12B, or deeper thinking from the 26B, if measurement shows they
   cost the same night?
4. Is losing the assistant for about an hour each night acceptable long term, or is "always available" worth new hardware?

---

## 14. Sources

Repository (read 2026-12-21; live checkout, read-only): docs/CANONICAL.md; docs/VISION.md; docs/ROADMAP.md;
docs/knowledge/voice-pipeline.md; panel-ttfa-breakdown-2026-09-28.md; first-sound-latency-2026-10-09.md;
ram-audit-voice-2026-11.md; ram-audit-nonvoice-2026-11.md; brain-flags-tuning-2026-09.md; brain-prefix-cache-2026-10-12.md;
panel-kv-residency-2026-10-19.md; llama-cpp-bump-b13004-ab.md; little-gemma-deep-dive-2026-10-10.md;
two-stage-router-rollout.md; router-promotion-2026-12.md; night-window.md; zoe-plus-rules.md; smart-turn-offline-eval-2026-11-04.md;
voice-reflex.md; open-problems.md; docs/research/brain-slot-isolation-2026-10-29.md; inference-speech-stack-2026-10-03.md;
scout-setups-inference-hardware-2026-10-07.md; docs/strategy/zoe-replicate-muse-abilities-and-optimisation-2026-12-05.md;
scripts/setup/systemd/llama-server.service; scripts/night/night_window.py; scripts/night/night_llm_proxy.py;
scripts/perf/README.md; services/zoe-data/fast_tiers.py, intent_router.py, zoe_core_client.py, skybridge_service.py,
zoe_flue_client.py, brain_prefix_keeper.py, voice_speculation.py, forget_reach.py, routers/voice_tts.py.

External (all accessed 2026-12-21):
- Google, "Accelerating Gemma 4: faster inference with multi-token prediction drafters", 2026-05-05 (opened): https://blog.google/innovation-and-ai/technology/developers-tools/multi-token-prediction-gemma-4/
- Gemma 4 model card (opened): https://gemma.ai/models/gemma-4/model-card/
- llama.cpp PR #27794, "add TENSOR_READ_LAZY" (opened): https://github.com/ggml-org/llama.cpp/pull/27794
- Unsloth gemma-4-26B-A4B-it-qat-GGUF file listing (opened): https://huggingface.co/unsloth/gemma-4-26B-A4B-it-qat-GGUF/tree/main
- NVIDIA TensorRT Edge-LLM performance benchmarks (opened): https://nvidia.github.io/TensorRT-Edge-LLM/latest/user_guide/performance/performance-benchmarks.html
- Google AI Edge, LiteRT-LM README (opened): https://github.com/google-ai-edge/LiteRT-LM
- Daily, "Announcing Smart Turn v3", 2025-09-11 (opened): https://www.daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/
- Jung et al., "Hiding Tool Latency in On-Device Cascaded Voice Agent through Speculative Execution", arXiv 2610.07641 (opened): https://arxiv.org/abs/2610.07641
- Li and Grover, "PredGen", arXiv 2506.15556 (opened): https://arxiv.org/abs/2506.15556
- Chen, Zaharia, Zou, "FrugalGPT", arXiv 2305.05176 (opened): https://arxiv.org/abs/2305.05176
- Ong et al., "RouteLLM", arXiv 2406.18665 (opened): https://arxiv.org/abs/2406.18665
- Li, Lin, Xia, Jin, "Rethinking Mixture-of-Agents", arXiv 2502.00674 (opened): https://arxiv.org/abs/2502.00674
- Li et al., "PAPILLON", NAACL 2025, arXiv 2410.17127 (opened): https://arxiv.org/abs/2410.17127
- Lin et al., "Sleep-time Compute", arXiv 2504.13171 (opened): https://arxiv.org/abs/2504.13171
- Ding et al., "Hybrid LLM", ICLR 2024, arXiv 2404.14618 (abstract via search): https://arxiv.org/abs/2404.14618
- Narasimhan et al., "Faster Cascades via Speculative Decoding", ICLR 2025, arXiv 2405.19261 (abstract via search): https://arxiv.org/abs/2405.19261
- Leviathan, Kalman, Matias, "Fast Inference from Transformers via Speculative Decoding", ICML 2023, arXiv 2211.17192 (abstract via search): https://arxiv.org/abs/2211.17192
- Li et al., "EAGLE-3", NeurIPS 2025, arXiv 2503.01840 (abstract via search): https://arxiv.org/abs/2503.01840
- Elhoushi et al., "LayerSkip", ACL 2024, arXiv 2404.16710 (abstract via search): https://arxiv.org/abs/2404.16710
- Liu et al., "KIVI", ICML 2024, arXiv 2402.02750 (abstract via search): https://arxiv.org/abs/2402.02750
- Zheng et al., "SGLang / RadixAttention", arXiv 2312.07104 (abstract via search): https://arxiv.org/abs/2312.07104
- Dong et al., "XGrammar", arXiv 2411.15100 (abstract via search): https://arxiv.org/abs/2411.15100
- Tam et al., "Let Me Speak Freely?", EMNLP 2024 Industry, arXiv 2408.02442 (abstract via search): https://arxiv.org/abs/2408.02442
- Jiang et al., "LLMLingua", EMNLP 2023, arXiv 2310.05736 (abstract via search): https://arxiv.org/abs/2310.05736
- Alizadeh et al., "LLM in a flash", ACL 2024, arXiv 2312.11514 (abstract via search): https://arxiv.org/abs/2312.11514
- Défossez et al., "Moshi", arXiv 2410.00037 (abstract via search): https://arxiv.org/abs/2410.00037
- Erdogan et al., "TinyAgent", EMNLP 2024 demos, arXiv 2409.00608 (abstract via search): https://arxiv.org/abs/2409.00608
- Google, "FunctionGemma" blog (via search): https://blog.google/technology/developers/functiongemma/
- Google, "Gemma 3 QAT models" blog (via search): https://developers.googleblog.com/en/gemma-3-quantized-aware-trained-state-of-the-art-ai-to-consumer-gpus/
- NVIDIA Jetson Orin module specifications (via search): https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/

**Not finished.** I did not open the full texts of the "via search" papers; I did not obtain TensorRT Edge-LLM's Orin NX
numbers, any MLC, ExecuTorch or vLLM measurement on this board, or an NVMe read rate for this box. The 26B and
duplicate-weight arithmetic are estimates awaiting N3 and N4.
