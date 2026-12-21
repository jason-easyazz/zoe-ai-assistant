---
type: research-evidence
title: "Lane 1 - Cognitive architectures and metacognition: what a cognitive architecture for Zoe actually is"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: Classical and language-model cognitive architectures, metacognition (calibration, abstention, self-monitoring, introspection) and initiative, evaluated against Zoe's real fast/slow split, ending in a named set of components and contracts over what already exists rather than a rewrite.
---

# Lane 1 - Cognitive architectures and metacognition

Evidence labels used on every claim:
`[DEMONSTRATED: who, on what, source]` shown by someone, source opened on 2026-12-21;
`[REPO: path:line]` true of Zoe's code or docs today, read by me;
`[HYPOTHESIS]` testable, the settling test is named;
`[SPECULATIVE]` long-horizon, what would have to become true is named;
`[NOT VERIFIED]` I could not open the source.

All repository paths are relative to the repository root. I read the repository read-only and ran nothing in it. I could
not read live environment values (by rule), so where this report says a flag's state it is the CODE DEFAULT unless a
repository record says what is live, and it says which.

---

## 0. Answer first (the five findings that most change what Zoe should do)

1. **Zoe already has a cognitive architecture; it is just unnamed and its arbitration is implicit.** The day path is a
   layered stack - a panel reflex, about 29 deterministic "tiers" tried in a fixed code order, a calibrated two-stage router,
   the 4B brain, then guards on the stream - and the night path is an offline deliberator (digest, dreaming, night mind,
   self-review, struggle proposals) on a bigger model. The six "laws" of the October blueprint ("the model points; code
   decides", "withhold, do not instruct", ...) are exactly the contracts a cognitive architecture needs
   [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:104-115]. What is missing is not a new mind; it is (a) a
   named component list with written contracts, (b) one per-turn record of which module bid and which won, and (c) a typed,
   forget-reachable exchange contract between the fast day mind and the slow night mind. A rewrite toward Soar, LIDA or a
   "global workspace" would buy nothing measurable on this box.
2. **Metacognition for Zoe should be external and statistical, not introspective.** The strongest evidence of 2023-2025
   says language models cannot reliably self-correct or self-verify without an outside check
   [DEMONSTRATED: Huang et al., ICLR 2024, arXiv 2310.01798; Stechly et al., arXiv 2402.08115], verbalised confidence is
   over-confident and improves with scale [DEMONSTRATED: Xiong et al., ICLR 2024, arXiv 2306.13063], prompting alone does
   not give calibration [DEMONSTRATED: Kapoor et al., NeurIPS 2024, arXiv 2406.08391], and introspection, where it exists at
   all, works about 20% of the time in the largest models tested [DEMONSTRATED: Lindsey, Anthropic, 2025]. Zoe's best
   metacognitive parts are already of the external kind: the write-claim guard checks a spoken "done" against write receipts
   [REPO: docs/knowledge/write-claim-guard.md:1-40], the plan loop renders replies from receipts
   [REPO: docs/knowledge/plan-loop.md:9-25], the router uses temperature-scaled probabilities with per-area floors and a
   two-model agreement rule [REPO: services/zoe-data/router_two_stage.py:440-475;
   docs/knowledge/router-promotion-2026-12.md:19-42]. The design rule should be stated: *Zoe knows what she does not know by
   counting her own outcomes, never by asking the 4B how sure it is.*
3. **The one measured miscalibration in Zoe is in the fast path, and it is the confident band.** The legacy router head was
   right only 60-77% of the time in its 0.80-0.95 confidence band [REPO: docs/IDEAS.md:130]. A confidence floor cannot catch a
   confident miss; only calibration against outcomes can. The December "agree" policy calibrates the head and adds an
   agreement test [REPO: docs/knowledge/router-promotion-2026-12.md:22-42], but no reliability table yet ties ANY component's
   stated confidence to what actually happened in the household. That table is the cheapest, highest-value metacognitive
   piece Zoe lacks, and its raw material already exists (struggle events, turn outcomes, write receipts).
4. **The day-to-night exchange is the weakest contract in the architecture, and one gap is already written down.** The
   reasoning scheduler cannot move the person extractor to the night because "a durable queue is needed first (not built)"
   [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:43-46]. The night mind's output was written for weeks while no day
   reader served it [REPO: docs/knowledge/night-mind.md:115-119], and the November re-measurement found the readers starved
   (0 of 42 threads raised, memory used in 2 of 32 member replies) [REPO: docs/research/samantha-frontier-2026-11-11.md:18-20,39].
   The sleep-time compute literature [DEMONSTRATED: Lin et al., arXiv 2504.13171] and the Talker-Reasoner design
   [DEMONSTRATED: Christakopoulou et al., arXiv 2410.08328] both put the value of a slow mind in what it hands the fast one.
   A cognitive architecture for Zoe is therefore mostly a *contract for that hand-off*: what the night may write, in what
   shape, how the day reads it, how a forget reaches it, and how anyone can tell it was read.
5. **Initiative should stay a code decision, and the existing policy table is the right shape; what it lacks is
   calibration against acceptance.** "Model chooses when to speak" is forbidden by law L1
   [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:110] and by owner principle 10 until a camera and
   presence detection exist [REPO: docs/VISION.md:58-66]. The proactive policy is a 14-row rule table with rungs from silent
   to speak, log-only [REPO: docs/knowledge/proactive-policy-log.md:26-55]. Research systems that decide when to contribute
   (Inner Thoughts [DEMONSTRATED: Liu et al., arXiv 2501.00383]; Proactive Agent, F1 66.47% on 6,790 events
   [DEMONSTRATED: Lu et al., arXiv 2410.12361]) show that even trained systems are wrong about a third of the time on when to
   offer help. That argues for Zoe's conservative ladder plus a learned acceptance estimate that can only *lower* a rung,
   never raise one.

---

## 1. Question and scope

**This lane answers:** what a "cognitive architecture" should mean for a fully local household companion whose day brain is
a fixed 4B-class model on a single 8,192-token slot, whose deep thinking happens in a nightly window on a bigger model, and
whose consequential actions are authorised by a separate kernel. Specifically:

- which ideas from classical cognitive architectures (Soar, ACT-R, LIDA, global workspace theory, the Common Model of
  Cognition) survive contact with language-model systems;
- which language-model agent architectures (CoALA, generative agents, MemGPT/Letta, sleep-time compute, fast/slow and
  talker/reasoner designs, active inference, world models and JEPA) carry over to this box;
- metacognition proper: confidence calibration, selective answering and abstention, self-monitoring, uncertainty for small
  local models, introspection and its limits;
- attention and initiative: when to speak and when to stay quiet;
- how the fast reactive voice loop and the slow background mind should divide work and exchange state;
- and, as the output, a named set of components and contracts layered on what exists.

**Deliberately left to other lanes** (referenced, not duplicated): how Zoe learns from experience (fine-tuning, adapters,
the router self-train loop) - the learning lane; memory stores, retrieval and forgetting mechanics - the memory lane; the
self-improver and self-modification gates - the self-improvement lane; inference speed, quantisation and the second slot -
the inference lane; boards and memory budgets beyond the arithmetic this lane needs - the hardware lane; persona and
continuity of self - the identity lane; benchmark design and judges in general - the evaluation lane. Where my conclusions
depend on theirs I say so in section 6.

---

## 2. State of the art

### 2.1 Classical cognitive architectures

**The Common Model of Cognition (formerly the "Standard Model of the Mind").** Laird, Lebiere and Rosenbloom, "A Standard
Model of the Mind: Toward a Common Computational Framework across Artificial Intelligence, Cognitive Science, Neuroscience,
and Robotics", AI Magazine 38(4):13-26, 2017. It records a community consensus, begun at the 2013 AAAI Fall Symposium on
Integrated Cognition, about the structures and processes shared by human-like architectures; the authors say a cognitive
architecture is the right abstraction for defining it, while the standard model is not itself an architecture
[DEMONSTRATED: bibliographic facts and scope from the AAAI listing and search results; the full text was behind a bot
wall, so I could not open it]. The component detail I rely on below - a working memory that acts as the hub between
perception, motor, a procedural memory and a declarative long-term memory, with a cognitive cycle on the order of 50 ms in
which procedural knowledge selects one action from working-memory contents, and learning that is incremental and
side-effect of processing - is from my prior knowledge of the paper [NOT VERIFIED against the text on 2026-12-21]. A
published critique (Bello and Bringsjord) argues the model has a "glaring omission" and questions whether a standard model
yet exists [NOT VERIFIED: seen only as a search snippet].

*What survives contact with language models:* the separation of a small, capacity-limited working memory from large
long-term stores, and the rule that one thing is selected per cycle. In Zoe these are the 8,192-token packet (working
memory) and the fact that one module answers each turn. *What does not survive:* the assumption that procedural knowledge
is a set of symbolic rules learned by the architecture itself; in an LLM system most "procedure" is in weights nobody can
inspect, plus prompt text.

**Soar.** Laird, "Introduction to Soar", arXiv 2205.03854 (2022): working, semantic and episodic memories, a decision
cycle, impasses that create substates, chunking as procedural learning, reinforcement learning and spatial-visual reasoning
[DEMONSTRATED: Laird, arXiv 2205.03854, page opened]. The idea that transfers is the **impasse**: when the fast procedural
level cannot choose, the architecture does not guess - it opens a substate to deliberate, and the result is cached
("chunked") so the next time the fast level can choose. Zoe has the first half (a tier or the router abstains and the turn
falls to the brain [REPO: services/zoe-data/router_two_stage.py:20-25]) and a weak version of the second (the router
self-train loop mines misses into training data [REPO: docs/CANONICAL.md:102-105]). It does not have a general rule that
every abstention is recorded as an impasse with its resolution so the night can turn repeated ones into fast-path knowledge.

**ACT-R.** I did not open an ACT-R primary source this session. What a design decision here depends on is ACT-R's
activation equation for declarative retrieval (base-level activation rises with frequency and recency of use and decays
as a power law), which Generative Agents later echoed with an exponential recency decay [NOT VERIFIED this session; the
Generative Agents numbers are recorded in REPO: docs/research/samantha-mind-layer-2026-10-07.md:18 from the PDF read on
2026-10-07]. That belongs to the memory lane; I note only that Zoe's selector already uses an importance-times-decay
salience [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:196].

**LIDA and global workspace theory.** LIDA (Franklin and colleagues) implements Baars's global workspace theory as a
cognitive cycle of understanding, attention ("consciousness") and action selection with learning; "attention codelets"
form coalitions from the situational model that compete for the global workspace, and the winner is broadcast to all
processes; higher cognition spans many cycles [DEMONSTRATED as a description only: search results summarising Franklin et
al. and the Wikipedia article; primary papers not opened, so treat the specifics as NOT VERIFIED]. Romero et al. (AAAI Fall
Symposium 2023, arXiv 2308.09830) sketch three ways to join LLMs and cognitive architectures - modular (LLM inside a Common
Model architecture), agency (a Society-of-Mind / LIDA-style collection of LLM-driven or symbolic agents) and neuro-symbolic
(CLARION-like bottom-up extraction and top-down prompting) - as an exploratory analysis with no reported measurements
[DEMONSTRATED: Romero et al., arXiv 2308.09830, abstract opened].

Goldstein and Kirk-Giannini argue that if global workspace theory is right, language agents "might easily be made
phenomenally conscious if they are not already" [DEMONSTRATED: arXiv 2410.11407, abstract opened]. Butlin, Long and 18
co-authors derive "indicator properties" from five theories (global workspace, recurrent processing, higher-order,
predictive processing, attention schema) and conclude "no current AI systems are conscious" [DEMONSTRATED: arXiv
2308.08708, abstract opened]. **For Zoe the workspace is an engineering pattern, not a consciousness claim**: many
specialists propose, one selection is made under a capacity limit, and the selection is made visible to all. That pattern
is useful because it makes arbitration explicit and auditable. Anything stronger is out of scope and would be a risk to
emotional safety with children (section 11).

### 2.2 Language-model agent architectures

**CoALA.** Sumers, Yao, Narasimhan and Griffiths, "Cognitive Architectures for Language Agents", TMLR 2024, arXiv
2309.02427: modular memory components, a structured action space over internal memory and the external world, and a
generalised decision process [DEMONSTRATED: arXiv 2309.02427, abstract opened]. The repository's October record read the
PDF and recorded the taxonomy - working memory across calls; episodic, semantic and procedural long-term memory; internal
actions retrieval, reasoning and learning; a propose-evaluate-select-execute cycle - and two named gaps, unlearning and the
risk of writing procedural memory [REPO: docs/research/samantha-mind-layer-2026-10-07.md:50]. I agree with that record and
add one disagreement: CoALA's decision cycle assumes the LLM does the "evaluate" step. On a 4B that is the step most likely
to fail (finding 2), so Zoe's version must put "evaluate" in code or in the night model.

**Generative Agents.** Park et al., UIST 2023, arXiv 2304.03442: a memory stream in natural language, reflection that
synthesises higher-level inferences, and planning; ablation shows observation, planning and reflection each contribute to
believability [DEMONSTRATED: arXiv 2304.03442, abstract opened]. The repository already recorded the ablation means from
the PDF (memory 4.4, reflection 3.0, planning 1.2 TrueSkill points) and the 150 importance threshold
[REPO: docs/research/samantha-mind-layer-2026-10-07.md:18]. The cost side matters more on this box: reflection is many
model calls per agent-day. Zoe's night mind is a constrained version - pointer-shaped observations, at most 7 calls per
member-night - and the lesson Zoe already learned is that narrative reflections were inert while cited, deterministic
artefacts helped (portrait 3 vs 4 of 21; card +6 of 21) [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:111].

**MemGPT / Letta.** Packer et al., arXiv 2310.08560 (2023): "virtual context management" modelled on operating-system memory
hierarchies, memory tiers within a fixed context window, interrupts for control flow; evaluated on long documents and
multi-session chat [DEMONSTRATED: arXiv 2310.08560, abstract opened]. Letta's current documentation no longer uses the term
"sleep-time agent" on the page I opened; it describes **"Dreaming"**: background subagents that "review recent
conversations, consolidate useful lessons, and update memory", triggered after a chosen number of agent steps or when the
context is compacted [DEMONSTRATED: docs.letta.com sleeptime guide, opened 2026-12-21]. The idea that matters for Zoe is
*self-managed memory*: the model edits its own memory blocks with tools. On a 4B this conflicts with law L2 ("a claim is a
pointer to the owner's words") and with the authority wall [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:111;
REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:231]. Zoe should take the tiering idea (packet vs stores) and
leave self-editing to code and the night model.

**Sleep-time compute.** Lin, Snell, Wang, Packer, Wooders, Stoica, Gonzalez, arXiv 2504.13171 (April 2025): precomputing
inferences about a known context before the question arrives cut test-time compute for equal accuracy by about 5x on
Stateful GSM-Symbolic and Stateful AIME, raised accuracy by up to 13% and 18% when sleep-time compute was scaled, and cut
average cost per query by 2.5x when several related queries shared the same precompute [DEMONSTRATED: arXiv 2504.13171,
abstract opened]. Two cautions: the benchmarks are maths with a fixed context, not household conversation, and the
benefit depends on how predictable the next question is - the paper's own framing. For Zoe, the household's "context" (the
calendar, lists, open threads, routines) is known overnight and many daytime questions are predictable; the owner already
pinned "cards built for questions asked again and again" [REPO: docs/IDEAS.md, per the title of commit 2931caf22
"docs(ideas): pin cards built for questions asked again and again (owner, 2026-12-13)"; my grep of the file did not find the
pin's text, so its exact wording is unread].

**Fast/slow and talker/reasoner.** Christakopoulou, Mourad and Matarić, "Agents Thinking Fast and Slow: A Talker-Reasoner
Architecture", arXiv 2410.08328 (2024): a fast Talker writes the conversational reply; a slow Reasoner does multi-step
reasoning, tool calls and produces the new agent state; illustrated with a sleep-coaching agent; claimed benefits are
modularity and lower latency [DEMONSTRATED: arXiv 2410.08328, abstract opened; the state-exchange mechanism is in the full
paper, which I did not read, so its details are NOT VERIFIED]. Zoe's split is more extreme than this: the Reasoner runs
hours later on a different model while the Talker sleeps. That makes the state exchange a *durable store contract*, not an
in-memory belief object.

**Active inference and predictive processing.** Pezzulo, Parr, Cisek, Clark and Friston, "Generating meaning: active
inference and the scope and limits of passive AI", Trends in Cognitive Sciences 28(2):97-112, 2024: biological generative
models are anchored in life-sustaining sensorimotor interaction, while generative AI learns passively from corpora
[DEMONSTRATED as bibliographic facts and central claim: search results with the journal record; full text not opened, so
the argument's details are NOT VERIFIED]. The engineering content usable now is small: active inference selects actions
that minimise expected free energy, which decomposes into a pragmatic term (reach preferred outcomes) and an epistemic term
(reduce uncertainty). The epistemic term is a principled reason to *ask a clarifying question* rather than guess. Zoe's
plan loop and calendar re-ask tier already do this by rule [REPO: docs/knowledge/plan-loop.md:17-25;
REPO: services/zoe-data/fast_tiers.py:580]. A full active-inference agent needs a generative model of the household, which
does not exist (section 2.2, world models).

**World models and JEPA.** LeCun's 2022 position paper proposes a joint-embedding predictive architecture, a world model, a
cost module, a configurator and two modes - reactive ("mode 1") and deliberate planning through the world model ("mode 2")
[NOT VERIFIED: the OpenReview page returned a bot check]. The 2025 V-JEPA 2 paper is the strongest demonstration: an
action-free video model pretrained on over 1 million hours of internet video, then an action-conditioned version trained
on under 62 hours of unlabelled robot video, deployed zero-shot for pick-and-place on Franka arms in two labs
[DEMONSTRATED: Assran et al., arXiv 2506.09985, abstract opened]. For a household voice companion with no camera and no
presence sensors [REPO: docs/knowledge/proactive-policy-log.md:49-53], a perceptual world model has nothing to predict
today. A *symbolic* world model - what the household's week usually looks like, derived from calendar, routines and turn
times - is what Zoe's anticipation situation model already is, in pure code [REPO: docs/knowledge/anticipation.md:28-53].

### 2.3 Metacognition proper

**Do models know what they know?** Kadavath et al., arXiv 2207.05221 (2022): larger models are well calibrated on properly
formatted multiple-choice and true/false questions; they can estimate P(True) for their own proposed answers, better when
they see several of their own samples first; P(IK) ("I know") can be trained, generalises only partly across tasks, and
rises appropriately when relevant source material is supplied; self-evaluation improves with model size
[DEMONSTRATED: arXiv 2207.05221, abstract opened]. The size dependence is the point for Zoe: a 4B is at the weak end.

**Verbalised confidence.** Xiong et al., ICLR 2024, arXiv 2306.13063: verbalised confidence is over-confident; consistency
across sampled answers plus better aggregation mitigates it; calibration and failure prediction improve with capability
[DEMONSTRATED: arXiv 2306.13063, abstract opened].

**Calibration needs training, not prompting.** Kapoor et al., NeurIPS 2024, arXiv 2406.08391: "prompting on its own is
insufficient"; fine-tuning on about a thousand graded examples beats baselines; training through the model's internal
features is necessary for good performance (LoRA makes it practical); a model can estimate another model's uncertainty
[DEMONSTRATED: arXiv 2406.08391, abstract opened]. This is the most actionable paper for a small local model: an uncertainty
head can be trained *on a different, bigger model at night* and still judge the 4B's answers, but that crosses into the
learning lane.

**Sampling-based uncertainty.** Farquhar, Kossen, Kuhn and Gal, Nature 630:625-630 (2024): semantic entropy samples
several answers (ten for sentence-length answers in the paper), clusters them by bidirectional entailment, and takes the
entropy over meaning clusters; a discrete variant uses cluster frequencies when token probabilities are unavailable; it
detects *confabulations* (arbitrary, seed-dependent wrong answers), not consistent errors learned in training, deliberate
lying or systematic reasoning failure; average AUROC 0.790 against 0.691 for naive entropy over 30 task-model combinations
[DEMONSTRATED: Nature 2024, open-access copy on PubMed Central, opened]. Cost is multiple generations plus pairwise
entailment checks per answer - not a hot-path tool on a single 4B slot (section 3.3).

**Selective prediction and guarantees.** Mohri and Hashimoto, arXiv 2402.10978 (2024): conformal factuality treats
correctness as uncertainty quantification over entailment sets; a back-off makes the output "progressively less specific"
until a high-probability correctness guarantee holds; 80-90% correctness guarantees on FActScore, NaturalQuestions and MATH
while keeping most of the output; works with black-box models and "very few" human-annotated samples
[DEMONSTRATED: arXiv 2402.10978, abstract opened; calibration-set size NOT VERIFIED]. Wen et al., TACL 2024, arXiv
2407.18418, survey abstention from the query, model and human-values perspectives and list "can abstention be a general
capability" as open [DEMONSTRATED: abstract opened]. LM-Polygraph (Fadeeva et al., EMNLP 2023 demo, arXiv 2311.07383) is
an open framework and benchmark that implements many uncertainty estimators behind one Python interface
[DEMONSTRATED: abstract opened; licence and repository not stated on the page, NOT VERIFIED].

**Self-correction and self-verification - the strongest work against the fashionable view.** Huang et al., ICLR 2024,
arXiv 2310.01798: "LLMs struggle to self-correct their responses without external feedback", and sometimes get worse
[DEMONSTRATED]. Stechly, Valmeekam and Kambhampati, arXiv 2402.08115: on Game of 24, graph colouring and STRIPS planning,
GPT-4 self-critique causes "significant performance collapse"; an external sound verifier gives "significant performance
gains", and simply re-prompting with a sound verifier keeps most of them [DEMONSTRATED]. Kambhampati et al., ICML 2024
position paper, arXiv 2402.01817: auto-regressive LLMs cannot by themselves plan or self-verify; the LLM-Modulo framework
pairs them with external model-based verifiers in a loop [DEMONSTRATED]. **These are the reason "reflection" in Zoe must be
verified by something that is not the reflecting model** - code, receipts, a different model, or the owner.

**Introspection and its limits.** Binder et al., arXiv 2410.13787 (2024): fine-tuned models (GPT-4, GPT-4o, Llama-3)
predicted their own hypothetical behaviour better than a second model trained on their behaviour, and kept doing so after
their behaviour was deliberately changed; it worked on simple tasks and failed on complex or out-of-distribution ones
[DEMONSTRATED: abstract opened]. Lindsey (Anthropic, October 2025) injected concept activations and found the largest models
tested sometimes noticed and named them, "about 20% of the time" at the best layer and strength; "failures remain the
norm"; details models give about their experiences may be confabulated and cannot be verified
[DEMONSTRATED: transformer-circuits.pub/2025/introspection, first 100,000 characters read]. A 4B model's self-report is
therefore not an instrument. Zoe's self-model already follows this: it is "generated from the real registries ... never
hand-written", and the 4B alone failed three of four honesty cells while the generated model passed all four
[REPO: docs/knowledge/self-model.md:12-14,122-132].

**Metacognition as wisdom.** Johnson, Karimi, Bengio, Chater, Gerstenberg, Larson, Levine, Mitchell, Rahwan, Schölkopf and
Grossmann, arXiv 2411.02478 (2024, revised January 2026): wisdom is a set of object-level strategies managed by
metacognitive ones (intellectual humility, perspective-taking, context-adaptability); AI is weakest at the latter; better
metacognition would make systems more robust, explainable, cooperative and safe [DEMONSTRATED: abstract opened]. This is
the right framing for a household: the metacognitive job is mostly *knowing which situation this is and which strategy
fits*, not estimating a probability.

### 2.4 Attention and initiative

**When to speak in a conversation.** Voice Activity Projection (Ekstedt and Skantze, Interspeech 2022, arXiv 2205.09812)
predicts each speaker's future voice activity, self-supervised, as a continuous turn-taking model, with follow-ups on
prosody and multilingual use [DEMONSTRATED as description: search results with the arXiv and ACL Anthology listings; full
text not opened, numbers NOT VERIFIED]. That is the micro-level (end of turn, backchannel) and belongs to the voice and
inference lanes; Zoe's panel reflex is a deliberately tiny version, blocked from playing until a crisis/medical/refusal gate
exists at the close [REPO: docs/knowledge/voice-reflex.md:13-35].

**When to raise something unprompted.** Inner Thoughts (Liu et al., arXiv 2501.00383, 2024/2025) runs a covert train of
thought in parallel with the conversation and models an "intrinsic motivation" to express each thought, choosing the moment
to contribute; user studies favoured it over baselines on anthropomorphism, coherence, intelligence and turn-taking
appropriateness [DEMONSTRATED: abstract opened; the scoring rule and numbers are NOT VERIFIED]. Proactive Agent (Lu et al.,
arXiv 2410.12361) labels predicted proactive tasks as accepted or rejected by humans, trains a reward model on those
labels, and reaches F1 66.47% on ProactiveBench (6,790 events) [DEMONSTRATED: abstract opened]. The lesson is quantitative:
a model trained specifically for "should I offer help now?" is wrong roughly one time in three. In a home, a wrong
unprompted offer costs more than a missed one (Zoe's owner rules say so: [REPO: docs/VISION.md:58-66]).

---

## 3. Foundations

### 3.1 Calibration, defined

A predictor outputs a confidence `c` in [0,1] for a decision. It is **calibrated** if, among all decisions made with
confidence about `c`, the fraction correct is about `c`. With `B` confidence bins `b`, `n_b` decisions in bin `b`,
accuracy `acc_b` and mean confidence `conf_b`, the **expected calibration error** is

    ECE = sum_b (n_b / N) * | acc_b - conf_b |

**Worked example from Zoe.** The legacy router head's 0.80-0.95 band was 60-77% correct [REPO: docs/IDEAS.md:130]. Taking
the band's mean confidence as about 0.875 and accuracy as about 0.685, that band alone contributes |0.685 - 0.875| = 0.19
times its share of decisions to the ECE. If a third of routed turns fall in that band, ECE is at least 0.063 from that band
alone. A floor at 0.70 leaves the whole band through; only recalibration (or abstaining above the floor) fixes it.

**Temperature scaling**, used by the agree head [REPO: docs/knowledge/router-promotion-2026-12.md:23-24]: calibrated
`p'_i = softmax(log p_i / T)_i`, with one scalar `T > 0` fitted on held-out data to minimise negative log-likelihood. `T > 1`
flattens over-confident outputs. It cannot change which class wins, only how sure the head says it is, which is exactly what
a gate on confidence needs.

### 3.2 Selective prediction (answering, deferring or abstaining)

Each decision is either *acted on* or *handed back* (to the brain, to a clarifying question, to the night, or to "I don't
know"). With confidence threshold `t`:

    coverage(t) = P(c >= t)                    -- share of turns acted on
    selective risk(t) = P(wrong | c >= t)      -- error rate among those acted on

The **risk-coverage curve** traces both as `t` varies; its area (AURC) summarises a confidence signal independent of any one
threshold. AUROC of confidence for separating right from wrong is the other standard summary (the semantic entropy paper's
0.790 vs 0.691 is an AUROC [DEMONSTRATED: Farquhar et al. 2024]).

**Choosing `t` from a budget, with a guarantee.** Split-conformal selection: on a calibration set of `n` decisions with
known correctness, choose the smallest `t` such that the empirical selective risk is at most `alpha` after a finite-sample
correction. For a binomial bound with `k` errors among `m` accepted decisions, a one-sided Clopper-Pearson upper bound
`U(k, m, delta)` replaces the raw `k/m`; accept `t` only if `U <= alpha`. **Worked numbers:** to certify a write-intent
error rate under 2% at 95% confidence with zero observed errors needs `m >= ln(0.05)/ln(0.98) ≈ 149` accepted decisions; with
one observed error about 236. So a per-intent guarantee needs a few hundred labelled decisions *per intent* - feasible from
the replay corpus and synthetic data, not from one household's week of 51 brain turns
[REPO: docs/research/samantha-frontier-2026-11-11.md:30].

The blueprint's K1 ship bar already uses this logic: "K1 Wilson lower bound >= 0.85 over >= 40 decidable observations"
[REPO: docs/knowledge/night-mind.md:73]. The Wilson lower bound for `s` successes in `n` trials at z = 1.96 is

    ( p + z^2/(2n) - z * sqrt( p(1-p)/n + z^2/(4n^2) ) ) / (1 + z^2/n),   p = s/n

At n = 40 and s = 40 it is 0.912; at s = 38 it is 0.835 - so two misses in forty already fail a 0.85 bar. That arithmetic is
why every metacognitive gate below states `n` before the run.

### 3.3 Uncertainty signals available to a small local model, and what each costs here

Let the brain decode at `r` tokens per second on the single slot (`--parallel 1`) [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:122].
Measured figures in the repository: about 20 tok/s on the panel lane (July 2026) and about 60 tok/s effective decode in the
night-mind smoke with MTP speculative decoding [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:173;
REPO: docs/knowledge/night-mind.md:69]; the 12B night model decoded 3.9-6.24 tok/s [REPO: docs/knowledge/night-mind.md:172].

| Signal | How | Extra compute per answer | Hot path? |
|---|---|---|---|
| Token log-probabilities (mean negative log-likelihood, max token entropy, first-token margin) | request `logprobs`/`top_logprobs` from llama-server, as the router already does on its own sidecar [REPO: services/zoe-data/router_two_stage.py:524-565] | almost none (the probabilities are computed anyway); response size grows | yes, if the brain lane can pass them through (unverified: see section 12) |
| Verbalised confidence ("how sure are you, 0-10?") | one extra instruction or turn | 3-10 tokens, or a whole extra call | yes, but known to be over-confident [DEMONSTRATED: Xiong et al.] |
| Self-consistency / discrete semantic entropy | `k` extra samples of the answer, cluster by entailment | `k * L` tokens; with `k = 5`, `L = 30`, `r = 20`: 7.5 s sequential on one slot | **no** on the 4B by day; yes at night |
| Trained probe on hidden states (P(IK)-style) | small classifier on activations | microseconds, but needs activations out of llama.cpp and a labelled set | not today (learning lane) |
| Outcome statistics (this report's reliability ledger) | count what happened after decisions of this kind | none on the turn; nightly aggregation | it is *read* on the hot path as a number |

**Night-time audit budget.** At the 12B's 3.9-6.24 tok/s, ten samples of 40 tokens (400 tokens) cost 64-103 s per audited
answer, plus entailment checks. At about 51 household brain turns a week [REPO: docs/research/samantha-frontier-2026-11-11.md:30],
auditing every factual brain answer (say 7 a night) costs about 7.5-12 minutes a night. The self-review job's cap is 600 s
[REPO: docs/knowledge/night-window.md:381], so an audit of this size would need its own budget line or sampling.

### 3.4 Arbitration: from an ordered chain to explicit bids

Today `fast_tiers._resolve_tiers` tries the tiers in a fixed order and the first non-`None` answer wins
[REPO: services/zoe-data/fast_tiers.py:1258-1450]; I counted 29 `answered = ...` call sites in that function (a `grep -c`,
not a semantic count). This is a **subsumption / first-match production system**: correct as long as every tier's trigger is
disjoint from the triggers of tiers below it. Its failure mode is silent shadowing: a higher tier that matches a turn hides
a lower tier that would have answered better, and nothing records that the lower tier would have bid. The write-claim
incident shows the class: a list path "took the whole sentence as an item" before anything else could see it
[REPO: docs/knowledge/write-claim-guard.md:17-22].

An explicit-bid formulation (the useful core of a global workspace): each module `m` returns either nothing or a bid
`(m, action, confidence c_m, priority class k_m, evidence)`; a selector chooses by a fixed lexicographic rule - safety class
first (distress, medical, refusal), then the owner's explicit correction, then the highest calibrated confidence above the
module's floor - and *logs every bid*, not just the winner. The fixed order remains the tie-break, so behaviour can be made
byte-identical to today while the log reveals the shadowing. Cost: running all tiers instead of stopping at the first match
is the main expense; most tiers return in microseconds after one regex or flag check
[REPO: services/zoe-data/fast_tiers.py:1404-1420], but a few touch stores, so the log-only version should record bids only
from tiers that are cheap or already ran (section 7, prototype P1).

### 3.5 Initiative as expected value with an asymmetric cost

For a candidate raise `x` at moment `t`, with estimated acceptance probability `a(x,t)`, value of an accepted raise `V`,
cost of an unwelcome one `C`, and value of waiting `W` (the item may be raised later at a better moment):

    raise now  iff  a(x,t) * V - (1 - a(x,t)) * C  >  W(x)

With `C = 3V` (an unwelcome interruption costs three times a welcome one - an owner-set number, not a measured one), the
break-even acceptance is `a > 0.75` even when waiting is worth nothing. The best trained proactive model in the literature
reaches F1 0.66 [DEMONSTRATED: Lu et al.], so an estimated `a` should be used only to **downgrade** a rung chosen by the
rule table, never to raise one. That is the shape of rows 12 and 13 in Zoe's policy table already (downgrade after ignored
raises; weekly caps) [REPO: docs/knowledge/proactive-policy-log.md:30-48].

### 3.6 Memory arithmetic that constrains the architecture

- The day slot is 8,192 tokens; the static worst case of the packet was 6,487 tokens, leaving 1,705 for history, the turn and
  the reply [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:200-213]. The November measurement put the mean
  system prompt at 3,320 tokens and the resident prompt at about 4.6k [REPO: docs/research/samantha-frontier-2026-11-11.md:38].
  **Any metacognitive text added to the packet competes with history.** A one-line reliability note (about 20 tokens) is
  affordable; a reflective paragraph is not.
- Kokoro alone holds about 2.3 GB of unified memory [REPO: docs/CANONICAL.md:26]; "nothing new is resident by day"
  [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:114]. A second always-on model for monitoring is ruled out
  on this box (section 9).
- At night, after the stops, MemAvailable was about 12.6 GB and about 4.0 GB after the 12B loaded [REPO: docs/knowledge/night-mind.md:173];
  the 26B-A4B profile keeps experts of early layers memory-mapped and is fenced by a floor guard [REPO: docs/knowledge/night-window.md:621-626].
  The night deliberator can afford sampling-based audits; the day cannot.

---

## 4. Zoe today

### 4.1 The components that exist, mapped to classical roles

| Classical role | Zoe component | Exists | Runs? (what the records say) |
|---|---|---|---|
| Perception, low level | panel wake word, VAD, endpoint; Moonshine STT in zoe-data | [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:168; docs/knowledge/voice-pipeline.md:16-22] | live (the rocks) |
| Reflex (sub-cognitive) | panel reflex "Mm." | [REPO: docs/knowledge/voice-reflex.md:13-35] | `on` is blocked in source; shadow at most |
| Procedural fast path (System 1, rules) | 29 deterministic tiers in `fast_tiers` | [REPO: services/zoe-data/fast_tiers.py:826-1450] | live (each tier behind its own flag; many default off) |
| Procedural fast path (System 1, learned) | two-stage router: SetFit MLP head then FunctionGemma-270M under a grammar; abstain falls to the brain | [REPO: services/zoe-data/router_two_stage.py:1-55; docs/CANONICAL.md:102-105] | live (`ZOE_ROUTER_HEAD=active` per CANONICAL); `agree` policy code default `legacy` |
| Working memory | the packet on one 8,192-token slot, blocks chosen by code | [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:183-213] | live |
| Language production / Talker | Gemma 4 E4B via the Flue sidecar | [REPO: docs/CANONICAL.md:74-94] | live (the rock) |
| Output monitors | write-claim guard (enforce by default), role-guess guard, narration strip, verify-on-challenge | [REPO: docs/knowledge/write-claim-guard.md:1-10; docs/architecture/samantha-brain-blueprint-2026-10-09.md:220-231] | claim guard default `enforce`; others mixed |
| Executive authority | the kernel ("Zoe OS"): one door per area, refusal final, unreachable kernel does not block | [REPO: docs/knowledge/zoe-os-integration.md:16-30] | per-area flags `ZOE_OS_<AREA>`, code default off; live state not recorded in that doc |
| Action policy table | household authority table (action class x role) | [REPO: docs/knowledge/authority-table.md:9-20] | `ZOE_PROBLEM_LOOP` default off (log-only) |
| Deliberate multi-step action | plan-act-verify loop, frozen plan, receipts | [REPO: docs/knowledge/plan-loop.md:9-25] | default off, "not wired to any turn" |
| Self-model | generated from registries; "can you X?" answers; capability block for the brain | [REPO: docs/knowledge/self-model.md:12-91] | `ZOE_SELF_MODEL` default `shadow`; `ZOE_CAPABILITY_BLOCK` default off [REPO: docs/knowledge/flag-inventory.json, code defaults] |
| Attention / restraint | sensitivity classes withheld from packet, brief and raise; voice privacy wall in every mode | [REPO: docs/knowledge/restraint.md:17-33,84-102] | `ZOE_RESTRAINT` default shadow; the voice wall bites in every mode |
| Relevance gate | recall gate | [REPO: docs/knowledge/recall-gate.md:9-46] | default `shadow` |
| Resource scheduler | brain scheduler (classifies every 4B caller; log by default), brain gate (queues background behind turns and wakes) | [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:11-36; docs/knowledge/brain-gate-2026-11-28.md:27-50] | scheduler default `log`; gate default off |
| Initiative policy | proactive policy table, rungs silent/dot/card/speak; anticipation engine (offers ride a person's turn) | [REPO: docs/knowledge/proactive-policy-log.md:9-55; docs/knowledge/anticipation.md:8-53] | policy log default off; anticipation default off |
| Error detection (online) | struggle detector: signals off the turn path, words only for members | [REPO: services/zoe-data/struggle_detector.py:1-35] | default `shadow` per the module docstring |
| Offline deliberation (System 2) | night window on the 12B (26B profile exists, default `12b`): digest, extract pre-pass, dreaming, night mind, struggle proposals, self-review, clean read, day review | [REPO: docs/knowledge/night-window.md:372-382,617-642; docs/CANONICAL.md:133-135] | the window runs nightly per its records; night mind writes in `enforce` from the window CLI [REPO: docs/knowledge/night-mind.md:117-119]; self-review default off |
| Learning from impasses | router self-train loop as a night stage | [REPO: docs/knowledge/night-window.md:560-580; docs/CANONICAL.md:102-105] | `ZOE_ROUTER_SELFTRAIN` default off |

**The six laws** - model points, code decides; claims are pointers; withhold, do not instruct; floors are structural; nothing
new is resident by day; measure before tuning [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:104-115] - are
an architecture's contracts in all but name. I found no document that calls them that or that lists components against
them.

### 4.2 What earlier research in the repository concluded, and where I differ

- The mind-layer record (2026-10-07) defined a companion brain as seven duties (perceive, associative recall, working memory,
  three long-term memories, reflect, act and initiate, consolidate in idle) plus a user model and a self model, and found the
  missing *loop*, not the 4B, to be the first bottleneck [REPO: docs/research/samantha-mind-layer-2026-10-07.md:18,38-48].
  **I agree, and add an eighth duty it did not list: monitor** - compare what was claimed or decided with what happened, and
  keep score. Zoe has monitors, but they are not counted as one function with one vocabulary.
- The blueprint (2026-10-09) set L1 "the model points; code decides" on the measured 1-in-5 unprompted surfacing of the 4B
  [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:110]. **I agree for today and disagree as a permanent law**:
  it should be written as a *capability-indexed* rule (section 8, ADR-4), because a future model that passes the same cells
  should be allowed to point at more.
- The Samantha frontier (2026-11-11) found the break had moved "from delivery to supply": the stores the new features read
  were empty or thin [REPO: docs/research/samantha-frontier-2026-11-11.md:18-20]. **This matters for this lane**: a better
  arbitration or metacognition layer cannot help a mind with nothing to think about. My IMPLEMENT NOW list is chosen to be
  cheap and to serve supply (the day-night queue, the read-receipts) rather than compete with it.
- The night-mind record shows the pattern this lane recommends working well: the 4B and 12B "point" (ids, exact spans,
  enums), code verifies spans, and quote discipline held with 0 of about 40 moments dropped for a non-verbatim quote
  [REPO: docs/knowledge/night-mind.md:22-41,70]. It also shows the limit: the same cells failed on both models where the
  cause was code (K9, K10), and the 12B beat the 4B only on compression and resolution (K6, K11)
  [REPO: docs/knowledge/night-mind.md:150-186]. Bigger night models help reflection, but only where the instrument is right.

### 4.3 Exists versus runs - the honest summary

- **Runs (per records):** rocks, router (legacy policy), tiers, packet builder, write-claim guard, night window with the
  digest and night-mind writing.
- **Exists, shadow or log-only:** self-model answers, restraint (outside the voice wall), recall gate, brain scheduler,
  struggle detector.
- **Exists, off by code default:** capability block, brain gate, proactive policy log, anticipation, self-review, plan loop,
  authority table check, router `agree` policy, router self-train, kernel doors.
- **Not built:** a reliability ledger tying confidence to outcomes; a per-turn bid record; a durable day-to-night queue
  [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:43-46]; any uncertainty signal from the 4B brain itself; a
  calibrated acceptance estimate for raises; a crisis/medical/refusal gate at the voice close
  [REPO: docs/knowledge/voice-reflex.md:30-34].

I could not verify live flag values (rule: no `.env` reads). The coordinator should take "runs" from the ground-truth script
on the box, not from this table.

---

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

1. **No confidence from the Talker.** The 4B's answers carry no uncertainty signal anywhere in the path I read. Every
   abstention decision is made *before* the brain (router, tiers) or *after* it on claims of action (claim guard). A wrong
   world fact or a confabulated recall is spoken with the same voice as a right one.
2. **Arbitration is invisible.** First-match ordering across 29 tiers plus the router gives no record of which other module
   would have answered. Shadowing bugs are found by incident, not by measurement.
3. **The night's output has no read-receipt contract.** The night mind wrote for weeks with no day reader; the frontier
   measured 0 of 42 threads raised [REPO: docs/knowledge/night-mind.md:117; docs/research/samantha-frontier-2026-11-11.md:39].
   Nothing in the architecture fails loudly when a night artefact is never read.
4. **Daytime work that should wait has nowhere durable to wait.** A refused daytime background call "loses the fact"
   [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:43-46].

### 5.2 Where Zoe is ahead of mainstream personal-AI projects

1. **Claims checked against receipts by code** (write-claim guard, plan loop). Self-managed-memory frameworks let the model
   assert its own success; Zoe does not.
2. **Restraint by withholding**: "the brain is never told what not to say" - sensitive rows are removed before the model sees
   them [REPO: docs/knowledge/restraint.md:17-19]. I know of no mainstream companion framework with an equivalent structural
   rule.
3. **A self-model generated from registries**, with negative controls that go red on an invented capability
   [REPO: docs/knowledge/self-model.md:111-141]. This is metacognition about *capability* done the only reliable way.
4. **Pointer-shaped reflection with exact-span verification and forget reach** [REPO: docs/knowledge/night-mind.md:42-43,123],
   where Generative Agents and Letta keep free-text reflections.
5. **A slow mind on a different, bigger model than the fast one.** Talker-Reasoner and sleep-time compute papers use the
   same model family for both; Zoe's night model is independent enough to act as an outside verifier of the day model -
   which is exactly what the self-verification literature says is required.

### 5.3 Opportunities others are not pursuing (argued from evidence)

**O1. Outcome-calibrated self-knowledge ("the reliability ledger").** Mainstream assistants express capability as fixed
marketing text or as model self-report. The evidence says self-report is over-confident and introspection unreliable
(section 2.3), while Zoe already records outcomes per turn (struggle events, turn outcomes, write receipts, router reasons)
[REPO: services/zoe-data/struggle_detector.py:140-247; services/zoe-data/turn_outcomes.py:80-131]. Counting, per intent and
per tool, how often a decision was followed by a correction, a rephrase within 60 s, a claim block or a contradicting next
turn gives an empirical P(correct | module, intent) with a Wilson interval. That number can (a) set per-intent router floors,
(b) let the self-model say "I'm still unreliable at notes - want me to put it on a list instead?", (c) choose which turns the
night audits. Nobody I found computes a household-specific, outcome-calibrated capability profile; it is cheap here because
the signals exist. [HYPOTHESIS: settled by P2 in section 7.]

**O2. Cross-model verification as the default form of reflection.** The literature's strongest result is that external
verification helps where self-critique hurts (Stechly; Kambhampati). Most local assistants have one model. Zoe has two
families of size on one box, at different times. Using the night model as the *verifier* of the day model's factual answers
and recall claims (semantic-entropy audit plus entailment against the cited rows) turns a hardware constraint into a
metacognitive asset. [HYPOTHESIS: settled by P3.]

**O3. Deferred deliberation as an honest answer.** "I'm not sure - I'll think about it tonight and tell you in the morning" is
a Soar impasse resolved by a substate that runs later, plus sleep-time compute. Commercial assistants answer immediately
because they have cloud compute; a local box with a slow mind can make *waiting* a feature, provided the promise is kept.
Zoe already has a promise/commitment ledger idea and a first-turn brief [REPO: docs/research/samantha-frontier-2026-11-11.md:41;
docs/architecture/samantha-brain-blueprint-2026-10-09.md:195]. [HYPOTHESIS: settled by P4.]

**O4. Restraint as a first-class metacognitive output.** Abstention research is about *not answering*; Zoe's restraint is
about *not raising*. Combining them - a single "hold" decision with reasons (uncertain / sensitive / wrong moment / not
yours to see) - gives a vocabulary the owner can audit. This is cheap because the reasons already exist in three modules.

### 5.4 A conventional approach challenged

**"Add reflection: let the agent critique and revise its own answer."** Self-refine and reflection loops are the standard
recipe in agent frameworks. On a 4B, with no external signal, the evidence says it is as likely to hurt as help (Huang;
Stechly), and on this box it costs a second generation on the only slot. Zoe should not add in-turn self-critique on the
day brain. Reflection belongs at night, on a different model, with a code or receipt verifier.

### 5.5 One of Zoe's own assumptions challenged

**"The fixed tier order is the policy."** The tier order encodes priorities (distress before calendar re-ask before
feedback ...), but nowhere is it written down as a policy separate from code position, and no test asks "if two tiers both
match this utterance, which should win?". The comment trail shows each ordering decision was made locally for one incident
[REPO: services/zoe-data/fast_tiers.py:1260-1275]. I challenge the assumption that a first-match chain stays correct as tiers
are added; with 29 and growing, the probability of an unexamined overlap grows roughly with the number of tier pairs (406
pairs at 29 tiers). The log-only bid record (P1) measures how often overlaps actually happen before anyone changes the order.

A second assumption, challenged more gently: **L1 as permanent**. It is evidence-based for the 4B today. Written as a law,
it would also forbid a future model that measurably can point well from doing so. It should be indexed to cells passed.

---

## 6. Classification

Horizons: 1, 3, 5, 10 years. "Depends on" names other lanes as *learning*, *memory*, *self-improvement*, *inference*,
*hardware*, *identity*, *evaluation*.

| # | Proposal | Class | Horizon | Depends on | Evidence |
|---|---|---|---|---|---|
| N1 | Write the cognitive architecture down: one architecture record naming the components and contracts of section 8, mapped to existing modules, with the six laws as its contracts | IMPLEMENT NOW (docs only) | 1 | none | [REPO] section 4 shows every component exists |
| N2 | Durable day-to-night deferral queue for background work refused by day (forget-reachable, registered in the forget inventory) so the brain scheduler can move to `enforce` without losing facts | IMPLEMENT NOW | 1 | memory (forget reach) | [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:43-46] |
| N3 | Night-artefact read-receipts: every night-written artefact type declares its day reader; a counts-only line per morning says written / servable / served; zero served for 7 nights raises an alarm in the night report | IMPLEMENT NOW | 1 | evaluation | [REPO: docs/knowledge/night-mind.md:117; docs/research/samantha-frontier-2026-11-11.md:39] |
| N4 | Reliability ledger, counts only: nightly per-module, per-intent outcome rates with Wilson intervals from existing struggle/outcome/receipt rows; report only, nothing served | IMPLEMENT NOW | 1 | evaluation | [REPO: struggle_detector.py; turn_outcomes.py]; calibration method [DEMONSTRATED: section 3] |
| N5 | A rule, written into the architecture record: no in-turn self-critique on the day brain; reflection only off-turn with an external verifier | IMPLEMENT NOW (policy) | 1 | self-improvement | [DEMONSTRATED: Huang 2024; Stechly 2024; Kambhampati 2024] |
| P1 | Log-only bid record for the fast tiers (which tiers would have answered, winner unchanged) | PROTOTYPE | 1 | inference (voice path replay gate) | [HYPOTHESIS] |
| P2 | Serve the reliability ledger: per-intent floors for the router and a capability caveat in self-model answers | PROTOTYPE | 1 | learning (router), identity (wording) | [HYPOTHESIS] |
| P3 | Night audit of the day's factual brain answers by the night model: discrete semantic entropy plus entailment against cited rows; findings feed self-review | PROTOTYPE | 1-3 | inference (night budget), self-improvement | [DEMONSTRATED: Farquhar 2024 method; HYPOTHESIS for this box] |
| P4 | Deferred deliberation: on a low-confidence factual or planning question, offer to "think about it tonight"; the night answers; the morning brief delivers once | PROTOTYPE | 1-3 | memory, P3, N2 | [DEMONSTRATED: Lin 2025 on maths; HYPOTHESIS here] |
| P5 | Cheap token-probability uncertainty from the 4B (first-token margin, mean token entropy) measured for AUROC on synthetic factual questions | PROTOTYPE | 1 | inference (whether the sidecar can expose log-probabilities) | [DEMONSTRATED: Kadavath 2022 for large models; HYPOTHESIS for a 4B QAT] |
| P6 | Acceptance estimate for raises that can only downgrade a policy rung | PROTOTYPE | 1-3 | evaluation (day-sim), identity | [DEMONSTRATED: Lu 2024 F1 0.66; HYPOTHESIS here] |
| P7 | Sleep-time precompute of answers to predictable questions (cards) with a staleness check at serve time | PROTOTYPE | 1-3 | memory | [DEMONSTRATED: Lin 2025 2.5x amortised cost; HYPOTHESIS here] |
| L1 | Trained uncertainty head (about 1,000 graded examples, LoRA) on the night model judging the day model; re-trained at every model change | LONG-TERM RESEARCH | 3 | learning, hardware | [DEMONSTRATED: Kapoor 2024] |
| L2 | Capability-indexed L1: let a model point at more kinds of decision once it passes the relevant cells, per model version | LONG-TERM RESEARCH | 3-5 | evaluation, identity | [SPECULATIVE] |
| L3 | Concurrent background specialists by day (a true workspace with parallel processes) | LONG-TERM RESEARCH | 5 | hardware (second slot or second device), inference | [SPECULATIVE] |
| L4 | Symbolic household world model that predicts the week (routines, presence, load) and drives initiative by expected value | LONG-TERM RESEARCH | 5 | presence sensing (owner principle 10 amendment), memory | [SPECULATIVE] |
| L5 | Perceptual world model (JEPA-style) from camera/audio | LONG-TERM RESEARCH | 10 | hardware, owner consent, privacy design | [DEMONSTRATED for robots: V-JEPA 2; SPECULATIVE for homes] |
| L6 | Introspective self-report from activations as a monitor signal | LONG-TERM RESEARCH | 10 | model internals access | [DEMONSTRATED unreliable: Lindsey 2025, about 20%] |
| L7 | Active-inference formulation of initiative (expected free energy with an epistemic term) | LONG-TERM RESEARCH | 5-10 | L4 | [NOT VERIFIED for the source; SPECULATIVE] |
| R1 | Rewrite Zoe onto Soar, LIDA, a Letta server or an "agent OS" | REJECTED | - | - | section 8, ADR-1 |

---

## 7. Experiment specifications (every PROTOTYPE item)

Common rules for all: lab only, under a new directory `labs/cognition/` with its own `AGENTS.md` and a Forbidden list (never
read the live database, never call port 11434 or the panel, never write outside the lab directory, synthetic data only);
any run touching a model takes `flock /tmp/zoe-brain-window.lock` and respects the night window check
(`scripts/maintenance/night_busy.sh test`) [REPO: docs/knowledge/reasoning-scheduler-2026-11-05.md:50-53]. Thresholds below
are set now, before any run. "Reviewer re-derives" means an independent agent repeats the stated computation from the saved
raw outputs.

### P1 - Log-only bid record for the fast tiers

- **Hypothesis:** at least one pair of tiers both match on 1% or more of a realistic utterance set, and at least one such
  overlap is resolved by the current order in the less appropriate tier's favour.
- **Null hypothesis:** tier triggers are effectively disjoint (overlap on under 0.2% of utterances) and order never matters.
- **Setup:** a pure offline harness in `labs/cognition/tier-bids/` that imports `fast_tiers` in the same way the existing
  shadow-identity tests do (the self-model test proves the pattern: IO functions raise if touched
  [REPO: docs/knowledge/self-model.md:143-144]), with every tier's flag forced on and stores replaced by fakes. For each
  utterance, call every tier independently (not the chain) and record which return non-`None`. Pin the repository commit.
- **Data:** synthetic only. (a) The existing replay and fixture corpora already committed for tests (scenario fixtures,
  self-model seed set); (b) 2,000 generated utterances: for each tier, 40 paraphrases of its documented triggers, plus 40
  "near-miss" variants that combine two tiers' cues ("remind me what I said about the doctor", "add that to my list and how
  much is 2 plus 2"), generated by template, no household text.
- **Procedure:** 1) enumerate tiers from `_resolve_tiers` by AST; 2) run all tiers on all utterances; 3) for each utterance
  with two or more bids, record the winner under the current order; 4) two human-written labels per overlapping utterance
  (which tier *should* answer), from the tier's own documentation; 5) compute metrics.
- **Metrics:** overlap rate = (utterances with >= 2 bids) / N; misordered rate = (overlaps where the order picks a tier
  neither label picks) / overlaps; Cohen's kappa between the two labellers.
- **Pass:** a measured overlap and misordered rate with kappa >= 0.6, reported per tier pair. **Fail (null kept):** overlap
  under 0.2%. **Kill:** if forcing all flags on requires touching live stores in more than three tiers, stop and report which.
- **Cost:** CPU only, about 1 hour of compute, under 1 GB; about a day of agent time.
- **Reviewer re-derives:** the overlap table from the saved bid matrix; re-labels 50 random overlaps.
- **Roadmap change:** a misordered rate above 5% on any pair makes the bid record (live, log-only, behind a flag, replay
  gated) the next fast-path change; under 1% everywhere means leave the chain alone and close this item.

### P2 - Serving the reliability ledger

- **Hypothesis:** per-intent floors derived from outcome rates reduce wrong tool actions by at least 25% relative at a
  coverage loss of under 5 percentage points, compared with the single global floor.
- **Null:** no reduction beyond noise, or the coverage loss exceeds the gain.
- **Setup:** `labs/cognition/reliability/`; inputs are the router's committed evaluation corpora (the frozen 81-case corpus
  and the eval sets named in the router records [REPO: services/zoe-data/router_two_stage.py:17-19]) plus a synthetic outcome
  simulator: each decision is labelled right/wrong from the corpus truth; "household outcome" signals are simulated as a
  rephrase with probability 0.6 after a wrong action and 0.05 after a right one (parameters stated, varied in a sensitivity
  run at 0.4/0.1 and 0.8/0.02).
- **Procedure:** 1) fit per-intent Wilson lower bounds from a training half; 2) set each intent's floor to the smallest
  confidence at which the selective risk upper bound <= alpha (alpha = 0.05) per section 3.2; 3) evaluate on the held-out
  half; 4) repeat over 20 random splits.
- **Metrics:** wrong-action rate, coverage, AURC; difference against the global 0.70 floor with a paired bootstrap 95% CI.
- **Pass:** wrong actions down >= 25% relative with CI excluding 0 and coverage loss < 5 points. **Fail:** CI includes 0.
  **Kill:** fewer than 100 decisions available for more than half the intents (the ledger cannot be per-intent; fall back to
  per-area).
- **Cost:** CPU, minutes; under 500 MB.
- **Reviewer re-derives:** floors and metrics from the saved splits; checks the Wilson computation against a library.
- **Roadmap change:** pass makes "floors from outcomes" the router's calibration rule (hand to the learning lane's ratchet);
  fail keeps temperature scaling plus a global floor.

### P3 - Night audit of day answers (cross-model verification)

- **Hypothesis:** on synthetic factual and recall questions answered by the 4B, a night-model audit (discrete semantic
  entropy over k = 8 samples from the 4B, clustered by the night model's bidirectional entailment, plus an entailment check
  of the answer against the cited memory rows) separates wrong from right answers with AUROC >= 0.75.
- **Null:** AUROC <= 0.65 (no better than naive length or entropy baselines).
- **Setup:** `labs/cognition/night-audit/`; the 4B and the night model run *only* inside a lab window with the voice stack
  down (or on a clone in the bake-off pattern [REPO: docs/knowledge/night-window.md:11]); pin llama.cpp build b13004 and the
  model files named in CANONICAL [REPO: docs/CANONICAL.md:24,109]. Optional comparison: LM-Polygraph's estimators run offline
  over saved outputs (pin a version; licence to be checked before use - NOT VERIFIED).
- **Data:** synthetic: (a) 300 world-fact questions from a public QA set with short answers (for example NaturalQuestions
  open split; licence checked before download); (b) 200 recall questions over a synthetic household memory built by the
  existing bench generator (`scripts/perf/zmb/`, seed `zmb-v1` [REPO: docs/knowledge/night-mind.md:73]), half answerable from
  the rows, half not.
- **Procedure:** 1) the 4B answers each question once at its live sampling settings (the "served" answer) and k = 8 more
  times at temperature 1.0; 2) the night model clusters the 9 answers by bidirectional entailment; 3) compute discrete
  semantic entropy; 4) for recall questions, the night model checks entailment of the served answer by the cited rows;
  5) truth labels from the dataset or the generator.
- **Metrics:** AUROC and AURC of (a) semantic entropy, (b) row-entailment failure, (c) their OR, (d) baselines: answer length,
  mean token negative log-likelihood if available; wall time per question; MemAvailable minimum.
- **Pass:** AUROC >= 0.75 for (c) on both sets and wall time <= 120 s per question on the 12B. **Fail:** AUROC < 0.65.
  **Kill:** MemAvailable under the window's floor at any point, or more than 25 s per entailment call.
- **Cost:** about 500 questions x (9 x 4B answers + about 20 entailment calls on the night model). At 3.9-6.24 tok/s for 20
  calls of about 40 output tokens, roughly 130-205 s per question on the 12B: 18-28 hours of night-model time, so the run is
  split across lab days or reduced to 150 questions (about 6-9 hours). Memory as the night window.
- **Reviewer re-derives:** AUROC from saved per-question scores and labels; re-clusters 50 questions by hand.
- **Roadmap change:** pass makes the audit a night-window job feeding self-review (budget from section 3.3); fail drops
  sampling audits and keeps only receipt- and row-based checks.

### P4 - Deferred deliberation ("I'll think about it tonight")

- **Hypothesis:** for questions the 4B gets wrong at least 30% of the time (multi-step planning over the household's
  synthetic calendar, comparisons across memories), a night-model answer delivered next morning is correct at least 25
  percentage points more often, and a synthetic-user rubric judges the deferral acceptable in at least 70% of cases.
- **Null:** the night answer is no more accurate, or the deferral is judged unacceptable.
- **Setup:** `labs/cognition/defer/`; the deferral trigger is P5's or P3's signal (whichever passed) or, failing both, a
  fixed list of question shapes; the queue is the N2 queue in a scratch database; delivery reuses the first-turn brief shape.
- **Data:** 150 synthetic questions over the bench household with ground truth computed by code (calendar arithmetic,
  set operations over rows).
- **Procedure:** 1) 4B answers; 2) the same questions queued; 3) the night model answers with the full rows in a larger
  context; 4) both scored by code; 5) a rubric judge (the evaluation lane's) rates the deferral sentence and the morning
  delivery for appropriateness on 50 cases, with two human spot-checks of 20.
- **Metrics:** accuracy difference with McNemar's test; acceptability rate; promise-kept rate (answers delivered / deferrals)
  which must be 100% in the lab.
- **Pass:** +25 points, p < 0.01, acceptability >= 70%, promise-kept 100%. **Fail:** otherwise. **Kill:** any deferred item
  for one synthetic member delivered to another.
- **Cost:** 4B minutes; night model about 150 x 30 s = 1.25 hours; under the window's memory.
- **Reviewer re-derives:** accuracy table and McNemar from saved outputs.
- **Roadmap change:** pass makes deferral an owner decision (it is a product behaviour: section 13).

### P5 - Token-probability uncertainty from the 4B

- **Hypothesis:** first-token margin or mean token entropy of the 4B's answer separates right from wrong short factual
  answers with AUROC >= 0.70.
- **Null:** AUROC <= 0.60.
- **Setup:** `labs/cognition/logprob/`; a lab `llama-server` of the same build and model files, `--parallel 1`, with
  `logprobs`/`top_logprobs` requested exactly as the router does [REPO: services/zoe-data/router_two_stage.py:524-540]; record
  whether the MTP speculative path returns log-probabilities for every token (if not, run with and without the drafter and
  report both, noting the drafter-off run is not the live configuration).
- **Data:** the same 300 public short-answer questions as P3.
- **Procedure:** answer at the live sampling settings; compute signals; label by exact or normalised match plus a manual pass
  on ambiguous cases.
- **Metrics:** AUROC, ECE of a fitted temperature, latency overhead per turn (must be measured, not assumed zero).
- **Pass:** AUROC >= 0.70 and overhead <= 20 ms per turn. **Fail:** AUROC <= 0.60. **Kill:** the sidecar path cannot return
  probabilities without changing the live serving flags (then the item moves to the inference lane).
- **Cost:** about 1 hour of lab model time; memory as the live brain.
- **Reviewer re-derives:** AUROC from saved per-answer signals.
- **Roadmap change:** pass gives the Talker a confidence signal for P4's trigger and for a spoken hedge; fail confirms that
  uncertainty must come from outcomes (P2) and the night (P3).

### P6 - Acceptance estimate that can only downgrade a rung

- **Hypothesis:** a logistic model over the policy table's existing signals (kind, age, time of day, recent voice activity,
  prior ignores, restraint class) predicts synthetic acceptance with AUROC >= 0.75, and using it only to downgrade cuts
  unwelcome raises by >= 30% while losing <= 10% of welcome ones.
- **Null:** no improvement over the rule table's rows 12-13.
- **Setup:** `labs/cognition/initiative/`; a synthetic household simulator with explicit preference parameters per synthetic
  member (stated in the spec: e.g., accepts event cards in the morning with p = 0.7, emotional raises never by default);
  the rule table from `proactive/policy_log.py` imported as a pure function [REPO: docs/knowledge/proactive-policy-log.md:19-25].
- **Data:** 60 synthetic member-weeks generated by the day-sim pattern; parameters drawn from stated ranges.
- **Procedure:** train on 40 member-weeks, test on 20; compare rule-only with rule-plus-downgrade.
- **Metrics:** unwelcome raises per member-week, welcome raises lost, AUROC.
- **Pass/fail as in the hypothesis; Kill:** any case where the model raises a rung (a code bug: the contract is
  downgrade-only).
- **Cost:** CPU, minutes.
- **Reviewer re-derives:** confusion tables from saved predictions; checks the downgrade-only property by property test.
- **Roadmap change:** pass makes acceptance learning a candidate for the household shadow (owner decision); fail keeps the
  rule table only. Note: a synthetic simulator encodes the experimenter's beliefs; a pass is evidence of mechanism, not of
  household value (section 12).

### P7 - Sleep-time precompute of predictable answers

- **Hypothesis:** for a synthetic household, at least 30% of next-day questions are answerable from precomputed cards, and
  serving them cuts median time to first sound on those turns by >= 40% with zero stale answers served.
- **Null:** fewer than 10% matchable, or any stale answer served.
- **Setup:** `labs/cognition/precompute/`; question prediction from the previous 14 synthetic days; each card carries the
  source row ids and a validity check re-run at serve time.
- **Data:** synthetic 30-day household logs with injected late changes (an event moved at 07:00) to test staleness.
- **Metrics:** match rate, latency difference (simulated against measured brain timings from the repository records),
  stale-serve count.
- **Pass/fail/kill:** as the hypothesis; **kill** on a single stale serve after the validity check.
- **Cost:** CPU plus about 1 hour of night-model time.
- **Reviewer re-derives:** match and stale counts from saved logs.
- **Roadmap change:** pass makes precompute a night stage (memory and inference lanes own it).

---

## 8. Architecture decisions

### ADR-1: Name and keep the existing architecture; do not rewrite onto a classical or framework architecture

- **Context:** every component a cognitive architecture needs exists (section 4.1); the six laws are its contracts; the
  binding problem measured in November was supply, not structure [REPO: docs/research/samantha-frontier-2026-11-11.md:18-20].
- **Decision:** Zoe's cognitive architecture is the following named set of components with written contracts, implemented by
  the modules listed, with no new process:

| Component | Implemented by | Contract (what it may and may not do) |
|---|---|---|
| **Reflex** | panel daemon reflex | may emit only a non-lexical sound; never on a crisis, medical or refusal turn; off until such a gate exists |
| **Fast procedural layer** | fast tiers + two-stage router | returns an answer or abstains; never calls the 4B; every abstention is an *impasse* recorded with a reason |
| **Workspace** (the packet) | packet builder + restraint + recall gate | code decides what enters; withheld material leaves no trace; fixed token budget; nothing enters without a source id |
| **Talker** | the 4B brain behind the Flue sidecar | produces words and tool calls; points (ids, spans, enums); never decides when to speak, never self-certifies an action |
| **Monitor** | write-claim guard, receipts, struggle detector, role guard, (P3 audit, N4 ledger) | compares claims with evidence; never asks the Talker to grade itself; reports in one vocabulary of hold reasons |
| **Self-model** | `self_model.py` (+ N4/P2 numbers) | generated from registries and measured outcomes; never hand-written capability claims |
| **Initiative governor** | proactive policy table, anticipation, restraint, brain gate | code chooses the rung; learned estimates may only lower it; principle 10 holds |
| **Executive authority** | the kernel and its doors; authority table | every consequential action asks; a refusal is final; outside the cognitive components' reach to change |
| **Deliberator** | night window jobs on the night model | writes only pointer-shaped, cited, forget-reachable artefacts or proposals; never applies a change to code or policy itself |
| **Exchange** | night stores + N2 queue + N3 read-receipts | typed artefacts with a declared day reader, a validity interval and a forget path; a day request to the night is durable |

- **Alternatives rejected:** a Soar or ACT-R core (their procedural learning assumes symbolic rules the system writes; Zoe's
  procedure lives in model weights and code under review); a LIDA-style concurrent codelet system (needs parallel resident
  processes the day memory budget forbids [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:114]); a Letta-style
  self-editing memory server (conflicts with L2 and the authority wall; the repository's own evaluation put Letta's server in
  slow maintenance [REPO: docs/research/samantha-mind-layer-2026-10-07.md:23]).
- **Consequences:** new work is judged by which component it extends and whether it keeps that component's contract.
- **Reversal:** a measured result showing a framework's whole loop beats Zoe's on the Samantha bar and the memory bench at
  equal memory, with forget reach intact.

### ADR-2: Metacognition is external and outcome-based

- **Context:** section 2.3.
- **Decision:** Zoe's confidence about her own behaviour comes from (1) calibrated scores of small, trained deciders (the
  router), (2) counts of outcomes (N4), (3) a different model at night (P3, if it passes). The day Talker's self-report is
  never used as a gate. Token-probability signals from the Talker may be used only if P5 passes.
- **Alternatives rejected:** verbalised confidence (over-confident [DEMONSTRATED: Xiong 2024]); in-turn self-critique (hurts
  without an external verifier [DEMONSTRATED: Huang 2024, Stechly 2024]); introspection (about 20% in the best case
  [DEMONSTRATED: Lindsey 2025]).
- **Consequences:** metacognitive quality grows with recorded outcomes, which requires real use (supply again).
- **Reversal:** a trained uncertainty head (L1) on the deployed model reaching AUROC >= 0.85 on held-out household-shaped
  questions.

### ADR-3: The day-night exchange is a typed contract with read-receipts and a durable request queue

- **Context:** sections 4.2 and 5.1 (night output written but unread; refused daytime work lost).
- **Decision:** every artefact type the night writes must declare: its day reader(s), its shape (pointer plus enums, or
  proposal), its validity interval, its forget path (registered in the forget inventory), and a counts-only served metric.
  Day-to-night requests go through one durable queue with the same forget rules.
- **Alternatives rejected:** in-memory hand-off (the day process is stopped during the night window); free-text night
  summaries (L2).
- **Consequences:** a night job with no declared reader cannot be added; an unread artefact becomes visible within a week.
- **Reversal:** none expected; the shape may change.

### ADR-4: "The model points; code decides" is capability-indexed, not absolute (OPEN)

- **Context:** L1 rests on measured 4B limits [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:110].
- **Proposed decision:** for each decision kind (choose a tool, choose a moment, write a summary, resolve a thread), record
  the cells a model must pass to be allowed to decide it; the default is "code decides" until passed, re-tested at every model
  change. **Left OPEN**: no evidence yet that any available model passes them on this hardware; the evaluation lane owns the
  cells.

### ADR-5: Initiative rungs are chosen by rule; learned estimates may only downgrade

- **Context:** section 3.5; principle 10 [REPO: docs/VISION.md:58-66].
- **Decision:** as stated; the downgrade-only property is a test, not a convention.
- **Reversal:** owner decision after presence sensing exists and P6 passes in a household shadow.

---

## 9. Hardware

- **Now (Orin NX 16 GB, shared memory):** everything in IMPLEMENT NOW is counts, tables and queues: no new resident model,
  megabytes at most. P1, P2, P6 are CPU-only offline. P5 adds per-turn probability payloads (unmeasured; must be under
  20 ms). P3, P4 and P7 use the night model inside the existing window; P3 at full size needs 18-28 hours of night-model time
  in the lab (section 7), so it is sampled.
- **Why not a second always-on monitor model by day:** Kokoro about 2.3 GB [REPO: docs/CANONICAL.md:26]; waking MemAvailable
  was about 1.7-2.5 GB median in November [REPO: docs/research/samantha-frontier-2026-11-11.md:46]. Even a 0.5B-class judge
  plus its KV cache would eat a large share of that margin. Ruled out on this box.
- **Three years:** if the hardware lane adds a second slot or a second device, the first cognitive use should be a **monitor
  slot** (P3-style checks on the day's answers within minutes rather than overnight) before any second Talker. The arithmetic
  for a second slot belongs to the inference and hardware lanes [REPO: docs/knowledge/brain-gate-2026-11-28.md:11-13 cites the
  second slot as "the destination, lab-first"].
- **Five to ten years:** concurrent day specialists (L3) and a perceptual world model (L5) need either much more unified
  memory or a split across devices; no number here is defensible today [SPECULATIVE].
- **What stays possible on the present box indefinitely:** the whole architecture of ADR-1, because its contracts are code
  and data, not model size.

---

## 10. Evaluation (independent of the system measured)

- **The judge is not the Talker.** Every metacognitive metric is computed by code from ground truth (synthetic labels, receipts,
  dataset answers) or by a different model with a human spot-check sample (P3, P4). The 4B never grades itself.
- **Instruments are seen red first.** Each metric ships with a negative control, following the repository rule
  [REPO: docs/architecture/samantha-brain-blueprint-2026-10-09.md:115]: for the reliability ledger, a planted module that is
  always wrong must show a lower bound under 0.5; for the bid record, a planted duplicate tier must show 100% overlap; for the
  read-receipts, a planted night artefact with no reader must alarm.
- **Calibration metrics:** ECE, AURC and AUROC with bootstrap intervals and stated `n` (section 3.2). Never one composite
  "metacognition score".
- **What cannot be self-reported:** whether a raise was welcome (only the person's next action or explicit feedback); whether
  an answer was right (only ground truth or a verifier); whether a night artefact was used (only the serve log). The household
  counts-only measures - served / written, rephrase-after-answer rate, claim blocks - are the live evaluation; they come from
  logs the evaluated module does not write itself where possible (the claim guard's blocks, the struggle detector's rows).
- **Model change:** at every change of the day or night model, re-run P5 (if adopted), the ledger's controls, the self-model
  cells S28-S31 [REPO: docs/knowledge/self-model.md:111-116] and the night-mind cells K1-K12 before the new model may serve.
  This is how the architecture survives a model change: the contracts stay, the calibrations are re-fitted, and capability-
  indexed permissions (ADR-4) are re-earned.

---

## 11. Risks

| Risk | Likelihood | Impact | Mitigation | Tripwire (stop the work) |
|---|---|---|---|---|
| **Privacy:** the reliability ledger or bid record logs words | medium | high | counts and labels only, member ids hashed as the policy log does [REPO: docs/knowledge/proactive-policy-log.md:56-60] | any text field in a ledger row in review |
| **Forget coverage:** the N2 queue, P3 audit records, P4 deferred answers and P7 cards hold a person's words or derived content | high (by construction) | high | each registered in the forget inventory before it can write; erase fails closed as night-mind erase does [REPO: docs/knowledge/night-mind.md:53,142]; P7 cards re-validated at serve | a forget probe that finds content after erase; any store without a forget path = BLOCKED on that rule |
| **Children and emotional safety:** a "she's thinking about it tonight" promise to a child, or GWT language read as "Zoe is conscious" | medium | high | deferral not offered to children or guests in any prototype; no consciousness language in any user-facing text; the emotional-safety note governs [REPO: docs/governance/emotional-safety-note.md] | any child-account deferral in a lab log; any user-facing claim of feelings derived from this work |
| **Authority:** a "monitor" or "governor" grows a path to act | low | high | ADR-1: these components report or downgrade only; actions go through kernel doors | a monitor function that calls a writer |
| **Reliability of the household system:** P5 payloads slow the voice path; P1 bid record adds work to every turn | medium | medium | replay gate on any voice-path change [REPO: AGENTS.md voice gate rules]; bids from cheap tiers only | p50 time to first sound up by more than 20 ms in the replay harness |
| **False confidence in instruments:** a synthetic simulator (P6) encodes the experimenter's beliefs | high | medium | label pass as mechanism evidence only; household shadow decides | adopting P6 live on synthetic evidence alone |
| **Lock-in:** to a model's log-probability format or a framework | low | medium | signals behind a seam; outcome ledger is model-independent | a design that cannot be re-fitted after a model change |
| **Cost:** night-model time spent on audits displaces supply jobs (digest, night mind) | medium | medium | audits sampled and last in priority, as the planner already orders optional jobs [REPO: docs/knowledge/night-window.md:552] | any night where an essential job is cut for an audit |

---

## 12. How to challenge this report

**Weakest claim 1: "the confident band of the router is miscalibrated."** It rests on one recorded line about the *legacy*
head in September [REPO: docs/IDEAS.md:130]. The December agree head is temperature-calibrated; it may already be well
calibrated. *Falsifier:* a reliability diagram of the agree head on held-out data with ECE under 0.03. *Check first:* the
calibration section of the agree head's JSON and its evaluation record.

**Weakest claim 2: "token probabilities could be cheap on the hot path."** I did not verify that the Flue sidecar can pass
llama-server log-probabilities through, nor that the MTP speculative path returns them per token. *Falsifier:* P5's kill
condition. *Check first:* the sidecar's model client code under `labs/flue-zoe-brain-2x/src/` and llama.cpp's server code
for the pinned build (via `opensrc`).

**Weakest claim 3: "tier overlap is a real risk."** The 406-pairs argument is combinatorial, not measured; tiers may be
designed disjoint by their flags and anchored regexes. *Falsifier:* P1's null (overlap under 0.2%). *Check first:* run the
P1 harness on the committed fixtures only, which takes an hour.

If I distrusted this whole report, I would first check that every "exists" claim in section 4.1 still holds at the current
commit (modules move fast here), and second re-open the three external sources the decisions lean on hardest (Huang 2024,
Stechly 2024, Farquhar 2024) to confirm the claims are as stated.

**Things I did not finish or could not verify:** the full texts of the Common Model of Cognition, LeCun 2022, LIDA papers,
Pezzulo et al. 2024 and Voice Activity Projection (only abstracts, listings or search summaries); the Talker-Reasoner
state-exchange mechanism; the exact text of the 2026-12-13 IDEAS pin on cards for repeated questions; live flag values; the
LM-Polygraph licence.

---

## 13. Open questions for the owner (product choices only)

1. When Zoe is unsure of an answer, would you rather she **say she is unsure now**, or **offer to think it over and tell you
   in the morning**, or both?
2. Should Zoe ever tell you **what she is still bad at** ("I'm not reliable with notes yet - shall I put it on a list?"), or
   only quietly avoid it?
3. Should the morning report show you **how often Zoe was wrong yesterday, by kind of task**, as a plain count?
4. Until a camera and presence detection exist, should cards and dots on the panel **learn from which ones you ignore**
   (only ever showing fewer, never more)?

---

## 14. Sources (all opened 2026-12-21 unless marked)

- Sumers, Yao, Narasimhan, Griffiths, "Cognitive Architectures for Language Agents", arXiv 2309.02427 (TMLR 2024): https://arxiv.org/abs/2309.02427
- Park et al., "Generative Agents: Interactive Simulacra of Human Behavior", arXiv 2304.03442: https://arxiv.org/abs/2304.03442
- Packer et al., "MemGPT: Towards LLMs as Operating Systems", arXiv 2310.08560: https://arxiv.org/abs/2310.08560
- Lin, Snell, Wang, Packer, Wooders, Stoica, Gonzalez, "Sleep-time Compute: Beyond Inference Scaling at Test-time", arXiv 2504.13171: https://arxiv.org/abs/2504.13171
- Letta documentation, sleep-time / Dreaming guide: https://docs.letta.com/guides/agents/architectures/sleeptime
- Christakopoulou, Mourad, Matarić, "Agents Thinking Fast and Slow: A Talker-Reasoner Architecture", arXiv 2410.08328: https://arxiv.org/abs/2410.08328
- Kadavath et al., "Language Models (Mostly) Know What They Know", arXiv 2207.05221: https://arxiv.org/abs/2207.05221
- Xiong et al., "Can LLMs Express Their Uncertainty?", ICLR 2024, arXiv 2306.13063: https://arxiv.org/abs/2306.13063
- Kapoor et al., "Large Language Models Must Be Taught to Know What They Don't Know", NeurIPS 2024, arXiv 2406.08391: https://arxiv.org/abs/2406.08391
- Farquhar, Kossen, Kuhn, Gal, "Detecting hallucinations in large language models using semantic entropy", Nature 630 (2024), open copy: https://pmc.ncbi.nlm.nih.gov/articles/PMC11186750/ (the nature.com link redirected to a login and was not read)
- Mohri, Hashimoto, "Language Models with Conformal Factuality Guarantees", arXiv 2402.10978: https://arxiv.org/abs/2402.10978
- Wen et al., "Know Your Limits: A Survey of Abstention in Large Language Models", TACL, arXiv 2407.18418: https://arxiv.org/abs/2407.18418
- Fadeeva et al., "LM-Polygraph: Uncertainty Estimation for Language Models", EMNLP 2023 demo, arXiv 2311.07383: https://arxiv.org/abs/2311.07383
- Huang et al., "Large Language Models Cannot Self-Correct Reasoning Yet", ICLR 2024, arXiv 2310.01798: https://arxiv.org/abs/2310.01798
- Stechly, Valmeekam, Kambhampati, "On the Self-Verification Limitations of Large Language Models on Reasoning and Planning Tasks", arXiv 2402.08115: https://arxiv.org/abs/2402.08115
- Kambhampati et al., "LLMs Can't Plan, But Can Help Planning in LLM-Modulo Frameworks", ICML 2024, arXiv 2402.01817: https://arxiv.org/abs/2402.01817
- Binder et al., "Looking Inward: Language Models Can Learn About Themselves by Introspection", arXiv 2410.13787: https://arxiv.org/abs/2410.13787
- Lindsey, "Emergent Introspective Awareness in Large Language Models", Anthropic, 2025-10-29: https://transformer-circuits.pub/2025/introspection/index.html (first 100,000 characters read)
- Johnson et al., "Imagining and building wise machines: The centrality of AI metacognition", arXiv 2411.02478: https://arxiv.org/abs/2411.02478
- Liu et al., "Proactive Conversational Agents with Inner Thoughts", arXiv 2501.00383: https://arxiv.org/abs/2501.00383
- Lu et al., "Proactive Agent: Shifting LLM Agents from Reactive Responses to Active Assistance", arXiv 2410.12361: https://arxiv.org/abs/2410.12361
- Goldstein, Kirk-Giannini, "A Case for AI Consciousness: Language Agents and Global Workspace Theory", arXiv 2410.11407: https://arxiv.org/abs/2410.11407
- Butlin, Long et al., "Consciousness in Artificial Intelligence: Insights from the Science of Consciousness", arXiv 2308.08708: https://arxiv.org/abs/2308.08708
- Laird, "Introduction to Soar", arXiv 2205.03854: https://arxiv.org/abs/2205.03854
- Romero, Zimmerman, Steinfeld, Tomasic, "Synergistic Integration of Large Language Models and Cognitive Architectures for Robust AI", AAAI Fall Symposium 2023, arXiv 2308.09830: https://arxiv.org/abs/2308.09830
- Assran et al., "V-JEPA 2: Self-Supervised Video Models Enable Understanding, Prediction and Planning", arXiv 2506.09985: https://arxiv.org/abs/2506.09985
- Laird, Lebiere, Rosenbloom, "A Standard Model of the Mind", AI Magazine 38(4), 2017: https://ojs.aaai.org/index.php/aimagazine/article/view/2744 (bot wall; bibliographic facts from search results only; content NOT VERIFIED)
- Pezzulo, Parr, Cisek, Clark, Friston, "Generating meaning: active inference and the scope and limits of passive AI", Trends in Cognitive Sciences 28(2), 2024: https://discovery.ucl.ac.uk/id/eprint/10182406/ (search result listing only; full text NOT VERIFIED)
- LIDA: Franklin et al., via https://en.wikipedia.org/wiki/LIDA_(cognitive_architecture) and https://ccrg.cs.memphis.edu/assets/papers/LIDA%20paper%20Fall%20AI%20Symposium%20Final.pdf (search summaries only; NOT VERIFIED)
- Ekstedt, Skantze, "Voice Activity Projection: Self-supervised Learning of Turn-taking Events", Interspeech 2022, arXiv 2205.09812: https://arxiv.org/abs/2205.09812 (listing via search only; numbers NOT VERIFIED)
- LeCun, "A Path Towards Autonomous Machine Intelligence", 2022: https://openreview.net/forum?id=BZ5a1r-kVsf (bot check; NOT VERIFIED)
