---
type: Reference
title: llama.cpp b11982 -> b13004 for the live brain - control / candidate / control A/B (2026-12-05)
description: The live brain (Gemma 4 E4B QAT UD-Q4_K_XL + MTP drafter, :11434) moved from llama.cpp b11982 (8a199ad) to b13004 (a105b19) on 2026-12-05 with every flag unchanged. Measured on this box with the live unit's exact flags, interleaved control / candidate / control: first token ~12% sooner, decode ~8% faster, long-input prefill ~29% faster, same memory, identical chat template, tool use no worse.
tags: [llama-cpp, brain, measurement, mtp, voice]
timestamp: 2026-12-05T20:00:00+08:00
---

# llama.cpp b13004 for the live brain (2026-12-05)

**Decision:** owner, 2026-12-05 ("Yes, switch"), after the roadmap's Updates item (keep the current build unless the
candidate is clearly better). **Switched live:** 2026-12-05 ~19:40, `~/.config/systemd/user/llama-server.service` path-only
change (args identical); b11982 kept on disk for rollback; backup of the unit in `~/.zoe/unit-backups/`.

## Build

`~/llama.cpp-b13004/build-jetson`, tag `b13004` (commit `a105b19`), the live build's CMake options (CUDA on, arch 87, FA on,
FA_ALL_QUANTS off, native, no curl; CUDA graphs on as before). Every flag in the live unit is accepted unchanged.

## Method

Borrowed from the inference-optimisation method noted in the 2026-12-05 research review: one change only (the build), the
live unit's exact flags on both builds, interleaved **control / candidate / control** so drift shows, medians over 30
measured turns per arm (two passes of Zoe's real 3,771-token system prompt + 9 conversations, a warmup pass discarded),
accept only a candidate that beats both neighbouring controls with nothing more than ~3% worse. Instrument:
`scripts/perf/engine_bench.py` (candidate arms added in #2804), one 14-minute brain-stop window; tool use by
`scripts/perf/tool_use_bench.py` with each build serving the real sidecar (replay envelope, demo identity).

## Results

| arm | first token (median) | decode tok/s (median) | prefill tok/s (median) | MTP acceptance |
|---|---|---|---|---|
| b11982 (control, before) | 114 ms | 21.1 | 247 | 39.8 % |
| **b13004** | **99 ms** | **23.4** | **272** | 43.2 % |
| b11982 (control, after) | 111 ms | 21.8 | 248 | 43.9 % |
| b13004, draft 2 | 100 ms | 23.0 | 274 | 52.4 % |
| b13004, draft 3 | 102 ms | 22.2 | 274 | 43.3 % |

Long user turns (500+ tokens, prefill-bound): 944 / 1,735 ms on b11982 against 679 / 1,229 ms on b13004 (about 29% faster).
Memory (nvmap): 3.26 GB on both. Draft length 2 accepts more drafts but is not faster overall: **keep 4**.

- **Chat template:** byte-identical rendering of the same messages on both builds.
- **KV:** `kv_unified = false` on both (the 2026-10-29 brain research keeps the unified pool off).
- **Greedy output:** differs in word choice on 22 of 30 turns ("I'd love to" / "I'd be happy to"); not a regression: the same
  build is not bit-stable across its own passes either (b11982 13/15, b13004 14/15 identical) - normal kernel numerics.
- **Tool use** (25 asks x 3 samples per round, temperature as live): right tool 162/294 (55%) on b11982 over four rounds,
  107/189 (57%) on b13004 over three; no invented question or argument 72% vs 78%. Round-to-round spread is large on both
  (43-60% and 49-63%): no worse, any edge is noise.

## Switching: the trap that cost six minutes

The first restart on b13004 failed with `NvMapMemAllocInternalTagged ... error 12`, and so did the rollback restart on b11982:
Kokoro (restarted earlier by a voice probe) held about 2.2 GB of GPU memory. Stopping Kokoro, restarting the brain (with
the page cache dropped while it loads), then starting Kokoro worked on both builds. The b11982 switch runbook now says so
in step 2. Brain down 19:31 to about 19:37.

## Rollback

Restore every unit file the switch touched from `~/.zoe/unit-backups/<the 2026-12-05 llama-b13004 dir>/`: the base
`llama-server.service`, and any drop-in in `~/.config/systemd/user/llama-server.service.d/` that names the build (on
2026-12-05 none did: `grep -l llama.cpp-b1 ~/.config/systemd/user/llama-server.service.d/*` was empty; check again, and
back up and restore any that appears). Then `systemctl --user daemon-reload`, stop `kokoro-tts`, restart `llama-server`,
start `kokoro-tts`, and confirm `readlink /proc/$(systemctl --user show -p MainPID --value llama-server)/exe` names
`llama.cpp-b11982` (binary and `LD_LIBRARY_PATH` must name the same build).
