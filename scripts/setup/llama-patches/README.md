# llama.cpp patches for the brain build

Status: **design + lab only.** The live brain is untouched. Nothing here is applied until the
operator runs the brain-window gate below.

## b13004-swa-full-state.patch

llama.cpp b13004 (commit a105b19). The live brain runs Gemma 4 E4B with `--swa-full --parallel 1 --cache-ram 512`.

### The problem

1. `--swa-full` sizes the SWA KV cache like the full cache (`src/llama-kv-cache-iswa.cpp:76-80`, `size_swa = size_base`).
2. When a slot's state is parked in the host prompt cache (`--cache-ram`), `llama_kv_cache::state_write`
   (`src/llama-kv-cache.cpp:2367`) drops every SWA-masked cell of the sequence
   (`is_masked_swa` check, `src/llama-kv-cache.cpp:2395-2402`). The saved SWA layers keep only the last ~512 positions.
3. After restore, `llama_memory_seq_pos_min` is about `end - 512`.
4. The server sets `n_swa = 0` under swa-full (`tools/server/server-context.cpp:1471`), so in
   `server_prompt::get_reuse` (`tools/server/server-slot-sched.cpp:13-48`) `pos_min_thold = pos_eval`.
   `pos_min >= pos_eval` and there are no checkpoints (swa-full makes none), so it returns `n_past = 0`.
5. Net effect: a restored prompt resumes only when the new prompt diverges inside its last ~512 tokens.
   Deeper divergence re-prefills the whole prompt (4.6-6.3k tokens, 7-9 s on the live box).

### The fix

A `keep_masked_swa` flag on `llama_kv_cache`, set by the iswa constructor when `swa_full` is true
(`kv_swa->set_keep_masked_swa(swa_full)`). `state_write` skips the `is_masked_swa` filter when it is set.
The state then holds every SWA cell, so `pos_min` after restore is 0 and the server reuses the prefix at any depth.
Without `--swa-full` nothing changes.

Restore side (`state_read_meta`, `src/llama-kv-cache.cpp:2651`): it reads `cell_count` cells and places them with
`find_slot`. The only guard is `cell_count > cells.size()`; under swa-full the SWA cache has `size_base` cells, so
reading more SWA cells than `n_swa` is fine. No change needed on the read side.

### Things checked

- `find_slot` (`src/llama-kv-cache.cpp:1060-1125`) may reuse a SWA-masked cell during normal decoding. It scans from
  `head_cur`, which only moves forward until the ring wraps, and a full-size SWA cache has empty cells first. So masked
  cells survive until the slot's context wraps (not reachable inside one 8192 context). A prompt that has been
  truncated by a partial `seq_rm` simply frees cells again. The lab result below confirms it empirically.
- `llama-memory-hybrid-iswa.cpp` builds a `llama_kv_cache_iswa` (`mem_attn`, line 34), so it gets the fix through the
  constructor. Not used by Gemma 4.
- `llama-kv-cache-dsa-iswa.cpp` builds its own `kv_swa` (DeepSeek-style sparse attention). Not patched: not a model we run.
- The live brain also loads an MTP draft model with its own context. Whether the draft context's state travels with the
  saved prompt, and whether it is affected, is to be confirmed in the brain window (compare outputs, see gate below).

### Memory arithmetic (Gemma 4 E4B, q8_0 K and V = 1.0625 B/element)

From the GGUF: 42 blocks, 18 shared-KV layers, so 24 layers own KV; pattern 5 SWA : 1 global gives 20 SWA + 4 global
layers. `head_count_kv` 2. Global layers: key/value length 512. SWA layers: `key_length_swa`/`value_length_swa` 256.

| piece | per token |
|---|---|
| 4 global layers: 2 heads x (512 K + 512 V) x 1.0625 B x 4 | 8,704 B |
| 20 SWA layers: 2 heads x (256 K + 256 V) x 1.0625 B x 20 | 21,760 B |
| full state | 30,464 B (about 30.4 KB) |

Saved entry size, stock (SWA truncated to 512) vs patched:

| prompt tokens | stock | patched |
|---|---|---|
| 4,600 | 48.7 MiB | 133.6 MiB |
| 6,300 | 62.8 MiB | 183 MiB |

Roughly 2.7-2.9x per entry. At `--cache-ram 512` the patched build holds about 3-4 entries of that size; 768 holds
about 5, 1024 about 7 (it was 1024 until 2026-11-08). Suggested start: `--cache-ram 768`, then watch `MemAvailable` over 24 h.

### Lab result (CPU build, gemma3 270M iswa, `--swa-full --parallel 1 --cache-ram 256 --ctx-size 8192`, 2026-12-05)

Prompt A = 4070 tokens. A is parked in the host cache by four unrelated prompts, then B is sent.

| case | build | prompt_n | cache_n | prompt ms | text vs cold server |
|---|---|---|---|---|---|
| deep (diverges 1000 tokens before A's end) | stock behaviour | 3082 | 0 | 11509 | identical |
| deep | patched | 11 | 3071 | 119 | identical |
| shallow (200 tokens before A's end) | stock behaviour | 11 | 3871 | 111 | identical |
| shallow | patched | 11 | 3871 | 132 | identical |

Saved entry for A (4074 tokens): 19.5 MiB stock behaviour, 71.7 MiB patched.
"Stock behaviour" is the same binary with `LLAMA_SWA_FULL_STATE=0`, a switch that exists only in the lab build and is not part of the patch.

## Build (never in the live tree)

`apply_and_build.sh` copies the source into a NEW directory, applies the patch, builds only `llama-server` with
`nice -n 19 -j1`, and waits/pauses while a voice landing is pending or `MemAvailable` < 1.5 GB. It refuses to run
with the live tree as target.

```bash
# CPU lab build (what the lab used)
scripts/setup/llama-patches/apply_and_build.sh --dest ~/llama.cpp-b13004-swafix
# Jetson CUDA build, same flags as the live brain (GGML_CUDA=ON, CUDA_ARCHITECTURES=87, FA=ON, GRAPHS=ON, NATIVE=ON, Release)
scripts/setup/llama-patches/apply_and_build.sh --cuda --dest ~/llama.cpp-b13004-swafix
#   -> ~/llama.cpp-b13004-swafix/build-jetson/bin/llama-server
```

## Lab

`scripts/perf/swa_full_state_lab.py` starts a scratch CPU llama-server on loopback (default port 18093) with a small iswa
model, parks prompt A in the host cache, then sends a deep-divergence B (1000 tokens before A's end, past the 512
window) and a shallow control. It prints `prompt_n` / `cache_n`, the logged state sizes, and checks B's text is byte
identical to a cold server's. Results for this change are in the PR description.

Run it through the night-window guard and the harness / brain-window locks (`scripts/AGENTS.md`: nothing that loads a model
runs during the night window or a landing; `night_busy.sh test` exits 0 when work must pause). Each correctness control
starts a fresh server, so the "cold" reference is cold.

```bash
ZOE_PERF=1 flock -w 3600 /tmp/zoe-voice-harness.lock flock -s -w 3600 /tmp/zoe-brain-window.lock \
  bash -c 'scripts/landing/night_busy.sh test && { echo "night window or backup running: pause"; exit 1; }
    exec python3 scripts/perf/swa_full_state_lab.py --server ~/llama.cpp-b13004-swafix/build-cpu/bin/llama-server \
      --model ~/models/functiongemma-router/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf --label patched'
```

## Brain-window gate (operator)

Only in a brain window. Stock b13004 stays on disk untouched, so rollback is a one-line removal.

```bash
# 0. before the window: build the CUDA binary into the NEW dir (see above), then save a baseline
scripts/setup/llama-patches/apply_and_build.sh --cuda --dest ~/llama.cpp-b13004-swafix
journalctl --user -u llama-server --since -24h | grep -c 'selected slot by LRU'   # baseline counts

# 1. take the window lock
exec 9>/tmp/zoe-brain-window.lock && flock -n 9 || { echo "window busy"; exit 1; }

# 2. drop-in: new binary + new library dir + bigger host cache
mkdir -p ~/.config/systemd/user/llama-server.service.d
cat > ~/.config/systemd/user/llama-server.service.d/swa-full-state.conf <<'EOF'
[Service]
Environment=LD_LIBRARY_PATH=%h/llama.cpp-b13004-swafix/build-jetson/bin
ExecStart=
ExecStart=%h/llama.cpp-b13004-swafix/build-jetson/bin/llama-server \
  --model %h/models/gemma4-e4b-qat/gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf \
  --model-draft %h/models/gemma4-e4b-qat/mtp-gemma-4-E4B-it.gguf \
  --spec-type draft-mtp --spec-draft-n-max 4 --spec-draft-p-min 0.6 --spec-draft-ngl 99 \
  --host 127.0.0.1 --port 11434 --ctx-size 8192 --parallel 1 \
  --cache-type-k q8_0 --cache-type-v q8_0 --cache-ram 768 \
  --n-gpu-layers 99 --cont-batching --fit off --flash-attn on \
  --temp 0.7 --top-k 64 --top-p 0.95 --jinja --reasoning off \
  --load-mode mmap+mlock --swa-full --metrics
EOF
# (keep this ExecStart identical to the unit's current one except binary path and --cache-ram)
systemctl --user daemon-reload
systemctl --user restart llama-server
curl -sf http://127.0.0.1:11434/health

# 3. measure
#   a) voice replay gate: PASS required (compares against the saved baseline; reads status from the results file)
python3 scripts/maintenance/voice_regression_probe.py
python3 -c "import json,os;print(json.load(open(os.path.expanduser('~/.cache/zoe/voice_regression_last.json')))['status'])"
#   b) byte-identical outputs vs the stock build on a fixed prompt set at temperature 0
#      (run the set against stock first, save; run again on the patched build; diff). prompts.txt = one prompt per line.
run_set() { while IFS= read -r p; do
    jq -n --arg p "$p" '{prompt:$p,n_predict:48,temperature:0,seed:1,cache_prompt:false}' \
      | curl -sf http://127.0.0.1:11434/completion -d @- | jq -r .content; done < prompts.txt; }
run_set > out-stock.txt      # before step 2 (stock build still serving)
run_set > out-patched.txt    # after step 2 (patched build serving)
diff out-stock.txt out-patched.txt && echo IDENTICAL
#   c) after 24 h: RSS and MemAvailable
systemctl --user show llama-server -p MainPID | cut -d= -f2 | xargs -I{} grep VmRSS /proc/{}/status
grep MemAvailable /proc/meminfo
#   d) live metric: count of FLUE_PROMPT_CACHE first_cache_n=0 on voice-panel turns (should fall)
#   e) journal: 'prompt eval' token counts right after 'selected slot by LRU' (should be small, not the full prompt)
journalctl --user -u llama-server --since -24h | grep -A3 'selected slot by LRU' | grep 'prompt eval'

# 4. success: release the window (close fd 9) and keep the drop-in.
exec 9>&-
```

Rollback (instead of step 4, only on a failed step; never after a pass):

```bash
rm ~/.config/systemd/user/llama-server.service.d/swa-full-state.conf
systemctl --user daemon-reload && systemctl --user restart llama-server
exec 9>&-
```

Pass bar: replay PASS, outputs byte-identical to stock, `MemAvailable` stays healthy over 24 h, and the
`first_cache_n=0` count on voice-panel turns drops.
