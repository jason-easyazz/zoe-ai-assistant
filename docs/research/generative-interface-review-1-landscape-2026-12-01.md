---
type: record
title: "Generative interfaces review, lane 1: landscape (2026-12-01)"
description: The film's interface per its designers, and what shipping and open generative-interface systems do, with lessons for a voice-first wall panel.
tags: [generative-ui, landscape, panel, research]
timestamp: 2026-12-01T00:00:00Z
---

# Generative interfaces review, lane 1: landscape (2026-12-01)

Method: web search plus page fetches. Each source is marked READ (page fetched and summarised) or MENTIONED (only seen in search results/snippets). The fetch tool summarises pages with a small model, so READ means "read through that summary", not verbatim. Several publishers blocked fetches (Gizmodo, ACM Interactions, TechRadar, Marketplace returned nothing usable). Third-party text is paraphrased.

---

## Part A - the "Her" interface as a design reference

### What the sources say

- READ https://scifiinterfaces.com/2014/02/11/her-interface-components/ (fan design analysis, not the production team). The assistant is spread across several access points: a small earpiece, a small folding handheld with a camera and display, a large desktop monitor with no keyboard, and microphones around the home. Voice does most of the work. The earpiece has a private mode and a louder room mode, and makes small tones. The handheld takes only occasional swipes, and a glowing edge acts as an attention cue. The desktop screen is used only a few times. The designers avoided giving the assistant a face or a camera "eye", avoided any visible physical link between devices (she is not housed in one object), and avoided visuals that would limit what viewers imagine.
- READ https://www.pushing-pixels.org/2018/04/05/screen-graphics-of-her-interview-with-geoff-mcfetridge.html (interview with the screen-graphics designer, Geoff McFetridge). He worked from physical models, paper and drawings rather than software. An early idea of painted, decorative functional interfaces was dropped as too arty and distracting. He then concentrated on colour and form to make the interfaces feel warm; his stated reference was Rothko-like soft glowing shapes, with the frame acting as controls and the centre standing for the AI. He and the director avoided: far-fetched sci-fi (flying cars), interfaces that were too familiar or too arty, floating type-covered hovering "holograms", and anything suggesting stress or overwork. Because the system is voice-controlled, the interfaces could recede; the point is that the character talks to the assistant rather than staring at a phone.
- READ https://www.motionpictures.org/2013/12/production-designer-k-k-barrett-on-creating-hers-beautiful-future/ (production designer interview). Technology was kept close to present day, made to feel comfortable and not to pull attention from the people. The desktop monitor sits in a wooden frame like a picture frame. Visual clutter (signage, traffic) was removed from the world. The aim was "cleaned-up present", neither dystopian nor utopian.
- READ https://www.thewrap.com/oscarwrap-production-design/ . The design team chose not to out-design Apple. The handheld was meant to feel good to hold and fiddle with (a craft object, like a lighter), not a sleeker phone.
- MENTIONED (search snippet only) Gizmodo write-up of a McFetridge radio interview: he started from the idea that the human hand should be visible in the interface, each user's interface was imagined as customised to their personality, hand-drawn bias rather than typical OS look. https://gizmodo.com.au/?p=729989 (page would not fetch). Note the pushing-pixels interview says the hand-drawn direction was later dropped in favour of colour and form, so "handwriting-like text" is NOT well supported by what I read; treat it as unverified.
- MENTIONED: Spike Jonze interview on why the OS is "all talk" (TechRadar) https://techradar.com/news/world-of-tech/him-and-her-spike-jonze-reveals-why-the-os-of-the-future-is-all-talk-1223067 and Marketplace "tech is designed to be invisible" https://www.marketplace.org/episode/in-the-futuristic-world-of-her-tech-is-designed-to-be-invisible (bodies not retrievable; snippets say the handheld was designed first as a portal to her voice).

### What I could NOT confirm from primary sources
Specific claims in the owner's framing: "a few words written out", "a sorted list", "a sketch" appearing on screen; handwriting-like text; and "generative" in the sense that the film's UI was composed per moment. The sources I read describe a calm, warm, low-chrome, voice-led system; they do not describe on-screen content moment by moment. The film's own screens were designed, not generated, so "generative interface" is the owner's/our reading, not the designers' stated intent.

### Principles a real product could take

1. Voice leads; the screen is secondary and optional. (from the film/designers: voice-controlled so interfaces could recede)
2. The default state is calm and nearly empty. (from the designers: avoided clutter, stress, hovering type; inference for "empty" specifically)
3. Warmth through colour and soft form, not decoration. (from McFetridge: colour and form for warmth; arty decoration rejected as distracting)
4. No face or avatar for the assistant; presence is voice and a gentle glow. (from the film/designers: avoided a face/eye; glow as alert on handheld)
5. Several access points, one personality; no single object is "her". (from the film/designers)
6. Attention cues are minimal and ambient (a lit edge, a soft tone), not pop-ups. (from the film/designers: glowing edge, beeps; extension to a wall panel is my inference)
7. Screens that appear should be about the thing being discussed and leave when done. (my inference; the film shows screens used sparingly)
8. Familiar enough to be trusted, not a showcase of novelty. (from the designers: not too arty, not too sci-fi)
9. Physical frame matters: make the screen look like part of the home (picture-frame idea). (from the designers, applied by inference)
10. A private mode and a room mode for audio (earpiece vs speaker); the equivalent for a wall panel is deciding what is shown aloud vs on screen with other people present. (from the film's device design; the household application is my inference)
11. Remove noise instead of adding features: success is things the user does not see. (from the designers: removed clutter; inference for product)
12. Personalise by person, not by app layout. (from McFetridge's per-user idea, MENTIONED only)

---

## Part B - shipping and published systems, 2025-2026

### Google generative UI (Gemini "dynamic view" / "visual layout", AI Mode)
- READ https://research.google/blog/generative-ui-a-rich-custom-visual-interactive-user-experience-for-any-prompt/ ; abstract READ https://arxiv.org/abs/2604.09577 ; repo README READ https://github.com/gemini3pro/generative-ui
- Who authors: the model writes the interface as HTML/CSS/JS (code), using Gemini 3 Pro plus tool access (image generation, search), long system instructions and post-processors. Renders in the user's browser "as is".
- Safety: the blog and repo describe none beyond the unspecified post-processing; no sandboxing is documented.
- Latency: can take a minute or more; the evaluation explicitly ignored generation speed.
- Evaluation: 100 prompts from LMArena, 2 raters per pairwise result. Generative UI Elo about 1710.7, below human-expert pages and well above top search result and raw text/markdown. Abstract says comparable to expert-made UIs in "at least 50%" of cases; the repo README says 44% (the two sources disagree, possibly different versions). Newer models do better. Dataset PAGEN released.
- Availability: Gemini app experiments and AI Mode for paid US users.
- Model size: frontier cloud model only.

### Academic "Generative Interfaces for Language Models" (READ https://arxiv.org/html/2508.19227v2)
- Pipeline: requirement spec, interaction state machine, HTML/JS generation, LLM-written reward function, up to five refinement rounds. Claude 3.7 default.
- Human win rates versus plain chat: 84% vs Claude 3.7 chat, 69% vs GPT-4o chat, 75% vs prompted UI. Strong on data analysis (about 94%) and business strategy (about 88%); chat preferred for simple how-to questions. In a real-user study (380 queries, 76 people) it won only 50.8%, tied 8.2%, lost 41.1%. Refinement can take several minutes; interfaces get generated even when not needed.

### Anthropic artifacts and "Imagine with Claude"
- MENTIONED only (third-party coverage; no Anthropic page read): https://www.datacamp.com/tutorial/imagine-with-claude , https://heise.de/-10699104 . A short research preview (about five days, Max subscribers) in which a desktop-like surface generated software on the fly by an agent system; hands-on reviews called it buggy (buttons that did not work, small context). Anthropic has not said it will return. Artifacts themselves (model-written code in a sandboxed pane) I did not look up separately.

### OpenAI Apps SDK / ChatGPT widgets
- MENTIONED (search snippets of official docs): https://developers.openai.com/apps-sdk/build/chatgpt-ui , https://developers.openai.com/apps-sdk/concepts/ui-guidelines . Developer-authored components run in an iframe and talk to the host over the MCP Apps bridge (JSON-RPC over postMessage); the model chooses which app and tool to call, not the layout. A design-system kit and display modes (inline, fullscreen, picture-in-picture) are provided; submissions are reviewed. No numbers. Canvas not researched.

### Vercel AI SDK / json-render
- MENTIONED: https://github.com/vercel-labs/json-render , https://www.infoq.com/news/2026/03/vercel-json-render . Catalog-composed: the developer lists allowed components and actions as Zod schemas; the model emits a JSON spec constrained to the catalog; props validated at runtime; streams via AI SDK; 36 prebuilt shadcn components. Billed as experimental at launch. No independent evaluation.

### Thesys C1 / OpenUI
- READ (README) https://raw.githubusercontent.com/thesysdev/openui/main/README.md ; MENTIONED https://secure.businesswire.com/news/home/20250418761213/en/Thesys-Introduces-C1-to-Launch-the-Era-of-Generative-UI . Catalog-composed: model streams a compact "OpenUI Lang" over your registered components; renderer shows it progressively. Vendor numbers: 4,800 tokens vs 10,180 (json-render) and 9,948 (C1 JSON) over seven scenarios (about 52% fewer; "up to 67%" is best case); vendor-quoted latency 4.9s vs 14.2s for json-render/A2UI and about 20s for CopilotKit open generation. Not independently reproduced.
- Small-model fine-tune "OUI-1": READ via a third-party blog https://webkul.com/blog/oui-1-the-generative-ui-model/ (not Thesys's own page). Claims a 26B-total, 4B-active fine-tune scored 71.7% on Thesys's own benchmark vs 13.0% for its base; 1.9s per output on an RTX 5090 at FP8; about 26 GiB GPU memory at FP8. The article's comparison table lists model names I cannot verify. Treat as unverified vendor claim, and note 26 GiB is not small by household-device standards.

### CopilotKit Open Generative UI / AG-UI / A2UI
- MENTIONED: https://developers.googleblog.com/build-generative-ui-apps-with-a2ui-copilotkit-agents/ , https://docs.copilotkit.ai/built-in-agent/generative-ui/open-generative-ui . Three patterns: controlled (developer components), declarative (A2UI spec over AG-UI transport), open-ended (model writes HTML/SVG, rendered in a sandboxed iframe with a small validated callback bridge). Safety by iframe sandbox and typed callbacks. No evaluation numbers.

### Microsoft Adaptive Cards
- MENTIONED: https://learn.microsoft.com/adaptive-cards/resources/principles , https://learn.microsoft.com/en-au/agents/design-guidelines/adaptive-cards-for-agent-design . Declarative JSON, no code behind cards, host controls the look, unknown elements dropped, version fallbacks. Model fills a template/schema; hosts differ in supported versions, so cards can fail silently. Mature, safe by construction, low expressiveness. No LLM numbers found.

### Apple interactive snippets / Live Activities
- MENTIONED: https://developer.apple.com/videos/play/wwdc2025/281 , https://developer.apple.com/design/human-interface-guidelines/snippets.md . Developer-authored SwiftUI views returned by App Intents, shown in Siri/Spotlight/Shortcuts, with system dialogue text and system buttons. Not model-generated. Live Activities not researched.

### Amazon Alexa+ / Echo Show
- MENTIONED: https://developer.amazon.com/docs/alexaplus/add-ons/mcp-toolkit-design-guide.html . Partners supply a UI payload (sandboxed, postMessage only) or data only, in which case Alexa uses its own native components or voice only. 768x480 reference canvas scaled per device. I found no evidence that Alexa+ composes screens with a model, and APL's relation to Alexa+ is unconfirmed.

### Google Home / Nest Hub
- MENTIONED: https://9to5google.com/2026/07/08/gemini-nest-hub-answer-weather-redesign/ , https://9to5google.com/2026/11/11/google-home-update-nest-hub-gemini-cameras/ . Gemini for Home on displays shows designed "visual cards" (weather, general knowledge, relevant images alongside answers) and asks a clarifying question rather than guessing ("which bedroom?"). These are pre-built card templates filled by the model, not per-turn generated layouts.

### Home Assistant
- MENTIONED: https://www.home-assistant.io/blog/2025/09/11/ai-in-home-assistant , community projects such as https://github.com/sbenodiz/ai_agent_ha (LLM writes dashboard config, user restarts to see it). The official project offers LLM chat and a fixed default dashboard; AI-written dashboards exist only as third-party add-ons with review advised.

### Humane, Rabbit
- MENTIONED: https://spectrum.ieee.org/ai-gadgets-2024 , https://www.engadget.com/ai/the-humane-ai-pin-debacle-is-a-reminder-that-ai-alone-doesnt-make-a-compelling-product-190119112.html . Post-mortems agree on: cloud latency, hard-to-read projected display, overheating, shipping before the tech was ready, and a standalone device having to beat the phone. Humane's servers were switched off 28 Feb 2025 and the assets sold to HP. Rabbit R1 survives as a cheap companion device with disputed usage. Lesson for us: the failures were latency, reliability and utility, not the idea of voice-first.

### Brain Technologies "Natural" / app-less phone
- MENTIONED: https://techcrunch.com/2024/02/29/with-brain-ai-generative-ai-is-the-os , https://www.tomsguide.com/ai/brain-ai-wants-to-bring-you-to-the-app-less-future-of-smartphones . Builds an interface around each request instead of an app grid; hands-on reviewer was not fully convinced. One secondary source says OS-native devices went on sale in Japan in April 2026 (single source, unverified). No published evaluation found.

### Small / on-device models
- READ abstract https://www.ijcai.org/proceedings/2026/267 (StructureBench): 11 on-device models, 0.5B to 8B, JSON/tool-call and other structured tasks, comparing prompting with Outlines, XGrammar, Guidance. Constrained decoding reliably fixes syntax but does not reliably improve meaning, and can hurt small models on complex grammars. For Qwen3-0.6B with XGrammar on schema-aligned tasks, 94.8% of structural failures fixed but only 70.5% got a semantic bonus; on meaning-heavy tasks (SQL etc.) 16.0% fixed, 7.2% repetition.
- MENTIONED: https://arxiv.org/pdf/2604.24636 (small on-device models fail differently: valid JSON with wrong values, code fences); https://arxiv.org/pdf/2509.24361 (UI-UG, 7B UI generation/understanding, JSON format compliance); OUI-1 above. I did not find a study of a truly small (about 4B dense, or smaller) on-device model fine-tuned for UI specs with real-user results.

---

## Part C - synthesis

### 1. Taxonomy

| Who authors | When | Examples | Practical trade-offs seen |
|---|---|---|---|
| Developer | Pre-built | Apple snippets, Adaptive Cards, ChatGPT app widgets, Alexa+ payloads, Nest Hub weather cards | Consistent, safe, fast, looks polished; model only picks and fills. Coverage is limited to what was built. |
| Catalog-composed (model emits a spec over registered components) | Per turn | json-render, OpenUI/C1, A2UI | Safe by validation; consistent look; fast if the spec is compact (vendor: seconds). Weak when the catalog lacks the right piece. Small models can follow it only with fine-tuning or constraints. |
| Model-written code | Per turn | Google dynamic view, academic GenUI, Imagine with Claude, CopilotKit open iframe | Highest flexibility and, in raters' eyes, the best-looking answers. Slowest (up to minutes), least predictable, needs a sandbox, needs a frontier model, errors in buttons and data. |
| Ambient (system composes unprompted from context) | Always on | Mostly absent in what I found; Home Assistant dashboards by AI are config generation, not live | No published evidence of a working general system. |

### 2. What makes people prefer a generated interface, and what annoys them
Evidence of preference (all for text answers on screens, none for voice/ambient): raters prefer generated UI over plain chat in structured, data-heavy, interactive tasks (about 94% data analysis, 80% interactive) and prefer plain chat for simple how-to questions. In a realistic user study the win rate fell to 51% against 41% losses. Google's raters rank hand-designed pages above generated ones. Reported annoyances: latency (minutes), buttons that do nothing, wrong or hallucinated data (one study participant said trust collapsed), unrequested interfaces, polish flaws (truncated text, misalignment), inability to see or undo what changed, and consent when layouts restructure invisibly. Citing sources restored trust (READ via snippet: DuetUI https://arxiv.org/pdf/2509.13444 ; C2C study https://arxiv.org/pdf/2604.25455). Evidence on muscle memory/consistency is thin; I found none that tests it directly.

### 3. Lessons for a voice-first, always-on wall panel with children
- Silence is a feature; the Humane/Rabbit record says latency and reliability kill trust faster than missing features. Show something only when it helps the thing being said.
- Use the generation latency budget of speech: say the answer first, let the screen fill progressively, never block voice on UI.
- Keep a stable, hand-designed home state and stable positions for core things (lists, timers, doors) so children and adults retain muscle memory; generate only secondary views.
- For children: no free-form model-written code on the panel (script execution, links, forms). Prefer a fixed catalog with validation, a short allowlist of actions, and large touch targets. Privacy depends on who is in the room; decide what appears on screen versus is spoken (Her's private earpiece vs room speaker is the analogue).
- Ask a clarifying question instead of guessing which device or person (Google's own 2026 direction).
- Every generated view should show where its data came from and be dismissible by voice and touch.
- Interaction that flows back should be a small typed set of actions the host owns (all the production systems that handle safety do this: postMessage with validated functions).
- (Inference) A wall panel is seen from across a room, so type size and contrast constraints matter more than in any browser-based generative-UI research I found.

### 4. Realistic for a small local model versus a cloud model
- Small local model (a few billion parameters): choose among pre-built cards, fill known slots, emit short specs over a small catalog with grammar/JSON-schema constraints. Constrained decoding makes output valid, not correct, so validate and use fallbacks. Sub-second to a few seconds is plausible for compact specs, but I found no verified numbers on household-class hardware.
- Fine-tuning for a fixed catalog looks promising (OUI-1 claim: from 13% to 72% on its vendor benchmark) but is unverified, vendor-reported and at a larger memory size than a small model.
- Needs a large cloud model: open-ended generated code/pages (Google's results rely on Gemini 3 Pro), multi-round refinement, novel visualisations or sketches, and pages that need research.
- (Inference) A hybrid is the pattern the evidence supports: local model picks and fills a catalog; cloud model optionally drafts rare custom views, rendered only inside a sandbox.

### 5. Hype versus evidence
- Strong hype: "apps disappear". No shipping product I found has removed the app model; Brain's phone and Humane/Rabbit are cautionary or unproven.
- Hype: "generative UI beats chat". True in controlled rating studies for structured tasks; the real-user study was roughly a coin flip; and Google's raters still preferred human-designed pages.
- Hype: vendor token/latency/benchmark numbers (OpenUI, OUI-1) are self-published and not reproduced.
- Real: declarative, validated catalogs are safe and work today; Google's Nest Hub moves toward designed visual cards; sandboxed iframes with typed bridges are a convergent safety pattern.
- Real but unproven for us: small-model UI-spec generation.

### 6. What I could not verify
- Gizmodo, ACM Interactions, TechRadar and Marketplace bodies; so Jonze's own words on the interface and handwriting-like text in the film are unconfirmed.
- Anthropic's own announcement of Imagine with Claude; OpenAI, Vercel, CopilotKit, Microsoft, Apple, Amazon and Brain pages were seen only as search snippets.
- Google's discrepancy between 44% and 50% "comparable to experts"; the full paper's preference tables; any safety design.
- OUI-1's model names and benchmark, and Brain's 2026 Japan launch.
- Alexa+ generating screens with a model; Google Home generating (not templating) layouts.
- Any real-user study of generated interfaces on voice-first or ambient displays, or with children.
- Any latency numbers on a small local model for UI generation.
