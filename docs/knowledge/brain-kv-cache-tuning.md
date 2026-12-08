---
type: runbook
title: Brain KV-cache tuning — 2 warm slots + host prompt cache (2026-07-21; superseded: the template now runs --parallel 1)
description: Historical (2026-07-21); `scripts/setup/systemd/llama-server.service` now runs a single slot (--parallel 1) because of draft-MTP. Evidence, apply steps, verification and rollback for the 2026-07-21 llama-server config change (ctx 16384 / parallel 2 / q8 K / cache-ram cap / cache-reuse removed; FA + q8 V came later with B0.4).
---

# Brain KV-cache tuning (2026-07-21)

## The problem, measured live

- Persona-sized prompt (~4.4k tok), cold prefix: **~5.1s TTFT**. Warm: **0.2–0.4s**.
- At `--parallel 1` a single slot means voice/chat/session alternation evicts the
  prefix → up to ~5s re-process per switch. This was the documented reason the
  earlier `--parallel 2` attempt was reverted ("box lacks RAM for ctx 16384").

## Why the memory objection is obsolete (verified two ways)

GGUF metadata (`gemma4`): 42 layers, `shared_kv_layers=18` → only 24 store KV;
5:1 sliding pattern → only ~4 global layers scale with ctx; SWA layers cap at a
**512-token window**. llama.cpp's SWA-aware cache (PR #13194, default) sizes SWA
layers `PAD(n_swa·n_seq_max + n_batch)` — independent of `-c`. So 8192→16384
costs tens of MB, halved again by q8 V-quant. Build `f449e0553` (2026-06-20) is
after the Gemma `--swa-full` fix (#22288, 2026-04-24) and has `--cache-ram`.

## The changes (scripts/setup/systemd/llama-server.service)

| Change | Why |
|---|---|
| `--ctx-size 16384 --parallel 2` | two 8192 slots; voice+chat keep separate warm prefixes and no longer queue. **Reverted to `--parallel 1` by B0.4 (2026-09-27):** upstream llama.cpp#28286 (open) leaks content between concurrent draft-MTP requests. See [voice-pipeline.md](voice-pipeline.md). |
| V-quant **NOT applied**; K stays q8 | FA on **crashes with the MTP draft on this build** (documented at the #810 template sync), and q8 V requires FA (issue #10378) — so V stays f16 while MTP is in use. Cost: only the ~4 global layers, ~64MB at 16384. Revisit only if MTP is ever dropped or the crash is fixed upstream. **Update 2026-09-27 (B0.4):** fixed upstream (#25148); the template now targets llama.cpp b11194 with FA on and V at q8_0, replay-gated. See [voice-pipeline.md](voice-pipeline.md) ("Brain build + flags — B0.4"). |
| `--cache-ram 2048` (**1024 since 2026-10-04**, see the update rows below) | Oct-2025 host prompt cache (PR #16391): similarity hot-swap of whole cached prompts, **SWA-compatible** — the real replacement for prefix eviction. **Capped** because the 8192 MiB default is an OOM hazard on 15.6G unified memory. The running server today has NO cap — latent hazard until this deploys. |
| `--cache-reuse 256` **removed** | Post-#22288 (2026-04-24, in our build @ f449e0553) shifting IS available for Gemma — but only with `--swa-full`, which grows the SWA KV cache ~50× (~1.5GB): unaffordable here, so removal is a RAM-budget choice, not an upstream limitation. Prefix stability (#1612) + `--cache-ram` are the strategy. **Update 2026-10-04:** the "~50x / ~1.5GB" figure was measured on E2B at a larger context; `--swa-full` is now ON (next row) and `--cache-reuse` stays off by choice (re-enabled by swa-full, optional, unmeasured). |
| `--swa-full` **added 2026-10-04** | Replay-gated live change (drop-in `80-swa-full.conf`, now in the template). Sizes the SWA layers like the base cache, which turns the SWA prompt checkpoints off and removes the split-prefill forward passes (~55-60 ms each, action 1 of [inference-speech-stack-2026-10-03.md](../research/inference-speech-stack-2026-10-03.md)). Cost on the live E4B at ctx 8192 + q8_0: SWA cache ≈ +150 MiB (computed). Measured 2026-10-04 23:43-23:51 on the 20-sample replay probe: **18/18 OK, no said-vs-did regression**, brain 1586 ms / e2e 1775 ms (1447 ms brain with the router mlock alone, same evening). |
| `--cache-ram 2048 -> 1024` **2026-10-04** | On top of `--swa-full`: each cached entry halves (no checkpoints; ~172 -> ~81 MiB for a ~2.8k-token turn), so 1024 MiB holds the coverage 2048 did. Measured: probe brain 1491 ms / e2e 1813 ms, **MemAvailable ~2.0 GB -> 4.4 GB**, brain cgroup 1.8 GB right after restart. Cost: a cold conversation (entry evicted) re-reads its prompt, ~4 s. Pinned together in `tests/unit/test_llama_server_unit_flags.py`. |

## Apply (operator)

**⚠️ A warm-box restart CRASHES (proven live 2026-07-21, twice).** Once Kokoro
(~2.4G) + the agent stack fill memory, CUDA cannot allocate the brain's ~2.6G
transient load buffer — the unit core-dumps or fails with
`failed to allocate CUDA0 buffer`. Even the OLD config cannot reload on a warm
box. The brain fits because boot order loads it FIRST.

**Blessed path — apply + reboot:**
```bash
cp ~/assistant/scripts/setup/systemd/llama-server.service ~/.config/systemd/user/
systemctl --user daemon-reload
sudo reboot
```

**No-reboot path — park Kokoro to recreate boot order (voice is down either way):**
```bash
cp ~/assistant/scripts/setup/systemd/llama-server.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user stop kokoro-tts
systemctl --user restart llama-server     # loads in ~12s with the memory free
systemctl --user start kokoro-tts
```
(The cp + daemon-reload are load-bearing: restarting without them relaunches the
OLD unit, and every later verification tests the wrong config.)

**Run the replay gate immediately post-boot, and nowhere else.** Right after
boot there is briefly well over 2G free; run the gate THEN, before the agent
fleet fills memory. Do NOT run it merely because free memory ticks past 2G on
a warm box: the probe loads a second Kokoro (~2.3G) and its transient burst can
crash the ALREADY-LOADED brain even when the probe's own 1500MB floor passes —
producing another CUDA-OOM `error` artifact instead of a verdict (this is the
standing cgroup-guards-don't-cover-CUDA rule). Later in uptime the floor makes
it SKIP anyway, and a skip is NOT a pass. (2026-07-21: the artifact currently
reads `error` from the crash window — it must be re-run green post-boot before
this change counts as done.)

## Verify

1. `curl -s localhost:11434/props | python3 -c 'import json,sys;print(json.load(sys.stdin)["total_slots"])'` → **2**
2. `free -m` — available should be within ~200Mi of pre-restart.
3. Persona alternation: two different ~4k system prompts, alternating turns —
   second visit to each should be **<0.5s**, not ~5s.
4. **Replay gate (MANDATORY — this is the voice path):**
   `flock /tmp/zoe-voice-harness.lock python3 scripts/maintenance/voice_regression_probe.py`
   needs ≥2G free; said-vs-did must not regress.

## Risks & rollback

- FA stays off — the earlier "reason unrecorded" was wrong: the #810 sync note
  records that **FA on crashes with MTP** on this build. Do not flip it while
  `--spec-type draft-mtp` is present.
- Rollback = restore previous unit (git), daemon-reload, restart. All changes
  are serving-config only; the model rock is untouched.

## Not chosen

- TensorRT-LLM on Orin: frozen at v0.12.0-jetson, mainline unsupported — dead end.
- ~~`--swa-full`~~: was rejected here as defeating the SWA memory savings (E2B figure). **Adopted 2026-10-04** on the E4B at ctx 8192 (≈ +150 MiB; see the changes table).
- `--slot-save-path`: viable later for persona snapshots to NVMe if 2 slots prove insufficient.
