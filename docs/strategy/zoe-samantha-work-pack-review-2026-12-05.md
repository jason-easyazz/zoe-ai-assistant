---
type: research-review
audience: the owner + every agent
date: 2026-12-05
---
# Review of the Samantha / Muse work pack and its addendum and research docs (5 December 2026)

A second set of eyes on Zoe (Muse) wrote the work pack, an addendum on open pull requests and three research docs in this
folder. This page records what was checked against the code and the live box on 2026-12-05, what was taken into the roadmap,
and what does not hold. Where this page and those docs disagree, this page is the checked version.

## Taken into the roadmap (owner yes, 2026-12-05)

- **Zoe knows herself and you, on every turn** (roadmap Next 1; work pack item 3): the self-model's existing block now goes to
  the brain behind `ZOE_CAPABILITY_BLOCK` (#2795); open promises and an adults-only mood line join the nightly now card (#2796).
- **She learns from "that's wrong"** (Next 2; item 11) and **the repeat-call breaker, wired in** (Next 3; item 4).
- **Land what is built** (Now 3): the addendum's main finding holds. Seventeen drafts of 2026-11-28 (#2743 to #2759 inclusive) sit on a
  week-old base and are real, flag-off work; its landing order (instruments and fencing, then voice honesty, then memory with
  #2766 before #2757, then home / panel / night) is the order to land them in.
- **Design input kept for later items:** a one-time approval bound to the exact words asked and checked by code, never a model
  (the approval record, item 2, on top of #2741); a vault the model never sees secrets from (an acceptance test for the credential
  broker); an hourly daytime check that stays silent unless there is something to offer through the pull queue (the owner's
  "think ahead" decision; nothing is spoken first); skill learning with panel approval, never auto-promoted (the owner's skills
  decision).

## Checked and does not hold (or is already done)

| Claim | Checked state on 2026-12-05 |
|---|---|
| Voice sessions, enrolment offers and face recognition are off; run a speaker-ID shadow week | all three are switched on live; speaker ID runs on a ResNet34 model (the ECAPA suggestion, C5, is superseded) |
| Expressive voice is off | switched on live |
| "Make failure loud" fixes are open / draft (#2457, #2458, #2459, #2462) | all merged |
| The brain's `--cache-ram` 512 is not applied | applied live |
| Routines need a design note first | built and merged (switched off) |
| The user-model block is still to build | built and live (`ZOE_USER_MODEL_BLOCK`): the nightly user-model card reaches the brain |
| `zoe_capability_profile` is only a plan | it exists in code, as the self-improvement pipeline's contract; the runtime "what I can do" list is the self-model |
| The voice path hardcodes STT confidence 1.0 | only a confirmed "yes" carries 1.0; a mishearing-correction step (STT snap) exists in shadow; a real STT confidence score does not |
| Tools are picked from the last user message only | that is the non-default mode; the default keeps tools across the conversation |
| 9 proactive triggers; soul + 9 doctrines | 7 to 8 triggers; 12 doctrines |
| Pin Flue at 2.1.1 | already pinned at exactly 2.1.1 |
| Adopt openWakeWord on the panel | the panel already uses it |
| Adopt Smart Turn v3.2 | already vendored (the LiveKit lane); bringing it to the panel is the open part |
| Tiered memory on sqlite-vec (C3) | not adopted: Zoe's own memory store won the 2026-10 bake-off and was kept |
| EmbeddingGemma 2 as the recall embedder (A3) | a lab comparison at most: changing the embedder re-indexes every memory |
| Qwen3.5-4B (B1) | Gemma is a fixed model; a parity eval is harmless but low value |
| The roadmap's Now / Next numbering | the roadmap was rewritten on 2026-12-01 (#2772); the pack cites the older numbering |

## The GitHub scan and the optimisation research (added 2026-12-05, later)

Two more docs arrived the same day: [the first daily GitHub Awesome scan](zoe-github-awesome-scan-2026-12-05.md) (105
projects) and [replicating Muse's abilities and optimising Gemma, the harness and the router](zoe-replicate-muse-abilities-and-optimisation-2026-12-05.md).
Both say they were written without reading the repository or the box, so most of their "adopt now" items were checked here
against the live settings and Zoe's own earlier measurements. Nothing below has been built; the owner decides.

**Worth taking (proposed, not started):**

- **A measurement method for the llama.cpp update test** (scan item 1, inference-optimisation-skill, MIT; read at source): one
  change per run, control / candidate / control interleaved, at least 6 samples per run with the median, accept only a candidate
  that beats both neighbouring controls with nothing more than ~3 % worse, repeat any surprising win, and a greedy-output
  equivalence check for anything claimed to be lossless. It fits the roadmap's "Updates" item (keep the current build unless
  the candidate is clearly better) and costs nothing to borrow. The repo itself has no Jetson results.
- **The brain sidecar listens on every interface.** The optimisation doc's item 10.9 holds: `:3579` is bound to all
  interfaces and the box has no firewall. Its token gate fails closed and nothing connects from off the box, but binding it
  to loopback would remove the exposure entirely (a small, separate fix).
- **An "undo that" window for the last home action** (scan item 7, OS1's 60-second undo queue): there is no undo for a
  device action today.
- **For routines and the panel** (scan item 5, the-burrow, MIT; read at source): a reward ledger for children's routine steps
  where a parent approves rewards (it pairs with the routines child card), and an "on this day" photo page as the panel's idle
  screen. Both are owner product calls.
- **A per-request lower temperature for tool-calling rounds** (optimisation 9.12): the brain runs one temperature (0.5 by default,
  `DEFAULT_TEMPERATURE` in `capped-completions.ts`, overridable via `ZOE_BRAIN_TEMPERATURE`) for
  chat and tools. A lab comparison on the router and tool suites, not a change.
- **A check that the paths named in the AGENTS.md files exist** (scan item 16, ratchet's idea, written as an in-repo test; no
  new tool installed).

**Checked and does not hold:**

| Claim | Checked state on 2026-12-05 |
|---|---|
| Keep the brain on Q4_0; UD-Q4_K_XL is a "watch" | the live brain already runs `gemma-4-E4B-it-qat-UD-Q4_K_XL` |
| Never set `--swa-full` | set on purpose since 2026-10-04 and probe-measured: it keeps the whole prompt reusable, at 238 MiB for the 8,192-token slot |
| Add `--cache-reuse 256` | rejected in the 2026-10-29 brain research: shifted KV is not equivalent to a re-prefill and breaks the byte-identical replay gate |
| MTP draft length 2 to 3; check MTP is really on | MTP is on (draft-mtp, up to 4, p-min 0.6); lengths 2, 3 and 4 are already among the update test's five checks |
| Use Google's sampling (temperature 1.0) | 0.5 is the checked-in default (0.7 is llama-server's own fallback, tied to the measured token glitch); only the tool-round split above is open |
| Build llama.cpp with CUDA graphs off on Jetson | the live build has graphs on and has been stable for weeks; kept as a check in the update test, not a change |
| Freeze JetPack 7.2.1 | the box runs JetPack 6.2 (L4T R36.4.3) in MAXN_SUPER; no reflash is planned |
| Adopt Smart Turn v3 now | measured offline on 979 of the household's own clips (2026-11-04): it cuts speakers off more often than today; a retuned fixed tail does better |
| Turn swap off | the voice stack and the router already run with swap off (`MemorySwapMax=0`); the box swapfile is a safety net |
| Build an eval harness and a RAM budget | the voice-gate replay corpus, the router eval and the brain budget records exist and gate every change |
| Fine-tune FunctionGemma | done: the live router is the round-2 fine-tune (90.1 %), and round 3 is being promoted |
| Memory is a SQLite file; adopt infino, clara or linger for long-term memory | Zoe has long-term memory in its own store on PostgreSQL, with nightly consolidation; nothing here replaces it |
| Zoe has no Home Assistant; its tools are not MCP | Home Assistant is Zoe's home layer, reached through an MCP bridge (temperature by voice landed today, #2789) |
| Set Flue trace content off | Zoe does not use Flue's OpenTelemetry package; nothing to change |
| gputaskman for VRAM diagnostics | it reads per-process memory from NVML; on this Orin `nvidia-smi` shows per-process memory as N/A and device memory as "Not Supported" (checked 2026-12-05), so it would show nothing; `tegrastats` stays the tool |
| Qwen-Audio-Jev Tiny as an audio judge | about 1.8 GiB in BF16 plus PyTorch, against under 2 GB free on the box; speaker ID already exists. Watch at most |
| fewer / nonhuman token rules | per-tool output caps and the tool-round ceiling exist; coding-agent rules in the voice prompt would cost tokens for little gain |

## Not changed

The rules the pack repeats stand: no unprompted speech without the owner's written decision (VISION principle 10; the owner
has since allowed the doorbell as an exception, 2026-11-30), the three fixed models, no auto-sent email, no training on the
household's data, no ambient capture without speaker ID and consent, nothing installed from Nod, n8n, Hermes Agent, OpenClaw or
OpenMausBot (patterns only).
