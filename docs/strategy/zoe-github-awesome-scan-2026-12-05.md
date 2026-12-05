> **For Claude — first daily GitHub Awesome scan (5 December 2026).**
>
> Read this after finishing the work-pack prompt already sent, along with the work pack, the open-PR addendum (which supersedes the pack where they disagree), the three research docs from earlier today, and `docs/strategy/zoe-replicate-muse-abilities-and-optimisation-2026-12-05.md`.
>
> Docs only — do not start building from this file until Jason says so. Verify every claim against current main and all open PRs before coding, and report discrepancies first. Do not flip `ZOE_PROACTIVE_SPOKEN` without Jason's written decision (VISION Principle 10, 2026-10-18). Borrow patterns only — do not install whole systems as-is, no cloud replacements, no auto-send email, no ambient capture, no training on user data.
>
> Note: githubawesome.com text versions are paywalled after project No.1, so the episode lists in this report came from the free YouTube videos and transcripts. Vendor performance claims in it are unreproduced, and Jetson / Orin compatibility is unverified for several items — check before acting on them.
>
> The report below is reproduced verbatim, with its values, hedges, caveats and source links preserved.

# GitHub Awesome for Zoe — deep scan of the newest episodes (as of 5 December 2026)

## Summary

**Episodes covered (newest first):** GitHub Trending Today #63 (published 2026-12-04), GitHub
Trending Monthly #13 for November 2026 (published 2026-12-02), GitHub Trending Weekly #62
(published 2026-12-01). 105 projects in total, all accounted for below.

**Headline:** no new runtime component to install into Zoe. The four **Adopt now** items are all
dev-time methods/tools or prompt patterns to fold into Zoe's own code — notably the
**inference-optimisation-skill** (systematic llama-server tuning for the Orin) and **gputaskman**
(VRAM diagnostics), plus the **fewer** and **nonhuman** token-economy patterns for Zoe's single
8192-token slot. The richest seam is **Watch / replicate ideas**: the-burrow (household hub
that maps almost 1:1 onto the Pi touch panel), OS1 and linger (proactivity/memory patterns),
phonebox (approve-from-panel), Qwen-Audio-Jev (a tiny audio decision head as a router-side
judge), infino (local retrieval layer for long-term memory), and clara (markdown-file memory).

**Confidence/basis:** episode lists are solid (YouTube descriptions + ainotes.us transcripts,
cross-checked). Deep-dive verdicts rest on GitHub READMEs and secondary write-ups read via the
web index on 2026-12-05 — flagged `index` below. Only the githubawesome.com paywall and the
YouTube channel check were `verified live` in the research browser. Nothing here required a
sign-in, purchase, or form submission.

**Scope note:** githubawesome.com text versions are **paywalled after project No.1** ("This post
is for paying subscribers only" — verified live 2026-12-05 on Today #63; same lock on Monthly
#13, Weekly #62, Today #62, Weekly #61). Full lists therefore come from the free YouTube videos
and ainotes.us transcripts. Trending AI Projects #3 is from **2026-03-19** (8+ months old, out
of scope) and no #4 or newer Skills episode exists as of 5 Dec 2026.

**Rules honoured:** no cloud-only service is recommended as a replacement; no auto-send email
(ram-altman is satire — do not install; f-ck_data_brokers is manual-send/draft-only); no ambient
capture without consent; no training on user data (sthiti explicitly rejected on that ground
among others). Zoe's locked stack (Gemma 4 E4B-QAT+MTP via llama-server, Moonshine v2 STT,
Kokoro TTS, FunctionGemma-270M router, Flue 2.x sidecar, Pi panel) is treated as fixed — nothing
below proposes replacing a locked component.

---

## ADOPT NOW — dev-time method/tool, or a pattern to fold into Zoe's own code

### 1. inference-optimisation-skill — Monthly #13
- **Repo:** https://github.com/sybil-solutions/inference-optimisation-skill
- **Version/date:** created 2026-11-16, MIT, ~3k stars, single-commit release. Source: ainotes.us Monthly #13 summary + GitHub (index).
- **What it does:** an agent skill (SKILL.md + stdlib Python bench.py + bash) that hill-climbs a
  local LLM server's speed: compute the theoretical ceiling first, change one variable at a
  time, interleave control runs, keep a ledger, accept only changes that beat neighbouring
  controls, with long-context and full-KV stability gates. Covers decode, speculative
  decoding/MTP, prefill, KV capacity, startup, TTFT. Works with llama.cpp / vLLM / SGLang;
  example config targets llama.cpp on :8080.
- **Implication for Zoe:** run its method against Zoe's llama-server / Gemma 4 E4B-QAT+MTP on
  the Orin NX to tune flags (threads, batch, MTP settings, KV sizing). No runtime component,
  no RAM cost, MIT. Treat its vendor numbers as method, not Orin results — all published
  results are Intel Arc / RTX 3090 / H200, none on Jetson/Orin.

### 2. gputaskman — Monthly #13
- **Repo:** https://github.com/shanselman/gputaskman
- **Version/date:** created 2026-11-03, MIT, v0.1.0 (2026-11-03), v0.4.5 (2026-11-21),
  PyPI 0.4.1, Python 3.11+. Source: ainotes.us Monthly #13 summary + GitHub (index).
- **What it does:** terminal GPU task manager ("htop for what's inside your GPU"): per-process
  VRAM, spill to system RAM, engine activity, and a model inspector splitting weights vs
  KV cache vs compute buffers (e.g. llama-server Qwen3-0.6B: 604 MB weights / 448 MB KV /
  30 MB buffers; KV cost per token). Linux via NVML. Early/experimental; classifications are
  estimates.
- **Implication for Zoe:** adopt as a dev/ops diagnostic (`uv tool install gputaskman`) for
  Orin VRAM debugging — exactly the weights-vs-KV split Zoe needs when the 16 GB budget is
  tight. Zero runtime cost when not running. Verify Jetson/NVML support on the Orin first.

### 3. fewer — Weekly #62 (adopt the pattern, not the tool)
- **Repo:** https://github.com/hazemdawahi/fewer
- **Version/date:** Apache-2.0. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** Claude Code plugin/CLI that shortens long tool outputs, keeps the full text
  verbatim in searchable memory, and retrieves it on demand. Claims 86% fewer tokens with the
  same answers (9 tasks × 12 runs, Claude Code 2.1.332 / Opus 5.5; later runs cite Opus 6.5,
  84–97% per round).
- **Implication for Zoe:** cannot install it (Claude Code only; Zoe's brain is Gemma 4 via
  llama-server). But the pattern is directly transferable to Zoe's single 8192-token slot:
  truncate verbose tool outputs in-context, store the full text in local retrievable memory,
  let the brain re-fetch by query. Implement in Zoe's own code.

### 4. nonhuman — Weekly #62 (adopt the rules, not the plugin)
- **Repo:** https://github.com/nagisanzenin/nonhuman
- **Version/date:** MIT, created 2026-11-24, v1.2. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** a 700-token skill: batch independent tool calls, read targeted file ranges
  once, one edit per file, verify against the diff; never cuts validation, auth, escaping,
  bounds checks, or data-loss handling. Claims −18% billed cost (Claude Opus 5.5), −23%
  (Gemini 4 Neon XHigh), 16/16 SWE-Bench Pro.
- **Implication for Zoe:** fold its rules into Zoe's router/brain system prompts as
  FunctionGemma + Gemma 4 discipline — fewer round-trips means fewer 8192-token re-reads.
  Zero runtime cost (it's text). Do not install the plugin (Claude/Codex-targeted).

---

## WATCH — replicate the idea in Zoe's own code, or evaluate later (do not install as-is)

### 5. the-burrow — Today #63 ★ closest household-hub reference in all three episodes
- **Repo:** https://github.com/theNetworkChuck/the-burrow
- **Version/date:** MIT, created ~2026-11-28, ~283 stars. Source: GitHub README via index.
- **What it does:** local-first family portal + 1920×1080 kitchen wall dashboard (Bun +
  TypeScript + React + SQLite, single server port 7780; `/panel` login-free on LAN, `/`
  portal; single SQLite file). 8 modules: calendar/countdowns, tasks + Burrow Koin reward
  ledger, groceries/dinner, photo memories + idle newspaper screensaver, notes/family mail,
  house map with timers, music, spaced-repetition memory decks (FSRS-6.0). Works with zero
  API keys/demo data; optional Google Calendar, Home Assistant, Immich, Music Assistant;
  optional AI drafting needs an Anthropic/OpenAI/Gemini key.
- **Implication for Zoe:** the Pi touch panel's content model, nearly ready-made — calendar,
  tasks, dinner, timers, memories. Either run Burrow's `/panel` as the panel's dashboard
  surface with Zoe as the voice layer, or replicate its module list as Zoe tools. Caution:
  don't split the household surface in two; check Bun-on-ARM and its demo-data defaults
  before adopting whole. (NetworkChuck's video build used a Pi 5 + 27-inch Waveshare
  touchscreen + a Hermes agent on Proxmox — separate from the repo.)

### 6. Qwen-Audio-Jev — Today #63
- **Repo:** https://github.com/QwenAudio/Qwen-Audio-Jev
- **Version/date:** MIT, code/demo/weights released 2026-11-29–30, paper arXiv:2610.21614
  (Oct 2026). Source: GitHub + paper via index.
- **What it does:** decision-only audio head (Choice / Noul / Score) on
  Qwen-Audio-3.1-ASR-Flash-Next — no autoregressive text. Tiny variant ~0.9B total
  (Qwen3.5-0.8B dense + 160M encoder), ~1.73–1.88 GiB BF16; Base is 35B MoE (~3B active)
  + 636M encoder, ~64.9 GiB. Tasks: language/dialect/emotion/instrument/scene
  classification, speaker verification, sarcasm, turn completion, synthetic-voice detection,
  streaming VAD + SNR every 160 ms. Needs CUDA PyTorch + Transformers 5.3.0.
- **Implication for Zoe:** test Tiny offline as a router-side audio judge — wake-phrase
  verification, turn completion, speaker verification — feeding FunctionGemma. Not a
  Moonshine STT replacement, and it adds a second model competing for VRAM. Do not confuse
  with the separate Hugging Face checkpoint sammyliu/audio-jev-qwen-v1 (different research
  checkpoint, ~8.3B params).

### 7. OS1 / os1-her — Weekly #62
- **Repo:** https://github.com/nickvasilescu/os1-her
- **Version/date:** MIT, created 2026-11-22. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** Her-inspired voice-first personal OS: Electron + React + Three.js client,
  LiveKit voice, Fish Audio Drama 3 TTS, Hermes background agent on a dedicated cloud VM,
  Jev generative UI/turn router (optional), Composio connectors, FastAPI orchestrator +
  SQLite memory ledger, 60-second undo queue, risk-tiered confirmation, "Let me drive"
  kill switch. Requires Anthropic + LiveKit Cloud + Fish Audio keys — cloud-dependent.
- **Implication for Zoe:** do not install (violates the offline rule). Replicate the ideas:
  three loops at three speeds (presence 100–600 ms / work / ambient); deterministic
  speakable-phrase-to-control matching without an LLM (maps to the FunctionGemma router);
  SQLite memory ledger; undo queue; risk-tiered confirmation.

### 8. linger — Monthly #13
- **Repo:** https://github.com/simplexai-labs/linger
- **Version/date:** custom "Linger Open Source License" (Apache 2.0 base + extra conditions;
  hosted use needs a commercial licence), created 2026-11-10, desktop v0.1.5 (2026-11-19) /
  v0.1.6 (2026-11-20), ~4,826 stars (2026-11-26). Source: ainotes.us Monthly #13 summary
  + GitHub (index).
- **What it does:** local personal agent: PolyStrata MoE engine (MIT, separate) tiers experts
  GPU/RAM/SSD; Autopilot picks a model for the hardware (64K context minimum); nightly
  wiki/memory from mail/chats/meetings; "Another Me" proactive agent polls inbox/calendar/
  Slack every 10 min; nightly "Dreaming" rewrites its rules from user reactions; desktop/
  browser control. Headline claim of a 125B MoE on 12 GB GPU + 64 GB RAM at 45.5 tok/s is
  the vendor's own, unproven.
- **Implication for Zoe:** do not install (non-standard licence, hardware demands far above a
  16 GB Orin, early 0.1.x, unsigned builds). Replicate the proactivity patterns in Zoe's own
  code: poll-and-notify, nightly memory consolidation, rule learning from reactions.

### 9. phonebox — Monthly #13
- **Repo:** https://github.com/ersinkoc/phonebox
- **Version/date:** MIT, created 2026-11-07, v0.10.6 (2026-12-01), ~10–12k stars. Source:
  ainotes.us Monthly #13 summary + GitHub (index).
- **What it does:** old Android phone as a touch control deck: .NET 10 desktop agent
  (Windows/Linux/macOS, Linux ARM64 glibc builds) + Android app (5.0+), USB (adb reverse,
  pinned TLS) or paired Wi-Fi (HTTPS 8766, pinned cert, QR pairing), no root/account/cloud/
  telemetry. Browser visual editor (127.0.0.1:8765), 120+ widgets, 30 templates, 12×6 grid;
  widgets include CPU/GPU/RAM/disk/net, AI coding quotas + Allow/Deny on agent permission
  prompts from the phone, media, OBS, Home Assistant controls, webhooks, calendars, weather,
  pomodoro.
- **Implication for Zoe:** Zoe's panel is a Raspberry Pi touch panel, not an Android phone —
  cannot install as-is. But the pattern maps 1:1 onto the Pi panel: glanceable widgets,
  approve/deny agent actions from the panel, local-only transport. Borrow its widget list and
  approval-from-panel design.

### 10. infino — Weekly #62
- **Repo:** https://github.com/infino-ai/infino
- **Version/date:** Apache-2.0, v0.11.19/0.11.20 (Nov 2026). Source: ainotes.us Weekly #62
  summary (index).
- **What it does:** Rust embedded retrieval engine: data in Parquet files (local disk/S3),
  BM25 + vector (IVF) + hybrid + SQL in one library, no daemon/server; Python/Node/Rust
  APIs, `pip install infino`, Python 3.9+.
- **Implication for Zoe:** candidate retrieval layer if/when Zoe adds long-term memory. Needs
  an embedding model (extra VRAM/RAM) and is a library, not a memory system; ARM/Jetson
  build unverified (wheels noted as musllinux x86_64). Evaluate the ARM build + embedding
  cost first.

### 11. clara — Weekly #62
- **Repo:** https://github.com/sherwinvishesh/clara
- **Version/date:** Apache-2.0, created 2026-11-26, v1.0.0, ~780 stars by 2026-12-03.
  Source: ainotes.us Weekly #62 summary (index).
- **What it does:** markdown project board in the repo (`.clara/`), CLI + local web board
  (127.0.0.1) + 19 MCP tools; agents claim tickets in own git worktrees, checks must pass,
  human approves; "second brain" linked wiki (index.md/log.md/[[wikilinks]], Karpathy
  LLM-wiki pattern), Node 22+.
- **Implication for Zoe:** built for coding-agent teams, not a home companion — do not
  install. Replicate the memory pattern: markdown-file memory with index + log, handover
  notes, lint for stale links. Cheap, offline, zero model cost.

### 12. yogurt — Monthly #13
- **Repo:** https://github.com/FrigadeHQ/yogurt
- **Version/date:** MIT, Show HN 2026-11-11, ~4.2k stars. Source: ainotes.us Monthly #13
  summary + GitHub (index).
- **What it does:** private meeting notes: records mic + system call audio without joining
  as a bot, live/saved transcripts via whisper.cpp (large-v3-turbo; Apple SpeechAnalyzer on
  Mac), summaries + Q&A across meetings via a local open-weight model through llama.cpp
  (Gemma 4 / gpt-oss / Qwen3 families, sized to hardware), 8 GB minimum, Electron, offline
  after model download, optional read-only local MCP server (off by default). Linux build
  is an x86_64 AppImage — ARM/Jetson build unverified.
- **Implication for Zoe:** do not install on the Orin (x86 AppImage; a second llama.cpp
  instance would fight Gemma for VRAM). Replicate the pattern if Zoe ever adds call/meeting
  memory: local transcription + local summarisation + searchable archive.

### 13. BasinKV — Today #63
- **Repo:** https://github.com/zellige-ai/basinkv
- **Version/date:** Apache-2.0 per LICENSE file (GitHub metadata reports NOASSERTION),
  published ~2026-11-30, v0.1.0 tagged 2026-12-03. Source: GitHub via index.
- **What it does:** sparse KV-cache offload to pinned host RAM/NVMe for llama.cpp, SGLang,
  vLLM V1; fixed GPU working set of 2048 tokens by default; claims 256K context at
  ~67 tok/s on a 24 GB L4 with Qwen3.6-35B-A3B Q4_K_M where stock llama.cpp OOMs from 64K.
  The llama.cpp path is a pinned patch against commit ca123ba76, not upstream; CUDA
  sm_75–sm_120; verified on T4/L4/A100/H100, not Jetson/Orin; MLA models rejected.
- **Implication for Zoe:** conflicts with Zoe's locked llama-server stack. Re-evaluate only
  if upstream/Jetson-verified support appears; do not patch the locked server now.

### 14. flatwhite-ha — Today #63
- **Repo:** https://github.com/flatwhiteflow/flatwhite-ha
- **Version/date:** MIT, created 2026-11-29, v1.2.1 (2026-12-03), ~237 stars. Source: GitHub
  via index.
- **What it does:** Home Assistant "Liquid Glass" dashboard card (web components, shadow
  DOM; build with Bun; single `flatwhite-home.js` resource). Cards for lights, speakers, TV,
  La Marzocco coffee, Home Connect dishwasher, Tesla Fleet, Dreame/Mova vacuum, Bambu Lab
  printer, network status.
- **Implication for Zoe:** only relevant if the household runs Home Assistant; Zoe's stack has
  no HA. Watch as a glanceable-UI reference for the Pi panel.

### 15. mcpfs — Today #63
- **Repo:** https://github.com/openai/mcpfs
- **Version/date:** created 2026-12-01, Apache-2.0, Rust. Source: GitHub via index.
- **What it does:** exposes MCP servers as a read-only Linux filesystem via FUSE or
  virtio-fs; resources/skills/tools become files/scripts. Explicit developer demo, not
  production ready, only trusted servers.
- **Implication for Zoe:** idea only. Zoe's tool layer is FunctionGemma + llama-server, not
  MCP; "skills-as-files" could inspire how Zoe's local skills are loaded.

### 16. ratchet — Weekly #62
- **Repo:** https://github.com/itsthecsguy/ratchet
- **Version/date:** MIT, offline Rust binary. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** linter/enforcer for agent guidance files (CLAUDE.md / AGENTS.md /
  SKILL.md): typechecks frontmatter, dead globs, stale paths/symbols, broken links,
  contradictions; compiles rules into deterministic checks via agent lifecycle hooks; can
  deny violations.
- **Implication for Zoe:** dev hygiene for Zoe's own guidance/skill files
  (jason-easyazz/zoe-ai-assistant). Evaluate as a CI check; it is a dev tool, not a Zoe
  runtime component.

### 17. qix — Today #63 (very early)
- **Repo:** https://github.com/Iturintel/qix
- **Version/date:** Apache-2.0, created 2026-12-01, ~103 stars, 1 contributor. Source:
  Trendshift/upstar via index.
- **What it does:** "a quick inference engine. Tunes itself to your GPU, layer by layer."
  Python.
- **Implication for Zoe:** possible future self-tuning inference tool alongside the
  inference-optimisation-skill method — but 3 days old, single contributor, no evidence of
  llama.cpp/GGUF or Jetson/ARM support. Watch only.

### 18. claude-ready — Today #63 (idea only)
- **Repo:** https://github.com/shifulegend/claude-ready
- **Version/date:** MIT, published 2026-11-28, ~162 stars. Source: skillget/devsly via index.
- **What it does:** a single Claude Code skill (`/claude-ready`) that audits a repo read-only
  and scaffolds a lean CLAUDE.md, path-scoped `.claude/rules/`, and `.claude/settings.json`
  permissions and hooks. Requires Claude Code CLI v2.1.x+; hooks run with full user
  privileges, so review before committing.
- **Implication for Zoe:** borrow the "lean guidance file + scoped rules + audit" pattern for
  Zoe's own repo guidance (cf. ratchet, nonhuman). Do not install — Claude Code only.

### 19. drawio-design — Today #63 (skill-format reference only)
- **Repo:** https://github.com/MitchStares/drawio-design
- **Version/date:** MIT, published 2026-11-29, ~209 stars. Source: hotskills/devsly via index.
- **What it does:** agent skill that draws editorial diagrams as native, editable draw.io
  files: 52 visual types, brand profiles, a checker script and CLI export (Python 3.10+;
  draw.io desktop needed for PNG/SVG/PDF export). A port of Cathryn Lavery's diagram-design.
- **Implication for Zoe:** no diagram need in a voice companion. The skill packaging
  (SKILL.md + checker + CLI export) is a good reference for how Zoe's own skills could be
  packaged and self-checked.

### 20. unprompted — Weekly #62 (panel style-guide idea)
- **Repo:** https://github.com/mocasus/unprompted
- **Version/date:** MIT. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** anti-slop web design skill for AI coding agents: 40 craft rules, six
  design archetypes, a 22-rule sloplinter, WCAG contrast checker, pre-commit hook.
- **Implication for Zoe:** a coding-agent skill, not a Zoe component — but its 40 craft rules
  could serve as a style guide for the Pi panel's UI so the panel never looks "AI slop".

### 21. opencode-rune — Weekly #62 (voice-dictation idea)
- **Repo:** https://github.com/anomalyco/opencode-rune
- **Version/date:** Rust desktop client for OpenCode. Source: ainotes.us Weekly #62 summary
  (index).
- **What it does:** Rust rewrite of the OpenCode desktop app: side-by-side edit review,
  Ghostty-powered terminal, GPU-rendered text from font outlines, Chromium only when the
  browser pane opens; includes voice dictation, Luau plugins, office-document previews.
- **Implication for Zoe:** Zoe doesn't run OpenCode — do not install. Note only that a
  desktop coding client now ships built-in voice dictation; the pattern (voice input
  embedded in a desktop surface) is the same one Zoe's panel already embodies.

### 22. pods — Weekly #62 (minor audio-input note)
- **Repo:** https://github.com/superultrainc/pods
- **Version/date:** MIT. Source: ainotes.us Weekly #62 summary (index).
- **What it does:** Linux desktop tool from Superwhisper for using AirPods features outside
  the headset Bluetooth profile: reads the AirPods mic through the earbuds' own protocol
  and exposes it as a 64 kHz PipeWire input while keeping high-quality A2DP playback; bud/
  case batteries, noise-control modes, ear detection, MPRIS pause/resume. Runs as a
  sandboxed systemd user service on x86-64 or ARM64 Linux with BlueZ + PipeWire.
- **Implication for Zoe:** a real Linux path for AirPods-as-mic input exists if Zoe ever
  needs one (e.g. a household member's AirPods as a mic source). Not needed now — Zoe's STT
  is Moonshine in-process. File under "known to exist".

### 23. agy-fast — Monthly #13 (batching idea)
- **Repo:** https://github.com/INK-Q/agy-fast
- **Version/date:** zero-dependency local MCP accelerator plugin for Google Antigravity.
  Source: ainotes.us Monthly #13 summary (index).
- **What it does:** persistent local MCP server + workspace snapshot + routing rules + five
  composite tools (batch_search up to 20 concurrent searches, quick_outline/read_slices,
  apply_edits, run_checks) to batch agent work into fewer tool calls.
- **Implication for Zoe:** Antigravity-specific, not installable — but the batching idea is
  the same one nonhuman encodes as prompt discipline. Reinforces the Adopt-now verdict for
  nonhuman's rules.

### 24. 100x-engineer-skill — Monthly #13 (verification-workflow idea)
- **Repo:** https://github.com/DeadInternetStudios/100x-engineer-skill
- **Version/date:** MIT, Node 22+. Source: ainotes.us Monthly #13 summary (index).
- **What it does:** workflow/CLI for Claude Code, Cursor, Codex, Pi: staged runs (plan →
  riskiest part first → polish → test critical behaviour → second-model review → report
  from saved evidence); property-checking per block (state, transitions, preconditions,
  postconditions, invariants, liveness) with a verification ledger; properties must expose
  a planted failure before they count.
- **Implication for Zoe:** a coding-agent workflow, not a Zoe component. The property-
  checking + evidence-ledger pattern is worth borrowing for Zoe's own tool-call
  verification (did the tool actually do what was claimed?).

### 25. pinky — Monthly #13 (approval-gateway pattern)
- **Repo:** https://github.com/DIYgod/pinky
- **Version/date:** Apache-2.0, pre-alpha. Source: ainotes.us Monthly #13 summary (index).
- **What it does:** desktop app letting AI agents operate real iPhones/Androids through MCP
  while a person watches, approves risky actions, and can take over; its gateway enforces
  approval rules outside the agent (payments, transfers, messages, installs, deletions,
  calls, orders gated by a click; banking/wallet/password-manager apps blocked by default;
  agents cannot type into password or one-time-code fields). macOS/Windows/Linux.
- **Implication for Zoe:** do not install (phone-control agent, pre-alpha, outside Zoe's
  scope). The pattern matters: approval rules enforced *outside* the agent, with risky
  categories gated — the same shape as OS1's risk-tiered confirmation and phonebox's
  approve-from-panel. Zoe's panel should be the approval surface, not a phone.

### 26. f-ck_data_brokers — Monthly #13 (draft-only; never auto-send)
- **Repo:** https://github.com/gary23w/f-ck_data_brokers
- **Version/date:** MIT, Python 3.8+, no dependencies. Source: ainotes.us Monthly #13
  summary (index).
- **What it does:** script that drafts batches of 20 opt-out/deletion letters to data
  brokers from public registries, based on location and privacy law; can prepare letters
  for manual sending or send through the user's own mailbox; tracks replies, late responses,
  reminders; optional MCP server with instructions to request confirmation before sending
  and never submit identity documents.
- **Implication for Zoe:** a legitimate household task Zoe could one day *draft* (letters
  prepared for the user to send). **Do not enable auto-send** — manual send only, per the
  mission constraints. No install now.

### 27. obsidian-prism — Monthly #13 (context-vial idea)
- **Repo:** https://github.com/RMvdesi/obsidian-prism
- **Version/date:** GPL-3.0-only, for Google Antigravity v2.33.0+. Source: ainotes.us Monthly
  #13 summary (index).
- **What it does:** native UI suite / local plugin for Google's Antigravity desktop client:
  themes, periodic-table model picker, reasoning-effort slider, a 512K context and quota
  "vial" showing five-hour and weekly forecasts plus main/subagent token attribution, pixel
  companions, side-pane browser.
- **Implication for Zoe:** Antigravity-only, do not install. The context-usage vial is a good
  Pi-panel idea: show Gemma's 8192-token context usage and quota at a glance.

---

## IGNORE — no plausible Zoe relevance (one line each)

### Today #63 (27 of 35)
| Project | Repo | Why skipped |
|---|---|---|
| Editroom | robbietilton/Editroom | Mac video editor (MIT, ~1,966 stars, macOS 14+ Apple Silicon) — desktop video editing. |
| h3-ncnn-vulkan | nihui/h3-ncnn-vulkan | MiniMax-H3 video + stereo audio generation via ncnn/Vulkan (Apache-2.0, ~1.9k stars) — video generation, heavy. |
| shapeshift-labs-ink-studio | siliconjungle/shapeshift-labs-ink-studio | 3D sculpting library — no Zoe relevance. |
| vsrustium | rokartur/vsrustium | VS Code rebuilt in Rust — dev editor, not a companion component. |
| anymachine | apekshik/anymachine | Blender agent building mechanical rigs from generated meshes (~1,449 stars) — 3D content. |
| forma | wrong-nebula/forma | 1.2 MB pure-Rust headless Blender / 3D B-rep engine for agents (~8k stars) — 3D CAD. |
| Unlimited-SVG | baidu/Unlimited-SVG | SVG generation model — image generation, not voice/memory. |
| mate-wayland-desktop | scottsturrock/mate-wayland-desktop | Linux desktop environment — Zoe runs headless + Pi panel. |
| screenbench | xintu1314/screenbench | Multi-screen UI design systems + local MCP workbench for coding agents (MIT, ~236 stars, open-core Pro) — coding-agent UI tool; at most a design-token idea for the panel. |
| BatteryHub | ferloom/Wireless-Device-Battery-Monitor | Windows taskbar battery levels for wireless peripherals (GPL-3.0, v2.0, ~0.2 MB RAM) — Windows-only utility; idea only (battery widget for the panel). |
| raspberry-vpn | rohamrajabzadeh/raspberry-vpn | Turns a Pi into a Wi-Fi AP tunnelling clients' traffic *out* through a commercial VPN subscription — wrong direction for Zoe (outbound gateway, not remote access in); installing it on the Pi panel would take over its Wi-Fi. Tailscale/WireGuard remain the right remote-access answer; neither appears in these episodes. |
| misa77 | welcome-to-the-sunny-side/misa77 | LZ compression codec, 1.5–3× faster decode than LZ4 on x86/ARM (MIT, v0.x, format unstable, decoder not hardened) — compression, no voice/memory relevance. |
| Clean_your_phone | Mingo07-dev/Clean_your_phone | Phone cleaner app — not a companion component. |
| RecognizeMe | RyouDYFZ/RecognizeMe | Local lock-screen face recognition for Apple Silicon Macs (GPL-3.0, macOS 15+, CoreML) — Mac-only. Idea only: on-device face-based personalisation with encrypted templates and explicit consent. |
| ane-native | paoloanzn/ane-native | C/C++17 inference library for the Apple Neural Engine (BSD-3-Clause, ~202 stars, M4/macOS 26.7.1 verified, private framework) — Mac-only. |
| ctrl_wheel | Duneholy/ctrl_wheel | Hold Ctrl while pasting to choose plain text/list/table — desktop paste helper. |
| silent-dictation | oliverbhull/silent-dictation | macOS 14+ prototype recognising a small vocabulary from AirPods motion (spoken + silently mouthed pairs); no licence declared; needs a separate Memo Agent/Whistle runtime — Mac/AirPods-only, tiny vocab, not a general STT. |
| sthiti | NandhaKishorM/sthiti | Checked in-forward-pass lessons on frozen LLMs (Apache-2.0, ~100 stars); claims +10.8 pp on MCQ for Qwen3.8-27B, needs a B200 GPU, single-model single-run unproven — research training method; Zoe must not train on user data. |
| opencalendarcompanion | shanselman/opencalendarcompanion | Tiny read-only Windows taskbar calendar + People companion for Microsoft 365 (MIT, v0.2.0/v0.2.1) — Windows + M365 only. Idea only: a tiny read-only calendar glance could one day be a local CalDAV tool. |
| nugget-linux | ActionRetro/nugget-linux | Mainline Linux on a stock 4 MB Macintosh Plus from floppies (GPL-2.0, v0.5) — retrocomputing novelty. |
| tela | sfumato-ai/tela | Bare-metal C++20/CUDA inference engine for MiniMax-H3 video generation (v0.4.1, ~443 stars, claims +81% vs ComfyUI, 6 GB VRAM) — video generation. |
| Elijah | veriepicc/Elijah | 1.51M-parameter transformer written in pure HolyC, trained from scratch inside TempleOS V5.03 — novelty/tribute. |
| even-more-gestures | parterburn/even-more-gestures | Touchpad gestures utility — desktop input, no Zoe relevance. |
| nixorium | giovantenne/nixorium | Local-first NixOS fleet management for school labs (MIT, born 2024, ~67 stars) — fleet management. |
| BEN3 | PramaLLC/BEN3 | Image/video background-removal model, 465 MB checkpoint (published 2026-12-01, ~114 stars); MIT claimed but the GitHub repo has **no LICENSE file**, and the headline 0.9054 benchmark comes from a proprietary fusion stage not in the release — image editing, plus licence ambiguity. |
| HyScribe | hyscaler/HyScribe | Rust drop-in replacement for WordPress (AGPL-3.0, v0.1.0/v0.2.2, ARM64 builds, not production-ready, no plugins ported, no security audit) — CMS. |
| registreasy | dellarb/registreasy | Domain registration helper — not a companion component. |

### Weekly #62 (26 of 35)
| Project | Repo | Why skipped |
|---|---|---|
| yoji | firecrawl/yoji | Desktop agentic workspace (tasks, calendar, inbox, agent chats); data in a Convex deployment; macOS primary; agent chats use configured Anthropic/OpenAI models — cloud-oriented, Mac-first. |
| Arke | Koimsurai/Arke | Rust Windows file explorer (AGPL-3.0, GPU-rendered, NTFS index) — Windows-only file manager. |
| img-auto-parallax | antfu/img-auto-parallax | Drop-in `<img>` tag adding WebGPU depth-estimated parallax on hover/tilt — web visual effect. |
| rustyfiles | gelenmedya/rustyfiles | Rust file explorer/finder for Windows/macOS (MIT, GPU UI, NTFS change-journal search) — desktop file manager. |
| cpui | DEEIX-AI/cpui | Rust immediate-mode UI framework rendering entirely on CPU (Apache-2.0, 40+ widgets, idle window ~27 MB) — UI framework for desktop apps; not Zoe's stack. |
| truss | finiteloop/truss | Prototype programming language from Bret Taylor for formally verified agent-written software (contracts + proofs) — language research, not a Zoe component. |
| glsl-studies | gokayfem/glsl-studies | Library of 454 procedural GLSL graphics studies (MIT) — shader art. |
| rustorizer | dqev/rustorizer | Rust raster-to-SVG vectorizer (MIT) — image conversion tool. |
| fast-decomp | DimitriFourny/fast-decomp | Experimental Rust static decompiler for x86-64 PE/ELF (MIT) — reverse engineering. |
| rediwm | oxydizer/rediwm | Linux Wayland compositor in Zig on wlroots (Apache-2.0/MIT) — desktop shell. |
| unlab | gregbell/unlab | Linux network lab in a browser tab (MIT; real kernels compiled to WASM, virtual switches, PCAP) — networking education. |
| x-minimal | os6/x-minimal | Chrome extension restyling x.com into a single-column interface (GPL-3.0) — social-media UI. |
| peat | Zabaca/peat | Fork of Neon's serverless Postgres with a Kubernetes operator (Apache-2.0, alpha) — database infra. |
| splat-to-model | hinderling/splat-to-model | Workflow turning room captures (3D Gaussian Splatting) into editable Blender scenes — 3D content pipeline. |
| golden-line | StarKnightt/golden-line | Endless browser-based steam-train ride (three.js/WebGPU, MIT) — a demo/toy. |
| orbit | emilnator/orbit | macOS web browser (Rust/gpui shell over Chromium, GPL-3.0) — Mac-only browser. |
| outtrue | jakubkrehel/outtrue | Oxlint plugin enforcing design-system rules in React/Tailwind v4 (MIT) — frontend linting. |
| CapyBar | stepn1k/CapyBar | Free menu-bar manager for macOS 27 (MIT, Swift/SwiftUI) — Mac-only utility. |
| Athar | Athar-HQ/Athar | Service-fingerprinting project (draft YAML rules, Go CLI; rules under Detection Rule License 1.1) — security scanning. |
| vnlogos | RinNguyens/vnlogos | Library/CLI of Vietnamese bank and merchant logos (MIT) — locale-specific asset library. |
| eBPFTrace | rainyZhou2/eBPFTrace | Apache-2.0 eBPF profiler for Linux wait time (incl. CUDA/NCCL waits, OpenTelemetry spans) — systems profiling; interesting only as a deep-diagnostics footnote, not a Zoe component. |
| Zeta0 | chenyizhi123/Zeta0 | Humanoid-robot world model (per episode listing; no description obtained in the sources read — see Could not verify) — robotics, no Zoe relevance. |
| VideoRSI-code | Steller-Chen/VideoRSI-code | AI code-to-video system: director model turns prompts into Three.js scenes, then guides a video model (Apache-2.0, Linux x86_64 + NVIDIA GPU, weights not included) — video generation. |
| zar-rs | brmmm3/zar-rs | Rust archive format/tool suite as a tar/ZIP/7z replacement (MIT/Apache-2.0, Zstd, AES-256-GCM) — archiving. |
| mergeon | Spilveru/mergeon | GPU-accelerated cross-platform desktop Git client in Rust/GPUI (GPL-3.0) — dev tool. |
| token-tv | click6067-ship-it/token-tv | Desk-pet tool turning a GeekMagic SmallTV clock into pixel pets for Claude Code/Codex — novelty desk toy. |

### Monthly #13 (25 of 35)
| Project | Repo | Why skipped |
|---|---|---|
| kiri | libracoder/kiri | Rust container runtime, Docker Desktop/OrbStack alternative (Apache-2.0) — container infra; Zoe's services are already deployed. |
| rust-anything | erkamyaman/rust-anything | Migrates slow app functions to Rust one at a time by replaying recorded inputs (MIT) — code migration tool. |
| exact | expo/exact | Expo app framework: UI described in a contract language, logic in TS/Rust (MIT, pre-1.0, no API stability) — app framework, not Zoe's stack. |
| unkernel | pithings/unkernel | Linux kernel compiled to WebAssembly, emulates ARM, runs Alpine/Debian in a browser tab (kernel GPL-2.0, SDK MIT) — emulation curiosity. |
| fast-anything | EL4CTEO/fast-anything | Profiles an app and hands the coding agent a single slow function to rewrite in Rust (MIT; benchmark 5 s → 42 ms) — code optimisation tool; same family as rust-anything. |
| xnulinux | AFK-surf/xnulinux | Loads Apple's XNU kernel as a module in 64-bit ARM Linux, runs macOS userspace beside Linux (GPL-2.0/APSL-2.0) — OS research. |
| MROffice | XinaTian/MROffice | Browser workspace of open editors (word/spreadsheet/presentation/PDF/handwriting/code); open editors AGPL-3.0, Office file support via hosted service — office suite. |
| llm.asm | alesha-pro/llm.asm | Qwen3-0.6B inference in pure x86-64 NASM assembly, incl. a bootable USB version (MIT, 15 KB engine) — x86-only; Jetson is ARM, so it cannot run on the Orin. |
| opengame | nexu-io/opengame | Game studio for coding agents: 12 MCP tools, 25 templates for HTML5/Canvas/Three.js games — game generation. |
| chimera-vocal-synth | jamesondh/chimera-vocal-synth | Browser-based physical-model singing voice synthesis (Rust→WASM, MIT; simulates lungs/vocal folds/tract) — singing synth, not a Kokoro TTS replacement. |
| quiet-md | s1dashu/quiet-md | Local-first notes app for macOS/Windows (Rust/GPUI, MIT, notes stored as DocxXML) — desktop notes app, Mac/Windows only. |
| cinecode | sarpstar/cinecode | Kit directing a coding agent to create short films/videos as code (Canvas 2D/Three.js, FFmpeg, MIT) — video generation. |
| Kernarium | imxieyi/Kernarium | iOS Linux emulator runtime: real User-mode Linux kernel as native ARM64 on iPhone (GPL-2.0, early-stage, not ready for release) — mobile emulation. |
| abyssal-garden | Noniv/abyssal-garden | Interactive WebGPU underwater world in a single <100 KB HTML file (MIT) — web art. |
| terminal-mac | govijr/terminal-mac | Boots an isolated macOS VM in the terminal for computer-use agents (Apple silicon Mac, macOS 14+, early RC, self-signed) — Mac-only. |
| mobile-agent-testers | pierridotite/mobile-agent-testers | GitHub Actions template for exploratory mobile-app testing with Claude Code agents on simulators/emulators (MIT) — mobile QA. |
| Henge | Leviidev/Henge | Emulates macOS on iPhone/iPad via its own JIT engine (GPL-2.0, sideloaded IPA, iOS 17+) — mobile emulation. |
| ram-altman | IainKay/ram-altman | **Satirical** cron script that emails you when over 10% of RAM sits idle — a joke; do not install, and do not recommend auto-send email. |
| sand3d | Sandflow-ai/sand3d | Python library writing 3D objects as short programs over Blender's bpy (Apache-2.0) — 3D modelling. |
| poki | JosssphZhou/poki | Lets AI agents operate a real iPhone via a local MCP server (AGPL-3.0; macOS 15+, full Xcode, physical iPhone over USB) — phone control, Mac-only. |
| papercraft | xikhar/papercraft | Agent skill for pop-up paper-style games/scenes/videos (MIT, Three.js/Canvas templates) — game art style. |
| vork | voyager-so/vork | Headless Rust/Slang 3D and VFX engine for agents (research preview, source-available, needs NVIDIA ray-tracing or Apple Silicon GPU) — 3D rendering. |
| nospeaker | os6/nospeaker | macOS CLI making a MacBook Force Touch trackpad produce audible speech via its haptic motor (MIT, private MultitouchSupport framework) — Mac-only novelty. |
| Arke | Koimsurai/Arke | (also in Weekly #62) Rust Windows file explorer — Windows-only. |
| rustyfiles | gelenmedya/rustyfiles | (also in Weekly #62) Rust file explorer for Windows/macOS — desktop file manager. |

---

## Could not verify / open questions

- **Trending AI Projects #4 / newer Skills episode:** none found. Latest AI episode is #3
  (published 2026-03-19, YouTube https://www.youtube.com/watch?v=v-6nm3gnh6g, text
  https://githubawesome.com/trending-ai-projects-3/) — 8+ months old, out of scope. The
  YouTube channel strip (checked live 2026-12-05, @githubawesome, 64.5K subscribers) shows no
  newer Today/Weekly/Monthly/Skills/AI video than Today #63.
- **Zeta0 (Weekly #62):** only the repo link (https://github.com/chenyizhi123/Zeta0) was
  confirmed from the ainotes.us tools list; no description entry was obtained in the pages
  read. Judged by name/owner as a humanoid-robot world model and skipped; the description
  itself is unverified.
- **Skip verdicts resting on names/episode descriptions only:** a handful of Today #63
  entries were not deep-dived to README level (Clean_your_phone, ctrl_wheel,
  even-more-gestures, registreasy, mate-wayland-desktop, vsrustium,
  shapeshift-labs-ink-studio, Unlimited-SVG). Their skip verdicts rest on the episode chapter
  list and short descriptions; none is plausibly Zoe-relevant by name, but a full README read
  was not done for these eight.
- **Vendor claims not independently verified:** all performance numbers in this report
  (inference-optimisation-skill's method results, fewer's 86%, nonhuman's −18%/−23%,
  linger's 125B-on-12GB claim, BasinKV's 256K-context claim, BEN3's benchmark scores,
  misa77's decode speeds, qix's self-tuning) are the projects' own claims as reported in
  their READMEs/secondary write-ups. None was reproduced. Jetson/Orin compatibility was
  explicitly unverified for gputaskman (NVML), infino (ARM wheels), BasinKV, and yogurt
  (x86 AppImage) — each is flagged above.
- **Paywall limitation:** githubawesome.com text versions are paywalled after project No.1,
  so episode ordering/descriptions were taken from YouTube descriptions and ainotes.us
  transcripts rather than the canonical text pages. The paywall was observed, not bypassed.

## Sources

Episode pages (index + live paywall check 2026-12-05):
- https://githubawesome.com/github-trending-today-63/ (published 2026-12-04T13:43:39Z; paywall verified live)
- https://githubawesome.com/github-trending-monthly-13-2026-11/ (published 2026-12-02T13:49:59Z)
- https://githubawesome.com/github-trending-weekly-62/ (published 2026-12-01T14:44:55Z)
- https://githubawesome.com/trending-ai-projects-3/ (Trending AI Projects #3, 2026-03-19)

YouTube (channel checked live 2026-12-05):
- https://www.youtube.com/watch?v=9aQR0JD-lVA (Today #63, 14:29)
- https://www.youtube.com/watch?v=L5yuFZNE1aU (Monthly #13, 14:50)
- https://www.youtube.com/watch?v=KNv3RZgBJEo (Weekly #62, 14:37)
- https://www.youtube.com/watch?v=v-6nm3gnh6g (Trending AI Projects #3)

Transcripts/summaries (read 2026-12-05):
- https://ainotes.us/summary/github-trending-weekly-62-unprompted-opencode-rune-yoji-arke-clara-img-auto
- https://ainotes.us/summary/github-trending-monthly-13-2026-11

Project repos cited (all read via index 2026-12-05; see notes/ for per-project detail):
Adopt: github.com/sybil-solutions/inference-optimisation-skill,
github.com/shanselman/gputaskman, github.com/hazemdawahi/fewer,
github.com/nagisanzenin/nonhuman.
Watch: github.com/theNetworkChuck/the-burrow, github.com/QwenAudio/Qwen-Audio-Jev,
github.com/nickvasilescu/os1-her, github.com/simplexai-labs/linger,
github.com/ersinkoc/phonebox, github.com/infino-ai/infino,
github.com/sherwinvishesh/clara, github.com/FrigadeHQ/yogurt,
github.com/zellige-ai/basinkv, github.com/flatwhiteflow/flatwhite-ha,
github.com/openai/mcpfs, github.com/itsthecsguy/ratchet, github.com/Iturintel/qix,
github.com/shifulegend/claude-ready, github.com/MitchStares/drawio-design,
github.com/mocasus/unprompted, github.com/anomalyco/opencode-rune,
github.com/superultrainc/pods, github.com/INK-Q/agy-fast,
github.com/DeadInternetStudios/100x-engineer-skill, github.com/DIYgod/pinky,
github.com/gary23w/f-ck_data_brokers, github.com/RMvdesi/obsidian-prism.
Skipped: see the tables above; repos under github.com/robbietilton/Editroom,
nihui/h3-ncnn-vulkan, apekshik/anymachine, wrong-nebula/forma, baidu/Unlimited-SVG,
ferloom/Wireless-Device-Battery-Monitor, rohamrajabzadeh/raspberry-vpn,
welcome-to-the-sunny-side/misa77, RyouDYFZ/RecognizeMe, paoloanzn/ane-native,
oliverbhull/silent-dictation, NandhaKishorM/sthiti, shanselman/opencalendarcompanion,
ActionRetro/nugget-linux, sfumato-ai/tela, veriepicc/Elijah, giovantenne/nixorium,
PramaLLC/BEN3, hyscaler/HyScribe, firecrawl/yoji, Koimsurai/Arke,
antfu/img-auto-parallax, gelenmedya/rustyfiles, DEEIX-AI/cpui, finiteloop/truss,
gokayfem/glsl-studies, dqev/rustorizer, DimitriFourny/fast-decomp, oxydizer/rediwm,
gregbell/unlab, os6/x-minimal, Zabaca/peat, hinderling/splat-to-model,
StarKnightt/golden-line, emilnator/orbit, jakubkrehel/outtrue, stepn1k/CapyBar,
Athar-HQ/Athar, RinNguyens/vnlogos, rainyZhou2/eBPFTrace, chenyizhi123/Zeta0,
Steller-Chen/VideoRSI-code, brmmm3/zar-rs, Spilveru/mergeon,
click6067-ship-it/token-tv, libracoder/kiri, erkamyaman/rust-anything, expo/exact,
pithings/unkernel, EL4CTEO/fast-anything, AFK-surf/xnulinux, XinaTian/MROffice,
alesha-pro/llm.asm, nexu-io/opengame, jamesondh/chimera-vocal-synth, s1dashu/quiet-md,
sarpstar/cinecode, imxieyi/Kernarium, Noniv/abyssal-garden, govijr/terminal-mac,
pierridotite/mobile-agent-testers, Leviidev/Henge, IainKay/ram-altman,
Sandflow-ai/sand3d, JosssphZhou/poki, xikhar/papercraft, voyager-so/vork,
os6/nospeaker.

Secondary write-ups consulted (index, 2026-12-05):
- https://hotrepo.ai/NandhaKishorM/sthiti, https://hotrepo.ai/paoloanzn/ane-native,
  https://hotrepo.ai/MitchStares/drawio-design, https://hotrepo.ai/PramaLLC/BEN3
- https://trendshift.io/repositories/393008 (qix stats)
- https://skillget.dev/listings/shifulegend-claude-ready,
  https://devsly.io/git/shifulegend/claude-ready
- https://news.the9.pro/p/ben3-beats-birefnet-on-hair-thin-cutouts-and-it-handles-10665/,
  https://traictory.com/news/2026-12-03-ben3-background-removal-open-release
- https://github.com/ActionRetro/nugget-linux (README via search)
- https://stringers.io/en/github/gh_ferloom__Wireless-Device-Battery-Monitor.html
- https://blog.andreszenteno.com/notes/trending-ai-projects-nvidia-nemoclaw-nightingale-openviktor-autoresearchclaw-openhanako (AI Projects #3 date)

Working notes: notes/episodes-overview.md, notes/deep-dives-1.md, notes/deep-dives-2.md
in this research directory.
