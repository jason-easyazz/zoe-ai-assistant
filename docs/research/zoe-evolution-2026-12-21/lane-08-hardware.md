---
type: research-evidence
title: "Lane 8: local and distributed AI hardware for Zoe (1, 3, 5 and 10 years)"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: What the present 16 GB Orin NX box can and cannot do, the bandwidth arithmetic that bounds every local model, the 2026 hardware landscape with sourced prices and measurements, distributed home designs, power and reliability hardware, and a measured-need rule for when any upgrade is justified.
---

# Lane 8: local and distributed AI hardware

Read-only research. Nothing was bought, installed, run, benchmarked or changed. The only commands run on the box were
`df -h /`, `free -m`, `nproc`, reading `/proc/device-tree/model` and `uptime` (all read-only, at 13:15 local time on
2026-12-21). Every web source was opened on 2026-12-21 unless marked otherwise; prices are given with the date the
source states.

Evidence labels: [DEMONSTRATED: who, where, source], [REPO: path:line], [HYPOTHESIS], [SPECULATIVE], [NOT VERIFIED],
plus [MEASURED TODAY] for the read-only commands above and [DERIVED] for arithmetic shown in full in this report.
A [DERIVED] number is only as good as its inputs, which are always named.

---

## 1. Question and scope

**This lane answers:**

1. What are the present box's real hardware limits, using numbers already measured and recorded in the repository?
2. What single law decides tokens per second for every local model, and what does it predict for 4B, 12B,
   26B-30B and 70B-class models on the hardware a household could buy?
3. What does the 2026 market actually offer (capacity, bandwidth, measured speed, power, noise, price, runtime
   maturity, 24/7 suitability), given that memory prices rose sharply in 2026?
4. How could a household split Zoe across machines (voice node, thinking node, room satellites), and what do the
   distributed-inference projects really cost in speed and maintenance?
5. What does it cost to run per year, what reliability hardware is missing, and what is the hardware roadmap at
   1, 3, 5 and 10 years?
6. What rule decides WHEN an upgrade is justified by a measured need rather than appetite?

**Constraints taken as given (not reopened here):** the live voice models are fixed today (Gemma 4 E4B QAT + MTP
brain, Moonshine v2 Medium speech-to-text, Kokoro text-to-speech) [REPO: docs/CANONICAL.md:24-26]
[REPO: docs/VISION.md:30-31]. Hardware is therefore framed as headroom for night thinking, a possible second node,
and future horizons, never as a reason to swap the voice path now.

**Left to other lanes:** which models Zoe should run in 3-10 years (models lane), continual learning and adapters
(learning lane; this lane only supplies their memory and compute arithmetic), memory architecture (memory lane),
speech model choice (speech lane), and the self-improver's governance. Where this lane's conclusions depend on those,
section 6 says so.

**Builds on, and does not repeat:** `docs/research/scout-setups-inference-hardware-2026-10-07.md` (the October
hardware scout) and `docs/research/inference-speech-stack-2026-10-03.md`. Where this report disagrees with them it
says so explicitly (section 5.4).

---

## 2. State of the art

### 2.1 The one idea that decides almost everything: decode is memory-bandwidth bound

**Problem it explains.** When a language model generates text one token at a time for one listener, every weight
that participates in that token must be read from memory once per token. Arithmetic per byte read is tiny (about two
floating-point operations per weight per token), so the processor waits on memory. The consequence is that
single-stream generation speed is set by memory bandwidth divided by bytes read per token, not by advertised
compute ("TOPS"). Prompt processing ("prefill") is the opposite: many tokens share one read of the weights, so it is
compute bound.

**Who has shown it, at what scale.** The llama.cpp project keeps public scoreboards of the same model (Llama 2 7B,
Q4_0, 3.56 GiB file) across devices. The ratio of measured generation speed to spec bandwidth is nearly constant
across a 25x range of hardware (section 3.2 works the numbers):

| Device | Spec bandwidth (GB/s) | Measured tg128 (tok/s) | Effective GB/s = tok/s x 3.82 GB | Efficiency |
|---|---|---|---|---|
| Apple M6 (12 GPU cores) | 170 | 35.74 | 136.5 | 0.80 |
| Apple M5 Pro (16 GPU cores) | 307 | 67.59 | 258 | 0.84 |
| Apple M4 Pro (20) | 273 | 50.74 | 194 | 0.71 |
| Apple M5 Max (40) | 614 | 119.92 | 458 | 0.75 |
| Apple M5 Ultra (80) | 1,228 | 179.10 | 684 | 0.56 |
| Jetson AGX Orin | 204.8 | 35.88 (flash attention on) | 137 | 0.67 |
| RTX 3090 | 936 [NOT VERIFIED] | 161.89 (flash attention on) | 618 | 0.66 |
| RTX 5090 | 1,792 [NOT VERIFIED today; search result only] | 300.40 (flash attention on) | 1,148 | 0.64 |

[DEMONSTRATED: llama.cpp community, Apple scoreboard https://github.com/ggml-org/llama.cpp/discussions/4167 and
CUDA scoreboard https://github.com/ggml-org/llama.cpp/discussions/15013, both opened 2026-12-21; the M5 and M6 rows
were measured on a newer commit than the older Apple rows, per the discussion]. The Jetson AGX Orin bandwidth is
NVIDIA's own figure [DEMONSTRATED: NVIDIA Jetson Orin page,
https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/].

**Strongest work against the fashionable view (that NPUs and TOPS are what matter for local LLMs).** Li, Qi and
Chen, "When NPUs Are Not Always Faster: A Stage-Level Analysis of Mobile LLM Inference", arXiv:2605.27435 (May 2026):
on a CPU-plus-NPU phone-class chip, the CPU beat the NPU in prefill by up to 1.6x; in decode the NPU gave only
1.05-1.2x; and more NPU offload raised energy by up to 51% [DEMONSTRATED: abstract,
https://arxiv.org/abs/2605.27435]. Jeff Geerling's review of the Raspberry Pi AI HAT+ 2 (Hailo-10H, 40 TOPS INT4,
8 GB on the HAT) found the Pi 5's own CPU "trounces" the Hailo for LLMs except near-parity on one 1.5B model, and
called it "a solution in search of a problem" [DEMONSTRATED: https://jeffgeerling.com/blog/2026/raspberry-pi-ai-hat-2;
the per-model numbers are only in charts I could not read as text].

### 2.2 Sparse (mixture-of-experts) models change the capacity-versus-bandwidth trade

**Problem solved.** A mixture-of-experts model stores many expert sub-networks but activates only a few per token.
Bytes read per token follow the ACTIVE parameters; memory needed follows the TOTAL parameters.

**Evidence.** On a 128 GB Strix Halo machine, Qwen3 30B-A3B (about 3B active) at Q4_K_M generates 86.1 tok/s while
dense Qwen2.5 32B at Q4_K_M generates 11.3 tok/s on the same box [DEMONSTRATED: visorcraft/strix-halo-llm-perf,
https://raw.githubusercontent.com/visorcraft/strix-halo-llm-perf/main/README.md]. On DGX Spark, gpt-oss-120B (MXFP4,
59.02 GiB, about 5B active) runs at 58.72 tok/s while the 7.54 GiB dense Qwen2.5-Coder 7B at Q8_0 runs at
29.43 tok/s [DEMONSTRATED: llama.cpp benches, https://github.com/ggml-org/llama.cpp/blob/master/benches/dgx-spark/dgx-spark.md,
build 7941, 2026-02-05].

**On Zoe's own box**, Gemma 4 26B-A4B with experts memory-mapped from disk decodes at about the same speed as the
dense 12B (5.9-6.8 tok/s) but prefills at about 43 tok/s against the 12B's 200, and keeps only about 3.4 GB resident
[working note `night-window-deep-dive-2026-12-13.md`:228-231, an untracked file in the coordinator's worktree, NOT in
the repository; its source is the night reports it calls VERIFIED; I did not read those reports]. The repository
records the profile and its arithmetic [REPO: docs/knowledge/night-window.md:617-642].

**Against it.** Expert memory-mapping makes the speed depend on what is in the page cache; once the experts do not
fit, decode is bound by storage random reads and CPU matrix work, not by memory bandwidth (section 3.4 shows the
efficiency collapses to about 0.14 on this box).

### 2.3 Unified-memory desktops (the "big memory, moderate bandwidth" class)

Common idea: one LPDDR5X pool shared by CPU and GPU on a 256-bit bus (about 256-273 GB/s), 64-128 GB. Large models
fit; dense models run slowly; sparse models run well.

| Machine | Memory / bandwidth | Measured generation (llama.cpp) | Idle / load power | Price (date of source) |
|---|---|---|---|---|
| NVIDIA DGX Spark (GB10) | 128 GB or 64 GB / 273 GB/s | gpt-oss-120B 58.72 tok/s; Qwen2.5-Coder 7B Q8_0 29.43; Gemma 3 4B QAT Q4_0 81.05 (depth 0) [DEMONSTRATED: llama.cpp benches link above] | idle about 22-45 W depending on firmware and display [NOT VERIFIED: search summaries of Tom's Hardware and ServeTheHome; the articles would not render] | 128 GB raised to $6,950, 64 GB at $4,999 (article 2026-10-02, sale from 2026-10-23) [DEMONSTRATED: https://hwbusters.com/news/nvidia-dgx-spark-64gb-arrives-at-4999-as-the-128gb-model-jumps-to-6950/]; launched at $3,999 |
| AMD Ryzen AI Max+ 395 ("Strix Halo") mini PCs | 128 GB / 256 GB/s (LPDDR5X-8000 x 256-bit = 8,000e6 x 32 B = 256 GB/s [DERIVED from the memory speed named in search results; AMD page not opened]) | Llama 3.1 70B Q4_K_M 5.1 tok/s; Qwen2.5 14B Q4_K_M 24.5; Qwen2.5 32B 11.3; Qwen3 30B-A3B 86.1; gpt-oss-120B 53.4 [DEMONSTRATED: visorcraft README] | idle 11-13 W at the outlet under Debian, peaks 98-144 W [DEMONSTRATED: ServeTheHome review of AMD's Ryzen AI Halo developer system, 2026-07-06, https://www.servethehome.com/amd-ryzen-ai-halo-developer-system-review-amd-goes-for-local-ai/6/] | AMD Ryzen AI Halo developer system $3,999 (same review, 2026-07-06); Framework Desktop 128 GB $3,449 (Phoronix, 2026-09-30) [NOT VERIFIED: page returned 403] |
| NVIDIA RTX Spark (announced Computex 2026) | up to 128 GB LPDDR5X, 256-bit; bandwidth not listed by NVIDIA; desktop 140 W | none found | not found | not listed by NVIDIA [DEMONSTRATED: spec page https://nvidia.com/en-us/products/rtx-spark/specifications] |

Software maturity for llama.cpp-class runtimes: DGX Spark has an official llama.cpp benchmark file and CUDA support;
Strix Halo runs well on Vulkan (RADV) and ROCm, with the backend choice changing results by tens of percent
[DEMONSTRATED: visorcraft README section 5]. Both run Linux, which fits Zoe's tooling.

### 2.4 Apple silicon (Mac mini and Mac Studio)

| Machine | Memory / bandwidth | Measured (Llama 2 7B Q4_0 tg128) | Idle / max power at the wall | Price |
|---|---|---|---|---|
| Mac mini M6 | 16 GB at 153 GB/s; 24 or 32 GB at 170 GB/s [DEMONSTRATED: Apple spec page https://images.apple.com/mac-mini/specs/] | 35.74 tok/s | 4 W / 70 W [DEMONSTRATED: Apple support 103253, https://support.apple.com/en-us/103253] | from $899 [NOT VERIFIED: search summaries of TechRepublic and MacRumors; Apple's page showed no price] |
| Mac mini M5 Pro | 24-64 GB / 307 GB/s | 67.59 tok/s | 6 W / 145 W (64 GB config) | from $1,699 [NOT VERIFIED, same] |
| Mac Studio M5 Max | 36-128 GB / up to 614 GB/s | 119.92 tok/s | not found | from $2,499 (36 GB) [DEMONSTRATED: 9to5Mac 2026-08-25, https://9to5mac.com/2026/08/25/apple-unveils-next-generation-mac-studio-with-m5-max-and-m5-ultra/] |
| Mac Studio M5 Ultra | 96-512 GB / up to 1.2 TB/s | 179.10 tok/s | not found; a previous-generation M3 Ultra idled under 10 W [DEMONSTRATED: Geerling, below] | from $5,499 (96 GB), same source |

Apple's acoustic figure for the Mac mini is "5 dBA at idle" (typical) [DEMONSTRATED: Apple spec page]. That idle
power (4-6 W) is the lowest of any machine in this report.

Caveats that matter to Zoe: the October scout recorded that llama.cpp's MTP speculative decoding was a net loss on
Metal in one report, while MLX-based tools gained [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:104-108;
I did not re-open those sources]. Kokoro's canonical runtime is a PyTorch/CUDA sidecar [REPO: docs/CANONICAL.md:26],
so moving Kokoro to a Mac is a change to a canonical row, not a free move [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:133].

### 2.5 Jetson modules (the present family and its successor)

| Module | Memory / bandwidth | Power | Price, old to new (NVIDIA FAQ, reported 2026-07-22) |
|---|---|---|---|
| Orin NX 16 GB (Zoe's) | 16 GB LPDDR5 / 102.4 GB/s; 1024-core Ampere at 1173 MHz in Super mode | 10-40 W | $599 to $999 (1,000-unit price) |
| AGX Orin 64 GB | 64 GB / 204.8 GB/s | 15-60 W | $1,599 to $2,999 |
| AGX Orin 32 GB | 32 GB / 204.8 GB/s | 15-60 W | $899 to $1,799 |
| Jetson T4000 (Thor family) | 64 GB LPDDR5X / 273 GB/s; 1536-core Blackwell | 40-70 W | $1,999 to $2,999 |
| Jetson T5000 / AGX Thor developer kit | 128 GB / 273 GB/s; 2560-core Blackwell | 40-130 W | T5000 $2,999 to $4,999; developer kit $3,499 to $5,499 |

Sources: specifications [DEMONSTRATED: https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/
and https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-thor.md]; prices [DEMONSTRATED: CNX
Software, 2026-07-22, https://cnx-software.com/2026/07/22/nvidia-increases-the-price-of-jetson-modules-and-devkits-by-up-to-101].
Module prices are 1,000-unit prices; single units cost more. The NVIDIA AGX Orin row in the CUDA scoreboard
(35.88 tok/s on Llama 2 7B Q4_0) is the only Jetson row there.

Reading: a Thor-class module has the same 273 GB/s as DGX Spark at a similar or higher price, with a robotics
software stack. Neither the October scout [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:96-99]
nor this lane finds a reason for a household to buy one.

### 2.6 Discrete consumer GPUs

Highest bandwidth per device and the most mature CUDA stack, but small memory (24-32 GB per card), high idle power
in a desktop host, fan noise under load, and 2026 prices far above list. RTX 5090: US market $3,500-4,500 and EU
listings above EUR 5,000 [NOT VERIFIED: search summaries of Guru3D, TweakTown, Tom's Hardware; no December 2026
price found]. A used RTX 3090 (24 GB, about 936 GB/s [NOT VERIFIED]) is the classic budget card; I found no current
price. Measured speeds: section 2.1 table.

### 2.7 NPUs in mini PCs, Intel and Qualcomm edge parts

Intel Panther Lake's NPU ran Llama 3.2 1B through OpenVINO at 65.26 tok/s, first token 275 ms [NOT VERIFIED: a
LinuxLinks review seen only as a search summary]. For Snapdragon X-class chips the sources disagree on whether
llama.cpp uses the Hexagon NPU at all [NOT VERIFIED: search summaries]. Neither has a mature llama.cpp NPU path for
Gemma-class models today; with section 2.1's evidence that decode is bandwidth bound, an NPU does not lift the
ceiling that matters. Verdict: not a fit for Zoe's brain; possibly relevant for always-on wake-word or small vision
tasks where watts matter more than tokens.

### 2.8 Low-power ARM boards and the panel class

Raspberry Pi 5 prices rose repeatedly in 2026: the 16 GB board launched at $120 (January 2025) and was reported at
$205 and later $385 [NOT VERIFIED: Tom's Hardware headline seen, body did not render]. The AI HAT+ 2 launched at
$130 and Raspberry Pi's product page now lists $200 [NOT VERIFIED: search summary]. Zoe's panel is already a Pi 5
with 8 GB, about 6.5 GB of it free, and no fan, idling at 76-82 C with a history of throttling
[REPO: docs/IDEAS.md:237] [REPO: docs/knowledge/incident-runbook.md:803-805].

### 2.9 Accelerators for speech

I found no dedicated consumer speech-recognition or speech-synthesis accelerator with published numbers for
Moonshine- or Kokoro-class models. The October scout measured the Kokoro-on-Pi option from a third-party port at a
real-time factor of 0.51-0.65 and first audio of 0.72-0.93 s against the Orin's about 0.3 s, and rejected it
[REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:77]. Kokoro on CUDA runs at a real-time factor
of about 0.08 and slower than real time on CPU [REPO: docs/CANONICAL.md:26]. Speech on a GPU you already own is the
state of the art for a household; a speech accelerator is not a category worth buying today [HYPOTHESIS: settled by
any published Moonshine/Kokoro number on an accelerator beating the Orin's GPU at equal watts].

### 2.10 Distributed inference across machines

- **llama.cpp RPC.** A host spreads weights and KV cache across remote `ggml-rpc-server` instances weighted by their
  memory, over TCP or RDMA (Linux RoCEv2 NICs; macOS 26.2+ over Thunderbolt 5). The project calls it "a proof of
  concept, fragile and insecure" and says never to run it on an open network [DEMONSTRATED: README
  https://github.com/ggml-org/llama.cpp/blob/master/tools/rpc/README.md]. **Measured overhead:** on two Strix Halo
  machines linked by USB4 (about 9.4 Gbit/s effective), the same Qwen3-Coder-Next Q6_K_XL model generated about
  38.65 tok/s on one host and about 26.3 tok/s split across two: about 32% slower [DEMONSTRATED: visorcraft README
  sections 5-6; different backends were best in each case, so the comparison is approximate].
- **exo.** Apache-2.0, MLX backend, tensor parallelism, RDMA over Thunderbolt 5; on Linux it runs on CPU only ("GPU
  support for Linux platforms is under development") [DEMONSTRATED: https://github.com/exo-explore/exo]. So it cannot
  use a Jetson's GPU today. Geerling's four-Mac-Studio test (about $39,600 of hardware) reached about 32 tok/s on
  Qwen3 235B; llama.cpp RPC slowed as nodes were added; some exo model loads failed, a TCP benchmark over Thunderbolt
  crashed and rebooted machines, and enabling RDMA needs a Recovery-mode command [DEMONSTRATED:
  https://jeffgeerling.com/blog/2025/15-tb-vram-on-mac-studio-rdma-over-thunderbolt-5].
- **Function split (the Home Assistant "Wyoming" pattern).** Speech-to-text, text-to-speech, wake and the LLM each
  live wherever they run best and talk over the network. The October scout noted that Zoe's panel lane already has
  this shape [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:83-90].

**Reading.** Splitting ONE model across machines buys capacity (a model too big for any one box), never single-stream
speed: every token still passes through every layer in sequence, and the network adds latency per token. Splitting
FUNCTIONS across machines is the mature, maintainable pattern.

### 2.11 Memory prices: the 2026 reversal

- NVIDIA raised every Jetson price by 33-101% (2026-07-22) [DEMONSTRATED: CNX Software above].
- DGX Spark 128 GB went from $3,999 at launch to $6,950 (October 2026) [DEMONSTRATED: Hardware Busters above, which
  cites Micron's warning that DRAM supply stays tight through 2028].
- TrendForce (2026-11-27): conventional DRAM contract price increases narrow through 2027, may level off in the
  second half of 2027, and decline from the first quarter of 2028 in the base case; a bear case starts declines in
  the fourth quarter of 2027 [DEMONSTRATED: https://www.trendforce.com/presscenter/news/20261127-13327.html; the
  press release gives no percentages and says nothing specific about LPDDR].

This is the single most important market fact for timing: **cost per GB of fast memory is not monotonic**. 2026
reversed a decades-long decline.

---

## 3. Foundations

### 3.1 Definitions

- `B` = spec memory bandwidth of the device the weights are read from (GB/s, 1 GB = 1e9 bytes).
- `eta` = achieved fraction of `B` during decode (dimensionless, 0-1).
- `P_active` = parameters read per generated token (all parameters for a dense model; active ones for a sparse one).
- `b` = bits per weight of the quantisation, including scales (Q4_0 = 4.5 bits; Q4_K_M about 4.8-4.9; Q8_0 = 8.5;
  F16 = 16). The Q4_0 and Q8_0 figures follow from their block layout (32 weights plus one 16-bit scale per block).
- `S_w = P_active x b / 8` = weight bytes read per token.
- `S_kv(ctx)` = key/value cache bytes read per token at context length `ctx` (grows linearly with context).
- `r` = tokens accepted per speculative verification pass (1 with no speculation).

### 3.2 The decode law

```
decode tok/s  <=  r x eta x B / (S_w + S_kv(ctx) + S_other)
```

Derivation: each forward pass streams the active weights once, plus the KV cache for attention, plus small
activations (`S_other`). Time per pass is at least bytes / (eta x B). Speculative decoding (MTP on Zoe) verifies
several drafted tokens in ONE pass, multiplying by `r`. Batching `n` independent streams also shares one weight read
across `n` tokens, so AGGREGATE throughput rises roughly n-fold until compute or KV reads dominate; per-stream speed
does not.

Calibration of `eta` from published measurements (section 2.1 table): 0.56-0.84 on Apple, 0.64-0.67 on CUDA GPUs
and AGX Orin, 0.85 for a 70B on Strix Halo (Llama 3.1 70B Q4_K_M at about 42.8 GB [DERIVED: 70.55e9 x 4.85 / 8;
the README does not state the file size] x 5.1 tok/s = 218 GB/s of 256), and 0.75-0.87 on DGX Spark (Gemma 3 4B QAT:
2.35 GiB = 2.52 GB x 81.05 = 204 GB/s of 273; Qwen2.5-Coder 7B Q8_0: 8.10 GB x 29.43 = 238 GB/s of 273). **Planning
value: eta = 0.65 for a well-supported GPU path; 0.45 when part of the model runs on a Jetson's CPU (Zoe's measured
12B; section 3.4).**

Prefill is compute bound: `prefill tok/s ~ FLOPS_eff / (2 x P_active)`. That is why the 26B-A4B's prefill fell to
about 43 tok/s on this box when its experts ran on the CPU.

### 3.3 Memory capacity on a 16 GB shared-memory box

On a Jetson, CPU and GPU share one 16 GB pool, so everything competes: the operating system, Zoe's services, the
voice stack and any model. The night window's own budget formula is:

```
need = model file + KV + compute (600 MiB) + floor (1,200 MiB) + night job processes (700 MiB)
KV(ctx) = (8,192 x ctx + 189,000,000) x bytes_per_element   (f16 2, q8_0 1.0625, q4_0 0.5625)
```

[REPO: docs/knowledge/night-window.md:67]. Worked: the 12B QAT file at ctx 8192 with q8_0 KV needs
6,653 + 260 + 600 + 1,200 + 700 = 9,412 MiB, against about 12,600 MiB available after Zoe's day services stop
[REPO: docs/knowledge/night-window.md:416-427].

Two Jetson-specific effects the arithmetic cannot see:

1. **Contiguous allocation.** The 12B's GPU weights are ONE CUDA buffer; a load can fail with plenty of free memory
   when too little of it is in free blocks of 2 MB and up [REPO: docs/knowledge/night-window.md:85]. Full GPU offload
   of the 12B failed on every variant (a single 6,638 MiB allocation) with 12.4-12.5 GB available
   [REPO: docs/knowledge/night-window.md:256-258].
2. **Weights held twice.** On JetPack 6.2, llama.cpp keeps a CPU-side file copy beside the GPU copy; in October the
   brain's process held 2.03 GB of file-backed memory, 1.95 GB of it locked [REPO: docs/research/inference-speech-stack-2026-10-03.md:94].
   Seeed measured a 40% drop in post-load memory for a 27B on AGX Orin 32 GB under JetPack 7.2 [REPO:
   docs/research/scout-setups-inference-hardware-2026-10-07.md:29-36; not re-opened today], unmeasured on an Orin NX.

### 3.4 Worked examples (the numbers that decide upgrades)

All rows: `tok/s ~ r x eta x B / S_w` with KV ignored at short context (add about 5-20% cost at 8k context for
these model shapes). "Fits" means weights + 8k KV + working space fit in the device's memory with the OS.

**4B class (Zoe's live brain, Gemma 4 E4B QAT, Q4_K_XL file 4.22 GB).** Weights actually streamed per token are the
transformer blocks, 2,118.5 MiB = 2.22 GB; the per-layer embedding table (1,512 MiB) and token embedding stay on the
CPU side and contribute one row per token [REPO: docs/research/inference-speech-stack-2026-10-03.md:99-102].

- Ceiling on this box without speculation: 102.4 / 2.22 = 46 tok/s at eta = 1; 30 tok/s at eta = 0.65.
- Measured: 23.4 tok/s decode median WITH MTP, first token 99 ms, prefill 272 tok/s, MTP acceptance 43.2%, 3.26 GB
  of GPU memory (llama.cpp b13004) [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:34,40].
- Reading [HYPOTHESIS]: 23.4 tok/s with MTP is below the eta = 0.65 no-speculation ceiling, so the live 4B on this
  box is NOT purely bandwidth bound; per-pass fixed costs (kernel launches at a pinned 1173 MHz GPU clock, the MTP
  draft, sampling, the CPU-side embedding lookups) and contention from other processes on the same memory bus are
  candidates. Test that would settle it: read llama-server's own per-pass timing with MTP off vs on in a brain-stop
  window and compute eta; if eta < 0.5 with MTP off, hardware bandwidth is not the binding limit for the 4B.
- On other hardware [DERIVED]: M6 Mac mini (170 GB/s, eta 0.80) about 61 tok/s; DGX Spark/Strix Halo
  (256-273 GB/s, eta 0.75) about 87-92 tok/s; consistent with DGX Spark's measured Gemma 3 4B QAT 81 tok/s.

**12B class (the night model today, Gemma 4 12B QAT q4_0 file 6,653 MiB = 6.98 GB).**

- Ceiling on this box: 102.4 / 6.98 = 14.7 tok/s at eta = 1; 9.5 at eta = 0.65.
- Measured: 6.5-6.9 tok/s sustained decode, 156-159 tok/s prefill at `-ngl 34` [REPO: docs/knowledge/night-window.md:427];
  6.89 at `-ngl 38` (loads only on an unfragmented box) [REPO: docs/knowledge/night-window.md:236-238,244-254].
  So eta = 6.7 x 6.98 / 102.4 = 0.46 [DERIVED].
- Reading [HYPOTHESIS]: the shortfall is the 14 or so layers left on the CPU (the Cortex-A78AE cluster reaches
  only part of the memory bandwidth) and the impossibility of full offload on JetPack 6.2. The repository already
  names JetPack 7.2 as the lever [REPO: docs/knowledge/night-window.md:258]. If full offload worked at eta 0.65,
  the same 12B would run at about 9.5 tok/s on the SAME hardware: a 40% gain for no purchase.
- On other hardware [DERIVED]: about 19 tok/s on an M6 Mac mini; 25-30 on a 256-273 GB/s unified-memory box;
  80+ on a 24 GB discrete GPU.

**26B-30B class.**

- Dense 27B at Q4_K_M (about 16.5 GB [DERIVED: 27e9 x 4.9 / 8]): does not fit beside anything on a 16 GB box.
  At eta 0.65: 10 tok/s on 256 GB/s; 12 on M5 Pro (307); 24 on M5 Max (614); 37 on an RTX 3090 if it fits in 24 GB
  with short context [DERIVED]. Published anchor: Qwen2.5 32B Q4_K_M at 11.3 tok/s on Strix Halo [DEMONSTRATED:
  visorcraft].
- Sparse 26B-A4B (Zoe's `26b-tuned` profile, file 13,770 MiB; experts 12,251 MiB) [working note
  `night-26b-trial-run-sheet-2026-12-07.md`:39-40, untracked, not in the repository]. Active bytes about
  4e9 x 4.5 / 8 = 2.25 GB [DERIVED; the active parameter count is taken from the model name "A4B"]. Ceiling on this
  box at eta 0.65 if everything were resident on the GPU: about 30 tok/s. Measured with experts memory-mapped:
  5.9-6.8 tok/s, i.e. eta about 0.14 [DERIVED from the working note's figures]. The gap is storage and CPU, not
  bandwidth: it is a capacity problem (13.8 GB of weights on a 16 GB box with the OS), which only more memory or a
  smaller quantisation solves. On a 64 GB, 256-273 GB/s box, everything resident: about 75-80 tok/s ceiling at eta
  0.65 [DERIVED]; the October scout recorded a third-party DGX Spark measurement of Gemma 4 26B-A4B at 40.9 tok/s
  without MTP and 108.8 with MTP under vLLM FP8 [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:100;
  source not re-opened today, NOT VERIFIED].

**70B class (dense, Q4_K_M, about 42.8 GB).**

- Never fits on the present box. Needs 48 GB or more.
- Measured: 5.1 tok/s on Strix Halo [DEMONSTRATED: visorcraft]. Predicted at eta 0.65-0.85 [DERIVED]: DGX Spark
  4.1-5.4; M5 Pro 64 GB (307 GB/s) 4.7-6.1 (fits only with short context); M5 Max 128 GB (614) 9.3-12; M5 Ultra
  (1,228, eta 0.56) about 16; two 32 GB discrete GPUs with layers split (each streams half; passes are sequential)
  about 27 [DERIVED: 0.65 x 1,792 / 42.8].
- Reading: a dense 70B is a 5 tok/s model on every box a household could reasonably buy in 2026 except an Ultra-class
  Mac or a multi-GPU desktop. At 5 tok/s a 400-token night reflection takes 80 s per call; acceptable for night work,
  unusable for voice.

**Time budget of the night window (why speed matters only up to a point).** The window has about 52 minutes for jobs
(about 02:52 to 03:43) [REPO: docs/knowledge/night-window.md:430]. Today's measured night work on the 26B is about
4 minutes in an 82-minute slot [working note `night-window-deep-dive-2026-12-13.md`:228-229, untracked]. So today the
binding constraint at night is **memory to load a better model and quality**, not tokens per second.

### 3.5 Training and adaptation arithmetic (for the learning lane)

Full fine-tuning with Adam needs about 16 bytes per parameter (16-bit weights 2, gradients 2, two 32-bit optimizer
moments 8, a 32-bit master copy 4) plus activations: a 4B model needs about 64 GB, far beyond this box [DERIVED,
standard mixed-precision accounting]. LoRA-style adapters train a small fraction of parameters on a frozen, possibly
4-bit, base (QLoRA); the frozen 4B base at 4.5 bits is about 2.3 GB, plus adapter, optimizer state for the adapter
only, and activations for short sequences: plausibly 4-6 GB, which fits only inside a night window with the voice
stack stopped [HYPOTHESIS: settled by one measured QLoRA step on this box in the night window, peak memory recorded].
The repository's router fine-tuning (FunctionGemma 270M) already trains at this scale [REPO: docs/CANONICAL.md:48-60].
Anything learned into weights or adapters is blocked on the "forgotten means forever" question (section 11).

### 3.6 Energy arithmetic

`annual kWh = average watts x 8,766 h / 1,000`. **Tariff assumption (stated, not a place): 0.35 currency units per
kWh**; costs scale linearly with any other tariff. So **every continuous watt costs about 3.07 units a year**.

---

## 4. Zoe today

### 4.1 The present box (what is true, with sources)

| Item | Value | Source |
|---|---|---|
| Module | Jetson Orin NX 16 GB in Super mode, 8 Cortex-A78AE cores, on a third-party carrier | [REPO: docs/research/inference-speech-stack-2026-10-03.md:82] [MEASURED TODAY: device-tree model, `nproc` = 8] |
| Software | JetPack 6.2 (L4T R36.4.3), driver 540.4, CUDA 12.6 (October reading) | [REPO: docs/research/inference-speech-stack-2026-10-03.md:83] |
| Power mode | MAXN_SUPER with `jetson_clocks` at boot; GPU pinned at 1173 MHz | [REPO: docs/research/inference-speech-stack-2026-10-03.md:84-85] [REPO: docs/knowledge/night-window.md:318] |
| Memory | 15,655 MiB total; 889 MiB available, 5,733 MiB of 51,199 MiB swap in use, 45 days of uptime | [MEASURED TODAY: `free -m`, `uptime`] |
| Memory bandwidth | 102.4 GB/s LPDDR5 | [DEMONSTRATED: NVIDIA Jetson Orin page] |
| Storage | 1.8 TB NVMe, 706 GB used (41%); holds a 50 GB swapfile | [MEASURED TODAY: `df -h /`] [REPO: docs/knowledge/memory-pressure-profile.md:75] |
| Thermal | SoC about 47 C at a night-window reading; the window warns within 10 C of the 85 C lowest trip; throttling was not the cause of an October speed dip | [REPO: docs/knowledge/night-window.md:317-329,361] |
| Live brain | 23.4 tok/s decode, 99 ms first token, 3.26 GB GPU memory | [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:34,40] |
| Kokoro | about 2.3 GB unified memory; CUDA load-bearing | [REPO: docs/CANONICAL.md:26] |
| Night model | 12B default (6.5-6.9 tok/s); `26b-tuned` profile exists, default `12b` | [REPO: docs/CANONICAL.md:133-135] [REPO: docs/knowledge/night-window.md:617-628] |
| Panel | Raspberry Pi 5, 8 GB, about 6.5 GB free, no fan, idles 76-82 C | [REPO: docs/IDEAS.md:237] [REPO: docs/knowledge/incident-runbook.md:803-805] |
| Power draw | **never measured at the wall**; module rating 10-40 W | [DEMONSTRATED: NVIDIA page]; no repository record found (searched docs/knowledge and docs/research for watts, nvpmodel, tegrastats) |

### 4.2 The real limits, in order of how often they bite

1. **Memory capacity and fragmentation, not bandwidth, is the daily limit.** Today 889 MiB is available with 5.7 GB
   swapped [MEASURED TODAY]; in October the audit saw 0.28-0.50 GB [REPO: docs/research/inference-speech-stack-2026-10-03.md:88];
   a 2026-08 sample saw 190 MiB [REPO: docs/knowledge/memory-pressure-profile.md:216]. The voice stack survives this
   only because of per-unit `MemorySwapMax=0` guards [REPO: docs/knowledge/memory-pressure-profile.md:15-18].
   RAM-latency work kept a 1.5-2 GB voice floor [REPO: docs/research/bakeoff-ram-latency-optimisation-2026-10-06.md:38-45].
   Much of the pressure is engineering-agent sessions on the same box, not Zoe [REPO: docs/knowledge/memory-pressure-profile.md:185].
2. **GPU contiguous allocation on JetPack 6.2** caps the 12B at partial offload [REPO: docs/knowledge/night-window.md:256-258].
3. **Bandwidth** (102.4 GB/s) caps the 12B at about 9.5 tok/s even if fully offloaded, and any dense 27B+ below 4 tok/s
   [DERIVED, section 3.4].
4. **Storage** holds the 26B's experts and a swapfile; NVMe reads do not wear flash, swap writes do [HYPOTHESIS about
   the wear share: settled by reading the drive's SMART "percentage used" and data-units-written twice a month apart].

### 4.3 Exists versus runs

- **Runs:** the single-box design; per-unit memory guards; the night window on the 12B; the off-box encrypted backup
  design and drill [REPO: docs/knowledge/offbox-backup.md:4] (whether the nightly job is running today I did not verify).
- **Merged, off:** the `26b-tuned` night profile (default `12b`) [REPO: docs/knowledge/night-window.md:617-640].
- **Planned only / pinned:** JetPack 7.2 trial on a spare NVMe (ranked first in October; I found no record that it
  ran) [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:123]; a second box (October recommendation:
  Mac mini M6 32 GB) [REPO: same file:133]; a separate small box for camera understanding ("Keystone", about 4 GB,
  not on the Jetson) [REPO: docs/IDEAS.md:245-251]; a 22 MB vision model to run on the panel's Pi [REPO: docs/IDEAS.md:237];
  a full-duplex speakerphone for a wake greeting [REPO: docs/IDEAS.md:254].
- **Not found anywhere:** a wall-power measurement, an uninterruptible power supply, a hardware watchdog
  configuration, NVMe wear tracking, or a spare-box recovery drill. (Searched docs/knowledge, docs/ROADMAP.md,
  docs/PLANS.md, docs/IDEAS.md for UPS, watchdog, wake-on, second node.)

### 4.4 What earlier research concluded, and where this lane stands

- October scout: "a bigger Jetson is now a bad buy; Apple silicon is the best RAM-per-dollar and bandwidth-per-dollar
  left" [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:22-28]. **Agree on Jetson. Partly disagree
  on Apple**: the base M6 16 GB is 153 GB/s, not 170 (Apple's own page), and a 256-273 GB/s Linux unified-memory box
  idling at 11-13 W now exists with measured llama.cpp numbers; see 5.4.
- October scout's top action, the JetPack 7.2 trial: **agree, and promote it** because section 3.4 shows the 12B runs
  at eta 0.46 on this box; the software lever is worth about +40% at zero hardware cost [HYPOTHESIS].
- October scout's single hardware recommendation (buy a Mac mini M6 32 GB as a speech + memory + zoe-data box):
  **disagree as a present action** (5.4).

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

- No power, wear or reliability instrumentation for the hardware itself (4.3).
- No uninterruptible power and no tested clean-shutdown path; a power cut mid-write risks Postgres and the vector
  store [HYPOTHESIS: Postgres is designed to recover from a crash with its write-ahead log intact; the risk is storage
  that lies about flushes. Settled by a pulled-plug drill on a lab copy].
- The night window cannot use all the memory a 16 GB box has because day services must stop; every night is a full
  stop-and-restore cycle with load-failure modes [REPO: docs/knowledge/night-window.md:478-492 section headings].

### 5.2 Where Zoe is ahead

- A measured memory budget per unit and a fit-or-refuse loader with fragmentation awareness [REPO: docs/knowledge/night-window.md:65-85];
  most hobby projects simply crash.
- Time-sharing one GPU between a day voice stack and a night thinking model: the same 16 GB does two jobs. Most
  local-assistant projects assume either one model forever or a big always-on server.
- Model-loading through a URL seam: the night jobs reach the model through `GEMMA_SERVER_URL` and a proxy
  [REPO: docs/knowledge/night-window.md:624]. That seam is what makes a remote thinking node cheap to try (E5).

### 5.3 Opportunities mainstream personal-AI projects are not pursuing

1. **Batch the night, not the day.** Decode is bandwidth bound per stream (3.2), so running 2-4 independent night
   jobs at once shares each weight read and should raise aggregate throughput close to linearly, at about 260 MiB of
   KV per extra 8k slot. The window forces `--parallel 1` because draft-MTP leaks between slots upstream, but "the
   12B has no draft" [REPO: docs/knowledge/night-window.md:69]. Evidence that batching multiplies aggregate
   throughput on llama.cpp exists as batched-bench tables in the DGX Spark benchmark file [DEMONSTRATED: present but
   not extracted by me; NOT VERIFIED as numbers]. Personal-AI projects copy server batching for many users; few use
   it to multiply one household's overnight thinking on a small box. Experiment E1.
2. **Treat eta (bandwidth efficiency) as the hardware key performance indicator.** A ledger that divides measured
   tok/s x bytes per token by spec bandwidth tells you whether the fix is software (eta low: the 12B at 0.46, the
   26B at 0.14) or hardware (eta already 0.65+). The fashion is to compare TOPS or price; section 2.1 shows TOPS do not
   predict decode at all. Implement-now item H2.
3. **Energy-proportional thinking: a big node that sleeps 22 hours a day.** The always-on part of a household
   assistant (wake, speech, a small brain) needs little; the heavy part (night reflection, digest, a large model)
   needs a lot for about an hour. A wake-on-demand thinking node at 150 W for 1.5 hours a night costs about 82 kWh a
   year [DERIVED: 150 x 1.5 x 365 / 1,000], about 25 units at the assumed tariff, against about 350-700 kWh for an
   always-on desktop. Commercial assistants assume a cloud that never sleeps; hobby projects assume one always-on
   box. Experiment E5.
4. **Sparse models with storage-backed experts for latency-tolerant work.** The 26B-A4B already runs on a 16 GB box at
   the 12B's speed (2.2). For night work where 6 tok/s is enough, a larger sparse model with experts streamed from
   NVMe is a capacity lever no consumer project markets. The trade (prefill 4-5x slower) is acceptable at night.
   [HYPOTHESIS: settled by the paired 12B-vs-26B quality run the working note already plans.]

### 5.4 Challenging a conventional approach and one of Zoe's own assumptions

- **Conventional approach challenged: "local AI needs a bigger GPU or an NPU".** For Zoe today the bigger risks are
  memory capacity, fragmentation, power loss and recovery. The measured gains available on the present box (JetPack
  7.2: hypothesised +40% for the 12B; night batching: hypothesised 1.6-3x aggregate) exceed what a mid-price purchase
  buys, and NPUs do not move the decode ceiling (2.1).
- **Zoe's assumption challenged: "the next hardware dollar is an always-on Mac mini as the speech + memory box"**
  [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:133]. Four reasons to stop and re-decide:
  (a) it moves Kokoro off its canonical CUDA runtime and puts a network hop into the voice path, which the voice
  replay gate would have to re-baseline [REPO: docs/CANONICAL.md:26] [REPO: AGENTS.md:23];
  (b) it makes the voice path depend on TWO machines, doubling the failure surface of the one feature that must
  always work; (c) the measured problem at night is capacity for a better model, which a 32 GB, 170 GB/s box solves
  only partly (a 26B-A4B fits; a dense 27B at Q4, about 16.5 GB, runs at about 8 tok/s [DERIVED:
  0.8 x 170 / 16.5 = 8.2]); (d) 2026 memory prices are at a peak with a forecast plateau in late 2027 (2.11). The better shape is
  ADR-H3: the voice path stays on one box; any second box is a thinking node that the day path never depends on.

### 5.5 Assumptions about "Samantha-grade" hardware worth stating plainly

- A 12B-class model at 6-7 tok/s is enough for nightly reflection at a household's volume today (3.4).
- A 70B-class dense model at about 5 tok/s on a $3,500-7,000 box is not a meaningful step for night work over a
  well-chosen sparse model, and is useless for voice (3.4).
- The first hardware that would genuinely change what Zoe can be is a box that holds the day voice stack AND a
  26-30B-class model at the same time, so night-quality thinking is available by day without stopping the voice
  stack. Arithmetic: voice stack about 3.3 (brain) + 2.3 (Kokoro) + 1.1 (zoe-data with Moonshine) + 0.4 (router)
  = about 7.1 GB [REPO: docs/research/inference-speech-stack-2026-10-03.md:94-97; docs/CANONICAL.md:26] plus a
  26B-A4B fully resident (about 14 GB at Q4) plus 8k KV and the OS: about 25-28 GB [DERIVED]. **32 GB is the
  threshold; 64 GB is comfortable.** That is the 3-5 year target for the voice node (section 9).

---

## 6. Classification

| # | Proposal | Class | Horizon | Depends on | Evidence |
|---|---|---|---|---|---|
| H1 | Measure wall power of the box (plug-in meter) and log the module's own power rails (`tegrastats` input-rail reading, read-only) to a daily summary | IMPLEMENT NOW | 1 | nothing | [REPO: section 4.1, never measured]; [DERIVED: 3.6] |
| H2 | Bandwidth-efficiency (eta) ledger: compute eta for every brain and night-model speed record already written (engine bench, night reports) and print it beside tok/s | IMPLEMENT NOW | 1 | read-only over existing records | [DEMONSTRATED: 2.1 table]; [DERIVED: 3.4] |
| H3 | NVMe health tracking: SMART "percentage used", data units written, media errors, weekly, alert at 70% used | IMPLEMENT NOW | 1 | owner OK for a read-only root command | [HYPOTHESIS: swap is the main writer, 4.2] |
| H4 | Uninterruptible power supply with a USB signal and a tested clean-shutdown sequence (Postgres, vector store, then the box); the network switch and wireless access point on the same supply | IMPLEMENT NOW (owner purchase) | 1 | owner product choice (13) | [HYPOTHESIS: 5.1; settled by a pulled-plug drill on a lab copy] |
| H5 | Spare boot NVMe imaged from the live system and a written "replacement box" drill (new module or new carrier, restore from the off-box backup) | IMPLEMENT NOW | 1 | off-box backup [REPO: docs/knowledge/offbox-backup.md:4] | [HYPOTHESIS: recovery time unknown until drilled] |
| H6 | Hardware watchdog: confirm the Tegra hardware watchdog is armed and systemd `RuntimeWatchdogSec` is set, so a kernel hang reboots the box | PROTOTYPE (read-only check first; changing it touches the live box) | 1 | owner OK | [NOT VERIFIED: I did not read the box's watchdog state] |
| E1 | Night batching: `--parallel 2/4` for the 12B in a daytime rehearsal window | PROTOTYPE | 1 | night window [REPO: docs/knowledge/night-window.md:669+]; night-quiet rules | [HYPOTHESIS: 3.2, 5.3-1] |
| E3 | JetPack 7.2 on a separate NVMe: full 12B offload, memory after load, voice-path parity | PROTOTYPE | 1 | spare NVMe (H5), voice replay gate | [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:29-36,123]; [HYPOTHESIS: 3.4] |
| E5 | Wake-on-demand thinking node through the night model URL seam, using a borrowed or existing machine first | PROTOTYPE | 1-3 | E1, models lane, forget-reach (11) | [REPO: night-window.md:624]; [DERIVED: 5.3-3] |
| E7 | Panel thermal fix (passive or active cooler on the Pi) before any new panel workload (Mirage, wake greeting) | PROTOTYPE (tiny) | 1 | owner purchase | [REPO: incident-runbook.md:803-805] |
| H7 | Voice-node replacement specification: at least 32 GB (64 preferred), at least 200 GB/s, CUDA or another runtime the voice replay gate passes on, under 15 W idle, fanless or under 30 dBA | LONG-TERM RESEARCH (decided at the 3-5 year review) | 3-5 | models lane; speech lane; DRAM prices | [DERIVED: 5.5]; [SPECULATIVE: product availability] |
| H8 | Cross-machine model splitting (llama.cpp RPC, exo) for any household workload | LONG-TERM RESEARCH (do not pursue) | 5-10 | a workload that needs > 128 GB | [DEMONSTRATED: 2.10, 32% slower, insecure by its authors' statement] |
| H9 | Watch list: in-memory compute, photonic interconnect, neuromorphic parts, new memory types | LONG-TERM RESEARCH | 10 | none | [SPECULATIVE: section 9.4] |
| H10 | Room satellites beyond the panel (microphone + speaker nodes doing wake and audio only) | LONG-TERM RESEARCH here; owned by the panel/voice lanes | 3 | speech lane, communications plans [REPO: docs/IDEAS.md:56] | [REPO: docs/research/scout-setups-inference-hardware-2026-10-07.md:83-90] |

---

## 7. Experiment specifications

Common rules for every experiment: no household data (synthetic or public prompts only); obey the night quiet rule
(`night_busy.sh voice|deploy|test`) and the voice-harness lock where the brain is touched [REPO: AGENTS.md:442, "Landings
keep clear of the night window"]; nothing runs during the measured night window; lab code lives under
`labs/hardware-headroom/` (new directory, its own `AGENTS.md` with a Forbidden list); results go to a dated markdown
record under `docs/knowledge/`.

### E1. Night batching on the present box

- **Hypothesis:** with `--parallel 2` the 12B's aggregate decode throughput is at least 1.6x that of `--parallel 1`,
  with no load failure and the MemAvailable floor intact.
- **Null hypothesis:** aggregate throughput at `--parallel 2` is under 1.2x (CPU-side layers or KV reads dominate).
- **Setup:** the night window's own 12B launch (llama.cpp build b11194 as the window pins today, QAT q4_0, `-ngl 34`,
  ctx 8192, KV q8_0, no mlock) [REPO: docs/knowledge/night-window.md:236-242]; the only change is `--parallel N` and
  ctx scaled to N x 8192 so each slot keeps 8k. Run inside a daytime rehearsal (`--rehearse-night` style no-write
  seam) [REPO: docs/knowledge/night-window.md:669].
- **Data:** 40 synthetic prompts of 2,800 tokens (the night shape) built from a public-domain text corpus, each asking
  for a 320-token summary; fixed seed; temperature 0.
- **Procedure:** (1) record MemAvailable after the stops; (2) load with N = 1, send 8 prompts sequentially, record
  llama-server `timings`; (3) restart with N = 2, send 8 prompts as 4 concurrent pairs; (4) N = 4 if N = 2 loaded
  with at least 1.5 GB margin; (5) restore; (6) repeat the whole sequence on a second day.
- **Metrics:** aggregate decode = total generated tokens / wall time of the decode phase; per-stream decode;
  prefill tok/s; MemAvailable low-water mark; load success; output equality at temperature 0 versus N = 1 (exact-match
  rate).
- **Thresholds (set before the run):** pass = aggregate >= 1.6x at N = 2, floor never breached, exact-match >= 90%;
  fail = < 1.2x; kill = any load failure at N = 2 on both days, or any floor breach.
- **Cost:** about 2 hours of operator time over two days, 45 minutes of brain-stop per day; memory +260 MiB per slot.
- **Reviewer must re-derive:** the KV arithmetic for N slots from the window's formula; re-run the N = 1 vs 2 pair.
- **Roadmap change:** pass makes night batching the cheapest capacity gain available and delays any thinking-node
  purchase; fail confirms that the CPU-side layers dominate and raises the priority of E3.

### E3. JetPack 7.2 on a separate NVMe

- **Hypothesis:** on JetPack 7.2 the 12B loads fully on the GPU (`-ngl 99`) and decodes at >= 8.5 tok/s (eta >= 0.58),
  and the live 4B's process memory after load drops by >= 0.8 GB with no voice-path regression.
- **Null:** full offload still fails, or the 4B's memory drops < 0.3 GB.
- **Setup:** a second NVMe flashed with the vendor's JetPack 7.2 image for this carrier family; the live NVMe removed
  and kept untouched; identical GGUF files; llama.cpp at the same commit as live, rebuilt for CUDA 13. Kokoro's
  PyTorch must have a CUDA 13 aarch64 wheel; if not, the experiment stops at the brain-only stage.
- **Data:** the engine bench's synthetic prompts [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:25-27] and the
  night-shape probe; the voice replay corpus only through the existing gated harness, never copied off the box.
- **Procedure:** boot from the new drive; run the 4B engine bench three times; run the 12B speed sweep rows 1a and
  4-34 [REPO: docs/knowledge/night-window.md:203-234]; if Kokoro installs, run the voice regression probe under its
  lock; swap the original drive back; re-run the 4B bench on the original to confirm nothing drifted.
- **Metrics:** decode/prefill tok/s and eta; nvmap and process memory; MemAvailable after all voice units start;
  replay said-vs-did and per-stage latency against the stored baseline.
- **Thresholds:** pass = all three hypotheses hold and replay shows no regression; fail = 12B full offload still
  fails; kill = the carrier's firmware cannot boot the old drive again (test the drive swap with a throwaway boot
  before anything else).
- **Cost:** about one day; a spare NVMe (owner purchase); no change to the live drive.
- **Reviewer must re-run:** the 12B row 4-34 on both drives on the same day.
- **Roadmap change:** pass would let the 12B (or a fully offloaded smaller sparse model) run faster at night with no
  purchase, and pushes any second node back by at least a year.

### E5. Wake-on-demand thinking node through the night model URL

- **Hypothesis:** a second machine woken by a network magic packet can be serving the night model within 120 s, run
  the night jobs through the existing proxy URL, and power down, with Zoe falling back to the on-box 12B on every
  failure; energy over a month is under 10 kWh.
- **Null:** wake or health failures on more than 2 of 30 nights, or the fallback path loses a night.
- **Setup:** any spare machine the owner already has, with at least 32 GB and a GPU or unified memory (lab only);
  wired Ethernet on the same switch; llama-server bound to the LAN interface only with an allow-list for the Jetson's
  address; no RPC server, no shared filesystem. Lab harness in `labs/hardware-headroom/` simulates the window: wake,
  poll `/health`, point `GEMMA_SERVER_URL` at the remote, run synthetic jobs, power off.
- **Data:** synthetic night jobs over generated fictional households (never household data); the remote node stores
  no prompts or outputs on disk (verified by a file-system diff before and after).
- **Procedure:** 30 simulated nights (can be compressed to 30 cycles by day); inject 5 failures (no wake, slow
  health, mid-job power cut, network unplugged, wrong model file).
- **Metrics:** wake-to-healthy seconds (p50, p95); job completion; fallback correctness; wall energy per cycle (from
  a plug meter, H1); bytes written to the remote's disk.
- **Thresholds:** pass = p95 wake-to-healthy <= 120 s, 30/30 cycles complete or correctly fall back, zero prompt bytes
  on the remote's disk; kill = any cycle where the Jetson waits past its own deadline instead of falling back.
- **Cost:** about 2 days of lab work; no purchase if a spare machine exists.
- **Reviewer must re-derive:** the energy figure from meter readings; re-run the 5 injected failures.
- **Roadmap change:** pass makes "thinking node" a buyable, low-risk option with a measured energy cost; fail keeps
  Zoe single-box until the voice node itself is replaced (H7).

### E7. Panel cooling

- **Hypothesis:** a passive or active cooler drops the panel's idle temperature below 65 C and clears new throttle
  events over 7 days.
- **Procedure:** record `vcgencmd measure_temp` and `get_throttled` every 5 minutes for 7 days before and after
  (read-only commands already used by the runbook [REPO: docs/knowledge/incident-runbook.md:803]).
- **Thresholds:** pass = idle median < 65 C and no new throttle bits; kill = any audio dropout attributed to fan noise
  pickup by the wake-word listener.
- **Cost:** under an hour; a cooler (owner purchase).

---

## 8. Architecture decisions

### ADR-H1: The live voice path runs on one box; no network hop is inserted into it for inference

- **Context:** speech, brain and voice must always work; RPC splitting is slower (2.10, about 32% on USB4) and
  insecure by its authors' statement; a function split moves the voice path onto two machines.
- **Decision:** the day voice path (wake handling on the panel excepted, as today) keeps speech-to-text, brain and
  text-to-speech on a single node.
- **Rejected:** llama.cpp RPC or exo across machines (slower, fragile, Linux GPU unsupported in exo); moving Kokoro or
  Moonshine to a second box (adds a network dependency and a runtime change to a canonical row).
- **Consequences:** the voice node must be big enough for the whole voice stack plus headroom; capacity growth for
  the voice path comes only from replacing that node.
- **Reverse if:** a replay-gated measurement shows a function split lowers time-to-first-audio and the second machine
  is as reliable as the first over 90 days.

### ADR-H2: Bandwidth efficiency, memory headroom and measured household needs are the hardware metrics; TOPS are ignored

- **Context:** sections 2.1 and 3.2.
- **Decision:** every speed record carries eta; every hardware proposal states bytes per token, bandwidth, capacity
  arithmetic and the measured need it answers.
- **Rejected:** comparing accelerators on TOPS; comparing by price alone.
- **Reverse if:** a runtime shows decode on an NPU or accelerator beating bandwidth / bytes (eta > 1 without
  speculation or batching), which would mean the law no longer holds.

### ADR-H3: A second machine, if any, is a thinking node the day path never depends on

- **Context:** the night seam already exists (`GEMMA_SERVER_URL`, proxy) [REPO: docs/knowledge/night-window.md:624];
  energy arithmetic favours a sleeping big node (5.3-3).
- **Decision:** a second node is reached only by night jobs (and later, opt-in slow tasks), wakes on demand, stores
  no household data at rest, and Zoe falls back to on-box models on every failure.
- **Rejected:** an always-on second box hosting speech, memory or zoe-data (the October recommendation).
- **Consequences:** the household still has one box to keep alive for daily use; the thinking node can be powered
  off, sold or replaced without touching the voice path.
- **Reverse if:** the household wants day-time access to a big model badly enough to accept a second always-on box,
  AND E5 shows 90-day reliability.

### ADR-H4: Reliability hardware comes before capacity hardware

- **Context:** no power protection, watchdog verification, wear tracking or recovery drill exists (4.3); memory prices
  peak in 2026-27 (2.11).
- **Decision:** H1, H3, H4, H5 (and H6 once checked) precede any compute purchase.
- **Reverse if:** a measured need (section 9.5 rule) fires before they are done.

### Open (evidence insufficient)

- Which family a thinking node should come from (Strix Halo-class Linux, DGX Spark-class, Apple): depends on E5 and
  the models lane's choice of night model and runtime.
- Whether the voice node's replacement stays on Jetson at all: depends on JetPack support life for Orin and on what
  32-64 GB, 200+ GB/s, low-idle parts exist in 2028-29.

---

## 9. Hardware

### 9.1 What stays possible on the present box

- The fixed voice stack plus the night window with a 12B or a memory-mapped 26B-A4B (today).
- With E3 passing: a fully offloaded 12B at about 9.5 tok/s, and more memory headroom by day [HYPOTHESIS].
- With E1 passing: 1.6-3x more night work per hour [HYPOTHESIS].
- Small adapter training (QLoRA-class on the 4B or the 270M router) only inside a night window [HYPOTHESIS, 3.5].
- Not possible: any dense 27B+ fully resident; any model of 20 GB+ at useful speed; a big model by day beside the
  voice stack.

### 9.2 Power and cost per year at the household's scale

Tariff assumption: 0.35 currency units per kWh; 1 continuous watt = 8.766 kWh = about 3.07 units a year (3.6).

| Configuration | Average watts (basis) | kWh / year | Cost / year at assumption |
|---|---|---|---|
| Present Orin box | 15-25 W assumed (module rated 10-40 W; never measured, H1) | 131-219 | 40-67 |
| Panel Pi 5 | 5-8 W assumed [NOT VERIFIED] | 44-70 | 13-21 |
| + Mac mini M6 always-on | 6-10 W (idle 4, max 70 at the wall, Apple) | 53-88 | 16-27 |
| + Strix Halo-class always-on | 15-25 W (idle 11-13, peaks 98-144, ServeTheHome) | 131-219 | 40-67 |
| + DGX Spark always-on | 25-45 W (idle 22-45 by firmware) [NOT VERIFIED] | 219-394 | 67-121 |
| + desktop with discrete GPU always-on | 60-100 W [NOT VERIFIED] | 526-877 | 161-269 |
| + thinking node woken 1.5 h a night at 150 W, 2 W standby | 9.4 + 1.9 | about 99 | about 30 |

[DERIVED: all costs from the formula above.] The difference between the cheapest and dearest second-node choices is
roughly 150-250 units a year: real but secondary to purchase price at 2026 prices.

### 9.3 Storage and backup hardware

- The live NVMe is 41% used [MEASURED TODAY]. Expert-mapped models make storage read speed part of night speed (2.2).
- Off-box encrypted backup exists by design [REPO: docs/knowledge/offbox-backup.md:4]; this lane adds a spare imaged
  boot drive (H5) for the "box dead tomorrow" case.
- A second local copy on a separate drive shortens restore time; it must obey the same forget rules as backups (the
  owner has decided backups are the exception to forget, time-bounded) [REPO: docs/knowledge/offbox-backup.md:58].

### 9.4 Roadmap with explicit uncertainty

**Established trends (evidence in hand):**

- Bandwidth per device rises steadily: Apple's base chip went 68 (M1, 2020) to 170 GB/s (M6, 2026), about 2.5x in
  about six years, roughly 16% a year; the top chip went 800 (M1 Ultra, 2022) to 1,228 GB/s (M5 Ultra, 2026), about
  11% a year [DERIVED from the llama.cpp Apple table; release years from my general knowledge, NOT VERIFIED].
- 256-273 GB/s unified-memory parts with 64-128 GB arrived from three vendors (AMD, NVIDIA GB10, NVIDIA Thor) in
  2025-26 (2.3, 2.5).
- Sparse models make capacity worth more than bandwidth for many workloads (2.2).
- Cost per GB of fast memory is NOT monotonic: it rose 33-101% across products in 2026 (2.11) and is forecast to
  plateau in late 2027 and fall from 2028 (TrendForce base case).

**Speculative (what would have to become true):** in-memory or near-memory computing in consumer parts (a shipping
product with a llama.cpp-class runtime); photonic interconnect (only relevant to multi-box splitting, which ADR-H1
avoids); neuromorphic parts (no evidence they run transformer LLMs at useful quality); new memory types replacing
LPDDR in consumer devices. None has a consumer product with published LLM decode numbers today [NOT VERIFIED that
none exists: I did not search exhaustively].

| Horizon | Most likely (with confidence) | What Zoe should do |
|---|---|---|
| 1 year (2027) | DRAM prices still high, plateau late in the year (medium confidence, TrendForce base case). JetPack 7.2 path available for Orin (high, per October scout). | No compute purchase for headroom alone. Do H1-H5, E1, E3, E7; prove E5 with a borrowed machine. |
| 3 years (2029) | Memory prices falling from 2028 (medium-low). 128 GB at 256-500 GB/s in compact Linux boxes at today's mid-range prices (low; extrapolation). The voice node is 5+ years old. | Run the decision rule (9.5). If the night model or a by-day big model needs it, buy a thinking node or replace the voice node with a 32-64 GB part that passes the voice replay gate on the then-current fixed models. |
| 5 years (2031) | Voice models will have changed at least once (high; models lane). Any 2026 hardware nears end of support (medium). | Replace the voice node by specification H7, chosen by measured need; keep the model-agnostic URL seams so the model change and the hardware change are separate events. |
| 10 years (2036) | Unknowable in detail (low). Plausible: a household node holds a model far above today's 26B class at voice speed; or the physics stalls and gains come only from sparsity and software. | Keep the design portable: every organ reached by URL, every model behind a profile, every store with a forget path, so hardware is replaceable without redesign. |

### 9.5 The decision rule: when an upgrade is justified

An upgrade (any purchase over a small consumable) is justified only when ALL five hold:

1. **A named household-facing need fails a written bar, measured, for at least 3 weeks.** Examples of bars: night
   jobs not finishing inside the window on 2+ nights a week; voice time-to-first-audio p95 regressing by more than
   10% because of memory pressure (swap-in or MemAvailable under the voice floor); a model the owner has approved
   cannot load.
2. **Software levers are exhausted or measured as insufficient:** eta for the workload is >= 0.6, or a recorded
   experiment (E1, E3) shows the lever does not close the gap.
3. **The arithmetic shows the candidate meets the bar with >= 30% headroom** (capacity: weights + KV + working space
   + voice floor; speed: eta x B / bytes per token at eta 0.65) and at least one independent published measurement
   on that hardware within 25% of the prediction.
4. **Three-year cost is stated**: purchase + energy at the stated tariff assumption + a replacement reserve, and the
   owner accepts it.
5. **The household can maintain it**: it passes a recovery drill (dies, is replaced, Zoe still works on the old box)
   before it becomes load-bearing.

Appetite signals that do NOT count: a new model "would be nice", a benchmark leaderboard, a price drop alone, a
product launch.

---

## 10. Evaluation

- **Instruments independent of Zoe:** a wall plug meter (energy), llama-server's own `timings` and NVIDIA's own
  tools (speed and memory), the drive's SMART log (wear), a thermometer reading from the SoC sensors. None of these
  is reported by the model or by Zoe's own code.
- **Who judges:** the experiments' pass/fail thresholds are fixed in section 7 before any run; an independent agent
  (a different vendor than the implementer, per the repository's cross-review rule) re-runs the named reviewer step.
- **Keeping the judge honest:** every speed claim carries the build, flags, date and the raw JSON file; every
  prediction (section 3.4) is checked against a measurement and the prediction error is recorded, so the model of
  the hardware is itself evaluated.
- **What cannot be self-reported:** energy, wear, recovery time, and whether a night actually completed (read from the
  night report and the box's journal, not from a job's own success line).

---

## 11. Risks

| Risk | Likelihood | Impact | Mitigation | Tripwire that stops the work |
|---|---|---|---|---|
| **Privacy:** a second node becomes a new store of household words (prompts, KV cache dumps, logs) | Medium | High | ADR-H3: no data at rest on the thinking node; prompt caching to disk disabled; logs without content; LAN-only bind with an allow-list | Any prompt or output bytes found on the node's disk in E5 |
| **Forget coverage:** anything learned into weights or adapters, or cached on a second node, escapes "forgotten means forever" | Medium | High | Training on household data (3.5) stays BLOCKED until the learning lane gives a forget answer; a thinking node holds nothing persistent; any new store is registered in the forget-reach map | Any proposal to persist on a second node without a forget-reach entry |
| **Children and emotional safety** | Low (hardware) | Medium | Hardware changes must not change the fixed voice models or safety prompts; replay gate on any voice-node change | Replay regression on any safety item |
| **Authority boundary:** a second node acts or holds credentials | Low | High | The kernel stays on the voice node; the thinking node only returns text through the proxy; no tools, no credentials on it | Any tool call or credential configured on the thinking node |
| **Reliability:** more boxes, more failures; JetPack upgrade bricks boot | Medium | High | ADR-H1, ADR-H3 fallbacks; E3 on a separate drive with the drive-swap tested first; H4 UPS; H5 spare drive | A failed drive-swap test; any lost night that did not fall back |
| **Power loss corrupting stores** | Medium (no UPS today) | High | H4 with clean shutdown; pulled-plug drill on a lab copy | Any database recovery error in the drill |
| **Storage wear from swap** | Low-medium | Medium | H3 tracking; reduce swap writes (fewer agent sessions on the box) | SMART percentage used > 70% |
| **Lock-in:** Apple MLX or a vendor CUDA stack | Medium | Medium | Prefer llama.cpp-class runtimes with GGUF files; keep models behind URL seams and profiles | A proposal that only one vendor's runtime can serve the fixed models |
| **Cost:** buying at the 2026 memory-price peak | High in 2027 | Medium | Decision rule 9.5; delay non-urgent purchases to the forecast plateau | A purchase proposed without a failing measured bar |
| **Thermal:** panel already throttles | Medium | Low-medium | E7 before any new panel workload | New throttle bits after a new panel feature |

---

## 12. How to challenge this report

**Weakest claim 1: "the live 4B is not purely bandwidth bound on this box" (3.4).** It rests on comparing a with-MTP
measurement against a no-speculation ceiling. Falsified if a brain-stop measurement with MTP off shows eta >= 0.6.
Check first: llama-server `timings` with `--spec-type` off versus on in one window.

**Weakest claim 2: "JetPack 7.2 is worth about +40% for the 12B at zero hardware cost".** It extrapolates a 27B on AGX
Orin 32 GB (Seeed, not re-opened today) and assumes full offload then works at eta 0.65. Falsified if E3's full
offload still fails or decodes below 8 tok/s. Check first: whether any published Orin NX + JetPack 7.2 + llama.cpp
full-offload number exists for a 10-14B model.

**Weakest claim 3: "night batching should give 1.6x or more" (5.3-1).** On a Jetson the CPU-side layers may dominate
and batching gains less; I did not extract the batched-bench numbers. Falsified by E1 at < 1.2x. Check first: the
DGX Spark batched-bench table in the llama.cpp benches file and any Jetson batched-bench report.

If you distrusted this report, re-open first: the CNX price table, the two llama.cpp scoreboards and the visorcraft
README (they carry most of the numbers), and re-read docs/knowledge/night-window.md sections 11 and 24 for the box's
own measurements. Note also that three numbers come from untracked working notes, not the repository (2.2, 3.4); they
should be checked against the night reports they summarise.

---

## 13. Open questions for the owner (product choices only)

1. Do you want Zoe protected against power cuts (a battery backup for the box, the network switch and the wireless
   access point), accepting a purchase and a small box beside the Jetson?
2. Would you accept a second machine that switches itself on only at night to think, and stays off the rest of the
   day, if it never holds the household's data and Zoe works exactly as today when it is off?
3. Is having a "big brain" available during the day (not just at night) something you want within three years, given
   it means either a second always-on box or replacing the main box?
4. Is a quieter, cooler panel worth adding a small cooler to it before Zoe gains new panel abilities?
5. Should spending wait for memory prices to settle (forecast late 2027), unless something the household notices is
   failing?

---

## 14. Sources (all opened 2026-12-21 unless marked)

- llama.cpp, Apple silicon performance discussion #4167: https://github.com/ggml-org/llama.cpp/discussions/4167
- llama.cpp, CUDA performance discussion #15013: https://github.com/ggml-org/llama.cpp/discussions/15013 (first 100,000 characters read)
- llama.cpp, DGX Spark discussion #16578: https://github.com/ggml-org/llama.cpp/discussions/16578
- llama.cpp, DGX Spark benchmark file (build 7941, 2026-02-05): https://github.com/ggml-org/llama.cpp/blob/master/benches/dgx-spark/dgx-spark.md
- llama.cpp, RPC README: https://github.com/ggml-org/llama.cpp/blob/master/tools/rpc/README.md
- visorcraft, Strix Halo LLM performance README: https://raw.githubusercontent.com/visorcraft/strix-halo-llm-perf/main/README.md
- exo repository: https://github.com/exo-explore/exo
- Jeff Geerling, "1.5 TB of VRAM on Mac Studio - RDMA over Thunderbolt 5" (2025): https://jeffgeerling.com/blog/2025/15-tb-vram-on-mac-studio-rdma-over-thunderbolt-5
- Jeff Geerling, Raspberry Pi AI HAT+ 2 review (2026): https://jeffgeerling.com/blog/2026/raspberry-pi-ai-hat-2
- Li, Qi, Chen, "When NPUs Are Not Always Faster: A Stage-Level Analysis of Mobile LLM Inference", arXiv:2605.27435 (2026): https://arxiv.org/abs/2605.27435
- NVIDIA Jetson Orin specifications: https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-orin/
- NVIDIA Jetson Thor specifications: https://www.nvidia.com/en-us/autonomous-machines/embedded-systems/jetson-thor.md
- NVIDIA RTX Spark specifications: https://nvidia.com/en-us/products/rtx-spark/specifications
- CNX Software, Jetson price increase (2026-07-22): https://cnx-software.com/2026/07/22/nvidia-increases-the-price-of-jetson-modules-and-devkits-by-up-to-101
- Hardware Busters, DGX Spark 64 GB and 128 GB prices (2026-10-02): https://hwbusters.com/news/nvidia-dgx-spark-64gb-arrives-at-4999-as-the-128gb-model-jumps-to-6950/
- TrendForce press release (2026-11-27): https://www.trendforce.com/presscenter/news/20261127-13327.html
- Apple, Mac mini technical specifications: https://images.apple.com/mac-mini/specs/
- Apple, Mac mini power consumption and thermal output: https://support.apple.com/en-us/103253
- 9to5Mac, Mac Studio M5 Max and M5 Ultra (2026-08-25): https://9to5mac.com/2026/08/25/apple-unveils-next-generation-mac-studio-with-m5-max-and-m5-ultra/
- ServeTheHome, AMD Ryzen AI Halo developer system review (2026-07-06): https://www.servethehome.com/amd-ryzen-ai-halo-developer-system-review-amd-goes-for-local-ai/6/
- Seen only as search summaries, page not rendered or refused (all NOT VERIFIED): Phoronix Framework Desktop pricing
  (403); Tom's Hardware Raspberry Pi 5 16 GB at $385 and DGX Spark idle-power update (bodies truncated);
  TechRepublic Mac mini M6 and Mac Studio pricing (403); RTX 5090 street-price reports (Guru3D, TweakTown, Tom's
  Hardware); LinuxLinks Panther Lake NPU review; Snapdragon llama.cpp NPU reports.
- Repository files read (read-only): docs/CANONICAL.md, docs/VISION.md, docs/IDEAS.md, docs/ROADMAP.md (grep),
  docs/PLANS.md (grep), docs/knowledge/night-window.md, docs/knowledge/llama-cpp-bump-b13004-ab.md,
  docs/knowledge/memory-pressure-profile.md, docs/knowledge/incident-runbook.md (lines 783-805),
  docs/knowledge/offbox-backup.md (lines 1-60), docs/research/scout-setups-inference-hardware-2026-10-07.md,
  docs/research/inference-speech-stack-2026-10-03.md (lines 70-115),
  docs/research/bakeoff-ram-latency-optimisation-2026-10-06.md (grep). Untracked working notes in the coordinator's
  worktree (not repository files): night-window-deep-dive-2026-12-13.md, night-26b-trial-run-sheet-2026-12-07.md.

**Not finished (stated honestly):** no December 2026 prices were found for any product (the newest are October 2026);
the Seeed JetPack 7.2 memory result and the third-party DGX Spark Gemma 4 26B-A4B numbers were carried from the October
scout, not re-opened; the llama.cpp batched-bench numbers were not extracted; the box's watchdog, SMART and
`nvpmodel` state were not read (root or sudo needed); no speech-accelerator product was found to evaluate.
