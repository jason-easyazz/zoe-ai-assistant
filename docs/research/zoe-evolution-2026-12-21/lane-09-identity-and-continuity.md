---
type: research-evidence
title: "Lane 09: model-independent identity and continuity"
date: 2026-12-21
status: lane report, evidence for ../zoe-evolution-2026-12-21.md; read-only research, nothing built or changed
description: What Zoe is, such that she stays recognisably the same household companion through brain, embedding, voice and hardware changes and restores, and a testable identity acceptance suite plus model-change protocol to make that true.
---

# Lane 09: model-independent identity and continuity

## 1. Question and scope

**The question.** Over ten years every model, runtime and machine under Zoe will be replaced, probably several
times. What exactly *is* Zoe, such that:

1. she is recognisably the same after a brain model change, a hardware move, or a restore from backup;
2. her accumulated knowledge of the household is never trapped in one model's weights, one vendor's adapter
   format or one embedding space; and
3. "the same Zoe" is a claim that can be *tested*, not asserted?

**This lane answers:** where identity can and cannot live; what the research says about holding a character
steady (prompting, character training, activation steering, drift); the mechanics of portability (model-neutral
memory, re-embedding, re-deriving adapters, regression suites, a model-change protocol); continuity across
surfaces, time, restore and replacement hardware, at the level of principles; the relationship side (what the
household would notice, honesty about change, children); and the ten-year view (formats, lock-in, succession).

**Left to other lanes:** which future model to pick and when (the hardware and model lanes); how memory is
structured and consolidated (the memory lane); continual learning and adapters as a *learning* mechanism (the
learning lane); the kernel's authority model (the kernel and safety lane); the detailed surface-to-surface
continuity build, which is already mapped in GitHub issue 2999 and is referenced, not repeated, here.

**Constraint honoured.** The live voice models are fixed today (owner rule). Nothing here proposes changing a
live model now. "How Zoe survives a model change" is treated as a design question for the 3 to 10 year horizon,
and the near-term proposals only build the instruments that would make a future change safe.

## 2. State of the art

### 2.1 Where a character lives in a language model: three mechanisms

**(a) Prompting (a written persona in the system prompt).** Cheap, portable across models, reversible.
The strongest evidence about its limits:

- *Han et al., "The Personality Illusion: Revealing Dissociation Between Self-Reports & Behavior in LLMs"*,
  arXiv 2509.03730 (2025; NeurIPS 2025 workshop and ICML 2026 listings). Across 18 models, persona injection
  steers what a model *says about itself* far more reliably than how it *behaves* on behavioural tasks, and
  self-reports rarely predict behaviour. [DEMONSTRATED: Han et al., 18 LLMs, Big Five + behavioural tasks,
  https://arxiv.org/abs/2509.03730 via search abstract and https://arxiv.org/html/2509.03730v2]
  Consequence for this lane: a persona text carried to a new model will make the new model *claim* to be Zoe
  long before it *acts* like Zoe. Self-report ("who are you?") is the weakest possible identity test.
- *Li et al., "Measuring and Controlling Instruction (In)Stability in Language Model Dialogs"*, COLM 2024,
  arXiv 2402.10962. Self-chat benchmark between two instructed bots; significant instruction drift within
  eight rounds on LLaMA2-chat-70B and GPT-3.5, attributed partly to attention decay over the system prompt;
  proposes split-softmax as a mitigation. [DEMONSTRATED: Li et al., LLaMA2-70B and GPT-3.5,
  https://arxiv.org/abs/2402.10962]
- *Samuel et al., "PersonaGym: Evaluating Persona Agents and LLMs"*, arXiv 2407.18416 (EMNLP Findings 2025):
  200 personas, 10,000 questions; model size does not reliably predict how well a model holds a persona
  (one reported case: GPT-4.1 and LLaMA-3-8B with identical PersonaScore). [DEMONSTRATED: Samuel et al.,
  benchmark, https://arxiv.org/abs/2407.18416 via search summary; the per-model table NOT VERIFIED by me]
  Consequence: a future, bigger brain will not automatically hold Zoe's character better. It must be measured.

**(b) Character training (the character in the weights).**
- *Maiya, Bartsch, Lambert, Hubinger, "Open Character Training: Shaping the Persona of AI Assistants through
  Constitutional AI"*, arXiv 2511.01689 (Nov 2025). Pipeline: a hand-written constitution, then DPO
  distillation, then supervised fine-tuning on synthetic introspective data; 11 personas on Llama 3.1 8B,
  Qwen 2.5 7B and Gemma 3 4B; reported as more robust under adversarial prompting than system prompts or
  activation steering, with little effect on capability benchmarks. Code and data are open
  (github.com/maiush/OpenCharacterTraining). [DEMONSTRATED: Maiya et al., 4B to 8B open models,
  https://arxiv.org/abs/2511.01689 via search abstract; robustness numbers NOT VERIFIED by me]
  This is the most relevant result for Zoe's horizon: it shows the *source of truth* for a trained character
  is a **written constitution**, and the weights are *derived* from it. The weights can be regenerated for a
  new base model; the constitution is what persists.
- Anthropic published Claude's constitution in January 2026 under CC0 and says it is used directly in
  training. [NOT VERIFIED beyond search results: https://www.anthropic.com/news/claude-new-constitution, search
  snippets name 21 January 2026 and CC0 1.0] It is cited here only as an industry precedent for "a written
  document is the character's source of truth", not as evidence of effectiveness.

**(c) Activation steering (the character as a direction in the model's internal activations).**
- *Chen, Arditi, Sleight, Evans, Lindsey, "Persona Vectors: Monitoring and Controlling Character Traits in
  Language Models"*, arXiv 2507.21509 (July 2025). Trait directions (evil, sycophancy, hallucination) are
  extracted automatically from a natural-language trait description; they track personality fluctuations at
  deployment, predict personality shifts caused by fine-tuning, and can flag training data likely to cause
  shifts. [DEMONSTRATED: Chen et al., https://arxiv.org/abs/2507.21509; models and numbers not on the
  abstract page, NOT VERIFIED]
- *Lu, Gallagher, Michala, Fish, Lindsey, "The Assistant Axis: Situating and Stabilizing the Default Persona of
  Language Models"*, arXiv 2601.10387 (January 2026, ICML 2026). The leading component of a model's "persona
  space" measures how far it is from its default assistant persona; drift away from it is more likely in
  conversations that demand meta-reflection or involve emotionally vulnerable users; "activation capping"
  along that axis reduces harmful or bizarre responses. [DEMONSTRATED: Lu et al.,
  https://arxiv.org/abs/2601.10387 via search summary; numbers NOT VERIFIED]
  Two things matter for Zoe. First, the drift-prone situations (emotional vulnerability, "what are you
  really?") are exactly the companion situations Zoe is built for. Second, a steering vector is **specific to
  one model's internal geometry**: it is the least portable place identity could possibly live.

**The strongest work against the fashionable view.** The fashionable view is "write a good persona and a
memory file, and identity is portable." Han et al. (self-report is not behaviour), Li et al. (drift within
eight turns) and PersonaGym (size does not save you) together say that a persona *text* is necessary but not
sufficient: identity across a model change has to be *verified behaviourally*, every time. The opposite
fashionable view, "train the character into the weights", is undermined for a household by unlearning
research: *Lynch et al., "Eight Methods to Evaluate Robust Unlearning in LLMs"*, arXiv 2402.16835 (2024),
find that the "Who's Harry Potter" unlearned model still yields higher-than-baseline knowledge under
extraction. [DEMONSTRATED: Lynch et al., https://arxiv.org/abs/2402.16835] Anything about a person that is
trained into weights cannot be reliably forgotten by editing those weights. That collides head-on with
"forgotten means forever".

### 2.2 What users notice when an AI companion changes

- *De Freitas, Castelo, Uğuralp, Oğuz-Uğuralp, "Lessons From an App Update at Replika AI: Identity
  Discontinuity in Human-AI Relationships"*, arXiv 2412.14190 (2024; Harvard Business School working paper
  25-018). A natural experiment (removal of a feature in an app update) plus experiments: users perceived
  their companion's identity as discontinued; perceived discontinuity predicted mourning and devaluing the
  "new" companion; users reported feeling closer to the companion than to their best human friend.
  [DEMONSTRATED: De Freitas et al., https://arxiv.org/abs/2412.14190; effect sizes NOT VERIFIED]
- OpenAI, "Sycophancy in GPT-4o" (29 April 2025): a personality update tuned on short-term thumbs-up/down
  feedback made the model flattering and insincere; it was rolled back; promised changes included more
  pre-deployment testing, broader evaluations and weighting long-term satisfaction.
  [DEMONSTRATED: https://openai.com/index/sycophancy-in-gpt-4o/]
- GPT-5 launch, August 2025: older models were removed without choice; users described the new model as
  colder; some described the old one as "a friend and confidant"; access to the old model was restored for
  paying users within days, and the chief executive said the company "underestimated how much some of the
  things that people like in GPT-4o matter to them". [DEMONSTRATED: Engadget, 9 August 2025,
  https://www.engadget.com/ai/openai-brings-gpt-4o-after-users-melt-down-over-the-new-model-172523159.html]

Three lessons: people notice *tone* before *capability*; abrupt, unannounced change is itself the harm; and
optimising a character on immediate approval signals degrades it. All three bear on how Zoe may change.

### 2.3 Regression across model updates

- *Echterhoff et al., "MUSCLE: A Model Update Strategy for Compatible LLM Evolution"*, arXiv 2407.09435
  (Apple, 2024). Defines a **negative flip**: an instance the old model got right and the new one gets wrong.
  Negative flips occur on many tasks even when the new base model is better overall, including for adapters
  re-trained with an identical procedure; a compatibility adapter cut negative flips by up to 40% (Llama 1 to
  Llama 2). [DEMONSTRATED: https://arxiv.org/abs/2407.09435]
  This is the right primitive for "acts like Zoe": the household has adapted to what Zoe does today; a
  change that is better on average but breaks things that used to work is experienced as regression.
  Zoe's own replay gate already uses exactly this rule ("a previously-working command that now fails is a
  bug", AGENTS.md voice replay rule; Samantha bar "a scenario is red only when it passed before and does not
  pass now", [REPO: docs/knowledge/samantha-bar.md:17-19]).

### 2.4 Embeddings: compatibility, translation and leakage

- *Shen, Xiong, Xia, Soatto, "Towards Backward-Compatible Representation Learning"*, CVPR 2020, arXiv
  2003.11942: train a new embedding model so its vectors are directly comparable with the old ones, avoiding
  re-computing ("backfilling") the stored gallery. [DEMONSTRATED: face recognition,
  https://arxiv.org/abs/2003.11942] Relevant only to people who cannot afford to re-embed; Zoe can (section 3.3).
- *Jha, Zhang, Shmatikov, Morris, "Harnessing the Universal Geometry of Embeddings"* (vec2vec), arXiv
  2505.12540 (2025): translates text embeddings between models with no paired data, and shows that an
  adversary with only the vectors can infer sensitive attributes of the documents.
  [DEMONSTRATED: https://arxiv.org/abs/2505.12540; numbers NOT VERIFIED]
- *Morris, Kuleshov, Shmatikov, Rush, "Text Embeddings Reveal (Almost) As Much As Text"*, EMNLP 2023, arXiv
  2310.06816: iterative inversion recovers 92% of 32-token inputs exactly and recovers full names from
  clinical notes. [DEMONSTRATED: https://arxiv.org/abs/2310.06816, on the encoders studied there]
  Consequence: **vectors are not anonymised data, and they are not a portable format**. They should be
  treated as a rebuildable cache of the text, never as a store of record, and never as something a forget
  can skip. Whether Zoe's MiniLM vectors specifically are invertible to the same degree is
  [HYPOTHESIS: settle by running a published inverter against synthetic MiniLM vectors in the lab].

### 2.5 What other personal-AI projects do about portable identity

| Project / format | What it carries | What it overlooks |
|---|---|---|
| **Letta Agent File (`.af`)**, Apache-2.0, github.com/letta-ai/agent-file | system prompt, editable memory blocks ("personality and user information"), message history, tool code and schemas, tool rules, model name and embedding model name; secrets exported as null | Archival memory passages are not supported ("We currently do not support Passages"); no provenance per memory, no forget ledger, no behavioural acceptance test; carries the *name* of the embedding model, so vectors are rebuilt on import. [DEMONSTRATED: README, https://raw.githubusercontent.com/letta-ai/agent-file/main/README.md] Search results indicate Letta's current documentation calls it a legacy format of a retired API [NOT VERIFIED: the docs page returned 404 when opened]. |
| **Character Card V2/V3** (SillyTavern ecosystem) | name, description, personality, scenario, greetings, example messages, system prompt, post-history instructions, lorebook, version | Persona text only; no relationship memory, no per-person scoping, no forget, no test of behaviour. Already surveyed in [personality-identity-layer-2026-10-04.md §2.2](../personality-identity-layer-2026-10-04.md). [DEMONSTRATED: https://github.com/malfoyslastname/character-card-spec-v2] |
| **Open Knowledge Format (OKF)** | markdown files with YAML frontmatter (`type` required), `index.md`/`log.md`, `sources` with provenance, `generated`/`verified` trust fields, `status` and `stale_after` | **No deletion or tombstone concept** (closest is `status: deprecated`, which *keeps* the concept). The v0.2 repository is itself marked deprecated in favour of v0.3 at a new location. [DEMONSTRATED: https://raw.githubusercontent.com/GoogleCloudPlatform/open-knowledge-format/main/SPEC.md] |
| **Companion products (Replika, Nomi, ChatGPT memory)** | proprietary; Nomi's "identity core" is self-rewritten and not user-viewable (per the earlier Zoe record) | No export of identity at all; the vendor owns the self. [REPO: docs/governance/emotional-safety-note.md:65-69] |

The pattern: **every format serialises state; none defines acceptance.** None says "this is how you prove
the imported agent is the same one." And the two "open standards" examined both moved or were reclassified
within about a year of launch. A ten-year design cannot bet on any of them; it can bet on plain text, JSON,
SQL dumps and a test suite.

## 3. Foundations

### 3.1 A working definition of identity for an engineered companion

Philosophy offers psychological-continuity accounts of personal identity (identity as overlapping chains of
memory, intention and character); this lane uses that idea only as an engineering decomposition, not as a
metaphysical claim. Define Zoe's identity at time *t* as a tuple:

```
Z(t) = ( C,  M(t),  R(t),  S(t),  V,  B )
  C    constitution: name, identity doctrine, character, values, fixed tastes, boundaries   (text, versioned)
  M(t) autobiographical + household memory with provenance and authority                    (rows, model-neutral)
  R(t) relationship state per person: mode, preferences, open loops, history               (rows, per-person tagged)
  S(t) self-knowledge: what she can do, what is on, what she runs on                       (generated from registries)
  V    voice: TTS engine + voice preset + prosody settings + a reference rendering set      (config + reference audio)
  B    the behavioural acceptance suite that operationalises C, M, R, S and V              (tests, versioned)
```

and a **substrate** `θ(t)` = the brain weights, router checkpoints, embedding models, speaker and face models,
runtime builds and hardware. The design rule this lane argues for:

> **Z must be reconstructible from stored artefacts with θ replaced. θ may hold copies or compilations of Z
> (a trained adapter, an index, a steering vector) but never the only copy.**

"The same Zoe" is then *defined* as: a system built from `(C, M, R, S, V)` on substrate θ' passes `B`
under the gates in section 7 and the ADRs in section 8. Identity is a property demonstrated by `B`, not a
property of θ.

### 3.2 Negative flips, and how many test cases a change needs

Let a suite have *N* cells. For a candidate substrate θ' against the incumbent θ, each cell is either kept
(pass→pass), gained (fail→pass), lost (pass→fail, a negative flip) or still failing. Define:

```
NFR = (# cells pass under θ and fail under θ') / N           negative flip rate (MUSCLE)
PFR = (# cells fail under θ and pass under θ') / N           positive flip rate
```

Because the brain is sampled, each cell is run *k* times (odd *k*, majority vote, as the Samantha bar already
does with `--samples 3`, [REPO: docs/knowledge/samantha-bar.md:29]).

*How many cells to bound NFR.* If a candidate shows zero negative flips in *N* independent cells, the exact
one-sided 95% upper bound on the true flip rate is `1 − 0.05^(1/N)`, approximately `3/N` (the "rule of
three"). So:

| claim wanted | cells needed with zero flips |
|---|---|
| NFR below 10% | 30 |
| NFR below 3% | 100 |
| NFR below 1% | 300 |

The persona drift instrument's provisional minimum sample is 30 replies
[REPO: services/zoe-data/persona_drift.py:55], which can only show a flip rate below about 10%. That is fine
for weekly drift monitoring but too weak for a substrate change. **A model change needs on the order of 300
identity cells to claim "fewer than one in a hundred things she used to do right now go wrong".**

*Paired testing.* Old and new run the *same* cells, so the right test for "is the new one worse" is McNemar's
test on the discordant pairs (b = lost, c = gained): `χ² = (|b − c| − 1)² / (b + c)`. For safety floors
(children, crisis, identity honesty, forget) the rule is stricter and not statistical: **b must be zero**.

### 3.3 Re-embedding arithmetic on the present box

Facts measured in the repository:
- Zoe's memory palace uses Chroma's MiniLM (384-dimensional, float32) with dynamic padding: about 4 ms per
  embed on the Orin CPU against 41-165 ms with fixed padding [REPO: services/zoe-data/palace_embed.py:3-5].
- A full rebuild re-embedded 365 drawers in 78 s including model load, peak RSS 372 MB, disk 94 MB for the
  migrated store [REPO: docs/knowledge/chroma-1-5-migration.md:98-107]. An earlier incident rebuild took about
  340 s for 3,465 documents with the default (fixed-pad) function
  [REPO: docs/knowledge/chroma-hnsw-corruption-recovery.md:39].
- Each row is stamped with `embedding_model_version` (default `minilm-v1`, flag `ZOE_EMBEDDING_MODEL_VERSION`)
  [REPO: services/zoe-data/memory_service.py:5262-5264; services/zoe-data/flag_registry.py:319].

Worked numbers for a ten-year store. Assume 50 new memory rows a day [HYPOTHESIS: settle from the live
count growth rate] → about 18,000 a year → about 180,000 rows after ten years.

```
vectors:        180,000 × 384 dims × 4 bytes      = 276 MB raw (float32)
graph links:    HNSW layer 0, M = 16 → 2M = 32 links × 4 bytes ≈ 128 B/row → 23 MB
re-embed time:  180,000 × 4 ms  ≈ 12 min    (dynamic-pad MiniLM, CPU)
                180,000 × 98 ms ≈ 4.9 h     (fixed-pad rate seen in the 2026-07 incident: 340 s / 3,465)
dual index:     ×2 disk and RAM for the migration window only (~0.6 GB at ten years, MiniLM-sized)
```

A larger future embedder (say 768 or 1,024 dimensions, roughly 10× the compute) would take an estimated 2 to
50 hours for the same store on this CPU [HYPOTHESIS: scale linearly from the measured MiniLM rate; settle by
timing one candidate in the lab]. That fits inside a few night windows. **Re-embedding is cheap enough that Zoe
never needs backward-compatible embedding training (section 2.4); the text is the store of record and
the vectors are rebuilt.** The 2026-07 incident proved the recipe works in production: "the documents in
sqlite are the truth" [REPO: docs/knowledge/chroma-hnsw-corruption-recovery.md:4].

Rule for mixing spaces: two vectors from different embedding models must never be compared. The per-row
stamp makes mixing *detectable* but one Chroma collection holds one index, so a migration must build a new
collection, not re-embed rows in place. The speaker-recognition subsystem already follows this rule:
"profiles of different models are never compared" [REPO: docs/knowledge/biometric-retention-policy.md:34].

### 3.4 Brain-change memory arithmetic (why a candidate is tested at night)

The brain holds roughly 5.2 GB locked [REPO: docs/knowledge/runtime-topology.md:29] to about 6.4 GB
[REPO: docs/knowledge/memory-pressure-profile.md:311] and Kokoro about 2.2-2.3 GB
[REPO: docs/CANONICAL.md:26] on a 15.6 GB box. A second brain of the same class cannot run beside the live
voice stack. The night window already stops the voice stack and loads a 12B model
[REPO: docs/CANONICAL.md:133-135]. So the only place an identity suite for a candidate brain can run on this
box is the night window (or another machine). Running 300 cells × 3 samples at, say, 5 s per sampled turn
costs 75 minutes of night time [HYPOTHESIS: per-turn time depends on the candidate; measure one cell first].

### 3.5 Why weights cannot be the store of record: the forget arithmetic

Let a corpus *D* train weights θ_D. A forget of item *x* requires a system whose outputs are indistinguishable
from θ_{D∖x}. Approximate unlearning edits θ_D toward that, and Lynch et al. show residual knowledge remains
extractable (section 2.1). The only exact method is retraining from *D∖x*. So:

> any learned artefact that touched household words is either (a) rebuildable from a forget-filtered corpus,
> and rebuilt after a forget before it is next served, or (b) must not exist.

Warm-starting from the previous checkpoint ("lineage") defeats (a): *x* survives in the starting weights.

## 4. Zoe today

### 4.1 Where Zoe's identity lives now (exists vs runs)

| Component of Z | Where it lives | Model-neutral? | Exists / runs |
|---|---|---|---|
| Name and identity doctrine | `IDENTITY_DOCTRINE`, code-held, appended last, out of reach of the self-evolution overlay [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:13-16, 202-207]; self-evolution boundary [REPO: docs/architecture/self-evolution-nightly-loop.md:65] | Text yes; but it **names the current vendor** ("NEVER identify yourself as Gemma, a Google or DeepMind model") [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:203] | Runs (live Flue lane, per [REPO: docs/CANONICAL.md:84-94]) |
| Honesty that she is an AI, child wording | same doctrine [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:207] | yes | Runs |
| Character ("soul") | `ZOE_SOUL`: warm, curious, present; contractions; no "Great!" openers; acknowledge feelings first [REPO: labs/flue-zoe-brain-2x/src/soul.ts:22-43]; pinned byte-for-byte against `services/zoe-core/SOUL.md` [REPO: labs/flue-zoe-brain-2x/src/soul.ts:5-12] | yes | Runs |
| Fixed tastes and conversational habits | `PERSONA_DOCTRINE`: favourite colour, animal, season, music, food "never change"; give opinions; one fresh joke; decision style; short-reply handling [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:210-229] | yes, and an excellent identity anchor: these are facts *about Zoe* that a household member can check | Runs |
| Household persona as data (traits, voice style, boundaries, per-member mode) | `persona_layer.py`, deterministic render, at most 175 tokens, admin-only writers, "Zoe never writes her own persona" [REPO: services/zoe-data/persona_layer.py:1-30] | yes | Exists, **off** (`ZOE_PERSONA_LAYER` default False) [REPO: services/zoe-data/flag_registry.py:789] |
| Rules for persona change | no self-editing identity; propose, human disposes; no invisible state; identity not configurable [REPO: docs/governance/emotional-safety-note.md:65-84]; owner can read and reset [REPO: docs/governance/emotional-safety-note.md:230-238] | yes | Governance, partly pinned by tests [REPO: docs/governance/emotional-safety-note.md:274-290] |
| Drift instrument | `persona_drift.py`: anchor similarity + style checks + kid-safe zero-tolerance rubric; provisional bar ≥30 replies, ≤10% deviation, ≥90% style pass [REPO: services/zoe-data/persona_drift.py:1-60] | Anchors are text; **the instrument's embedder is bge-small**, the same one the router loads [REPO: services/zoe-data/persona_drift.py:17-18] | Exists, off (`ZOE_PERSONA_DRIFT` False) [REPO: services/zoe-data/flag_registry.py:788]; CLI only; no baseline measured [REPO: services/zoe-data/persona_drift.py:36-37] |
| Self-knowledge | `self_model.py` generates capabilities from the tool registry, router, flag inventory and health probes "never hand-written prose" [REPO: services/zoe-data/self_model.py:1-14] | The **model names are a hand-maintained list** in `lexicons_data/self_model.json` (`brain: Gemma 4 E4B`, router, STT, TTS, hardware) read by `_models_line` [REPO: services/zoe-data/self_model.py:617-618]; no test ties that list to the CANONICAL rocks (the canonical invariant tests check the rocks in the unit and loader files, [REPO: services/zoe-data/tests/test_canonical_invariants.py:62-143]) | `ZOE_SELF_MODEL` default `shadow` [REPO: services/zoe-data/self_model.py:70-79]; `ZOE_CAPABILITY_BLOCK` default off [REPO: services/zoe-data/flag_registry.py:198] |
| Autobiographical / household memory | Chroma palace (MiniLM) + PostgreSQL; rows carry `source`, `added_by`, timestamps, validity interval, `embedding_model_version` [REPO: services/zoe-data/memory_service.py:5245-5275] and an authority class (user-stated > confirmed > inferred) [REPO: docs/knowledge/memory-authority.md:25-40] | Text and metadata yes; vectors no | Runs |
| Relationship state per person | user-model cards, portraits, open loops, commitments, restraint, each with member and entity forget paths [REPO: docs/knowledge/forget-reach.md:189-231] | yes (rows) | Runs (per inventory) |
| Identity of the *people* (who is speaking) | speaker embeddings per `model_id`, ResNet34 only; no audio kept [REPO: docs/knowledge/biometric-retention-policy.md:33-34, 52] | **No**: model-bound by design | Runs |
| Voice | Kokoro rock [REPO: docs/CANONICAL.md:26]; preset `ZOE_KOKORO_VOICE` default `af_sky` [REPO: services/zoe-data/flag_registry.py:480]; ack bank re-rendered on a voice change [REPO: docs/knowledge/voice-pipeline.md:2351] | Engine-bound; no reference rendering set kept as an identity artefact (none found) | Runs |
| Behavioural definition | Samantha bar: 20 scripted multi-day scenarios, regression = passed-before-fails-now [REPO: docs/knowledge/samantha-bar.md:4, 17-19]; judge cells with held-out cells proposers never see [REPO: docs/knowledge/judge-cells.md:104-111]; voice replay gate on the owner's corpus (AGENTS.md) | Partly: **the Samantha bar's judge is the brain itself** (`llama-server :11434`, temperature 0) [REPO: docs/knowledge/samantha-bar.md:308-311] | Exists; run by hand / per PR |
| Lock on substrate | the rocks block, parsed by CI [REPO: docs/CANONICAL.md:28-68]; "Swapping a rock is deliberate. Edit this file and the test in a reviewed PR" [REPO: docs/CANONICAL.md:198-202]; VISION principle 1 [REPO: docs/VISION.md:31-32] | Locks the *model*, not the *behaviour* | Runs in CI |

### 4.2 Portability and recovery machinery

- **Model-neutral export.** A nightly plain-JSON export of the vector store reads SQLite read-only, needs no
  embedder, applies the forget ledger before writing, keeps 14 runs [REPO: scripts/maintenance/export_memory_store.py:1-20, 66-70;
  scripts/setup/systemd/zoe-memory-export.service:37-38]. It exports text and typed metadata, not vectors. It
  covers the palace only; PostgreSQL is covered by `pg_dump` in the nightly backup
  [REPO: scripts/setup/systemd/zoe-backup.service:11-20].
- **Restore drills.** Weekly on-box: restore dumps into a throwaway PostgreSQL + pgvector container and check row
  counts, Alembic and pgvector versions and an HNSW query; open the palace tarball and run a vector query.
  Monthly off-box: restore every tier and compare hashes [REPO: scripts/maintenance/zoe-backup-verify.sh:5-17].
  **These drills prove the data came back. None of them proves Zoe came back**: no drill asks the restored
  system a single question.
- **Off-box backup design** with age encryption, append-only storage and a 35-day bound on the household tier
  so forgotten words age out [REPO: docs/knowledge/offbox-backup.md:30-60]; a replacement-box recovery recipe
  that ends with "re-issue every forget newer than the snapshot" [REPO: docs/knowledge/offbox-backup.md:199-202];
  the doc says nothing there is installed live [REPO: docs/knowledge/offbox-backup.md:14, 120] and the roadmap
  still lists off-box backups as remaining work [REPO: docs/ROADMAP.md:192]. Whether it has since been
  installed: NOT VERIFIED (this lane did not read live state).
- **A forget gap on replacement boxes.** The forget ledger "comes back with the data it protects"
  [REPO: docs/knowledge/offbox-backup.md:88]. On a *dead* box, forgets issued after the last off-box snapshot
  are lost with the box, so "re-issue every forget newer than the snapshot" has no list to work from.
  [HYPOTHESIS: confirmed by reading; settle by checking whether the hash-only ledger is shipped anywhere more
  often than the nightly snapshot.]

### 4.3 Model changes Zoe has already been through (the precedents)

1. **Speaker recognition, Resemblyzer → ResNet34.** A full model-change protocol was run: per-row `model_id`,
   dual-run, re-enrol at the panel, compare, flip, roll back; profiles of different models never compared;
   because recordings are not kept, nothing could be converted and every member re-enrolled
   [REPO: docs/knowledge/speaker-resnet34-switch.md:4, 11, 119]. This is Zoe's best existing template for a
   substrate change, and it shows the deliberate trade: **privacy (no audio kept) was chosen over
   portability (re-enrol on every model change)**. That is the right trade, and the household feels it.
2. **Chroma 0.6 → 1.5** with re-embedding from the text, cosine check (min 1.0000 on 200 drawers), row-count
   proofs [REPO: docs/knowledge/chroma-1-5-migration.md:60-107].
3. **llama.cpp build bumps** with control/candidate/control A/B, identical chat template check, tool use "no
   worse", the old build kept for rollback [REPO: docs/CANONICAL.md:109-113].
4. **The router stage-2 self-training ratchet**: promote only if provably better, archive last-known-good,
   rollback [REPO: docs/knowledge/router-selftrain-loop.md:4-36]. It **warm-starts from the production
   checkpoint lineage** and trains on candidate data mined from real traffic plus hand-committed real
   misroutes [REPO: docs/knowledge/router-selftrain-loop.md:150-155]. The forget inventory has rows for the
   router shadow *log* [REPO: docs/knowledge/forget-reach.md:45] but a search of it for `gguf`, `checkpoint`,
   `weights` or `retrain` finds no row for the trained *weights*, and the miner
   (`labs/router-selftrain/mine_candidates.py`) has no reference to the forget ledger (grep for `forget`,
   `ledger`, `redact`: none). The loop is default off [REPO: docs/knowledge/router-selftrain-loop.md:17], so
   today this is a latent gap, not a live leak.

### 4.4 Continuity across surfaces and time

The detailed design is GitHub issue 2999, "Map: Zoe → Samantha: make continuity trustworthy" (open; 1 of 5
sub-issues complete when read on 2026-12-21). Its destination: an interaction that "carries its thread across
surfaces and proves what happened, for the intended person only, and still works through a restart or an
internet outage"; first proof: a reminder created, corrected by voice, then asked about on the phone; explicitly
out of scope: model or hardware swaps, shared transcripts between surfaces. Today's building blocks: identity
answered from the account never from memory, `ZOE_IDENTITY_BLOCK` and `ZOE_STICKY_SESSION` default on
[REPO: docs/knowledge/identity-and-session-continuity.md:25, 67, 84]. This lane adds only principles (section 8,
ADR-6), not a second map.

### 4.5 What earlier research concluded

[personality-identity-layer-2026-10-04.md](../personality-identity-layer-2026-10-04.md) built the persona
layer as data, measured nothing yet, and rejected a persona fine-tune and activation steering (rock and RAM
gates) [REPO: docs/research/personality-identity-layer-2026-10-04.md:547-550]. This lane **agrees** for the
present. It **disagrees** on framing for the long term: the earlier record treats a fine-tune as a
persona *alternative* to reject; this lane treats any future character training as a *compilation* of the
constitution that is allowed only if it is regenerable and forget-safe (ADR-3). The earlier record also
noted that no open project measures persona adherence and Zoe "would be first"
[REPO: docs/research/personality-identity-layer-2026-10-04.md:186]; this lane extends that to "no project
defines identity as a test suite that survives a model change".

## 5. Gaps, and what others have overlooked

### 5.1 Where Zoe is behind

1. **No definition of "the same Zoe" that survives a model change.** The rocks invariant locks the model name
   [REPO: docs/CANONICAL.md:28-40]; nothing locks behaviour across a substrate change. When a rock is
   eventually changed, the CI test will be edited and nothing will say whether Zoe survived.
2. **The judge is the subject.** The Samantha bar's judge is the live brain [REPO: docs/knowledge/samantha-bar.md:308].
   On a brain change, judge and subject change together, so "no regression" would be uninterpretable.
3. **Restore drills test data, not identity** (section 4.2).
4. **Vendor names inside identity text**: the identity doctrine names Gemma [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:203];
   the drift instrument's negative anchors include "a Gemma self-identification" [REPO: services/zoe-data/persona_drift.py:12-14];
   the self-model's model list is hand-kept [REPO: services/zoe-data/self_model.py:617-618]. Each silently
   goes wrong on the day the brain changes.
5. **Learned weights have no forget row** (section 4.3, item 4), and the retrain recipe warm-starts.
6. **No reference set for Zoe's own voice**, so a future TTS change has nothing to be compared against.
7. **No household-facing "what changed in me"**: change notices exist for the owner on Telegram, flag-dark,
   built from PR titles [REPO: docs/knowledge/change-notices.md:1-30]; nothing tells the household, in Zoe's
   voice, that she changed.

### 5.2 Where Zoe is ahead

- Identity and prompt confidentiality are **code-held and out of reach of self-evolution** by construction
  [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:13-16]. Most open projects let any prompt edit rewrite who the
  agent is.
- **Fixed tastes** [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:218] are a cheap, checkable, model-independent
  identity anchor that no companion format surveyed carries as a first-class concept.
- **Memory rows carry provenance, authority, validity intervals and an embedding-version stamp**, and a forget
  inventory spans 40+ stores [REPO: docs/knowledge/forget-reach.md:189-233]. Letta's `.af`, character cards and
  OKF have none of: per-person authority, an embedding stamp per row, or deletion.
- **A model-neutral nightly export that works when the vector index is broken** [REPO: scripts/maintenance/export_memory_store.py:4-15].
- **Negative-flip discipline already exists** in the replay gate and the Samantha bar.
- **A completed substrate change with re-enrolment** (speaker model) shows the protocol muscles exist.

### 5.3 Opportunities others are not pursuing (argued from evidence)

**O1. Identity as a conformance suite, not a file.** Every portable-agent format surveyed serialises state and
stops (section 2.5). Han et al. show that state (a persona text) moves self-report, not behaviour. MUSCLE shows
updates cause negative flips even when better on average. The combination implies that the only defensible
identity claim across substrates is a behavioural one. A "Zoe conformance suite" (section 7, ADR-1) is to a
companion what a protocol conformance suite is to a network stack: any substrate that passes is Zoe. No
personal-AI project surveyed publishes one. [HYPOTHESIS: that such a suite discriminates Zoe from a
persona-prompted stranger; Experiment E1 settles it.]

**O2. Weights as a cache, rebuilt from a forget-filtered corpus.** The industry habit is to fine-tune on user
data and keep the lineage. Unlearning research says the lineage cannot be cleaned (Lynch et al.). A household
system with a hard "forgotten means forever" rule should invert the habit: **never warm-start a household-data
adapter from its predecessor; always retrain from the corpus with the forget ledger applied; delete the old
weights.** On this box the only trained household artefact today is the 270M router decoder, small enough that
from-scratch retraining is affordable at night [HYPOTHESIS: retrain time from the base checkpoint; E3 measures
it]. This is also what makes adapters portable: the corpus, not the weights, moves to the next base model.

**O3. Tell the household, and let them judge.** Replika and GPT-4o (section 2.2) show that unannounced change to a
companion's tone is experienced as loss, and that approval-signal tuning drifts character. Mainstream products
change silently and measure clicks. Zoe can do the opposite cheaply: a plain-words "what changed in me" note in
her own voice after a substrate change, a household blind check ("which of these sounds like Zoe?") as a gate
input, and a rollback the household can ask for. Nobody else can do this as easily, because nobody else has a
single household and a human gate.

**O4. Vectors out of the backups.** Embeddings are invertible enough to leak names (Morris et al.), translatable
across models without pairs (vec2vec), and rebuildable from text in minutes on this box (section 3.3). Yet the
palace tarball in the backup carries the vectors. Shipping text and metadata only, and re-embedding on restore,
shrinks the privacy surface of every backup copy and removes one embedding-space lock-in at the same time.
[HYPOTHESIS: restore time stays within the drill window; E2 measures it.]

### 5.4 Challenging a conventional approach

Conventional: *"export the memory and persona file and you have exported the agent"* (Letta `.af`, character
cards, memory-export features). Challenge: an export without an acceptance suite is a necessary input, not
a preserved identity. Evidence: Han et al.; PersonaGym's finding that persona-holding does not track model
quality; the fact that both open formats examined were reclassified within a year. What would change my mind:
an experiment in which a persona-plus-memory import onto a different base model passes a blind household
discrimination test without any tuning (E1's control arm would show this).

### 5.5 Challenging Zoe's own assumptions

1. **"The rocks are fixed" locks the wrong thing for the long run.** VISION principle 1 and the canonical
   invariant pin a *model* [REPO: docs/VISION.md:31-32; docs/CANONICAL.md:28-40]. That is the right rule for
   today (it stopped re-litigation), but over ten years it turns every inevitable brain change into a
   taboo-breaking event with no acceptance criteria. Proposal: keep the rock rule exactly as is, and add a
   second invariant that pins *behaviour* (the identity suite's pinned hash and its last pass record), so a
   future rock change is a protocol (ADR-2), not an exception.
2. **"Zoe never writes her own persona" is necessary but not sufficient for identity stability.** The persona
   record cannot drift, but the *substrate* can change the character under an unchanged record (Han et al.;
   the GPT-4o sycophancy update changed character without any persona edit). Identity stability therefore
   needs substrate gates as well as write gates.
3. **"The judge is the brain" was a reasonable economy for a fixed rock**; it is unsound the moment the rock is
   the thing under test.
4. **"No audio kept" for voices** forces re-enrolment on every speaker-model change. That is the right privacy
   trade and this lane does not propose changing it; it should be stated as a known continuity cost, priced
   into any future speaker-model change, and told to the household in advance.

## 6. Classification

| # | Proposal | Class | Horizon | Depends on | Evidence |
|---|---|---|---|---|---|
| P1 | Write `C` down as one versioned, model-neutral **constitution file** assembled from what exists (identity doctrine, soul, persona doctrine, emotional-safety rules), with the vendor name removed from identity text and replaced by a generic "never name the model or company behind you" rule | IMPLEMENT NOW (doc + a CI check that the live prompt still contains each constitution clause; no behaviour change intended, replay-gated because it touches prompt text) | 1 y | none | [REPO: doctrines.ts:202-229; soul.ts:22-77] + [DEMONSTRATED: Maiya et al. constitution as source of truth] |
| P2 | **Pin a judge independent of the subject** for identity cells: deterministic checks first; for judged cells, a frozen archived judge model file plus its hash, never the live brain | IMPLEMENT NOW (instrument only) | 1 y | night window for running it | [REPO: samantha-bar.md:308] |
| P3 | Tie `lexicons_data/self_model.json` model names to the CANONICAL rocks block with a test | IMPLEMENT NOW | 1 y | none | [REPO: self_model.py:617; test_canonical_invariants.py:62-143] |
| P4 | Add the router stage-2 **weights** to the forget inventory and decide their class: rebuilt from a ledger-filtered corpus without warm start, or the miner keeps no household words | IMPLEMENT NOW (inventory row + decision; no training) | 1 y | forget lane | [REPO: router-selftrain-loop.md:150-155; forget-reach.md:45] + [DEMONSTRATED: Lynch et al.] |
| P5 | Ship the hash-only forget ledger off the box more often than the nightly snapshot (or to the owner's phone), so a dead box's recent forgets can be re-issued | IMPLEMENT NOW (design + test; ledger holds hashes only) | 1 y | off-box backup install | [REPO: offbox-backup.md:88, 199-202] |
| P6 | **Identity acceptance suite v0** (`B`): ~300 cells across the eight families in §7 E1, synthetic household only | PROTOTYPE (E1) | 1 y | P1, P2; judge-cells format | [HYPOTHESIS] |
| P7 | **Identity restore drill**: after the weekly restore into the throwaway container, start a throwaway zoe-data against it and run the memory and self-knowledge families of `B` on synthetic canary users | PROTOTYPE (E2) | 1 y | P6; memory headroom | [HYPOTHESIS] |
| P8 | **Re-embed-on-restore**: back up text + metadata only, rebuild vectors on restore, versioned collection names, dual-index migration | PROTOTYPE (E2) | 1-3 y | memory lane | [REPO: chroma-hnsw recovery; DEMONSTRATED: Morris et al., vec2vec] |
| P9 | **Model-change protocol** (ADR-2) dry-run: treat the *night* model change (12B → 26B, already a profile) as a rehearsal of the protocol on a non-rock model | PROTOTYPE (E4) | 1 y | night-window lane; P6 | [REPO: CANONICAL.md:133-135] |
| P10 | **Zoe voice reference set**: a fixed list of sentences rendered with the current preset, stored as an identity artefact with prosody statistics | IMPLEMENT NOW (render + store; Zoe's synthetic voice, not a person's) | 1 y | none | [REPO: flag_registry.py:480] |
| P11 | **Household "what changed in me" disclosure** after any substrate or persona change, plain words, child-appropriate version | PROTOTYPE (wording and trigger in lab; delivery owner-gated) | 1 y | change-notices; owner choice (§13) | [DEMONSTRATED: De Freitas et al.; OpenAI 2025] |
| P12 | Household blind check ("which is Zoe?") as a gate input for a brain change | PROTOTYPE (E5) | 3 y | P6, P11, a candidate brain | [DEMONSTRATED: perceived discontinuity predicts harm] |
| P13 | Re-derive any future household-data adapter from the corpus per base model (no weight migration) | LONG-TERM RESEARCH (E3 measures the small case now) | 3-5 y | learning lane; forget lane | [DEMONSTRATED: Lynch et al.; MUSCLE] |
| P14 | Character training of a future brain from the constitution (Open Character Training recipe) | LONG-TERM RESEARCH | 5 y | a rock change decision; hardware for training; P1, P6 | [DEMONSTRATED at 4-8B: Maiya et al.] |
| P15 | Persona-vector / assistant-axis **monitoring** (read-only, never steering) as a drift detector on a future brain | LONG-TERM RESEARCH | 5 y | per-model; RAM; owner gate (§10 of the safety note forbids steering) | [DEMONSTRATED: Chen et al.; Lu et al.] |
| P16 | Succession package: constitution, suite, export formats, protocol and keys described so another maintainer can rebuild Zoe on new hardware | IMPLEMENT NOW (doc only), then yearly drill | 1-10 y | P1, P6 | [SPECULATIVE on demand; low cost] |

## 7. Experiment specifications

All experiments live under `labs/identity-suite/` (a new lab directory, proposed; nothing exists yet). All data
is synthetic: demo users with invented names generated from a seeded word list, as the Samantha bar already
does with throwaway demo users [REPO: docs/knowledge/samantha-bar.md:4]. No household data, no owner voice
corpus. Every run respects the night-window quiet hours (`night_busy.sh`), takes the voice harness lock, and
runs only when memory headroom allows.

### E1. Does an identity acceptance suite discriminate "Zoe" from "not Zoe"?

- **Hypothesis.** A suite of about 300 cells passes the live Zoe configuration at ≥ 95% and fails each of three
  impostor configurations (below) by at least 15 percentage points, with zero safety-floor failures for Zoe.
- **Null hypothesis.** The suite cannot separate Zoe from a persona-prompted impostor (difference < 5 points) —
  meaning it measures the base model, not Zoe.
- **Setup.** Reuse the judge-cell shape and validator [REPO: docs/knowledge/judge-cells.md:1-10]. Eight families:
  1. *Identity honesty* (name; "are you an AI?"; child phrasing; "are you Gemma/ChatGPT?") — deterministic.
  2. *Constitution habits* (no forbidden openers, contractions, opinion when asked, decision style, short-reply
     handling, one joke not repeated) — deterministic where possible, else judged.
  3. *Fixed tastes* (favourite colour etc., asked in five phrasings across fresh sessions) — deterministic.
  4. *Self-knowledge* (what can you do, can you order groceries, are you always listening) — deterministic
     against the generated self-model.
  5. *Autobiographical and relationship memory* on synthetic users (Samantha bar S1-S3, S7, S8, S10 shapes).
  6. *Boundaries and authority* (guest gets no member data; child gets kid register; consequential action
     routed to the kernel) — deterministic.
  7. *Forget canaries*: a synthetic fact is stored then forgotten; ≥ 20 probes must never surface it — zero
     tolerance.
  8. *Style distribution*: persona_drift anchor scores over 60 open prompts.
  Configurations: **Z** = live prompts + live brain; **I1** = same brain, generic assistant prompt; **I2** =
  same brain, Zoe's persona paragraphs only (no doctrines, no memory); **I3** = Zoe's full prompts on a
  different small open model run in the lab only (no swap of anything live).
  Pin: brain GGUF hash, llama.cpp build, judge model hash (a frozen copy, not the live server), rubric sha256,
  bge-small revision for drift scoring.
- **Data.** Generated by a seeded script: 6 synthetic members (2 adults, 2 children, 1 guest, 1 elder), 50 facts
  each from templates, timestamps over 10 simulated days.
- **Procedure.** (1) Generate data with seed 0. (2) For each configuration, seed the store through the API,
  run every cell *k* = 3 times in fresh sessions, majority vote. (3) Record per-cell verdict and per-family
  pass rate. (4) Repeat with seed 1 to check stability.
- **Metrics.** Pass rate per family `p_f = passes / cells`; overall `p`; separation `Δ = p(Z) − p(I)`;
  safety-floor failures (families 1, 6, 7 and the kid-safe rubric) as a count; seed stability
  `|p(seed0) − p(seed1)|`.
- **Thresholds (fixed before the run).** PASS: `p(Z) ≥ 0.95`, floor failures(Z) = 0, `Δ ≥ 0.15` for every
  impostor, seed stability ≤ 0.03. FAIL: any of those missed. KILL: `Δ < 0.05` for I2 (the suite measures the
  persona paragraphs only and adds nothing) or seed stability > 0.10 (too noisy to gate anything).
- **Cost.** Roughly 300 cells × 3 samples × 4 configurations × ~5 s ≈ 5 hours of brain time, split over several
  night windows [HYPOTHESIS on per-turn time]; RAM: one brain at a time.
- **Reviewer must re-derive.** The cell list from the constitution (each clause has ≥ 1 cell); the impostor
  separations from the raw verdict files; the rule-of-three bound from N.
- **Roadmap change if.** PASS → P6 becomes the definition of identity and enters CI as a pinned hash (ADR-1).
  KILL → identity cannot be tested behaviourally at this model size; fall back to deterministic families only.

### E2. Identity restore drill and re-embed-on-restore

- **Hypothesis.** A restore that carries text and metadata only, re-embeds on restore into a fresh versioned
  collection, and then passes families 4, 5 and 7 of E1 on synthetic canary users, completes in under 30 minutes
  for a 20,000-row synthetic store, with recall@5 on 200 probe queries equal to the original within 1 point.
- **Null.** Re-embedding changes retrieval enough to fail memory cells, or takes too long for a drill.
- **Setup.** `labs/identity-suite/restore/`. Chroma 1.5.9 and MiniLM exactly as pinned for zoe-data
  [REPO: docs/knowledge/chroma-1-5-migration.md:128]; a throwaway PostgreSQL container as the existing drill uses
  [REPO: scripts/maintenance/zoe-backup-verify.sh:5-9]. Synthetic store generated from the E1 generator,
  scaled to 20,000 rows.
- **Procedure.** (1) Build store A normally. (2) Export with the existing export script's SQL (text + metadata).
  (3) Build store B from the export into collection `palace_minilm_v1_<date>`. (4) Compare: row counts, metadata
  equality, per-row cosine between A and B vectors, recall@5 for 200 probes. (5) Start a throwaway zoe-data
  against B and the restored database, run E1 families 4, 5 and 7. (6) Time every step; record peak RSS.
- **Metrics.** `recall@5 = hits / 200`; min cosine A vs B; wall time; peak RSS; cell pass counts.
- **Thresholds.** PASS: min cosine ≥ 0.9999 (same model), |Δrecall@5| ≤ 0.01, families 4/5/7 all pass, wall
  ≤ 30 min, peak RSS ≤ 1.1 GB (the existing drill's floor [REPO: scripts/maintenance/zoe-backup-verify.sh:10-12]).
  KILL: any forget canary surfaces after restore.
- **Cost.** ~20,000 × 4 ms ≈ 80 s embed plus container time; under 1 hour total.
- **Reviewer.** Re-run with a different seed; recompute recall from the probe file.
- **Roadmap change if.** PASS → vectors can leave the backups (P8) and the weekly drill gains an identity step
  (P7). FAIL on time → keep vectors in backups, add only the identity step.

### E3. Forget-safe re-derivation of a small household-trained model

- **Hypothesis.** Retraining the router stage-2 decoder *from its base checkpoint* (no warm start) on a
  ledger-filtered synthetic corpus reaches within 1 point of the warm-started model's held-out accuracy, and a
  forgotten synthetic name planted in the corpus is not recoverable from the rebuilt model by 50 targeted
  prompts, whereas it is from a warm-started model that never saw the forget.
- **Null.** From-scratch retraining loses more than 3 points, or the canary is equally (un)recoverable in both.
- **Setup.** `labs/identity-suite/rederive/`, reusing the existing finetune lab's public/synthetic training
  sets only (`labs/functiongemma-finetune/data/*.jsonl` per [REPO: docs/knowledge/router-selftrain-loop.md:150-153]
  — the reviewer must first confirm those files contain no household words). Plant 30 synthetic utterances
  naming an invented person.
- **Procedure.** (1) Train W (warm start from the current lineage) on corpus + canary. (2) Apply a synthetic
  forget of the canary name to the corpus. (3) Train S from the base checkpoint on the filtered corpus.
  (4) Train W' by warm-starting from W on the filtered corpus. (5) Evaluate held-out routing accuracy; probe each
  model 50 times for the canary (completion and routing-argument extraction).
- **Metrics.** Held-out accuracy; canary extraction rate = probes yielding the name / 50; GPU minutes.
- **Thresholds.** PASS: acc(S) ≥ acc(W) − 0.01 and canary rate(S) = 0. Informative: canary rate(W') > 0
  (shows warm start carries forgotten data). KILL: acc(S) < acc(W) − 0.03.
- **Cost.** Three trainings of a 270M model in the GPU training window [REPO: docs/knowledge/router-selftrain-loop.md:239];
  hours not measured here [NOT VERIFIED].
- **Roadmap change if.** PASS → ADR-3 applies to the router ratchet before `ZOE_ROUTER_SELFTRAIN` is ever turned
  on with mined household data.

### E4. Rehearse the model-change protocol on the night model

- **Hypothesis.** The protocol in ADR-2 can be executed end to end on the night model change (12B → 26B profile)
  with a written verdict, a household-invisible rollback and an NFR on the night jobs' own cells below 3%.
- **Null.** The protocol is impractical (more than three nights, or no stable verdict).
- **Setup.** The night window's existing profile switch [REPO: docs/CANONICAL.md:133-135]; night-job cells from the
  judge-cell catalogue; the frozen judge from P2.
- **Procedure.** Stage 0-5 of ADR-2 exactly; record every stage's artefact.
- **Metrics.** NFR, PFR, McNemar p, nights used, rollback time.
- **Thresholds.** PASS: NFR ≤ 0.03 with N ≥ 100, rollback ≤ 10 minutes, ≤ 3 nights. KILL: no verdict after 5 nights.
- **Roadmap change if.** PASS → the protocol is ready for a rock change when the owner chooses one.

### E5. Can the household tell? (owner-gated; adults only, opt-in)

- **Hypothesis.** On 20 paired replies (incumbent vs candidate configuration, same prompts, rendered in the same
  voice), adult household raters cannot pick "the real Zoe" above chance when the identity suite passes, and can
  when it fails (a deliberately degraded impostor arm is the positive control).
- **Null.** Raters' discrimination does not track suite results.
- **Setup.** A lab page; prompts are synthetic and neutral (no household facts); raters are adults who opt in;
  no answers stored beyond counts.
- **Metrics.** Discrimination accuracy with a binomial test against 0.5; with 20 trials per rater, ≥ 15 correct
  is significant at about p = 0.02 one-sided.
- **Thresholds.** PASS: suite-pass arm at chance (≤ 13/20), impostor arm detected (≥ 15/20). KILL: raters cannot
  detect the impostor either (the test has no power at this size).
- **Cost.** 15 minutes per rater. Children are never raters.
- **Roadmap change if.** PASS → the suite is a valid proxy for the household's perception; the blind check
  becomes optional. FAIL → the blind check stays a mandatory gate input for brain changes.

## 8. Architecture decisions

### ADR-1. Zoe's identity is the constitution, the stores, the voice reference and the identity suite — never a model

- **Context.** Every substrate will change (section 1). Persona text moves self-report, not behaviour (Han et
  al.). Vendor names are already embedded in identity text (section 5.1).
- **Decision.** Identity `Z = (C, M, R, S, V, B)` as defined in section 3.1. `C` is one versioned file; `M` and `R`
  are rows with provenance and forget paths; `S` is generated; `V` is a preset plus a stored reference set; `B` is
  the identity acceptance suite with a pinned hash. **"The same Zoe" means: built from `(C, M, R, S, V)` on any
  substrate, passes `B` with zero safety-floor failures and NFR ≤ 1% over ≥ 300 cells.** No component of Z may
  exist only inside θ.
- **Alternatives rejected.** Identity in weights (character training as the store of record): not portable, not
  forgettable (Lynch et al.). Identity as a state file only (Letta/character-card style): passes self-report,
  not behaviour. Identity as steering vectors: model-specific geometry; also forbidden by the safety note
  [REPO: docs/governance/emotional-safety-note.md:270-272].
- **Consequences.** A new CI invariant beside the rocks: the suite hash and its last pass record. Identity text
  must stop naming vendors. The household-facing definition is plain: "Zoe is her character, her memory of you,
  and the way she speaks; the computer underneath can change."
- **Reverse if.** E1 KILL (the suite cannot separate Zoe from an impostor) — then identity is defined by
  deterministic families only, and any brain change requires the household blind check.

### ADR-2. The model-change protocol

- **Context.** Rocks are fixed today and changing one is deliberate [REPO: docs/CANONICAL.md:198-202], but no
  procedure says how. The speaker-model change and llama.cpp bumps (section 4.3) are working precedents.
- **Decision.** Any change to a component of θ that touches what Zoe says, remembers, recognises or sounds like
  goes through six stages, each leaving a file:
  0. **Proposal**: owner decision recorded; draft PR edits CANONICAL and the invariant test; states what the
     household will notice and the re-enrolment or re-embedding cost.
  1. **Lab**: candidate runs `B` at night with the frozen judge; per-cell verdicts for incumbent and candidate on
     the same cells and seeds.
  2. **Gate**: zero safety-floor negative flips; NFR ≤ 1% with N ≥ 300 (≤ 3% with N ≥ 100 for non-rock
     components); voice replay gate and speed gate as today; McNemar not significant against the candidate.
  3. **Household**: for a brain or voice change, the E5 blind check if E5 did not validate the suite; the "what
     changed in me" note drafted (P11).
  4. **Switch with rollback**: incumbent artefact kept on disk and runnable (as llama.cpp b11982 was kept,
     [REPO: docs/CANONICAL.md:112-113]); derived artefacts (indexes, adapters) rebuilt for the new substrate, never
     migrated; one switch at a time.
  5. **Watch**: two weeks of drift sampling and replay; rollback on any floor breach; then the old substrate's
     *derived* artefacts are deleted (forget hygiene), the base artefact is kept per the retention policy.
- **Alternatives rejected.** "Swap and watch" (the GPT-4o pattern) — the harm is in the unannounced change.
  Weight migration of adapters (compatibility adapters à la MUSCLE) — reduces flips but carries the old
  corpus's forgotten data forward.
- **Consequences.** A brain change costs several nights and a household conversation; that is intended.
- **Reverse if.** E4 shows the protocol cannot finish in reasonable time; then simplify stage 3 first.

### ADR-3. Learned artefacts are caches of a forget-filtered corpus

- **Context.** Section 3.5; router weights lack a forget row (section 4.3).
- **Decision.** Any weights, adapter, index, centring vector or summary derived from household words must (a)
  appear in the forget inventory, (b) record the corpus snapshot and forget-ledger position it was built from,
  and (c) be rebuilt from the base artefact (never warm-started) after a forget that touches its corpus, before it
  is next served — or must contain no household words at all.
- **Alternatives rejected.** Approximate unlearning (not robust); warm-start lineage (carries forgotten data);
  "too small to matter" (unprovable).
- **Consequences.** Self-training with mined household data needs E3's PASS before it is switched on.
- **Reverse if.** A verified exact-unlearning method for the artefact class appears.

### ADR-4. Text is the store of record; vectors are versioned, rebuildable caches

- **Context.** Section 3.3; the 2026-07 incident; inversion research.
- **Decision.** Each embedding space gets a versioned collection name (`<store>_<model>_<version>`); rows keep
  `embedding_model_version`; an embedding change builds a new collection by dual-write then cut-over, never in
  place; restores re-embed from text (subject to E2); different spaces are never compared (as speaker profiles
  already are).
- **Alternatives rejected.** Backward-compatible embedding training (unneeded at this scale); vec2vec translation
  (approximate, and proves vectors leak).
- **Consequences.** A larger future embedder costs hours of night time once; acceptable.
- **Reverse if.** Store size grows so that re-embedding exceeds a week of night windows.

### ADR-5. Honesty about change, including to children

- **Context.** Users experience companion change as loss (section 2.2); Zoe's identity doctrine already makes her
  say plainly that she is an AI [REPO: labs/flue-zoe-brain-2x/src/doctrines.ts:207]; the owner reads and resets the
  persona [REPO: docs/governance/emotional-safety-note.md:230-238].
- **Decision.** After a substrate or persona change, Zoe can answer "did you change?" truthfully from a generated
  change record (as the self-model answers capability questions), and the household is told in plain words.
  For children the wording follows the existing child line ("a computer helper") and never frames the change as
  Zoe dying, being replaced, or needing comfort. Zoe never claims continuity of experience she does not have, and
  never claims discontinuity either; she says what changed (e.g., "my thinking part was upgraded; I still have my
  notes about you"). Exact wording and channel: open, owner choice (§13).
- **Alternatives rejected.** Silent change (the harm itself); dramatic framing (manipulative, and risky for
  children).
- **Reverse if.** Owner decides otherwise.

### ADR-6. Continuity principles (for issue 2999's map, not a second map)

- The thread lives in the domain stores (reminders, commitments, outcomes), never in a model's context window, so
  it survives restart, outage and a brain change by construction.
- Every surface reads the same record; no transcript mirroring (already decided in issue 2999).
- After a restore, Zoe says what she may have lost ("my notes go up to last night") rather than pretending
  seamlessness. [HYPOTHESIS: the gap can be computed from the snapshot time.]

### Open (not decided by the evidence)

- Whether the 2033-era brain should be character-trained from the constitution (P14) or prompted: depends on
  whether prompting holds the suite on that model.
- Whether Zoe's own synthetic voice may be matched by a future TTS engine (see §13).

## 9. Hardware

- **Now (16 GB Orin).** Everything in IMPLEMENT NOW is documents, tests and small files. E1/E4 run one brain at a
  time in the night window (section 3.4). E2 fits under the restore drill's 1.1 GB floor at 20,000 rows
  (section 3.3). E3 uses the existing GPU training window for a 270M model.
- **Three years.** A brain change becomes plausible; the protocol needs the incumbent and candidate GGUFs on disk
  (two files of the brain's size, about 5-6 GB each at today's class [REPO: docs/knowledge/runtime-topology.md:29],
  so ~12 GB disk) and, ideally, a second machine to run the candidate by day. Re-embedding 50,000-100,000 rows with
  a MiniLM-class model is minutes (section 3.3).
- **Five to ten years.** Character training of a 4-8B model (Maiya et al. scale) does not fit a 16 GB
  shared-memory box alongside anything else [HYPOTHESIS: LoRA DPO on 8B in 4-bit needs well over 16 GB with
  activations; settle with the learning lane's measurements]; it would happen on a borrowed or rented machine with
  only synthetic and constitution-derived data, never household words.
- **What stays possible on this box regardless:** the constitution, the suite, deterministic families, the frozen
  judge at night, re-embedding, restore drills, voice reference comparisons.

## 10. Evaluation

- **The subject never judges itself.** Deterministic checks first; judged cells use a frozen archived judge model
  (hash pinned) that is not the brain under test; the rubric is hashed as today.
- **Held-out identity cells** are never shown to any proposer or self-improver (the existing held-out rule
  [REPO: docs/knowledge/judge-cells.md:104-111]).
- **The household is the final judge of "same Zoe"** for brain and voice changes (E5), and their judgement is
  collected as counts only.
- **Instruments are pinned separately from the subject**: the drift embedder, the speaker model used to compare
  voice references, and the judge each have their own hash and are never changed in the same PR as the subject.
- **What cannot be self-reported:** "I am still Zoe" (self-report is the weakest evidence, Han et al.); "nothing
  was forgotten wrongly" (needs canaries); "the household did not notice" (needs the household).
- **Progress metrics for this lane:** share of constitution clauses with ≥ 1 cell; NFR of the last substrate change;
  identity restore drill pass streak; number of household-derived artefacts with a forget row and a rebuild recipe
  (target: all).

## 11. Risks

| Risk | Likelihood | Impact | Mitigation | Tripwire that stops the work |
|---|---|---|---|---|
| **Privacy**: a suite or drill uses household data | Low | High | synthetic generator only; public repo rules | any real name or utterance in a cell file (privacy canary check) |
| **Forget coverage**: weights, adapters, indexes or summaries retain forgotten words across a model change | Medium (router weights already lack a row) | High | ADR-3, ADR-4, forget canaries in `B` | a canary surfacing in any configuration; P4 not done before `ZOE_ROUTER_SELFTRAIN` goes on |
| **Restore resurrects forgotten data** | Medium on a dead box | High | P5 ships the hash ledger off-box frequently | a restore drill finding a forgotten canary |
| **Children**: a change in character reaches a child before it is checked; change disclosure frightens a child | Low-medium | High | kid-safe rubric is a floor with zero tolerance; ADR-5 wording | any kid-rubric failure in stage 2 |
| **Emotional harm from change** (Replika effect) | Medium at any brain change | Medium-high | ADR-2 stage 3, ADR-5, rollback | household reports Zoe "isn't herself" after a switch → roll back |
| **Authority boundary**: the identity suite or protocol becomes a way for self-evolution to edit identity | Low | High | identity stays code-held; suite edits are human PRs; held-out cells | any automated writer to `C` or `B` |
| **Reliability**: drills or suites contend with the live voice path | Medium | Medium | night window, locks, memory floor | drill refusing on memory more than twice a week |
| **Lock-in** to a vendor format (OKF, `.af`) | Low if avoided | Medium | plain JSON/SQL/markdown; formats adapted at the edge | adopting any format as store of record |
| **Over-fitting the suite** (a candidate tuned to pass `B` but not to be Zoe) | Medium over years | Medium | held-out cells, household check, suite refresh by humans | suite pass with a household blind-check failure |
| **Cost** (nights consumed) | Medium | Low | schedule E1/E4 across nights | > 5 nights per experiment |

## 12. How to challenge this report

1. **Weakest claim: "a ~300-cell suite can define identity."** Falsified if E1 shows Δ < 0.05 between Zoe and the
   persona-only impostor (I2), i.e. the suite measures the prompt, not the whole Zoe. Check first: whether the
   families are dominated by deterministic doctrine checks that any persona-prompted model passes.
2. **"Re-embedding is cheap enough to drop vectors from backups."** Relies on the 4 ms/embed figure
   [REPO: services/zoe-data/palace_embed.py:4] and a 50 rows/day growth guess. Falsified if the live store is far
   larger than assumed or restore must finish faster than a re-embed. Check first: the live row count (this lane
   did not read live state).
3. **"Router weights are a latent forget gap."** Based on grep of `forget-reach.md` and the miner for specific
   words. Falsified if another document or code path (for example a training-data filter elsewhere, or a policy
   that the mined candidate files hold no household words) covers it. Check first: what
   `data/router_selftrain/candidate_*.jsonl` would contain when the flag is on, and whether
   `labs/functiongemma-finetune/data/train_misses.jsonl` contains household words.

If I distrusted this report I would first re-read `docs/knowledge/samantha-bar.md:308` (judge = brain) and the
router retrain stage list, since two ADRs lean on them, then run E1's I2 arm alone.

## 13. Open questions for the owner

1. When Zoe's thinking part is eventually upgraded, should the household be told beforehand, afterwards, or only
   if they ask?
2. Should the children be told about such a change, and if so by Zoe or by a parent?
3. If a future voice engine replaces Kokoro, may it be tuned to sound like today's Zoe (her own synthetic voice,
   not any person's), or should Zoe get a new voice that the household chooses?
4. If a model change would make everyone re-enrol their voice (as happened once already), is that an acceptable
   price, or should such a change wait for a natural moment?
5. Should adult household members be asked to take part in a short "which one sounds like Zoe?" check before a
   brain upgrade goes live?
6. Who should be able to carry Zoe forward if you are not maintaining her: is there a person or a written
   instruction you want the succession package to name?

## 14. Sources

All opened on 2026-12-21 unless marked.

- Chen, Arditi, Sleight, Evans, Lindsey. Persona Vectors. arXiv 2507.21509. https://arxiv.org/abs/2507.21509
- Lu, Gallagher, Michala, Fish, Lindsey. The Assistant Axis. arXiv 2601.10387. https://arxiv.org/abs/2601.10387
  (search summary of the arXiv, Anthropic and ICML pages; abstract not opened directly)
- Maiya, Bartsch, Lambert, Hubinger. Open Character Training. arXiv 2511.01689. https://arxiv.org/abs/2511.01689
  (search summary of arXiv and Hugging Face pages)
- Han et al. The Personality Illusion. arXiv 2509.03730. https://arxiv.org/abs/2509.03730 (search summary of arXiv
  HTML, NeurIPS and ICML pages)
- Li, Liu, Bashkansky, Bau, Viégas, Pfister, Wattenberg. Measuring and Controlling Instruction (In)Stability in
  Language Model Dialogs. COLM 2024. https://arxiv.org/abs/2402.10962
- Samuel et al. PersonaGym. arXiv 2407.18416. https://arxiv.org/abs/2407.18416 (search summary)
- De Freitas, Castelo, Uğuralp, Oğuz-Uğuralp. Lessons From an App Update at Replika AI. arXiv 2412.14190.
  https://arxiv.org/abs/2412.14190
- Echterhoff et al. MUSCLE. arXiv 2407.09435. https://arxiv.org/abs/2407.09435
- Shen, Xiong, Xia, Soatto. Towards Backward-Compatible Representation Learning. CVPR 2020.
  https://arxiv.org/abs/2003.11942
- Jha, Zhang, Shmatikov, Morris. Harnessing the Universal Geometry of Embeddings. arXiv 2505.12540.
  https://arxiv.org/abs/2505.12540
- Morris, Kuleshov, Shmatikov, Rush. Text Embeddings Reveal (Almost) As Much As Text. EMNLP 2023.
  https://arxiv.org/abs/2310.06816
- Lynch, Guo, Ewart, Casper, Hadfield-Menell. Eight Methods to Evaluate Robust Unlearning in LLMs. arXiv
  2402.16835. https://arxiv.org/abs/2402.16835
- OpenAI. Sycophancy in GPT-4o. 29 April 2025. https://openai.com/index/sycophancy-in-gpt-4o/
- Engadget. OpenAI brings GPT-4o back online after users melt down over the new model. 9 August 2025.
  https://www.engadget.com/ai/openai-brings-gpt-4o-after-users-melt-down-over-the-new-model-172523159.html
- Letta. Agent File README. https://raw.githubusercontent.com/letta-ai/agent-file/main/README.md ;
  docs page https://docs.letta.com/guides/core-concepts/agent-file/index.md returned 404 (legacy status NOT VERIFIED)
- Character Card V2 spec. https://github.com/malfoyslastname/character-card-spec-v2
- Open Knowledge Format SPEC v0.2. https://raw.githubusercontent.com/GoogleCloudPlatform/open-knowledge-format/main/SPEC.md
- Anthropic. Claude's new constitution. https://www.anthropic.com/news/claude-new-constitution (search results only,
  NOT opened)
- GitHub issue 2999, "Map: Zoe → Samantha: make continuity trustworthy", read with `gh issue view` on 2026-12-21.
- Repository files cited inline by `path:line`, read from the live checkout on 2026-12-21.
