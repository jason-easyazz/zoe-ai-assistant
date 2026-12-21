---
type: research-evidence
title: "Lane 5: memory consolidation and knowledge acquisition"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: What the neuroscience and the agent-memory field actually show about consolidation, forgetting and knowledge acquisition, measured against what Zoe's memory code already does, with the proposals classified, lab experiments specified and the forget requirement treated as a design constraint rather than a feature.
---

# Lane 5: memory consolidation and knowledge acquisition

Evidence labels used on every claim: [DEMONSTRATED: who, where, source], [REPO: path:line], [HYPOTHESIS],
[SPECULATIVE], [NOT VERIFIED]. Repository paths are relative to the repository root. "Default" for a flag means the
declared default in `docs/knowledge/flag-inventory.md` (a generated file); this lane did not read the box's
environment, so **no statement below says a flag is live unless a repository document records it running**.

---

## 1. Question and scope

**The question.** How should a household assistant turn what it hears, reads and is told into durable knowledge,
keep that knowledge true over months and years, learn new facts and skills about the household and the world, and
still be able to forget any of it completely when asked? And, against that, where does Zoe's memory stand: what is
ahead of the field, what is behind, and what is home-grown where a maintained project would do better?

**In scope.** The neuroscience designers borrow, and what it really supports. Agent memory systems and the benchmarks
that measure them. The mechanics of consolidation: turning episodes into facts, contradiction and supersession, time
validity, provenance, confidence, decay and salience, de-duplication, and the choice of store. When a larger offline
model should rewrite memory, and how to stop it inventing facts. Acquiring knowledge from conversation, documents and
connected services. Active learning: asking the one question that most reduces uncertainty. Curiosity in a home with
children. Procedural memory. The forget requirement as a first-class constraint.

**Left to other lanes.** The speech and brain models, the night window's scheduling and RAM, the self-improver,
kernel authorisation, emotional modelling and persona, proactive speech policy, and hardware procurement. This lane
names its dependencies on those lanes in section 6. Learning into model weights is covered here only as far as the
forget requirement constrains it. The training methods belong to the continual-learning lane.

**What this lane did.** I read the repository's memory code and documents (section 4 cites them), and the earlier
memory research records. I opened primary sources for the papers and projects in section 14. The numbers in section 2
were opened by a delegated fetch agent working under the same rules: it reported page summaries, and it marked
anything it could not open. I re-opened LightMem, ConvoMem and the neuroscience items myself. Nothing was run, built
or installed.

---

## 2. State of the art

### 2.1 The neuroscience designers borrow, and what it actually says

**Complementary learning systems.** McClelland, McNaughton and O'Reilly (1995) argued that a brain needs two
learners. A fast one, centred on the hippocampus, stores individual episodes after one exposure. A slow one, in the
neocortex, extracts structure by interleaving many experiences. Learning new items quickly into the slow learner
would overwrite old structure ("catastrophic interference"). Kumaran, Hassabis and McClelland (2016, Trends in
Cognitive Sciences, doi 10.1016/j.tics.2016.05.004) updated the theory and tied it explicitly to machine learning:
experience-replay buffers in deep reinforcement learning are a hippocampus-like store.
[DEMONSTRATED: the theory and its update are published reviews; the computational argument is shown in connectionist
simulations, not as a measured property of brains; source: Kumaran et al. 2016, opened via search 2026-12-21]

*What a designer may take from it.* Keep a verbatim episode store and a slowly built semantic store as separate
things, and build the second from the first by repeated, interleaved passes rather than one-shot overwrites.

*What a designer may not claim.* That a vector store "is" a hippocampus, or that a nightly LLM pass "is" systems
consolidation. The analogy is architectural, not mechanistic.

**Hippocampal replay and sleep.** Place cells active during waking experience are re-activated in compressed
sequences during rest and slow-wave sleep. The "active systems consolidation" account (Diekelmann and Born 2010,
Nature Reviews Neuroscience) holds that this replay drives the transfer of memory to cortex. The evidence for replay
itself is strong in rodents. The evidence that sleep *improves* human memory is weaker than textbooks suggest.

Cordi and Rasch (2021, Current Opinion in Neurobiology, "How robust are sleep-mediated memory benefits?") review
key findings that could not be replicated, or held only under certain conditions. They ask whether the effects are
smaller and less robust than the theories assume.
[DEMONSTRATED for rodent replay as a phenomenon; contested for the size of human sleep benefits; source: Cordi and
Rasch abstract via search 2026-12-21; Diekelmann and Born cited from the field's standard reference list,
NOT VERIFIED by opening]

*Design consequence.* "Consolidate at night" is an engineering convenience on Zoe's box: the big model can only load
when the voice stack sleeps. It is not a law of minds. The vision's own phrase, "no-nightly ... live -> idle -> store"
(`docs/VISION.md:25`), is closer to what the evidence supports: consolidate as soon as an episode closes, then refine
offline. [REPO: docs/VISION.md:25]

**Schemas speed consolidation.** Tse et al. (2007, Science 316:76-82) trained rats on six flavour-place pairs.
Once that schema existed, new pairs learned in a single trial became independent of the hippocampus within about
48 hours. A lesion at 48 hours left the memory intact, and a lesion at 3 hours abolished it. A critic argued the
result fits cellular rather than systems consolidation.
[DEMONSTRATED in rats; interpretation contested; source: PubMed 17412951 and commentary via search 2026-12-21]

*Design consequence.* New facts that fit an existing, well-structured record ("a new appointment for a known
person") can be integrated cheaply and quickly. Facts that fit nothing (a new person, a new domain) need more
evidence before they are trusted. This is a principled reason to grade the integration step by schema fit, not just
by text similarity. [HYPOTHESIS: testable as "schema-fit facts are correct more often at first write"; see E4]

**Forgetting as a feature.** Richards and Frankland (2017, Neuron 94:1071-1084) argue that transience (active
forgetting) and persistence together optimise decisions in a changing, noisy world. Forgetting outdated detail
prevents over-fitting to particular episodes and enables generalisation.
[DEMONSTRATED as a review argument with supporting animal evidence; source: Richards and Frankland 2017 via search
2026-12-21]

*Design consequence.* An assistant should let stale, unreinforced *inferences* lose influence. That is a different
operation from a person's request to forget, which must be total, and the two must never share a code path that could
blur them. Zoe already separates them: owner-stated facts do not decay in ranking, while model-written rows do
(`services/zoe-data/memory_service.py:5763-5767`). [REPO]

**Reconsolidation.** A retrieved memory can become labile and be re-stored, so updating at retrieval is possible
(Nader, Schafe and LeDoux 2000, Nature; NOT VERIFIED by opening). Human replications with propranolol have failed,
for example Bos, Beckers and Kindt (2014). Proposed "boundary conditions" (memory age, strength, prediction error)
have themselves failed to replicate (Stemerding et al. 2022, Scientific Reports).
[DEMONSTRATED that the effect is fragile; source: PMC4246921 and PMC8831535 via search 2026-12-21]

*Design consequence.* "Update a memory when it is recalled" is a sound engineering pattern: the correction-on-recall
path that `provenance_answers.py` offers. It should not be justified by appeal to reconsolidation, and it must never
let a *model's* re-telling at recall time overwrite the stored record. Zoe's authority rule already forbids that
(`services/zoe-data/memory_authority.py:17-30`). [REPO]

**Over-claiming to avoid.**
- "Dreaming", "REM" and "deep sleep" as names for jobs. Zoe's code uses all three
  (`services/zoe-data/memory_digest.py:3130`, `:3286`). They are names, not mechanisms. The "REM" pass is
  nearest-neighbour linking plus an access-count bump (section 4.6), which has nothing in common with REM sleep.
- The Ebbinghaus curve as a calibrated forgetting rate. MemoryBank uses it as inspiration (below). No paper opened
  here fitted a decay rate to assistant usage data.

### 2.2 Agent memory systems and their measured results

Numbers are the authors' own unless stated. Opened 2026-12-21. Licences and star counts are from the repository
pages.

| System | Problem it solves | Mechanism | Measured result (authors) | Status |
|---|---|---|---|---|
| **MemGPT / Letta** (Packer et al., arXiv 2310.08560) | context window too small | OS-style virtual context: tiers of memory, the agent pages data in and out with tool calls | document analysis and multi-session chat; on Zep's DMR table MemGPT scores 93.4% vs full conversation 94.4% (gpt-4-turbo), i.e. below full context | Letta, Apache-2.0, ~25.8k stars. Sleep-time agents (background agents that rewrite the primary agent's memory blocks) are documented as experimental [docs.letta.com sleeptime page] |
| **Sleep-time compute** (Lin et al., arXiv 2504.13171, Apr 2025) | test-time latency and cost | think about the context *before* the query, store the derived notes | about 5x less test-time compute for equal accuracy on Stateful GSM-Symbolic and Stateful AIME; up to +13% / +18% accuracy with more sleep-time compute; 2.5x lower cost per query when amortised over related queries | paper; gains largest when queries are predictable from context (authors) |
| **Mem0** (Chhikara et al., arXiv 2504.19413) | durable per-user facts at low latency | LLM extraction, then an LLM chooses ADD / UPDATE / DELETE / NOOP against similar memories; graph variant Mem0^g | LoCoMo LLM-judge J: Mem0 66.88, Mem0^g 68.44, Zep 65.99, OpenAI 52.90, LangMem 58.10, A-Mem 48.38, best RAG 60.97, **full context 72.90**. p95 latency 1.44 s vs 17.1 s for full context | Apache-2.0, ~70.8k stars |
| **Zep / Graphiti** (Rasmussen et al., arXiv 2501.13956) | facts that change over time | temporal knowledge graph; each edge has `t_valid`, `t_invalid` (world time) and `t'_created`, `t'_expired` (ingest time); an LLM invalidates an overlapping contradicted edge by setting its `t_invalid` | DMR 94.8% vs full conversation 94.4% (gpt-4-turbo); LongMemEval with gpt-4o: 71.2% vs full context 60.2%, latency 2.58 s vs 28.9 s | Graphiti Apache-2.0, ~33.7k stars, active |
| **A-MEM** (Xu et al., arXiv 2502.12110; NeurIPS 2025 per arXiv comments) | static memory organisation | Zettelkasten notes with keywords, tags and links; a new note may rewrite old notes' context ("memory evolution") | the authors report gains; in Mem0's re-run A-Mem scores 48.38 J on LoCoMo | research code |
| **HippoRAG** (Gutiérrez et al., arXiv 2405.14831, NeurIPS 2024) and **HippoRAG 2** (arXiv 2502.14802, ICML 2025 per arXiv) | multi-hop association across documents | OpenIE triples into a graph, synonym edges at embedding similarity > 0.8, Personalized PageRank seeded from query-matched nodes (damping 0.5) | HippoRAG 2 vs NV-Embed-v2, average F1 59.8 vs 57.0. Most of the gain is multi-hop (2Wiki 71.0 vs 61.5); simple factual QA moves little (NQ 63.3 vs 61.9) | research code |
| **GraphRAG** (Edge et al., arXiv 2404.16130) and **LightRAG** (Guo et al., arXiv 2410.05779) | "global" sense-making questions over a corpus | entity graph plus pre-generated community summaries (GraphRAG); graph plus vector, dual-level retrieval, incremental update (LightRAG) | better comprehensiveness and diversity on global questions over ~1M-token corpora. Indexing cost: NOT VERIFIED | GraphRAG-Bench (arXiv 2506.05690) reports that "GraphRAG frequently underperforms vanilla RAG on many real-world tasks" |
| **Generative agents** (Park et al., arXiv 2304.03442) | believable long-lived agents | memory stream; retrieval score = recency + importance + relevance, all weights 1; recency decay factor 0.995; LLM-rated importance 1-10; reflection fires when summed importance of recent events exceeds 150 | ablation (TrueSkill): full 29.89, no reflection 26.88, no memory, planning or reflection 21.21 | the canonical source of "reflection" |
| **MemoryBank** (Zhong et al., arXiv 2305.10250) | long-term companion memory | memory strength updated by elapsed time and importance, "inspired by the Ebbinghaus forgetting curve" | abstract only; the exact formula was not seen: NOT VERIFIED | research code |
| **LightMem** (Fang et al., arXiv 2510.18866, ICLR 2026 per arXiv) | cost of memory construction | sensory filter, topic-grouped short-term memory, offline "sleep-time" long-term update | up to +7.7% accuracy on LongMemEval and +29.3% on LoCoMo; tokens down up to 38x and 20.9x; API calls down up to 30x and 55.5x | open source (MIT per earlier repo record, `docs/research/scout-memory-cognition-2026-10-07.md`) |
| **Memory-R1** (arXiv 2508.19828) | which memory operation to apply | RL-trained manager (add / update / delete / no-op) and answer agent; PPO and GRPO | beats baselines with 152 training QA pairs on LoCoMo, MSC and LongMemEval (exact scores not seen) | preprint |
| **MemoryOS** (arXiv 2506.06326), **MIRIX** (arXiv 2507.07957), **MemOS** (arXiv 2505.22101) | memory as an operating-system resource | tiers with promotion (MemoryOS); six memory types including procedural (MIRIX); parametric, activation and plaintext memory unified (MemOS) | self-reported LoCoMo gains (MemoryOS +49.11% F1 over baselines; MIRIX 85.4%) | preprints |

**Procedural memory.**
- **Voyager** (Wang et al., arXiv 2305.16291) keeps an executable skill library and an automatic curriculum: 3.3x
  more unique items, and tech-tree milestones up to 15.3x faster, in Minecraft.
- **Agent Workflow Memory** (Wang, Mao, Fried and Neubig, arXiv 2409.07429) induces reusable workflows from past
  runs: relative success +24.6% on Mind2Web and +51.1% on WebArena.
- **ReasoningBank** (Ouyang et al., arXiv 2509.25140, ICLR 2026 per arXiv) distills strategies from both successes
  and failures.

[DEMONSTRATED: on agent benchmarks, not households]

### 2.3 Benchmarks, and the evidence against elaborate memory

- **LoCoMo** (Maharana et al., arXiv 2402.17753). Per the paper: 50 conversations, about 300 turns and about
  9.2k tokens each on average (text), over up to 35 sessions. Questions are single-hop, multi-hop, temporal,
  open-domain and adversarial. Other groups report 16-26k tokens per conversation as benchmarked. The figure depends
  on what is counted.
  - A third-party audit (Penfield Labs, with scripts in `dial481/locomo-audit`) reports 99 score-corrupting errors in
    1,540 questions (6.4%).
  - The same audit reports that the published judge accepted 62.81% of deliberately vague wrong answers.
  - [DEMONSTRATED by the auditors, not peer-reviewed]
- **LongMemEval** (Wu et al., arXiv 2410.10813, ICLR 2025) has 500 questions over five abilities: extraction,
  multi-session reasoning, temporal reasoning, knowledge update and abstention. The _S setting is about 115k tokens;
  _M is about 1.5M.
  - Commercial assistants lost accuracy against offline reading with the same model: ChatGPT -37%, Coze -64%.
  - Long-context models on _S lost 30.3% (GPT-4o) to 55.1% (Llama 3.1 70B).
  - The authors' fixes: session decomposition, fact-augmented keys (+9.4% recall), time-aware query expansion
    (+11.3% temporal recall) and Chain-of-Note reading.
- **MemoryAgentBench** (Hu, Wang and McAuley, arXiv 2507.05257) tests four competencies, including selective
  forgetting. On its fact-consolidation task (single-hop / multi-hop accuracy):
  - GPT-5-mini with long context: 78 / 28
  - HippoRAG-v2: 54 / 5
  - MemGPT: 28 / 3
  - Mem0: 18 / 2
  - Zep: 7 / 3

  The authors: "all methods fail on the multi-hop situation". This is the closest public measure of "a newer fact
  replaces an older one", and every memory engine is far below plain long context.
- **ConvoMem** (Pakhomov, Nijkamp and Xiong, arXiv 2511.10523). Full context reaches 70-82% on the hardest
  multi-message cases, against 30-45% for RAG memory such as Mem0, for histories under 150 conversations. The authors
  place the transition at about 150 conversations. [DEMONSTRATED, authors' benchmark]

**The strongest work against the fashionable view, collected.**
1. Mem0's own paper shows full context (72.90) beating every memory system, Mem0 included [Mem0 Table 2].
2. Zep barely beats full conversation on DMR [Zep Table 1].
3. ConvoMem shows long context winning below ~150 conversations.
4. MemoryAgentBench shows engines failing at updating facts.
5. Zep's rebuttal of Mem0's numbers says Mem0 misconfigured Zep in three ways and claims 75.14% when configured
   correctly. The rebuttal also notes that LoCoMo conversations fit in modern context windows and contain no
   knowledge-update questions [getzep.com blog].
6. The leaderboard is therefore vendor-contested, the most-quoted benchmark has a lenient judge, and the honest
   reading is that memory engines win on **latency and token cost**, not on accuracy, until histories outgrow the
   context window.

Zoe's own pre-registered bake-off found the same thing from a different angle.
- No maintained engine arm passed the floors, and today's Zoe led every shared axis.
- The 4B brain searched memory before answering in only 36 of 100 turns when given a memory tool.
- It retired a changed fact correctly 0 of 10 times.

[REPO: docs/research/memory-bakeoff-decision-2026-10-08.md:18-19, :75-77]

### 2.4 Consolidation mechanics in the field, in one view

| Mechanic | Field practice | Weakness the evidence shows |
|---|---|---|
| Episodic to semantic | LLM extracts facts from turns (Mem0, Graphiti, LightMem) | extraction from assistant turns and paraphrase drift. Zoe's 10-05 record found mem0 OSS extracts from assistant turns [REPO: docs/research/memory-system-decision-2026-10-05.md:14-20] |
| Contradiction | LLM judges newest-wins (Graphiti edge invalidation; Mem0 UPDATE/DELETE) | newest is not most authoritative. A model's paraphrase can retire the person's own statement. This was Zoe's 2026-10-05 incident [REPO: services/zoe-data/memory_authority.py:3-11] |
| Temporal validity | bitemporal edges (Graphiti) | event time is often taken from the model's reading, not the person's words |
| Reflection | importance-triggered LLM summaries (generative agents), sleep-time rewriting (Letta) | the summary is new prose with no per-claim source; Hindsight's 32k reflection failed Zoe's precision veto [REPO: docs/research/memory-bakeoff-decision-2026-10-08.md:82-88] |
| Decay and salience | recency x importance x relevance (generative agents), Ebbinghaus-style strength (MemoryBank) | weights are hand-set. None of the papers opened here calibrates them to user data |
| Forgetting | delete by id; Hindsight has a document-delete cascade [REPO: docs/research/memory-system-decision-2026-10-05.md:24-30] | no system opened here cascades a forget through paraphrased summaries, embeddings, caches and backups; Zoe's inventory does this store by store (section 4.5) |

---

## 3. Foundations

Only the mathematics a design decision here depends on.

### 3.1 Two timelines and supersession

A belief `b` holds a value for a subject-attribute key `k = (subject, attribute)` and carries:
- `valid_from`, the event time when it became true
- `end = min(invalid_at, valid_until)`, when it stopped being true
- `added_ts`, the transaction time when Zoe learned it
- `expired_at`, when Zoe stopped believing it

The interval is half-open, `[valid_from, end)`. This is exactly Zoe's contract
[REPO: services/zoe-data/memory_temporal.py:9-25] and Graphiti's [DEMONSTRATED: arXiv 2501.13956].

- **Point-in-time read.** "What did Zoe believe at time `t` about the state at time `s`" selects beliefs with
  `added_ts <= t < expired_at` and `valid_from <= s < end`.
- **Exclusive slot rule.** For a single-valued key, at most one belief with `expired_at = infinity` may cover any
  `s`. A new belief `b'` with `valid_from = v'` on the same key, whose **authority rank** satisfies
  `rank(b') >= 4` (a direct user class) or `rank(b') >= rank(b)`, closes `b` with `invalid_at = v'` and
  `expired_at = now`. Otherwise `b'` becomes a disputed candidate [REPO: services/zoe-data/memory_authority.py:17-30].
- **The difference from Graphiti.** Graphiti orders by transaction time (newest wins); Zoe orders by authority,
  then by `said_at` (when the person said it) [REPO: services/zoe-data/memory_temporal.py:17-21]. A late-arriving
  statement never retires one the person made after it. This is the property the field lacks.

### 3.2 Retrieval scoring as it exists, and what it implies

Zoe's semantic rerank [REPO: services/zoe-data/memory_service.py:5713-5806]:

```
semantic = (1 / (1 + d)) * conf * D(age)        where D(age) = exp(-ln2 * age_days / 70) for decaying rows, 1 for owner-stated rows
hotness  = 0.05 * ln(1 + access_count)
score    = semantic + hotness [+ graph 0.3/(1+depth)] [+ 0.50*keyword + 0.05*exp(-ln2*age/30) + 0.05*pref]   (bracketed terms behind flags)
```

Worked numbers for one recall question, with one row 10 days old and one 140 days old:
- **Two model-written rows at equal distance.** For `d = 0.8` and `conf = 0.7`:
  - The 10-day row scores 0.389 x 0.906 = 0.352.
  - The 140-day row scores 0.389 x 0.25 = 0.097.
  - The older row loses by 3.6x, as intended for inferences.
- **The same pair, owner-stated.** Both rows keep `D = 1`.
- **The hotness term.** Hotness at `access_count = 20` is 0.05 x 3.04 = 0.152. That exceeds the whole semantic
  score of the 140-day model row.

Access counts therefore matter, and section 4.6 shows they are inflated by a night job that is not a use.

Generative agents' score is `recency + importance + relevance`, each min-max normalised, with
`recency = 0.995^(hours since last access)` [DEMONSTRATED: arXiv 2304.03442]. 0.995 per hour is a half-life of
ln2 / -ln(0.995) = 138 hours, about 5.8 days. That is much faster than Zoe's 70 days, because their sandbox day is
short. Neither constant is calibrated to a household. Calibration is an experiment (E3), not a choice to argue about.

### 3.3 Grounding a derived claim in its sources

A consolidated item `c` derived from source spans `S = {s_1..s_n}` (verbatim spans of user turns) is admissible
only if:
1. every `s_i` is a substring of a still-live user turn by the same member;
2. `c`'s structured content (subject, attribute, value) is **entailed** by the union of `S`.

Zoe enforces (1) by code (substring check) and (2) by its own `supports` test, not a learned entailment model
[REPO: services/zoe-data/night_mind.py:11-29; services/zoe-data/memory_authority.py:37-41].

The admission error of a generator-verifier pair is bounded by the verifier. If the night model invents a claim with
probability `p_h`, and the verifier accepts an unsupported claim with probability `p_fa`, then the rate of false
claims admitted per proposed claim is `p_h x p_fa`.
- A substring-plus-slot verifier has a `p_fa` near zero for invented *values*: a value that is not in the span is
  rejected.
- The same verifier has a non-zero `p_fa` for wrong *subjects* or wrong *polarity*: a negation, or someone else's
  words quoted.

This is why the field's "the big model rewrites memory" designs need a verifier whose error rate is measured
separately from the generator's (E2).

### 3.4 Lineage and forget closure

Let `G = (V, E)` be the derivation graph, with an edge `u -> v` when `v` was computed using `u`.
- A forget of a source set `F ⊆ V` must remove or rebuild every `v` in the forward closure `R(F)`.
- With recursive queries, the cost is `O(|R(F)| + |E within R(F)|)`.
- Zoe's lab measured a phase-1 forget at 2.1-3.3 ms median for 1e3 to 1e5 sources, depth 1-4, with a closure fan-out
  median of 1-6 and a maximum of 28. This was on synthetic graphs, with SQLite on this box.

[REPO: docs/research/samantha-frontier-2026-11-11/lane-6-forget-first-memory.md:26-41]

**What counts as "derived"** is the hard part. The rule this lane recommends: `v` is derived from `u` if `u`'s
content was in any model or function input that produced `v`. That includes:
- a summary
- a cluster insight
- an embedding: it is a function of the text
- a cache entry: KV tensors are a function of the prompt
- a training example and any weights trained on it

Text embeddings are invertible enough to matter. Morris et al. (EMNLP 2023, arXiv 2310.06816) recovered about 92%
of 32-token inputs exactly from their embeddings [DEMONSTRATED]. So an embedding of a forgotten sentence is a copy of
it, not an anonymisation.

### 3.5 Choosing the one question to ask

Let `H` be the set of hypotheses about a key, for example the current value of an attribute, with belief `p(h)`. A
question `q` with answer distribution `p(a | q)` has expected information gain:

`EIG(q) = H[p(h)] - sum_a p(a|q) H[p(h | a, q)]`

Ask a question only if `EIG(q) x value(k) - cost(q, person, moment) > 0`, where:
- `value(k)` is how much acting on a wrong value of `k` would hurt: a medical fact far above a favourite colour;
- `cost(q, ...)` includes interruption, a per-day budget, and a hard zero-budget for children and for private
  classes.

Bayesian-experimental-design approaches for language models exist:
- BED-LLM, arXiv 2508.21184
- active task disambiguation, ICLR 2025
- value-of-information questioning, arXiv 2601.06407

They are found via search; I did not open them beyond their abstracts. [NOT VERIFIED beyond abstracts]

For Zoe the hypothesis space is small and explicit: a disputed candidate against the row it contradicts
[REPO: services/zoe-data/memory_disputes.py:4-13]. So `p(h)` can come from authority ranks and corroboration counts
without a model.

### 3.6 Memory and throughput arithmetic for this box

**Vector store.**
- MiniLM-L6 embeddings are 384 float32 = 1,536 bytes per row [REPO: the embedder at
  services/zoe-data/memory_service.py:204-247; dimension from the model card, NOT VERIFIED here].
- 10,000 rows is 15.4 MB of vectors. HNSW graph overhead is typically a small multiple [HYPOTHESIS].
- The approved-row count was 146 for the whole household on 2026-11-02
  [REPO: docs/research/samantha-initiative-2026-11-03/lane-C-memory.md:73-76].
- The store is tiny. RAM for memory data is not the constraint. RAM for *models* is.

**Pushing all of a member's facts into the prompt.**
- At about 25 tokens a row, 146 rows is about 3.7k tokens household-wide.
- The live brain prefills at a median of 272 tokens per second on b13004
  [REPO: docs/knowledge/llama-cpp-bump-b13004-ab.md:31-35].
- An uncached 2,000-token memory block therefore costs about 7.4 s of prefill [derived]. That is impossible on a
  voice turn.
- A **prefix-cached** block costs almost nothing after the first turn.
- So "full context beats memory systems" (section 2.3) is usable on this box only through a prefix-stable per-member
  block. Cache misses then cost the full prefill, and the box has had 48 cache misses on household panel turns in
  27 days [REPO: docs/ROADMAP.md:205-206; this measured count is cited from the ROADMAP, not re-measured].

**Night model.**
- The 12B at 32k context needs about 9,262 MB against about 8,003 MB available with the 4B and Kokoro stopped
  [REPO: docs/research/memory-bakeoff-decision-2026-10-08.md:90-92].
- The 26B-A4B profile runs at 8,192 context with experts partly on the CPU
  [REPO: docs/knowledge/night-window.md:621-623].
- Night consolidation is therefore bounded to 8k-context passes over chunks. That is why the night mind chunks a day
  into about 2,400-token pieces [REPO: services/zoe-data/night_mind.py:13-16].

---

## 4. Zoe today

This is the lane where Zoe has the most. The distinction that matters most is **exists** (merged code) versus
**runs** (a flag on, or a job scheduled and recorded running). Defaults come from `docs/knowledge/flag-inventory.md`.
Live values were not read.

### 4.1 The store and its row contract

**The store.**
- Chroma 1.5.9 (the MemPalace format) holds the memory rows; Postgres holds the people graph and many derived
  tables [REPO: docs/CANONICAL.md:106-107; services/zoe-data/requirements-py312.txt:79].
- The embedder is an in-process MiniLM ONNX session [REPO: services/zoe-data/memory_service.py:204-247].

**What every row carries** [REPO: services/zoe-data/memory_service.py:5244-5300]:
- the owner and visibility, and the memory type
- a confidence and the writing source
- a status: approved, pending, disputed, superseded or archived
- the two timelines (`added_ts`, `valid_from` plus basis and precision, `invalid_at`, `expired_at`, and `said_at`
  for late writers)
- the session and user-turn ids
- the source excerpt, scrubbed at one boundary
- the entity type and id
- `embedding_model_version`
- the "dreaming" fields: `concept_tags`, `related_ids`, `unique_query_count`, `consolidation_count`

`embedding_model_version` makes a later re-embedding traceable. This matters for surviving a model change (section 8,
ADR-5).

**Authority** [REPO: services/zoe-data/memory_authority.py:12-45, :270-284]:
- Every row has a provenance class from an allow-list, ranked
  `operator 6 > user_confirmed 5 > user_stated 4 > user_stated_derived 3 > user_unverified 2 > model_from_turn 1 = external_source 1 > model_from_transcript 0`.
- An unknown writer is rank 0.
- A write may supersede only if it is a direct user class or outranks the row. Otherwise it becomes a `disputed`
  candidate.
- A model writer earns `user_stated` only when the user's own sentence supports the fact.
- Assistant turns never count.
- Synthesis, consolidation and similar writers are `INFERRED_ONLY_AUTOMATIC`.

The 10-05 decision record found that none of eleven maintained systems has such a rule
[REPO: docs/research/memory-system-decision-2026-10-05.md:14-20]. Section 5.2 records this as **ahead of the field**.

**Temporal model.** Bitemporal on every row, unflagged [REPO: services/zoe-data/memory_temporal.py:1-30].
- An event time is read only from the person's own words.
- A future start date is treated as an intention, not a validity.

**Supersession** [REPO: services/zoe-data/memory_supersede.py:10-35]:
- Retirement keeps the old row (`status=superseded`, `superseded_by_id`, `invalid_at`).
- The deterministic implicit-change pass is flag-dark (`ZOE_MEMORY_IMPLICIT_SUPERSEDE`, default off).

**Corrections.** `value_correction.py` applies "X is 25, not 24" across sessions [REPO:
services/zoe-data/value_correction.py:1-25].
- It supersedes only rows that name the subject and hold the old value.
- It abstains when two people share a first name.
- The durable, word-free superseded-value registry is `off` by default and behaves as shadow when set to `on`
  [REPO: services/zoe-data/memory_value_registry.py:406-411].

### 4.2 Consolidation pipelines

| Pipeline | What it does | Model | Default / runs? |
|---|---|---|---|
| Per-turn digest | facts from the user's turn, authority-anchored | brain (4B) | the main live writer [REPO: services/zoe-data/memory_digest.py:1040] |
| Idle consolidation | re-read a whole conversation once it goes idle, extract durable facts | 4B | `ZOE_IDLE_CONSOLIDATION_ENABLED` default **off** [REPO: services/zoe-data/memory_idle_consolidation.py:14-16] |
| Nightly digest | day transcript, then facts, de-duplication, contradiction pass | 12B in the night window, else the 4B fallback | runs nightly per the night-window record [REPO: docs/knowledge/night-window.md:87-95] |
| "Dreaming": REM, open loops, conflicts, deep sleep, synthesis, portrait | linking, loop extraction, weekly promotion and cluster insight | 12B / 4B | REM nightly; deep sleep and synthesis on the household's Sunday night, unflagged [REPO: services/zoe-data/memory_digest.py:3876-3971] |
| Night mind | day -> cited moments -> threads; "the model points, code decides"; no field for model prose | 12B (26B profile available) | `ZOE_NIGHT_MIND` default off; the night window passes `--mode enforce` [REPO: services/zoe-data/night_mind.py:11-45; docs/knowledge/night-window.md:95] |
| Night extract | GLiNER-style relation model proposes facts, compared with the digest | small extractor | `ZOE_NIGHT_EXTRACT` default off, shadow only [REPO: services/zoe-data/night_extract.py:1-17] |
| Structured claims redesign | model proposes a structured claim, code validates | brain | "Nothing in production calls this module yet" [REPO: services/zoe-data/memory_claims.py:1-2]; ROADMAP gate "golden set 100%, zero false claims, the replay" [REPO: docs/ROADMAP.md:73-74, :210] |

The vision's "live -> idle -> store" loop [REPO: docs/VISION.md:25] is therefore **built but off by default**. The
store is filled by per-turn capture and the night.

### 4.3 Reading, delivery and answers about memory

- **Recall gate.** Triggers derived from rows, sticky, cooldown and delay, a token budget, authority ordering, and
  language independence by data files. Default `shadow`: the packet is byte-identical to the floor's
  [REPO: services/zoe-data/recall_gate.py:1-60].
- **Multi-hop recall.** A bounded second hop, default on [REPO: services/zoe-data/multi_hop_recall.py:1-30].
- **Provenance answers.**
  - "Why did you say that?" names the day and the owner's own words, from a per-reply ledger.
  - "What do you know about me?" is a grouped summary in which private classes are counted, never read.
  - "That's wrong, it's X" is a one-sentence fix.
  - "Off the record" works.
  - The tier is default on. The fix verb additionally needs `ZOE_CORRECTION_APPLY`, default off.
  [REPO: services/zoe-data/provenance_answers.py:1-50]
- **Person profiles.** Deterministic, every line carries authority and day; default off
  [REPO: services/zoe-data/person_profile.py:1-25].
- **Caregiver curation.** Adults curate memories about a child, sensitive categories are opt-in, and the curator's
  writes rank as `curated` authority; default off [REPO: services/zoe-data/memory_curation.py:1-60].
- **Episodes.** Pointers to turns, never copies; nothing stored; default off
  [REPO: services/zoe-data/memory_episodes.py:1-20].

### 4.4 Knowledge acquisition today

- **From conversation.**
  - Per-turn digest.
  - The explicit "remember that ..." tier, which stores the owner's verbatim words as `user_stated` and says
    "I'll remember" only after the write [REPO: services/zoe-data/ask_to_remember.py:1-35].
  - The person extractor.
- **From connected services.** `external_source` is a ranked class that points back to the feed item and is never
  above the person's word [REPO: services/zoe-data/memory_authority.py:18-20]. The calendar feed is built but off
  [REPO: docs/ROADMAP.md:211].
- **From documents.** No consolidation path found in this lane's reading [NOT VERIFIED that none exists].
- **Active questions.** There are two:
  - `ask_when_ambiguous.py` asks one question when a first name is shared by two contacts, and never asks about a
    statement [REPO: services/zoe-data/ask_when_ambiguous.py:1-25].
  - Disputed candidates are "askable later" through a review list [REPO: services/zoe-data/memory_disputes.py:4-13].
  - There is no policy that chooses *which* uncertainty is worth a question, and no question budget. This is a gap
    (section 5.1).

### 4.5 Forget

**The ledger and the paths.**
- **Inventory as code.** 147 stores: 82 reached, 32 out of scope, 33 known gaps. A CI test fails on drift
  [REPO: docs/knowledge/forget-reach.md:13-20, :181].
- **Two named paths plus the nameless ones:**
  - member erase
  - entity forget (cascade)
  - topic, turn and row forgets
  [REPO: docs/knowledge/forget-reach.md:22-37]
- **The obligation is written before the first source is removed.** A crash leaves markers, and a retry finishes the
  job [REPO: docs/knowledge/forget-reach.md:31-37].
- **Durable retry with no name stored.** The salted hash of a step label is kept, and derived text is re-matched with
  the ledger's own hashes [REPO: services/zoe-data/memory_forget_cascade.py:54-60].

**Serve walls and their limits.**
- The forget-completeness probe drives each derived layer in forgotten, erase-missed and control arms
  [REPO: docs/knowledge/forget-reach.md:120-135].
- Layers that are erase-only (palace reads, portrait, relationship graph, loops, candidates) are ledgered.
- Unprobed layers are ledgered too, including the llama prompt cache: "KV tensors ... b13004 cannot evict one entry"
  [REPO: docs/knowledge/forget-reach.md:316].

**Topic forget.** A row is the topic's only if it holds **every** topic word [REPO:
services/zoe-data/forget_topic.py:11-12]. This is precise for verbatim rows and blind to paraphrased derivatives
(section 5.1).

**Weights.** A trained router generation that learned a forgotten phrasing is flagged `needs_retrain`, and the
example is tombstoned [REPO: docs/knowledge/open-problems.md:520]. That is the only learned-into-weights store today,
and it already shows that a forget can mark weights stale but cannot remove anything from them.

**The kernel direction.** Zoe OS's lab spine:
- follows "derives from" links to any depth
- erases payloads in place
- withdraws events from queues
- keeps a keyed hash shield so a skill cannot re-publish forgotten words

[REPO: docs/architecture/zoe-os.md:174-200] This is a lineage-based forget, proven in the lab only.

### 4.6 Defects and weak spots found in this reading

1. **Synthesis outlives its sources** (already ledgered).
   - A forget that lands after `_synthesis_pass` has ingested an insight leaves the insight standing. Its sources are
     only `related_ids` metadata, written after the ingest, and no forget path follows them
     [REPO: docs/knowledge/open-problems.md:834; services/zoe-data/memory_digest.py:3500].
   - The pass runs on the weekly night with no flag [REPO: services/zoe-data/memory_digest.py:3968-3971].
   - It writes **model prose** ("one higher-order pattern or insight ... in one clear sentence") with no per-claim
     source span [REPO: services/zoe-data/memory_digest.py:3354-3361]. That contradicts the rule the night mind was
     built on: "There is no field for model prose" [REPO: services/zoe-data/night_mind.py:29].
   - Mitigation in place: synthesis is an inferred-only class, and the user-model card excludes it
     [REPO: services/zoe-data/memory_authority.py:277; services/zoe-data/user_model_card.py:46]. So the harm is
     bounded to recall ranking and the forget gap.
2. **`related_ids` means two different things.**
   - The REM pass writes it as "semantically similar" links, in both directions
     [REPO: services/zoe-data/memory_digest.py:3198-3216].
   - The synthesis pass writes it as "derived from" [REPO: services/zoe-data/memory_digest.py:3500].
   - A lineage-following forget cannot use a field that mixes similarity with derivation. Lane 6 noted the sharing
     [REPO: docs/research/samantha-frontier-2026-11-11/lane-6-forget-first-memory.md:62].
3. **A night job inflates the recall signal.**
   - The REM pass calls `tick_access` on each new row's five nearest neighbours
     [REPO: services/zoe-data/memory_digest.py:3198].
   - Recall adds `0.05 x ln(1 + access_count)` [REPO: services/zoe-data/memory_service.py:5768].
   - So a row near many new rows gains rank without ever being used. That is a rich-get-richer loop driven by
     similarity, not by usefulness.
   - [HYPOTHESIS: small but real; the effect is measurable as a rank shift on the memory bench with REM on and off;
     see E3]
4. **The weekly promotion score has hand-set weights.**
   - The weights are 0.30 confidence, 0.24 frequency, 0.15 diversity, 0.15 recency (30-day e-folding),
     0.10 consolidation depth and 0.06 concept richness, with promotion at 0.8 plus three unique queries
     [REPO: services/zoe-data/memory_digest.py:3240-3283].
   - Two of the inputs, frequency and consolidation, are partly produced by the night jobs themselves (item 3).
   - No calibration record was found [NOT VERIFIED that none exists].
5. **Many memory capabilities are merged but off by default:**
   - idle consolidation
   - implicit supersede
   - correction apply
   - episodes
   - person profiles
   - curators
   - the superseded registry
   - hybrid retrieval
   - night extract
   - the now card (`ZOE_MEMORY_NOW_CARD` default off; `docs/knowledge/flag-inventory.md:506`)
   - the structured-claims redesign, which is not called at all

   The owner's standing rule is "built-but-off is not done" (owner memory note, 2026-11-13). The finish-or-drop map
   is the right instrument for these, not new building.

### 4.7 What earlier research concluded, and where I agree or disagree

- **Bake-off, 2026-10-08: KEEP_Z0.** No engine adopted [REPO: docs/research/memory-bakeoff-decision-2026-10-08.md:18-19].
  **Agree.** The public evidence in section 2.3 independently says engines win on cost, not accuracy, and Zoe's cost
  regime is a small store.
- **Lane C, 2026-11-03:**
  - delivery, not storage, is the binding problem
  - push beats pull on a 4B
  - no facts in weights
  - derived memory as a view over pointers
  - the store is small, so graph machinery will not pay for years

  [REPO: docs/research/samantha-initiative-2026-11-03/lane-C-memory.md:32-84]

  **Agree on the first four.** **Disagree in part with the last.** It holds for *personal statements* (146 rows). It
  will not hold once knowledge acquisition from connected services and documents begins. A calendar, a mailbox's
  metadata or a shelf of manuals is one to three orders of magnitude larger than what the household says aloud
  [HYPOTHESIS: settle by counting a synthetic household's feeds, E5]. Zoe should plan for **two regimes**:
  - a small, pushed, authority-ranked personal memory
  - a large, pulled, source-linked world memory

  Only the second needs retrieval machinery, and every item in it is derived from an external source that can be
  disconnected or forgotten.
- **Lane 6, 2026-11-11: one rule, "no derived write without lineage".**
  [REPO: docs/research/samantha-frontier-2026-11-11/lane-6-forget-first-memory.md:72-86] **Agree, and extend**
  (section 5.1, ADR-1): the lineage edge must cover embeddings, caches and model-paraphrased outputs, and must be a
  different field from similarity.
- **The 10-05 decision put Hindsight forward as lead candidate.** Superseded by KEEP_Z0. I add nothing to reopen it.
  The maintained engines' weakness is in the write path (newest-wins), which is exactly the part Zoe would have to
  wrap anyway.

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

1. **Lineage is per-store, not structural.**
   - The forget is excellent but hand-wired: 147 inventory entries, each with its own eraser.
   - A new derived store is safe only after someone adds an eraser and the inventory test catches the omission.
   - The field has not solved this either.
   - Zoe's own lab shows the structural fix works on synthetic graphs [REPO: lane 6 record :26-41], and the kernel
     spine does it for events [REPO: docs/architecture/zoe-os.md:174-200].
2. **Paraphrase escapes lexical forget.** A topic forget needs every topic word in a row
   [REPO: services/zoe-data/forget_topic.py:11-12]. A night thread, synthesis or portrait line that paraphrases
   ("their mother's health", "a cardiac issue") does not match. Only lineage closes this without over-forgetting by
   similarity. [HYPOTHESIS: a golden case with a paraphrased derivative would fail today; E1 builds it]
3. **No calibrated salience or decay.** Constants are hand-set: 70-day and 30-day half-lives, and the promotion
   weights. The field is no better, but Zoe has the logs (served ids per reply, the reply ledger) to fit them
   [REPO: services/zoe-data/memory_provenance.py:6-20]. See E3.
4. **No question policy.** Zoe asks when names are ambiguous and lists disputes. It does not choose the single
   highest-value question in a day, has no per-person question budget, and has no rule against probing children.
5. **Consolidation ran on hand-tuned prose prompts before the structured-claims redesign.** The redesign (model emits
   a closed-schema claim, code validates) is the right shape and is not yet called
   [REPO: services/zoe-data/memory_claims.py:1-20].
6. **Procedural memory is narrow.**
   - Routines are explicit user data (`routines_store`).
   - Learned procedure exists only as router retraining on failures (struggle detector).
   - There is no store of "how this household likes X done", learned from kernel receipts of successful actions.

### 5.2 Where Zoe is ahead of the field (precise)

1. **The authority rule.** Who said it decides who may change it. Model inference can never retire the person's own
   statement; it becomes a disputed candidate [REPO: services/zoe-data/memory_authority.py:12-45]. None of eleven
   maintained systems had it [REPO: docs/research/memory-system-decision-2026-10-05.md:14-20].
   **Genuinely ahead.**
2. **Said-time ordering.** Supersession is ordered by when the person said it, not when Zoe ingested it
   [REPO: services/zoe-data/memory_temporal.py:17-21]. Graphiti orders by ingest time [DEMONSTRATED: arXiv 2501.13956].
   **Ahead**, and it matters for late writers: pendant recordings, night re-reads.
3. **Pointer-only reflection.** The night mind's model points to a turn and a verbatim quote that code checks; it
   writes no prose [REPO: services/zoe-data/night_mind.py:11-29]. Hindsight's reflection failed Zoe's precision veto
   at 32k [REPO: bake-off record :82-88]. Generative-agents reflection and Letta's sleep-time agents write free prose
   [DEMONSTRATED: arXiv 2304.03442; docs.letta.com]. **Ahead on grounding.** Not measured on recall usefulness
   against prose reflection [HYPOTHESIS].
4. **Forget as an engineered property.** The inventory test, serve walls, a completeness probe with negative
   controls, obligation-first markers, and a name-free durable retry [REPO: docs/knowledge/forget-reach.md]. I found
   no public memory system with a comparable probe [HYPOTHESIS: a negative search, not proof].
5. **A memory benchmark that measures what public ones do not:** authority, forgetting, poisoning, identity,
   abstention, temporal, exact words, each with a Wilson interval and a negative control
   [REPO: docs/knowledge/zoe-memory-bench.md:4, :24]. Public benchmarks have a lenient judge (LoCoMo audit) and no
   authority axis.
6. **A multi-principal household.** Per-member ownership, caregiver curation with sensitive categories, private
   classes counted but never read, and guests walled off [REPO: services/zoe-data/memory_curation.py:1-60;
   services/zoe-data/provenance_answers.py:20-27]. Mainstream engines are single-user.

### 5.3 Home-grown where a maintained project would do better ("adopt, don't rebuild")

- **Recall-time ranking and hybrid retrieval.** The keyword-overlap boost and hand weights
  [REPO: services/zoe-data/memory_service.py:1007-1050] reimplement BM25-plus-vector fusion poorly.
  - Reciprocal rank fusion of a BM25 list and a vector list is standard and parameter-light.
  - Postgres full-text search, already in the stack, can supply the BM25 list.
  - [HYPOTHESIS: settle by E3's ranking arm]
  - The *policy* (authority ordering, the recall gate's sticky and cooldown) stays Zoe's.
- **The "dreaming" REM / deep-sleep / synthesis trio.** This is home-grown folklore with uncalibrated weights
  (section 4.6). The maintained equivalents are no better, so "adopt" does not apply. The right move is to **retire or
  re-express** these passes in the night mind's pointer discipline (ADR-3), not to adopt an engine.
- **Relation extraction.** Night extract already tries a maintained extractor in shadow
  [REPO: services/zoe-data/night_extract.py:1-17]. This is the right pattern: a maintained model proposes, Zoe's
  validator decides.
- **Graph reasoning, should the world-knowledge regime arrive.** Adopt HippoRAG 2's personalised PageRank idea over
  Zoe's own people graph and source-linked documents rather than building a graph engine. This only matters if
  multi-hop over *ingested* sources becomes common [DEMONSTRATED gains are multi-hop only: arXiv 2502.14802].

### 5.4 Opportunities mainstream personal-AI projects are not pursuing

1. **Forget-closed derivation as a product guarantee.**
   - *Argument.* Every derived artefact carries edges to its sources, so "forget" is one closure operation plus a
     hash shield against re-derivation.
   - *Evidence.* Zoe's lab passed 103 property tests, and 8 of 8 single mutations turned red
     [REPO: lane 6 record :26-36].
   - *Why others skip it.* Single-user cloud products treat deletion as account deletion; their summaries live in
     model context and logs.
   - *Why it matters.* Embeddings are invertible (vec2text, ~92% exact on 32 tokens) and LLM unlearning is
     incomplete. On the "Who's Harry Potter" model, knowledge remained extractable (Lynch et al., arXiv 2402.16835).
     A forget that ignores derived copies is not a forget.
   - [DEMONSTRATED components; the household product is HYPOTHESIS]
2. **An authority-weighted question budget instead of silent inference.**
   - Every mainstream engine resolves uncertainty by a model's guess (newest-wins or judgement).
   - A household can afford one well-chosen question a day to an adult, and it gives a `user_confirmed` row
     (rank 5), which no amount of inference can reach.
   - Zoe already has the hypothesis set (disputed candidates) and the ranks.
   - [HYPOTHESIS: E4 measures correctness gain per question asked against an annoyance budget]
3. **Consolidation scheduled by episode closure, verified by a second model, and pointer-only.**
   - The field's sleep-time compute rewrites memory in prose (Letta), and reflection writes prose (generative agents).
   - None separates proposer and verifier with a measured verifier false-accept rate.
   - On a box that can load a bigger night model, a *bigger proposer with a smaller deterministic-plus-NLI verifier*
     is a cheap guard against invented facts (section 3.3).
   - [HYPOTHESIS: E2]
4. **Household procedural memory from receipts.**
   - The kernel records each consequential action's outcome with a read-back proof
     [REPO: docs/architecture/zoe-os.md:45].
   - Agent Workflow Memory and ReasoningBank show that workflows induced from successful runs transfer
     [DEMONSTRATED on web agents].
   - Nobody applies this to a household, where procedures are short ("dim the lounge, then music on the kitchen
     speaker for the morning routine") and the receipts already exist.
   - [HYPOTHESIS: E6]
5. **Two memory regimes with different machinery** (section 4.7): push for the small personal store, pull for world
   knowledge, with source-level forget for the latter. Mainstream products use one store for both.

### 5.5 Challenges

- **To a conventional approach: "let the LLM maintain memory" (UPDATE / DELETE / evolve).**
  - Mem0's own paper shows full context beating its LLM-managed store.
  - MemoryAgentBench shows LLM-managed engines at 2-28% on updating facts.
  - Zoe's bake-off saw 0/10 correct retirements by a 4B operating a memory engine.
  - The evidence supports the opposite design: an append-only record of what people said, deterministic
    projections, and models only as **proposers** whose outputs are validated against source spans. Zoe already
    leans this way.
  - **The conventional design should not be adopted, even in "maintained" form.**
- **To one of Zoe's own assumptions: "owner-stated facts never decay"** [REPO: services/zoe-data/memory_service.py:5763-5767].
  - That is right for *truth* and wrong for *relevance and currency*. "I'm training for a half-marathon" stated
    eight months ago is still the owner's own statement, still un-superseded, and probably stale.
  - Lane C found 2 of 146 approved rows with a validity end [REPO: lane C record :60-61].
  - The fix is not decay. It is **expected-validity classes**:
    - a plan has a horizon
    - a state ("I'm ill") is short-lived
    - a trait ("allergic to penicillin") is durable
  - Past the horizon, the row becomes a candidate question ("Are you still ...?") rather than a fact served
    silently.
  - [HYPOTHESIS: E4 includes stale-state cells]
- **To another of Zoe's habits: neuroscience names in code.** "REM" and "deep sleep" imply a validated mechanism.
  Names should describe what the job does: neighbour linking, weekly promotion.

---

## 6. Classification

| # | Proposal | Class | Horizon | Depends on | Evidence |
|---|---|---|---|---|---|
| N1 | Close the synthesis forget gap: retire synthesis rows whose sources are erased or rejected; write the source list inside the ingest | IMPLEMENT NOW | 1 yr | none | [REPO: docs/knowledge/open-problems.md:834 golden case already specified] |
| N2 | Split `related_ids` into `similar_ids` (REM) and `derived_from` (synthesis); forget follows only `derived_from` | IMPLEMENT NOW | 1 yr | N1 | [REPO: memory_digest.py:3198-3216, :3500] |
| N3 | Stop the REM pass from ticking `access_count`; keep a separate `assoc_count` if wanted | IMPLEMENT NOW (behind a flag, bench-gated) | 1 yr | memory bench | [REPO: memory_digest.py:3198; memory_service.py:5768]; [HYPOTHESIS] size of effect |
| N4 | Rename "REM / deep sleep / dreaming" jobs in docs and logs to what they do (keep code identifiers if renaming is costly) | IMPLEMENT NOW (docs only) | 1 yr | none | section 2.1 |
| N5 | Finish-or-drop the built-but-off memory features (idle consolidation, correction apply, implicit supersede, episodes, profiles, registry, now card), each through its existing gate | IMPLEMENT NOW (process, not code) | 1 yr | finish-or-drop map; voice replay | [REPO: section 4.6 item 5] |
| P1 | Lineage choke point for derived writes (lane 6's next experiment), extended to embeddings and paraphrased outputs, and a paraphrase forget golden case | PROTOTYPE (E1) | 1 yr | kernel lane (spine "derives from") | [REPO: lane 6 record]; [DEMONSTRATED synthetic] |
| P2 | Night proposer / verifier: 26B (or 12B) proposes structured claims with source spans; code plus a small NLI check verifies; measure verifier false-accept | PROTOTYPE (E2) | 1 yr | night-window lane (26B profile); memory claims redesign | [HYPOTHESIS]; section 3.3 |
| P3 | Calibrate recall ranking from the reply ledger: fit decay and hotness from "served and restated" vs "served and ignored"; compare against reciprocal rank fusion | PROTOTYPE (E3) | 1 yr | reply ledger; memory bench | [HYPOTHESIS] |
| P4 | Question budget: one highest-EIG-times-value question per adult per day, on disputes and expired-horizon facts; children never | PROTOTYPE (E4) | 1-3 yr | proactive-speech lane; emotional-safety lane | [HYPOTHESIS]; [DEMONSTRATED BED methods on toy tasks, abstracts only] |
| P5 | Two-regime memory: source-linked world memory for connected services and documents, with source-level forget | PROTOTYPE (E5) | 3 yr | connectors lane; kernel | [HYPOTHESIS] |
| P6 | Household procedural memory induced from kernel receipts (workflow induction) | PROTOTYPE (E6) | 3 yr | kernel receipts live; self-improver lane | [DEMONSTRATED on web agents: arXiv 2409.07429]; [HYPOTHESIS] for homes |
| P7 | Expected-validity classes (plan / state / trait) with horizon-triggered confirmation | PROTOTYPE (folded into E4) | 1 yr | P4 | [HYPOTHESIS] |
| L1 | Memory as projections of the kernel's event log, all re-derivable with a new model (model-change survival) | LONG-TERM RESEARCH | 3-5 yr | Zoe OS cutover | [REPO: docs/architecture/zoe-os.md:40-47]; [SPECULATIVE] at full scale |
| L2 | Personal facts in adapters or weights | LONG-TERM RESEARCH, **blocked on forget** | 5-10 yr | verifiable unlearning (not solved) | [DEMONSTRATED incomplete unlearning: arXiv 2402.16835] |
| L3 | Associative retrieval (HippoRAG-style personalised PageRank) over the people graph and world memory | LONG-TERM RESEARCH (trigger: P5 shows multi-hop over sources is common) | 3 yr | P5 | [DEMONSTRATED multi-hop gains only: arXiv 2502.14802] |
| L4 | Curiosity about the world (not the household) on a local news or reference feed, filtered at night | LONG-TERM RESEARCH | 5 yr | Zoe+ lane, egress policy | [SPECULATIVE] |

---

## 7. Experiment specifications

All experiments are lab-only.
- They use synthetic data and never household data.
- They respect the night gate: no harness inside the night window. Consult the repository's night-busy helper before
  starting.
- They take the voice-harness lock if anything loads a model.

### E1: Lineage-closed forget over paraphrased derivatives (P1)

- **Hypothesis.** A `derived_write(table, row, sources)` choke point plus closure forget removes every derivative of
  a forgotten source. This includes model paraphrases that share no topic word with the source, with zero
  layer-specific erase code and no over-forget of unrelated rows.
- **Null.** Some derivative survives a forget of its sources, or the closure removes rows not derived from them.
- **Setup.** Extend `labs/forget-first-memory/` (stdlib, sqlite3, pytest), which exists on main. Add a `paraphrase`
  derivation mode: a deterministic synonym-substitution function (no model), so a derivative contains no topic word
  of its source. Add three layer fakes modelled on the "no lineage" writers lane 6 listed: portrait, member register,
  digest open loops. Pin the Python version used by the lab today.
- **Data.**
  - Seeded random DAGs: 1e3 and 1e4 sources, depth 1-4, fan-in 1-5.
  - Hub sources: 1% of sources feeding 50+ derivatives. Lane 6 did not test hubs.
  - Topic words drawn from a synthetic vocabulary.
- **Procedure.**
  1. Build the DAG with paraphrase derivation.
  2. Run the topic forget as `forget_topic.row_matches` defines it (every topic word) on derivatives only, and record
     survivors. This is the baseline.
  3. Run the closure forget from the matched *sources* and record survivors.
  4. For over-forget, mark ground-truth unrelated rows and count removals.
  5. Repeat over 60 seeds.
- **Metrics.**
  - Survivor rate = derivatives of forgotten sources still served / all such derivatives.
  - Over-forget rate = unrelated rows removed / unrelated rows.
  - p95 forget latency.
- **Thresholds (fixed now).**
  - PASS: closure survivor rate = 0 over all seeds, over-forget = 0, and p95 forget under 50 ms at 1e4 sources with
    hubs.
  - FAIL: any survivor, or any over-forget.
  - KILL: a hub case pushes p95 over 1 s. The design then needs batching, and is reconsidered.
- **Expected baseline.** The lexical topic forget leaves most paraphrased derivatives [HYPOTHESIS]. This quantifies
  section 5.1 item 2.
- **Cost.** Under 2 hours, under 200 MB, no model.
- **Reviewer re-derives.** Re-run with a different seed set. Mutate the closure (drop one edge type) and confirm it
  goes red.
- **Changes the roadmap if.** PASS makes N1/N2 the first production step of a structural lineage rule. FAIL on
  over-forget means derivation edges must be finer than whole-row.

### E2: Night proposer / verifier false-claim rate (P2)

- **Hypothesis.** A larger night model proposes more correct structured claims per day than the 4B. A deterministic
  verifier (span substring, subject and slot match, as `memory_claims_validate` does) plus a small entailment check
  keeps admitted false claims at or below the 4B's rate.
- **Null.** The bigger proposer raises the admitted false-claim rate, or adds no correct claims.
- **Setup.**
  - `labs/memory-claims-lab/` exists; extend it.
  - Proposers: the 12B QAT and the 26B-A4B profile files already on the box, and the 4B as control, all through
    llama.cpp b13004 as served. No downloads.
  - Verifier: the merged `memory_claims` parser plus `memory_claims_validate`, then optionally one NLI model *already
    on the box*. If none exists, run the verifier arm without NLI and record that.
- **Data.**
  - 300 synthetic household days generated from a fixed template grammar: stated facts, corrections, negations,
    third-party quotes, plans with horizons, and assistant turns containing tempting false facts. Every day has a
    gold claim list.
  - The generator script lives in the lab and is seeded.
  - 20% of days contain an adversarial trap: the assistant asserting a fact the user never said, a quoted speaker,
    a hedge.
- **Procedure.**
  1. For each proposer, run claim proposal over all days at 8,192 context in the existing chunking.
  2. Apply the verifier.
  3. Score against gold.
  4. Run only in a daytime slot cleared by the night-busy helper, with the voice stack stopped per the lab's own
     rules (this is the dev box). Never during the night window.
- **Metrics.**
  - Precision and recall of admitted claims.
  - Verifier false-accept rate = admitted false / proposed false.
  - Trap admission count.
  - Wall time per day.
- **Thresholds.**
  - PASS: the bigger proposer's admitted precision is at least the 4B's (Wilson lower bound ≥ 4B point estimate),
    recall improves by ≥ 10 points, trap admissions = 0.
  - FAIL: any trap admitted, or precision lower.
  - KILL: false-accept ≥ 5% with the deterministic verifier alone. The verifier design is then wrong and must be
    fixed before any proposer comparison.
- **Cost.** About 4-8 hours of model time across arms, inside 8 GB available (per the night-window arithmetic). Run
  over two daytime sessions.
- **Reviewer re-derives.** Regenerate the days with a new seed, and hand-label 50 claims blind to the arm.
- **Changes the roadmap if.** PASS lets the night job write claims through the redesign gate, so the night model
  becomes the main consolidator. FAIL keeps the night model pointer-only, as the night mind is today.

### E3: Calibrated recall ranking (P3, N3)

- **Hypothesis.** Decay and hotness constants fitted on synthetic usage, or reciprocal rank fusion of BM25 and
  vector lists, beat the hand-set blend on the memory bench's recall axes. Removing REM's access ticks does not lower
  any axis.
- **Null.** No variant beats the current blend beyond the Wilson interval on any axis.
- **Setup.** The memory bench harness (`scripts/perf/zoe_memory_bench.py`, store tier, the Z0 arm) with variant
  arms:
  - (a) current
  - (b) REM tick off
  - (c) fitted constants
  - (d) RRF with k = 60 over BM25 (Postgres full-text in a scratch database, or an in-process BM25) and the existing
    vector list, then the authority ordering applied unchanged
- **Data.** The bench's synthetic cells, plus a synthetic usage trace: 90 days of simulated turns in which a
  ground-truth "useful" set is known.
- **Procedure.**
  1. Fit the constants on days 1-60.
  2. Evaluate on days 61-90 and on the bench.
  3. Run three seeds.
- **Metrics.** Recall@k against the useful set; bench axis pass rates with Wilson intervals; the rank shift of
  REM-ticked rows.
- **Thresholds.**
  - PASS for adoption: better on two axes, worse on none (the bench's existing winner clause).
  - N3 ships if (b) is no worse on every axis.
- **Cost.** About 2 hours of CPU, under 1 GB, no model calls beyond the embedder.
- **Reviewer.** Re-run with a fresh trace seed, and confirm the negative control (memory off) is red.
- **Changes the roadmap if.** RRF wins: replace the keyword boost with a maintained-pattern fusion (adopt, don't
  rebuild).

### E4: Question budget and expected-validity classes (P4, P7)

- **Hypothesis.** One question per adult per day, chosen by `EIG x value - cost`, raises the share of served facts
  that are true and current more than the same budget spent on random questions or on the newest dispute. It does
  this without exceeding an annoyance proxy.
- **Null.** No difference from the random policy, or the annoyance proxy is exceeded.
- **Setup.** A simulator in a new lab directory (`labs/question-budget/`), stdlib only.
  - A synthetic household with 3 adults and 2 children, 200 facts, a hidden truth timeline (plans expire, states
    change), and noisy observations at given authority ranks.
  - Policies: random, newest-dispute, EIG-only, EIG x value.
  - Children's facts are never asked about. An adult may be asked about a child only if they are the child's
    curator, and never about the private classes.
- **Data.** Fully synthetic and seeded.
- **Procedure.** Simulate 180 days and 50 seeds per policy.
- **Metrics.**
  - Fraction of served facts true at serve time.
  - Questions answered "I already told you" (a re-ask proxy).
  - Questions per adult per week.
  - Violations of the child rule (must be 0).
- **Thresholds.**
  - PASS: EIG x value beats random by ≥ 5 points of served-true rate with no more than 1 question per adult per day
    and zero child-rule violations.
  - KILL: any child-rule violation in any seed. That is a policy bug, fixed before anything else.
- **Cost.** Under 1 hour of CPU.
- **Reviewer.** Re-derive the EIG computation by hand for three logged decisions.
- **Changes the roadmap if.** PASS makes a "one question a day" product choice for the owner (section 13). FAIL
  keeps questions limited to ambiguity and disputes.

### E5: Two-regime size and forget by source (P5)

- **Hypothesis.** A synthetic household's connected feeds produce more than 10x the rows its spoken memory does, and
  a source-level forget (disconnect a feed, or forget one document) reaches every derived row through lineage.
- **Setup.** The E1 lineage store plus a synthetic calendar, a synthetic metadata-only mail feed and 20 synthetic
  manuals, each item a source node.
- **Metrics.** Rows per regime; survivor rate after a source forget; retrieval recall@5 for world questions with and
  without a pulled index.
- **Thresholds.**
  - PASS: the ratio is > 10x and the source-forget survivor rate is 0.
  - If the ratio is < 3x, the two-regime ADR is dropped.
- **Cost.** About 2 hours, no model.

### E6: Procedural memory from receipts (P6)

- **Hypothesis.** Short household workflows induced from successful synthetic kernel receipts (three or more
  repetitions) predict the next action sequence with ≥ 80% exact match. Proposing them as a "save as routine?" card
  needs no new authority path: the person confirms, and the routine store holds it.
- **Setup.** The kernel lab (`labs/zoe-os/`) receipt format; a synthetic receipt generator; a frequent-subsequence
  miner (no model) as baseline; optionally the 4B as a naming-only step.
- **Metrics.** Exact-match prediction rate; the false-routine proposal rate (a routine proposed from coincidence).
- **Thresholds.**
  - PASS: ≥ 80% exact match and false proposals ≤ 1 per member per month.
  - KILL: any proposal for a child-initiated sequence, or any receipt from a forgotten event used in mining.
- **Cost.** Under 2 hours.

---

## 8. Architecture decisions

**ADR-1: Derivation is a recorded edge, separate from similarity.**
- *Context.* The forget is hand-wired per store. `related_ids` mixes similarity with derivation (section 4.6). The
  kernel lab and the forget-first lab show closure works.
- *Decision.* Every derived artefact records `derived_from` source ids at write time, inside the same write. A
  similarity link is a different field and is never followed by a forget.
- *Alternatives rejected.*
  - Similarity-based forget: it over-forgets and is non-deterministic.
  - Lexical match only: it misses paraphrase.
- *Consequences.* Writers must declare their inputs, and a writer that cannot is refused (lane 6's FAIL condition).
- *Reverses if.* E1 shows whole-row edges over-forget at hubs, and finer edges are not expressible.

**ADR-2: Models propose, code decides, for every durable write.**
- *Context.* LLM-managed engines fail fact updating (MemoryAgentBench, the bake-off's 0/10). Zoe's best components
  (night mind, authority) already follow this rule.
- *Decision.* No model writes free prose into durable memory. Models emit pointers or closed-schema claims; code
  validates them against source spans and authority.
- *Alternatives rejected.* Prose reflection (generative agents, Letta sleep-time): it is ungrounded, and Hindsight's
  version failed the precision veto.
- *Consequences.* The weekly synthesis pass must be re-expressed as pointers or retired.
- *Reverses if.* A verifier with a measured false-accept under 1% on E2 traps exists for prose. Then prose with
  per-sentence citations could be admitted.

**ADR-3: Retire or re-express the "deep sleep" promotion and synthesis passes.**
- *Context.* The weights are uncalibrated and self-reinforcing, the passes write prose, and synthesis has the forget
  gap. The night mind covers the useful part (what changed, threads).
- *Decision.* Open, pending E3, and the owner's finish-or-drop practice. The evidence leans towards retiring
  synthesis and keeping promotion only with fitted weights.
- *Reverses if.* E3 shows the promotion score predicts usefulness.

**ADR-4: Personal facts never go into weights while forget cannot reach weights.**
- *Context.* LLM unlearning is incomplete (Lynch et al. 2024). Zoe's only weight store already needs a `needs_retrain`
  flag [REPO: open-problems.md:520].
- *Decision.* Weights and adapters may learn style and routing from data that holds no personal facts. Personal facts
  stay non-parametric.
- *Reverses if.* An unlearning method passes a Lynch-style eight-method evaluation on this box's model class.

**ADR-5: Memory must survive a model change.**
- *Context.* Over 3-10 years the brain, the embedder and the night model will change.
- *Decision.* The durable record is:
  - the person's verbatim words (within retention)
  - closed-schema claims
  - pointers

  Embeddings, summaries, caches and cards are projections, versioned (`embedding_model_version` exists) and rebuilt
  on a change.
- *Consequences.* A re-embed job is needed, and a migration bench that compares answers before and after a swap.
- *Reverses if.* Never, as a principle. The details are open.

**Open (not decided).**
- Two-regime memory (needs E5).
- The question budget (needs E4 and an owner choice).
- Procedural induction (needs E6 and the kernel live).

---

## 9. Hardware

- **Now (present box, 16 GB shared).** Every IMPLEMENT NOW item and E1, E3, E4, E5 and E6 run on the CPU in
  megabytes.
  - E2 needs the night model loaded outside the night window, which this dev box allows by owner rule with the voice
    stack stopped. About 8 GB is available with the voice stack stopped. The 12B needs about 9.3 GB at 32k, so it
    runs at 8k only [REPO: bake-off record :90-92].
  - Memory data is not the constraint: 10k rows of MiniLM vectors is about 15 MB [derived].
- **1 year.** No new hardware is required for this lane.
  - The 26B night profile, if adopted by the night lane, gives a better proposer. Its throughput sets how many
    member-days fit a night: the window's caps scale from a 6.24 tok/s reference
    [REPO: docs/knowledge/night-window.md:641].
- **3 years.** The world-memory regime (P5) at, say, 1e5 source items needs:
  - about 150 MB of vectors at 384 dimensions [derived]
  - indexing time dominated by the embedder: MiniLM on CPU at a few hundred sentences a second is about 5-10 minutes
    per 1e5 items [HYPOTHESIS: not measured on this box]

  Still feasible on the present box at night. A second box (planned elsewhere in the repo) would let consolidation
  run by day.
- **5-10 years.** Re-deriving every projection with a new model (ADR-5) is the expensive event. It is proportional
  to the size of the verbatim record times the cost per derivation, so a bounded verbatim retention keeps it
  tractable [SPECULATIVE].

---

## 10. Evaluation

- **The judge is not the system.** The memory bench's synthetic cells, with negative controls that must turn red, are
  the primary instrument [REPO: docs/knowledge/zoe-memory-bench.md:24]. No metric in this lane is self-reported by the
  component being measured.
- **Forget is judged by an adversary, not by the eraser.** For each forget test:
  - a separate probe tries to retrieve the forgotten content through every serve path, by name, by paraphrase and by
    embedding nearest neighbour;
  - bytes on disk are scanned for the forgotten string (lane 6's method).

  The existing completeness probe's three arms are the template [REPO: docs/knowledge/forget-reach.md:120-135].
- **Consolidation quality** is judged against synthetic gold claims (E2), plus a blind human label of a sample.
  Household corrections are an outcome signal, but correction volume is near zero
  [REPO: docs/ROADMAP.md:73-74]. Silence is therefore not evidence of correctness.
- **Benchmarks used only as sanity checks.**
  - LongMemEval's knowledge-update and abstention categories are the relevant public cells.
  - LoCoMo's judge is too lenient for fine comparisons (6.4% key errors, and 63% of vague wrong answers accepted).
- **What cannot be self-reported:**
  - "a forget succeeded" (needs the adversarial probe)
  - "a claim is grounded" (needs the span check by code)
  - "memory improved" (needs a pre-registered threshold and a control arm, as the bake-off did)

---

## 11. Risks

| Risk | Likelihood | Impact | Mitigation | Tripwire that stops work |
|---|---|---|---|---|
| A derived copy survives a forget (synthesis, paraphrase, embedding, prompt cache) | high today for synthesis (ledgered) | high: breaks "forgotten means forever" | N1, N2, ADR-1, E1; the KV cache limit is owner-accepted and leaves at restart [REPO: forget-reach.md:316] | any new derived store without a `derived_from` field or an inventory entry |
| A bigger night model invents facts | medium | high | ADR-2; E2's trap cells; authority caps night writers below user classes | any trap admitted in E2, or any admitted false claim on the bench |
| The question budget annoys, or probes children | medium | high (children, emotional safety) | hard zero for children and private classes; adults only; one a day; opt-out | one child-rule violation in simulation |
| Retiring the "dreaming" passes loses something the household valued | low | low | finish-or-drop with a bench comparison first | a bench axis drops |
| Ranking changes regress voice-turn recall | medium | medium | bench gate plus the voice replay for anything on the voice path | any axis worse, or any replay said-versus-did regression |
| World memory from connectors multiplies the forget surface | high when connectors arrive | high | source-node lineage (E5); disconnect = forget the source closure | a connector merged without a source-level forget test |
| Lock-in to a memory engine | low (KEEP_Z0) | medium | adopt components (RRF, PageRank idea, extractors) not engines | — |
| Personal facts creeping into weights through self-improvement | low today | very high | ADR-4; tombstone and `needs_retrain` precedent | any training set built from member turns without lineage and tombstones |
| Cost | low | low | everything here is local and CPU-light except E2 | — |

---

## 12. How to challenge this report

1. **Weakest claim: the REM pass's access ticks distort recall** (section 4.6 item 3).
   - The weight is 0.05 x log, and the store is small. The effect may be negligible.
   - *Falsify.* E3 arm (b) shows no rank shift beyond noise.
   - *Check first.* Count `access_count` on live rows by origin. That needs live access, which this lane did not have.
2. **Weak claim: world knowledge will be 10x larger than spoken memory and need a second regime.**
   - It rests on my reasoning about feeds, not a count.
   - *Falsify.* E5's ratio comes out below 3x, or the owner decides connectors stay metadata-only and tiny.
3. **Weak claim: pointer-only reflection is better than prose reflection for the household.**
   - What is measured is precision (the bake-off veto), not usefulness. Prose may be more useful while less safe.
   - *Falsify.* A usefulness cell (did the reply use it, did the person welcome it) shows prose reflection winning with
     zero false claims after a strong verifier.

If you distrust this report:
- Re-open the Mem0 paper's Table 2 and MemoryAgentBench's fact-consolidation table. They carry most of the weight of
  section 5.5.
- Read `services/zoe-data/memory_digest.py:3130-3283` and `:3354-3520` to confirm the REM, promotion and synthesis
  behaviour described.

---

## 13. Open questions for the owner

1. Should Zoe be allowed to ask an adult one short question a day to check something she is unsure about (for
   example "Are you still training for the race?"), never asking children? Or should she only ask when something is
   ambiguous, as today?
2. The weekly "insight" job writes sentences about patterns it noticed, without pointing to what was said. Should it
   be switched off, or kept only if it can show where each insight came from?
3. When Zoe learns from your connected calendar or documents, should disconnecting a source make her forget
   everything she learned from it, or only stop new learning?
4. Should a plan or a state you mentioned months ago ("I'm training for ...") be checked with you before Zoe repeats
   it as current?

---

## 14. Sources

Opened 2026-12-21 unless marked. "Opened (delegated)" means a fetch agent under this lane's rules opened the page and
reported its contents. Numbers are as the source states them.

**Agent memory systems and benchmarks.**
- MemGPT: https://arxiv.org/abs/2310.08560 (delegated)
- Letta repository: https://github.com/letta-ai/letta (delegated)
- Letta sleep-time agents: https://docs.letta.com/guides/agents/architectures/sleeptime (search result; marked experimental)
- Sleep-time compute: https://arxiv.org/abs/2504.13171 (delegated)
- Mem0: https://arxiv.org/abs/2504.19413 and https://arxiv.org/html/2504.19413 (delegated); repository https://github.com/mem0ai/mem0 (delegated)
- Zep: https://arxiv.org/abs/2501.13956 and https://arxiv.org/html/2501.13956 (delegated); Graphiti https://github.com/getzep/graphiti (delegated)
- Zep rebuttal: https://www.getzep.com/blog/lies-damn-lies-statistics-is-mem0-really-sota-in-agent-memory/ (delegated)
- A-MEM: https://arxiv.org/abs/2502.12110 (delegated)
- HippoRAG: https://arxiv.org/abs/2405.14831 (delegated); HippoRAG 2 https://arxiv.org/abs/2502.14802 (delegated)
- GraphRAG: https://arxiv.org/abs/2404.16130 (delegated); LightRAG https://arxiv.org/abs/2410.05779 (delegated)
- RAG vs GraphRAG: https://arxiv.org/abs/2502.11371 (delegated); GraphRAG-Bench https://arxiv.org/abs/2506.05690 (delegated)
- Generative agents: https://arxiv.org/abs/2304.03442 (delegated, read to 100k of 154k characters)
- MemoryBank: https://arxiv.org/abs/2305.10250 (delegated; formula NOT VERIFIED)
- LoCoMo: https://arxiv.org/abs/2402.17753 (delegated)
- LoCoMo audit: https://penfieldlabs.substack.com/p/we-audited-locomo-64-of-the-answer (search result summary)
- LongMemEval: https://arxiv.org/abs/2410.10813 (delegated)
- MemoryAgentBench: https://arxiv.org/abs/2507.05257 (delegated)
- ConvoMem: https://arxiv.org/abs/2511.10523 (opened)
- LightMem: https://arxiv.org/abs/2510.18866 (opened)
- Memory-R1: https://arxiv.org/abs/2508.19828 (delegated)
- MemoryOS: https://arxiv.org/abs/2506.06326 (delegated)
- MIRIX: https://arxiv.org/abs/2507.07957 (delegated)
- MemOS: https://arxiv.org/abs/2505.22101 (delegated)

**Procedural memory.**
- Agent Workflow Memory: https://arxiv.org/abs/2409.07429 (delegated)
- Voyager: https://arxiv.org/abs/2305.16291 (delegated)
- ReasoningBank: https://arxiv.org/abs/2509.25140 (delegated)

**Unlearning and embedding inversion.**
- Lynch et al.: https://arxiv.org/abs/2402.16835 (delegated)
- Morris et al.: https://arxiv.org/abs/2310.06816 (delegated)

**Active questioning** (search results only, abstracts not opened):
- BED-LLM: https://arxiv.org/html/2508.21184v1
- Value-of-information questioning: https://www.arxiv.org/pdf/2601.06407
- Active task disambiguation: https://proceedings.iclr.cc/paper_files/paper/2025/file/5e07476b6bd2497e1fbd11b8f0b2de3c-Paper-Conference.pdf

**Neuroscience** (search results with publisher or PubMed listings):
- Kumaran, Hassabis and McClelland 2016: https://web.stanford.edu/~jlmcc/papers/KumaranHassabisMcClelland16FinalMS.pdf
- Tse et al. 2007: https://pubmed.ncbi.nlm.nih.gov/17412951/
- Richards and Frankland 2017: Neuron 94:1071-1084 (citation via search; publisher page not opened)
- Cordi and Rasch 2021: https://www.aminer.org/pub/5f1ea66f9fced0a24bbae762/how-robust-are-sleep-mediated-memory-benefits
- Reconsolidation failures: https://pmc.ncbi.nlm.nih.gov/articles/PMC4246921 and https://pmc.ncbi.nlm.nih.gov/articles/PMC8831535
- Nader, Schafe and LeDoux 2000 and Diekelmann and Born 2010: NOT VERIFIED (cited from standard references, not opened)

**Repository** (read-only, the live checkout): every `path:line` above.

**Not finished in this lane.**
- Exact indexing costs of GraphRAG and LightRAG.
- The MemoryBank formula.
- The live values of every memory flag (environment not read by rule).
- Whether a document-ingestion memory path exists in code.
- A count of `access_count` by origin on live rows.
