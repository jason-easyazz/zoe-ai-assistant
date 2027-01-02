#!/usr/bin/env python3
"""The 12B NIGHT WINDOW: Zoe sleeps for about an hour, a bigger model does the night's thinking, everything is put back.

    night_window.sh --dry-run     the arithmetic for every lever combination, which fits TODAY, the generated 12B command, the plan. Changes nothing.
    night_window.sh               the window (timer 02:00: pre-sleep ~20 min, then Zoe sleeps ~02:20; hard cap 95 min, ends before 03:55)
    night_window.sh --trial       load the 12B only, score the reflection cells (K1-K5) on it and on the 4B at 32k, restore. Manual, about 25 min.
    night_window.sh --cells-only  load the 12B, one speed probe, score the night mind's OWN cells (K1-K12 via zoe-night-mind.py --cells) on it, restore. No ZMA-arm pass, no 4B phase. Manual, about 25 min.
    night_window.sh --rehearse-after the stages that follow the wake (voice replay, Serena restart, off-box copy, restore drill), awake, by hand; stops no household service
    night_window.sh --restore-only   put everything back (idempotent; reads the marker file the window leaves while it is open)
    night_window.sh --speed-sweep    the 12B SPEED SWEEP: one 12B per config (build, load mode, offload, quant, KV, batch, threads) with a fixed speed probe each, one restore at the end

What a window does (and ALWAYS undoes, on every exit path):

    preflight   refuse: the brain-window lock is held (a landing, the samantha bar, the bake-off), outside the night hours, a nightly timer job is
                running (training / backup / memory export / dreaming), the panel had a voice turn in the last 10 min, the window would overlap the
                04:10-04:52 voice gate, fragmented RAM without passwordless sudo, or even the optimistic RAM prediction cannot fit the smallest 12B
    sleep       stop zoe-data, the router, Kokoro, then the 4B brain (the marker file lists each BEFORE it is stopped); wait for the processes to be
                gone; compact physical memory (sudo -n) and log /proc/buddyinfo
    choose      MEASURE MemAvailable now; pick the best lever set that fits by arithmetic (QAT q4_0 file > Q4_K_M, ctx 32768 > 16384 > 8192, KV q8_0 > q4_0);
                nothing fits -> REFUSE, put everything back (one to two minutes of silence), exit 2
    load        the 12B from the PARKED deep-brain unit's ExecStart text (read, never edited), levers applied, port 11500, health polled, MemAvailable
                >= 1,200 MB required once loaded, one speed probe (prefill / decode tok/s)
    jobs        nightly digest (the body of zoe-data's 03:00 loop), zoe-nightly-dreaming, the night-mind pass: each with a timeout, wall time, model
                tokens (llama-server /metrics) and the MemAvailable low; a job that fails here runs again on the live 4B after the restore
    wake        stop the 12B, compact, start the 4B, Kokoro, the router, zoe-data IN THAT ORDER, polling each one's /health (a retry, then LOUD:
                an ALARM file, exit 4); then the weekly index-compaction trigger (it needs zoe-data) and the 4B fallbacks
    report      ~/.zoe/night-reports/<date>.md and .json

Every external action goes through ``Host`` (the bake-off's seam): the tests replace it with a double and run the REAL step logic.
docs/knowledge/night-window.md is the operator's page.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Optional

REPO = Path(__file__).resolve().parents[2]
#: seconds a killed job gets after SIGKILL (and, by default, after SIGTERM) before the runner stops waiting for it
KILL_GRACE_S = 15.0
#: SIGTERM grace for ``router_finish``: its handler turns the signal into a SystemExit that unwinds ``deploy()``'s rollback, which waits up to 120 s for the sidecar to answer (router_selftrain.py
#: ``deploy``) plus the unit stop/start around it - so 150 s (120 + 30). A job still alive then is SIGKILLed and ``recover_router`` finishes the rollback from the on-disk deploy marker.
ROUTER_FINISH_GRACE_S = 150.0
sys.path.insert(0, str(REPO / "scripts" / "perf"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from zmb import bakeoff as bk  # noqa: E402 - the bake-off's Host seam, lock, compaction, buddyinfo, clone generators
import speed_sweep as ss  # noqa: E402 - the speed sweep's pure pieces (grid, probes, parsers, winner, table)
from zmb import cells_budget as cb  # noqa: E402 - what the night-mind cells cost at a measured speed, and how many fit in the time left (also the CLI's --cell-budget)
import night_llm_proxy as nlp  # noqa: E402 - the night LLM proxy (thinking room, content-only replies, one retry): started only by a profile that names one

Refused, Aborted, Result = bk.Refused, bk.Aborted, bk.Result
EXIT_OK, EXIT_REFUSED, EXIT_ABORTED, EXIT_RESTORE_FAILED = bk.EXIT_OK, bk.EXIT_REFUSED, bk.EXIT_ABORTED, bk.EXIT_RESTORE_FAILED
EXIT_JOBS_FAILED = 5          # the box is back and healthy, but a night job did not finish anywhere (its 4B fallback included)
BUDGET_MARGIN_S = 60.0        # a budgeted job (``JobSpec.budget_flag``) plans to finish this long before the window would kill it (startup, the DB pool, the store)

HOME = os.environ.get("HOME", "/home/zoe")
MIB = 1024 * 1024
#: the cold-start page-cache drop loop (see ``cold_start_guard``); the tracked llama-server drop-in wires the same script as ExecStartPre
COLD_START_HELPER = REPO / "scripts" / "maintenance" / "brain_cold_start.sh"

# ── the units, in the order they sleep and wake ──────────────────────────────

BRAIN, KOKORO, ROUTER, ZOE_DATA = "llama-server.service", "kokoro-tts.service", "functiongemma-router.service", "zoe-data.service"
#: stop order: the consumers first, the brain last. RESTORE_ORDER is the owner's order: brain first, then Kokoro, router, zoe-data.
STOP_ORDER = (ZOE_DATA, ROUTER, KOKORO, BRAIN)
RESTORE_ORDER = (BRAIN, KOKORO, ROUTER, ZOE_DATA)
#: transient units this tool starts (systemd-run --user); the 12B and the 4B-at-32k both take port 11500, never together
NIGHT_UNITS = {"llm": "zoe-night-12b.service", "clone4": "zoe-night-4b32k.service", "shim": "zoe-night-embed.service"}


def _json_objects(text: str):
    """Every JSON object in ``text``, whether it sits on one line or is indented across many (a log mixes stderr lines with the CLI's stdout object)."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            v, end = dec.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(v, dict):
            yield v
        i = text.find("{", end)


def _json(text: str) -> dict:
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


@dataclasses.dataclass(frozen=True)
class Res:
    """The result of ONE external call made through ``NightWindow.attempt``: it never raises, a failure is a value (``ok`` False, ``error`` says what)."""
    ok: bool
    value: Any = None
    error: str = ""


@dataclasses.dataclass(frozen=True)
class UnitSpec:
    """How to know a unit is REALLY back: its /health answer, never ``systemctl is-active`` (it lies while a model is still loading)."""
    unit: str
    url: str
    ok: Callable[[str], bool]
    wait_s: float
    what: str
    #: how many start tries before the unit is reported NOT HEALTHY (the first is ``start``, the rest ``restart``)
    attempts: int = 2
    #: seconds to wait before try 2, 3, ... (the last value repeats); lets freed GPU/NvMap memory settle
    backoff_s: "tuple[float, ...]" = ()
    #: compact RAM (page cache + ``compact_memory``) before EVERY try. The router is CPU-only (``--n-gpu-layers 0``) yet still calls
    #: ``cudaMemGetInfo``, which needs one NvMap handle: on fragmented RAM that dies "NvMapMemAllocInternalTagged error 12" -> CUDA OOM -> SEGV/ABRT
    #: in about 1 s (2026-11-06: three restores x 2 tries, 40 min, all the same crash; the cold start of a router that CAN start is seconds).
    compact: bool = False
    #: total seconds this unit's tries may spend (0 = no budget): no new try starts once it is spent, so a stuck unit cannot eat the restore reserve the units behind it need
    budget_s: float = 0.0


def _status_ok(text: str) -> bool:
    return _json(text).get("status") == "ok"


def _kokoro_ok(text: str) -> bool:
    d = _json(text)
    return d.get("pipeline_loaded") is True and d.get("device") == "cuda"     # a CPU Kokoro "works" and chops every reply (voice-pipeline.md)


HEALTH = {
    BRAIN: UnitSpec(BRAIN, "http://127.0.0.1:11434/health", _status_ok, 240.0, "the 4B brain"),
    KOKORO: UnitSpec(KOKORO, "http://127.0.0.1:10201/health", _kokoro_ok, 240.0, "Kokoro (pipeline_loaded, device cuda)"),
    ROUTER: UnitSpec(ROUTER, "http://127.0.0.1:11436/health", _status_ok, 90.0, "the FunctionGemma router", attempts=4, backoff_s=(10.0, 20.0, 40.0), compact=True, budget_s=420.0),
    ZOE_DATA: UnitSpec(ZOE_DATA, "http://127.0.0.1:8000/health", _status_ok, 240.0, "zoe-data"),
}


# ── the arithmetic (pure) ────────────────────────────────────────────────────

#: the 12B's KV cache (reduced-SWA): bytes per element by cache type (llama.cpp block formats: q8_0 34 B / 32, q4_0 18 B / 32), elements per token
#: of the global layers and the constant sliding-window part (measured from the GGUF header by the bake-off coordinator, 2026-10-07)
KV_BYTES_PER_ELEM = {"f16": 2.0, "q8_0": 1.0625, "q4_0": 0.5625}
KV_GLOBAL_ELEMS_PER_TOKEN, KV_SWA_ELEMS = 8 * 1024, 189_000_000
COMPUTE_MIB = 600.0                      # compute buffers (the bake-off's figure; the first window measures the real one)
#: the share of a stopped unit's PSS that the dry run counts as freed. 0.8, not 1.0: run 2 measured less headroom after the 4B + Kokoro stopped than their RSS suggests.
#: ONLY the dry run and the refuse-before-stopping check use a prediction; the choice of lever set is made on the MEASURED MemAvailable after the stops.
FREED_FACTOR = 0.8
#: the llama.cpp build the speed sweep's winner ran on (the live 4B's build; the parked unit points at the older b9733)
WINNER_BINARY = f"{HOME}/llama.cpp-b11194/build-jetson/bin/llama-server"
#: the build a non-default profile needs (``--reasoning``, ``--n-cpu-moe``), confirmed from the binary itself before anything stops. ``llama-server --version`` prints
#: (to stderr, measured on the box's b11194 binary 2026-12-13) ``version: 0.5.0-dev (build 11194, commit <hash>)``; it loads no model.
REQUIRED_BUILD = 11194
BUILD_RE = re.compile(r"^version: \S+ \(build (\d+), commit ", re.M)
BUILD_CHECK_TIMEOUT_S = 5.0
MODEL_FILES = {"qat": "models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf", "q4km": "models/gemma4-12b/gemma-4-12B-it-Q4_K_M.gguf"}
CTX_OPTIONS = (32768, 16384, 8192)


@dataclasses.dataclass(frozen=True)
class NightProfile:
    """A NAMED night model (``--night-profile``, from ZOE_NIGHT_MODEL_PROFILE via the unit). ``12b`` is EVERY default (the lever choice over ``MODEL_FILES``, the unit's --ngl,
    no proxy): its command and job env are byte-identical to the code before profiles existed. Any other profile is a FIXED bundle: model file, GPU layers, context and KV,
    the MoE expert split, extra server args and the ``night_llm_proxy`` profile (which sets the jobs' timeout scale)."""
    name: str
    model_file: str = ""                 # relative to HOME; "" = the 12B's own lever choice
    ngl: "Optional[int]" = None          # None = NightCfg.ngl (the unit's --ngl)
    ctx: int = 0
    kv: str = ""
    n_cpu_moe: "Optional[int]" = None    # ``--n-cpu-moe N``: the experts of layers < N stay mmap'd on the CPU (mmap load mode, a load-time MemoryHigh ceiling, lifted once healthy)
    server_args: tuple = ()              # (flag, value) set or replaced LAST on the llama-server command
    proxy: str = ""                      # a ``night_llm_proxy.PROFILES`` key; "" = no proxy (the jobs talk to the server directly)
    job_thinking: tuple = ()             # ((job, "on" | "off" | "weekly"), ...) through the proxy; an unlisted job keeps the proxy's default (on). "weekly" = on only on the
                                         # night dreaming runs its weekly phases (``dreaming_weekly_night``), off otherwise
    job_order: tuple = ()                # the order the jobs run in (unlisted ones after, in the unit's order); () = the unit's order
    retry_cpu_moe_step: int = 0          # the LAST load attempt raises --n-cpu-moe by this (more experts on the CPU) instead of dropping GPU layers; 0 = drop GPU layers
    scale_caps: bool = False             # the job wall caps and struggle's bounds x ``cap_speed_factor``, the measured rates exported to the jobs, ``--think-tokens`` passed
                                         # (``scale_jobs``); False = the caps exactly as written (the 12b)

    def timeout_scale(self) -> float:
        """The factor the proxy adds to every job's model-call timeout (1.0 without a proxy)."""
        return nlp.timeout_scale(nlp.PROFILES[self.proxy]) if self.proxy else 1.0

    def thinks(self, job: str, now: float) -> bool:
        """Does ``job`` think tonight (``now`` = epoch seconds)? Only meaningful behind a proxy (the 12b's server runs ``--reasoning off``)."""
        mode = dict(self.job_thinking).get(job, "on")
        return mode == "on" or (mode == "weekly" and dreaming_weekly_night(now))

    def ordered(self, jobs: "list[Any]") -> "list[Any]":
        """``jobs`` (each with a ``name``) in this profile's order; the same list, untouched, for a profile with no order of its own (the 12b)."""
        if not self.job_order:
            return jobs
        rank = {n: i for i, n in enumerate(self.job_order)}
        return sorted(jobs, key=lambda j: rank.get(j.name, len(rank)))


#: dreaming's weekly night: the household-local date this many hours back is a Sunday (``memory_digest.run_dreaming_cycle``'s ``is_sunday``; a parity test drives both)
DREAMING_WEEKLY_BACK_H = 6


def dreaming_weekly_night(now: float) -> bool:
    """Does dreaming run its weekly phases at ``now`` (epoch seconds)? The SAME zone helper dreaming calls (``time_utils.today_for_zoe_tz``: ``ZOE_TIMEZONE``,
    which the jobs inherit from the window's env, else its default) on the instant ``DREAMING_WEEKLY_BACK_H`` hours back. Only the 26B's thinking choice reads it."""
    zd = str(REPO / "services" / "zoe-data")
    sys.path.insert(0, zd)
    try:
        from time_utils import today_for_zoe_tz
    finally:
        sys.path.remove(zd)
    return today_for_zoe_tz(dt.datetime.fromtimestamp(now, dt.timezone.utc) - dt.timedelta(hours=DREAMING_WEEKLY_BACK_H)).weekday() == 6


def job_thinking(rec: "dict[str, Any]", before: "Optional[dict]", after: "Optional[dict]") -> str:
    """Did a started job's model calls think: ``on``, ``off`` or ``no model calls``. Behind the proxy, from its counts over the job (a request's own thinking-off
    shows as off); without one (the 12b, which serves ``--reasoning off``), from the model's own prompt-token count over the job."""
    if before is None or after is None:
        tp = rec.get("tokens_prompt")
        if tp is None:                    # no metrics over the job (killed before a snapshot, or the model's /metrics did not answer): not evidence of no calls
            return "unknown (no model metrics)"
        return "off" if tp > 0 else "no model calls"
    d = {k: int(after.get(k) or 0) - int(before.get(k) or 0) for k in ("think_added", "think_job_off", "think_kept_off")}
    return "on" if d["think_added"] else "off" if d["think_job_off"] or d["think_kept_off"] else "no model calls"


DEFAULT_NIGHT_PROFILE = "12b"
NIGHT_PROFILES = {
    "12b": NightProfile("12b"),
    # The lab-measured tuned 26B (2026-12): Gemma 4 26B-A4B QAT UD-Q4_K_XL, every layer on the GPU with the experts of the first 25 layers on the CPU, 8k context,
    # thinking on with a 768-token budget (the server default; the proxy sends the same budget per request as ``thinking_budget_tokens``, the key llama.cpp honours).
    "26b-tuned": NightProfile("26b-tuned", model_file="models/gemma4-26b-night/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf", ngl=99, ctx=8192, kv="q8_0", n_cpu_moe=25,
                              server_args=(("--reasoning", "on"), ("--reasoning-budget", str(nlp.PROFILES["26b-tuned"]["think_budget"]))), proxy="26b-tuned",
                              # thinking (budget 768, the ceiling: 1,536 scored worse) only where the bench shows a gain; ~9x slower per call. The clean read turns it off itself.
                              job_thinking=(("night_mind", "on"), ("self_review", "on"), ("dreaming", "weekly"), ("digest", "off")),
                              # the jobs with NO fallback (night mind, self-review) before dreaming, which the 4B re-runs after the restore; the digest stays first (dreaming
                              # consolidates the facts it extracts) and the day review last (it takes whatever time is left)
                              job_order=("digest", "extract_prepass", "night_mind", "self_review", "struggle_proposals", "dreaming", "omi_cleanread", "omi_day_review"),
                              retry_cpu_moe_step=5,            # 25 -> 30: every expert layer on the CPU (loaded in the 12-08 lab windows); --ngl 99 -> 93 was a no-op
                              scale_caps=True),                # slower than the 12B the caps were sized on, and thinking: the caps follow its measured speed
}
#: GGML tensor type id -> (elements per block, bytes per block): gguf-py ``GGMLQuantizationType`` / ``GGML_QUANT_SIZES`` (llama.cpp gguf-py/gguf/constants.py, QK_K = 256).
#: A tensor's bytes = elements / block x bytes per block (ggml_nbytes); an id not listed here is a file this probe cannot vouch for, so it is malformed.
GGML_TYPE_SIZES = {0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20), 6: (32, 22), 7: (32, 24), 8: (32, 34), 9: (32, 36), 10: (256, 84), 11: (256, 110),
                   12: (256, 144), 13: (256, 176), 14: (256, 210), 15: (256, 292), 16: (256, 66), 17: (256, 74), 18: (256, 98), 19: (256, 50), 20: (32, 18),
                   21: (256, 110), 22: (256, 82), 23: (256, 136), 24: (1, 1), 25: (1, 2), 26: (1, 4), 27: (1, 8), 28: (1, 8), 29: (256, 56), 30: (1, 2),
                   34: (256, 54), 35: (256, 66), 39: (32, 17), 40: (64, 36), 41: (128, 18), 42: (64, 18), 43: (1, 1)}
#: ggml's dimension limit (``GGML_MAX_DIMS``, ggml/include/ggml.h in the opensrc llama.cpp 0.19.0 tree; gguf.cpp refuses more). A tensor with 0 dims (an empty
#: shape: ``math.prod(()) == 1``, the row check skipped) is refused here too: no model tensor is a scalar.
GGML_MAX_DIMS = 4
#: the longest key or tensor name the probe reads (ggml's tensor names are under 64 bytes; GGUF keys are short): a guard against a lying length, not a style rule
MAX_GGUF_NAME = 65536
#: llama.cpp's expert-tensor pattern (``LLM_FFN_EXPS_REGEX``, common/common.h, b11194) and a tensor's layer (``blk.<i>.``)
EXPERT_TENSOR_RE = re.compile(r"\.ffn_(up|down|gate|gate_up)_(ch|)exps")
LAYER_RE = re.compile(r"blk\.(\d+)\.")


def gguf_resident_split(path: str, n_cpu_moe: int) -> "dict[str, int]":
    """Bytes of a GGUF's tensor data that stay RESIDENT with ``--n-cpu-moe N`` (everything but the experts of layers < N, which stay mmap'd page cache the kernel can drop)
    and the CPU-side experts. Reads ONLY the header and the tensor table; a tensor's size is the gap to the next offset. Raises ValueError (OSError when unreadable) on
    anything malformed: a non-GGUF v2/v3, a short read, an alignment that is not a power of two up to 1 MiB, a count or a length the file cannot hold,
    a key or name over 64 KiB, two tensors with one name, dims outside 1..GGML_MAX_DIMS, an offset outside the data section, a zero dimension, two tensors at one offset, a tensor type llama.cpp does not know, a row that is not whole blocks, a tensor whose dims x type need more bytes than its gap
    (a duplicate offset, an overlap, an undersized gap), no tensors, no resident bytes, or tensor data under a quarter of the file."""
    import struct
    scalar = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    total = os.path.getsize(path)
    with open(path, "rb") as f:
        def u(fmt: str) -> int:
            raw = f.read(struct.calcsize(fmt))
            if len(raw) != struct.calcsize(fmt):
                raise ValueError(f"{path}: the GGUF header ends early")
            return struct.unpack("<" + fmt, raw)[0]

        def n_of(what: str) -> int:              # a count or length read from the file: never more than the file could hold (one byte each)
            n = u("Q")
            if n > total:
                raise ValueError(f"{path}: {what} {n} is larger than the file")
            return n

        def text() -> str:                       # a key or a tensor name: never more than MAX_GGUF_NAME bytes (a lying length must not read GBs into memory)
            n = n_of("a string length")
            if n > MAX_GGUF_NAME:
                raise ValueError(f"{path}: a {n}-byte key or tensor name")
            raw = f.read(n)
            if len(raw) != n:
                raise ValueError(f"{path}: the GGUF header ends early")
            return raw.decode("utf-8", "replace")

        def skip(vtype: int) -> None:
            if vtype in scalar:
                f.seek(scalar[vtype], 1)
            elif vtype == 8:
                f.seek(n_of("a string length"), 1)
            elif vtype == 9:
                itype, n = u("I"), n_of("an array length")
                if itype in scalar:
                    f.seek(scalar[itype] * n, 1)
                else:
                    for _ in range(n):
                        skip(itype)
            else:
                raise ValueError(f"unknown GGUF value type {vtype}")

        if f.read(4) != b"GGUF" or u("I") not in (2, 3):
            raise ValueError(f"{path} is not a GGUF v2/v3 file")
        n_tensors, n_kv = n_of("the tensor count"), n_of("the key count")
        align = 32
        for _ in range(n_kv):
            key, vtype = text(), u("I")
            if key == "general.alignment" and vtype == 4:
                align = u("I")
                if not 0 < align <= 1 << 20 or align & (align - 1):
                    raise ValueError(f"{path}: general.alignment {align} is not a power of two up to 1 MiB")
            else:
                skip(vtype)
        infos, names = [], set()
        for _ in range(n_tensors):
            name = text()
            if name in names:
                raise ValueError(f"{path}: two tensors named alike")             # llama.cpp refuses a duplicate name (gguf.cpp)
            names.add(name)
            dims = u("I")
            if not 1 <= dims <= GGML_MAX_DIMS:
                raise ValueError(f"{path}: a tensor with {dims} dimensions")
            shape = [u("Q") for _ in range(dims)]
            ttype = u("I")
            if ttype not in GGML_TYPE_SIZES:
                raise ValueError(f"{path}: a tensor of unknown type {ttype}")
            blck, tsize = GGML_TYPE_SIZES[ttype]
            if shape and shape[0] % blck:
                raise ValueError(f"{path}: a tensor row of {shape[0]} is not a whole number of {blck}-element blocks")
            elems = math.prod(shape)
            if elems <= 0:                      # a zero dimension: a tensor of 0 bytes would let a duplicate offset past the size check below
                raise ValueError(f"{path}: a tensor with a zero dimension")
            if elems // blck * tsize > total:
                raise ValueError(f"{path}: a tensor larger than the file")
            infos.append((u("Q"), elems // blck * tsize, name))
        data = -(-f.tell() // align) * align
    infos.sort()
    if data > total or any(off > total - data for off, _, _ in infos):
        raise ValueError(f"{path}: a tensor offset lies outside the data section")
    out = {"total": total, "experts_cpu": 0, "resident": 0}
    if any(infos[i + 1][0] <= infos[i][0] for i in range(len(infos) - 1)):
        raise ValueError(f"{path}: two tensors share an offset")       # offsets STRICTLY increase, whatever the tensors' sizes
    for i, (off, nbytes, name) in enumerate(infos):
        size = (infos[i + 1][0] if i + 1 < len(infos) else total - data) - off
        if size < nbytes:       # a duplicate offset (gap 0), an overlap, or a gap (or the file's end) too small for the tensor's own dims x type
            raise ValueError(f"{path}: a tensor's {nbytes} bytes do not fit the {size} bytes before the next one")
        layer = LAYER_RE.search(name)
        cpu = bool(EXPERT_TENSOR_RE.search(name)) and layer is not None and int(layer.group(1)) < n_cpu_moe     # an expert not attributable to a layer is counted resident
        out["experts_cpu" if cpu else "resident"] += size
    # Plausibility: a model file IS its tensor data. No tensors, no bytes, a resident part of 0 (the arithmetic would call any box big enough), or tensor data under a
    # quarter of the file is a malformed header, never a usable model (review on #2919: a padded header with zero tensors read as resident 0 and stopped the stack).
    if not infos or out["resident"] <= 0 or out["experts_cpu"] + out["resident"] < total // 4:
        raise ValueError(f"{path}: implausible tensor table ({len(infos)} tensors, {out['experts_cpu'] + out['resident']} of {total} bytes, {out['resident']} resident)")
    return out
KV_OPTIONS = ("q8_0", "q4_0")
#: preference: the QAT file first (it is TRAINED for q4_0 and is the smaller file; Q4_K_M is only offered by --model or when it is the only file on disk), then KV q8_0
#: (a q4_0 cache costs long-context accuracy; the jobs' prompts are 3-8k tokens, so 16k with q8_0 beats 32k with q4_0), then the larger context


@dataclasses.dataclass(frozen=True)
class Levers:
    model: str          # "qat" | "q4km"
    ctx: int
    kv: str             # "q8_0" | "q4_0"

    def label(self) -> str:
        return f"{self.model} ctx {self.ctx} KV {self.kv}"


def kv_mib(ctx: int, kv: str) -> float:
    return (KV_GLOBAL_ELEMS_PER_TOKEN * ctx + KV_SWA_ELEMS) * KV_BYTES_PER_ELEM[kv] / MIB


def lever_order(models: "tuple[str, ...]" = ("qat", "q4km")) -> "list[Levers]":
    return [Levers(m, c, k) for m in models for k in KV_OPTIONS for c in CTX_OPTIONS]


def need_mib(model_bytes: int, lv: Levers, floor_mib: float, job_reserve_mib: float = 0.0) -> "dict[str, float]":
    """MemAvailable (MiB) the box must show BEFORE the 12B starts: the model file (mlocked) + KV + compute + the floor that must remain once loaded,
    and (``need_jobs``) the resident size of the night job processes that run beside it."""
    model, kv = model_bytes / MIB, kv_mib(lv.ctx, lv.kv)
    load = model + kv + COMPUTE_MIB + floor_mib
    return {"model": model, "kv": kv, "compute": COMPUTE_MIB, "floor": floor_mib, "need_load": load, "job_reserve": job_reserve_mib,
            "need_jobs": load + job_reserve_mib, "need_cuda": model + kv + COMPUTE_MIB}


def evaluate(sizes: "dict[str, int]", avail_mib: float, floor_mib: float, job_reserve_mib: float, margin_mib: float = 0.0,
             models: "tuple[str, ...]" = ("qat", "q4km"), free_mib: "Optional[float]" = None) -> "list[dict[str, Any]]":
    """Every lever combination against ``avail_mib`` (MemAvailable): the table the dry run prints and the choice reads. ``free_mib`` (MemFree, measured after the stops
    and the compaction) is the OTHER half of the test: a Jetson's CUDA allocator takes the model, KV and compute buffers from FREE pages (June 2026: the 12B failed to
    load with 9.2 GB free and loaded at 10.7 GB free), not from page cache that MemAvailable counts; ``None`` = not measurable (the dry run's prediction)."""
    rows = []
    for lv in lever_order(models):
        if lv.model not in sizes:
            continue
        n = need_mib(sizes[lv.model], lv, floor_mib, job_reserve_mib)
        free_ok = True if free_mib is None else free_mib - n["need_cuda"] >= margin_mib
        rows.append({"levers": lv, **n, "avail": avail_mib, "free": free_mib, "margin_load": avail_mib - n["need_load"], "margin_jobs": avail_mib - n["need_jobs"],
                     "margin_free": None if free_mib is None else free_mib - n["need_cuda"],
                     "fits": avail_mib - n["need_jobs"] >= margin_mib and free_ok, "fits_load_only": avail_mib - n["need_load"] >= margin_mib and free_ok})
    return rows


def choose_levers(rows: "list[dict[str, Any]]", pin: "Optional[Levers]" = None, model: str = "auto", ctx: "Optional[int]" = None,
                  kv: "Optional[str]" = None) -> "Optional[dict[str, Any]]":
    """The first row (in preference order) that fits WITH the jobs beside it. ``model auto`` = the QAT file, falling to Q4_K_M only when the QAT file is
    missing (a bigger file never helps a box that is short of RAM). Pins (--model/--ctx/--kv) filter; a pinned set that does not fit is not substituted."""
    for r in rows:
        lv: Levers = r["levers"]
        if model == "auto" and lv.model != ("qat" if any(x["levers"].model == "qat" for x in rows) else "q4km"):
            continue
        if model in ("qat", "q4km") and lv.model != model:
            continue
        if (ctx and lv.ctx != ctx) or (kv and lv.kv != kv):
            continue
        if r["fits"]:
            return r
    return None


BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def write_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` so that a reader, a kill or a failed write never sees an empty or half-written file: write a temp file in the SAME directory, fsync it,
    then ``os.replace`` (atomic on one filesystem). On any failure the temp file is removed and the old file is left exactly as it was. The window's marker is the list of units
    a recovery still has to wake: ``Path.write_text`` truncates first, and an empty marker reads as "no marker"."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def proc_starttime(stat_text: str) -> "Optional[int]":
    """Field 22 of ``/proc/<pid>/stat`` (start time in clock ticks since boot): with the pid it names ONE process for the life of a boot. The command name (field 2) may contain
    spaces and brackets, so the fields are counted from the LAST ')'. None when the text is not a stat line."""
    try:
        return int(stat_text.rsplit(")", 1)[1].split()[19])
    except (IndexError, ValueError):
        return None


def high_order_mib(frag: "dict[int, int]", min_order: int = 9, page_kb: int = 4) -> float:
    """MiB held in FREE blocks of order >= ``min_order`` (order 9 = 2 MB) from /proc/buddyinfo. The 12B's one 6.6 GB CUDA buffer is built from big blocks on a Tegra: on 2026-10-09
    it failed three times with 12.7 GB of MemFree but only 6.1 GB in blocks of 2 MB and up (after the stops and one compaction)."""
    return sum(n * (page_kb << o) for o, n in frag.items() if o >= min_order) / 1024.0


NVMAP_FREE = "/sys/kernel/debug/nvmap/iovmm/free_size"


def parse_nvmap_free_mib(text: str) -> "Optional[float]":
    """``Max allocatable IOVMM memory: N bytes`` (NvMap's own answer to 'how big a CUDA buffer can I still get'), in MiB; None when unreadable."""
    m = re.search(r"Max allocatable IOVMM memory:\s*(\d+)\s*bytes", text or "")
    return int(m.group(1)) / MIB if m else None


def parse_pss_kb(text: str) -> float:
    m = re.search(r"^Pss:\s+(\d+)\s+kB", text or "", re.M)
    return float(m.group(1)) if m else 0.0


def predict_avail(avail_now: float, pss_mib: "dict[str, float]", stop: "tuple[str, ...]", factor: float = FREED_FACTOR) -> float:
    return avail_now + factor * sum(pss_mib.get(u, 0.0) for u in stop)


def parse_metrics(text: str) -> "dict[str, float]":
    """llama-server ``/metrics`` (Prometheus text): the four counters the job accounting reads."""
    out: "dict[str, float]" = {}
    for key in ("prompt_tokens_total", "tokens_predicted_total", "prompt_seconds_total", "tokens_predicted_seconds_total"):
        m = re.search(rf"^llamacpp:{key}\s+([0-9.eE+-]+)", text or "", re.M)
        if m:
            out[key] = float(m.group(1))
    return out


#: the jobs that exist to call the model. A clean exit with ZERO generated tokens from one of these is either "there was nothing to do" or "it silently did nothing": the window must
#: tell them apart, because both exit 0 in ~5 s (2026-10-25 and 10-27: four jobs "ok, 5.0 s, 0 tokens" - true, the household had no input, but indistinguishable from four broken jobs).
MODEL_JOBS = ("digest", "dreaming", "night_mind", "omi_day_review", "self_review")
#: a job status that is a success: ``ok`` (it worked) or ``idle`` (it positively reported there was no input - zero model calls is then the correct answer)
OK_JOB_STATUSES = ("ok", "idle")


def _last_json_line(text: str) -> "dict[str, Any]":
    for ln in reversed((text or "").splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            if isinstance(d, dict):
                return d
    return {}


def job_idle_evidence(name: str, text: str) -> str:
    """Why a model job's log POSITIVELY says it had nothing to do ('' = no such evidence: a silent no-op). Counts and verdicts only, read from the job's own log:

    * digest: its ``NIGHT_JOB digest {json}`` verdict is ``idle`` (no owned turn in the lookback) or ``all_skipped_insufficient_activity``;
    * night_mind: its summary JSON has members and EVERY one is ``skipped`` for ``quiet_day`` / ``opted_out`` (a ``load_error`` / ``error`` member is never idle), or ``nothing_to_do``;
    * omi_day_review: ``NIGHT_JOB omi_day_review status=nothing_to_do``;
    * self_review: ``NIGHT_JOB self_review status=nothing_to_do|flag_off``, or ``status=ok ... calls=0`` (nothing flagged, or only turns
      that are counted and never sent to the model);
    * dreaming: it finished (``Dreaming cycle complete``) and every ``OPEN_LOOPS`` line says ``status=no_messages``."""
    text = text or ""
    if name == "digest":
        m = re.search(r"^NIGHT_JOB digest (\{.*?\})(?: model=\S+)?\s*$", text, re.M)
        try:
            d = json.loads(m.group(1)) if m else {}
        except ValueError:
            d = {}
        if d.get("verdict") in ("idle", "all_skipped_insufficient_activity") and not d.get("errors") and not d.get("attempted"):
            return f"digest verdict {d['verdict']}"
    elif name == "night_mind":
        d = _last_json_line(text)
        members = d.get("members") if isinstance(d.get("members"), list) else []
        if d.get("status") == "nothing_to_do" and not members:
            return "no members to reflect on"
        if d.get("status") == "ok" and members and all(isinstance(mb, dict) and (mb.get("status") == "off" or (mb.get("status") == "skipped" and mb.get("skipped_reason") in ("quiet_day", "opted_out"))) for mb in members):
            return f"{len(members)} member(s), all skipped as a quiet day / opted out / mode off"
    elif name == "omi_day_review":
        d = re.search(r"^NIGHT_JOB omi_day_review status=ok days=(\d+) calls=0 stored=0 no_time=(\d+)(?: skipped=(\d+))?\s*$", text, re.M)
        if d and int(d.group(1)) > 0 and int(d.group(2)) + int(d.group(3) or 0) == int(d.group(1)):
            # the review PLANS inside its budget and filters its input: every day was either deferred for budget (no_time) or had nothing left to review (skipped: filtered out, busy,
            # deferred, erased) - no model call was due. An error / llm_unreachable day is in neither count, so it never lands here.
            return f"{d.group(2)} day(s) deferred for budget (no_time), {d.group(3) or 0} with nothing left to review after filtering"
        m = re.search(r"^NIGHT_JOB omi_day_review status=(nothing_to_do|flag_off|lane_day_only)\b", text, re.M)
        if m:         # flag_off (ZOE_OMI_DAY_REVIEW off - the default) and lane_day_only are the job's explicit opt-outs: a successful skip
            return {"nothing_to_do": "no pendant day to review", "flag_off": "flag_off: the day review is switched off", "lane_day_only": "lane_day_only: the review runs on the day lane"}[m.group(1)]
    elif name == "omi_cleanread":
        m = re.search(r"^NIGHT_JOB omi_cleanread status=(nothing_to_do|flag_off)\b", text, re.M)
        if m:
            return {"nothing_to_do": "no turn waiting to be cleaned", "flag_off": "flag_off: the clean read is switched off"}[m.group(1)]
    elif name == "self_review":
        m = re.search(r"^NIGHT_JOB self_review status=(nothing_to_do|flag_off)\b", text, re.M)
        if m:
            return {"nothing_to_do": "no household turn to review", "flag_off": "flag_off: the self-review is switched off"}[m.group(1)]
        d = re.search(r"^NIGHT_JOB self_review status=ok household=(\d+) flagged=(\d+) reviewed=0 no_time=(\d+) calls=0\s*$", text, re.M)
        if d:
            return f"{d.group(1)} household turn(s), {d.group(2)} flagged, no model call due ({d.group(3)} deferred for budget)"
    elif name == "dreaming":
        loops = re.findall(r"^OPEN_LOOPS .*?\bstatus=(\S+)", text, re.M)
        if loops and "Dreaming cycle complete" in text and "Dreaming cycle failed" not in text and all(st == "no_messages" for st in loops):
            return f"{len(loops)} member(s), no messages to read"
        if not loops and re.search(r"^DREAMING_USERS lookup=ok users=\d+\s*$", text, re.M) and re.search(r"^Dreaming cycle complete: 0 users processed\s*$", text, re.M) \
                and "Dreaming cycle failed" not in text:
            return "no users to dream for"       # POSITIVE signal: the runner printed `lookup=ok` itself. A failed lookup raises in the runner (exit 1); the service function's swallowed failure printed "0 users processed" with NO such line
    return ""


#: What a stage/job record means in the morning's words: exactly one of these. ``status`` (above) stays the window's own verdict - it drives the exit code and the headline - and this is
#: only how the report and the journal line SAY it, so a job that is switched off or had nothing to do never reads as work done.
JOB_OUTCOMES = ("ran", "idle", "off", "skipped", "failed")
#: the switch behind each job that has one (names only; never read here - the job reads its own flag and says ``status=flag_off`` / ``status=off``)
JOB_FLAGS = {"extract_prepass": "ZOE_NIGHT_EXTRACT", "struggle_proposals": "ZOE_STRUGGLE_PROPOSALS", "self_review": "ZOE_SELF_REVIEW", "omi_cleanread": "ZOE_OMI_CLEAN_READ",
             "omi_day_review": "ZOE_OMI_DAY_REVIEW", "omi_repass": "ZOE_OMI_NIGHT_REPASS"}
_FLAG_OFF_LINE = re.compile(r"^NIGHT_JOB \S+ (?:rc=\d+ )?status=(?:flag_off|off)\b")
_NOTHING_LINE = re.compile(r"^NIGHT_JOB \S+ (?:rc=\d+ )?status=(?:nothing_to_do|lane_day_only)\b")

_REPASS_IDLE_LINE = re.compile(r"^NIGHT_JOB omi_repass status=idle\b.*\bpending=0\b")


def job_outcome(rec: "dict[str, Any]") -> "tuple[str, str]":
    """``(outcome, reason)`` for one job / stage record, outcome in ``JOB_OUTCOMES``. Pure; reads only ``status`` and ``notes`` (the job's own NIGHT_JOB lines and the window's notes):

    * off     - the job ran clean or was skipped and says its switch is off (``status=flag_off`` / ``status=off``): the flag is named. (The router stages have no off record at
                all: with ZOE_ROUTER_SELFTRAIN off they are not built and the night says nothing about the router.)
    * idle    - clean, with nothing to do (status ``idle``, or ``status=nothing_to_do`` / ``lane_day_only`` in its line);
    * ran     - clean, and it did its work;
    * skipped - not started: no time, a precondition (e.g. off-box backup not configured), dropped for time, not run;
    * failed  - anything else (degraded, timeout, killed, failed(rc N)): never folded into a success."""
    status = str(rec.get("status") or "")
    notes = [str(n) for n in rec.get("notes") or []]
    name = str(rec.get("name") or "")
    first = notes[0] if notes else ""
    if status in (*OK_JOB_STATUSES, "skipped"):
        if any(_FLAG_OFF_LINE.match(n) or "no input: flag_off" in n for n in notes):
            return "off", f"its flag {JOB_FLAGS.get(name, '(unnamed)')} is off"
    if status == "ok":
        nothing = next((n for n in notes if _NOTHING_LINE.match(n)), "")
        return ("idle", nothing[:160]) if nothing else ("ran", "")
    if status == "idle":
        said = next((n for n in notes if n.startswith("no input: ")), first)
        return "idle", (said.removeprefix("no input: ") or "nothing to do")[:160]
    if status in ("skipped", "no time", "not run"):
        return "skipped", (first or status)[:160]
    return "failed", status


def outcome_counts(jobs: "list[dict[str, Any]]") -> "dict[str, int]":
    """How many records of each outcome (every record counts once: a job that failed on the 12B and ran on the 4B is one ``failed`` and one ``ran``)."""
    counts = {k: 0 for k in JOB_OUTCOMES}
    for j in jobs or []:
        counts[job_outcome(j)[0]] += 1
    return counts


def measured_keep_min(report_dir: Path, *, default: float = 12.0, floor: float = 10.0, ceiling: float = 28.0, nights: int = 7, load_min: float = 4.0, margin: float = 1.25,
                      min_nights: int = 3) -> float:
    """Minutes the 12B stage needs after the pre-jobs, from MEASURED history: the largest sum of the 12B jobs' wall times over the last ``nights`` real night reports, plus the load and
    probe (``load_min``), times ``margin``, clamped to [``floor``, ``ceiling``]. Fewer than ``min_nights`` reports (or an unreadable directory) -> ``default``. Read-only."""
    sums = []
    try:
        for f in sorted(Path(report_dir).glob("*.json"), reverse=True):
            if len(sums) >= nights:
                break
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict) or d.get("mode") != "night":
                continue
            wall = [float(j.get("wall_s") or 0) for j in (d.get("jobs") or []) if isinstance(j, dict) and j.get("backend") == "12B"]
            if wall:
                sums.append(sum(wall) / 60.0)
    except OSError:
        return default
    if len(sums) < min_nights:
        return default
    return round(min(ceiling, max(floor, (max(sums) + load_min) * margin)), 1)


def night_report_state(report_dir: Path, today: str) -> "tuple[str, str]":
    """('ran', file) when a REAL night window already RAN today (mode ``night``, any exit except a refusal), else ('refused', file) when one was REFUSED with NOTHING STOPPED (exit 2 and ``stack_stopped`` false: a lander held the box, the
    hour, RAM before the stops), else ('none', ''). A window that ran - even one whose jobs failed (5), aborted (3) or failed to restore (4) - is never repeated blindly: the failure
    needs a human, and a second 12B sleep the same night would not fix it."""
    refused = ""
    try:
        files = sorted(report_dir.glob(f"{today}*.json"))
    except OSError:
        return "none", ""
    for f in files:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("mode") == "night":
            if d.get("exit") != EXIT_REFUSED or d.get("stack_stopped") is not False:      # a refusal AFTER the household stack was stopped (e.g. the 12B did not fit after the stops) - or an old report that cannot say - is not a no-op night
                return "ran", f.name
            refused = refused or f.name
    return ("refused", refused) if refused else ("none", "")


def night_ran_today(report_dir: Path, today: str) -> str:
    """The report file name of a real night that already RAN today, or ''."""
    state, name = night_report_state(report_dir, today)
    return name if state == "ran" else ""


#: ``--skip-if-done`` only SKIPS from this local time on (minutes after midnight): before it, the run is the timer's first (02:50) slot and always starts; from it on, the run is a RETRY
#: slot (03:05, 03:15) and needs positive evidence of a refused night
RETRY_FROM_MIN = 3 * 60
#: the launcher's / driver's exit when the deploy's start lock was never free and NOTHING was started (EX_TEMPFAIL). The night itself exits EXIT_REFUSED with a refused report.
EXIT_START_LOCKED = 75
#: the timer's retry slots (03:05, 03:15; minutes after midnight, the earliest each can fire - pinned to zoe-night-window.timer by a test). A sleep refused before any stop while a
#: slot is still ahead DEFERS the sleep-independent stages to it: running them here would keep the unit active across the slot, and systemd leaves a running unit alone (the retry is lost)
RETRY_SLOTS_MIN = (3 * 60 + 5, 3 * 60 + 15)


def retry_decision(report_dir: Path, now: "dt.datetime") -> "tuple[bool, str]":
    """(run?, why) for ``--skip-if-done``. First slot (before 03:00): run. A retry slot: run ONLY if today has a refused night report and no ran one."""
    if now.hour * 60 + now.minute < RETRY_FROM_MIN:
        return True, "first slot"
    state, name = night_report_state(report_dir, now.strftime("%Y-%m-%d"))
    if state == "refused":
        return True, f"tonight's earlier attempt was refused ({name}): retrying"
    if state == "ran":
        return False, f"tonight's window already ran ({name})"
    return False, "no report of a refused attempt tonight (nothing to make up for)"


def digest_timeout_scale(decode_tps: "Optional[float]") -> int:
    """memory_digest's model-call timeouts assume about 11.4 tok/s (45 s for a 512-token extraction). Scale them for the measured decode speed with 1.5x slack."""
    if not decode_tps or decode_tps <= 0:
        return 8
    return int(min(20, max(1, math.ceil(1.5 * 11.4 / decode_tps))))


#: the steady decode rate (tok/s) the fixed job wall caps (``NightCfg.job_timeout_s``) and struggle proposals' 90 s / 240 s bounds were sized on: the 12B's measured night
#: speed (``PLAN_DECODE_TPS``, a test pins them equal). Its ``digest_timeout_scale`` (3) is the reference the cap factor divides by.
CAP_REF_DECODE_TPS = 6.24
#: struggle proposals' own model bounds (``struggle_proposals.summarise``'s per-call default and the CLI's --budget-s default): scaled only by a ``scale_caps`` profile
STRUGGLE_PER_CALL_S, STRUGGLE_BUDGET_S = 90.0, 240.0
#: the jobs whose CLI takes ``--think-tokens`` (a thinking model's room in their chunk / time planning): night mind, self-review, day review
THINK_TOKEN_JOBS = ("night_mind", "self_review", "omi_day_review")


#: ``--rehearse-night`` never starts inside this span (minutes after midnight): 01:50 (ten minutes before the window's timer) to 07:00 (the window, the 04:00-04:55
#: voice gate and the morning voice-test slot); and never when its cap would still run at 01:50
REHEARSE_NIGHT_QUIET = (110, 420)


def cap_speed_factor(decode_tps: "Optional[float]") -> float:
    """THE one factor a ``scale_caps`` profile's job wall caps and struggle bounds are multiplied by: the speed scale the proxy's upstream deadlines already use
    (``digest_timeout_scale`` of the same steady decode measurement), relative to the speed the fixed caps were sized on, never below 1. A 12B-speed model gets 1.0
    (the caps as written); a slower one proportionally more. ``exec_job`` still clips every job to the time the window's cap has left, so the night never overruns its end."""
    return max(1.0, digest_timeout_scale(decode_tps) / digest_timeout_scale(CAP_REF_DECODE_TPS))


class FloorBreach(Exception):
    """A sweep config took the box under the MemAvailable floor: that config is stopped and recorded; the sweep goes on."""


class LoadFailed(Aborted):
    """The 12B never became healthy (cudaMalloc / NvMap, or the process died): the window ends, restores, and counts it (``load_failures.json``)."""


# ── configuration ────────────────────────────────────────────────────────────

def _hhmm(text: str) -> int:
    h, _, m = text.partition(":")
    return int(h) * 60 + int(m or 0)


@dataclasses.dataclass
class NightCfg(bk.Cfg):
    """The bake-off's Cfg (lock path, floor, compaction, panel host, meminfo / buddyinfo paths, ports) with the night window's settings on top."""
    #: 95 since the router-train stage (2026-12-01): the window proper starts ~02:20 (timer 02:00 + the ~20 min pre-sleep phase) and must be over by end-by 03:55, so 95 is exactly
    #: what the day leaves; the 12B jobs still end first and the stage takes only what is left (it was 65 when the window started ~02:50)
    cap_min: float = float(os.environ.get("NIGHT_CAP_MIN", "95"))
    reserve_min: float = 12.0                      # kept back for the unload, the four restarts and the report
    min_avail_mb: float = float(os.environ.get("NIGHT_MIN_AVAIL_MB", "1200"))
    quiet_wait_max_min: float = float(os.environ.get("NIGHT_QUIET_WAIT_MIN", "30"))
    #: the voice gate (04:15 Serena restart, 04:18-04:52 nightly gate) is the only blackout: the 01:45-03:15 passes the BAKE-OFF avoids are exactly what this window is
    blackouts: tuple = ((250, 292),)
    home: str = HOME
    night_dir: Path = Path(os.environ.get("NIGHT_DIR", f"{HOME}/.zoe/night-window"))
    report_dir: Path = Path(os.environ.get("NIGHT_REPORT_DIR", f"{HOME}/.zoe/night-reports"))
    port: int = int(os.environ.get("NIGHT_PORT", "11500"))
    live_unit_text: str = ""
    end_by: int = _hhmm(os.environ.get("NIGHT_END_BY", "03:55"))            # zoe-data must be back before the Sunday 04:00 consolidation loop
    night_only: bool = True                                                  # a manual run in daylight needs --anytime
    night_hours: "tuple[int, int]" = (90, 220)                               # a window may START between 01:30 and 03:40
    stop_zoe_data: bool = True
    model_choice: str = "auto"
    #: MEASURED DEFAULTS (12B speed sweep, 2026-10-09, docs/knowledge/night-window.md '12B speed sweep 2026-10-09'): the winner of 26 configs, night-shape decode 6.89 tok/s / prefill
    #: 182 tok/s (the parked unit's flags: 5.46 / 141). Every one is applied EXPLICITLY to the generated command (``llm_spec``), never left to the parked unit's ExecStart, and every one
    #: has a flag and a NIGHT_* variable that overrides it. ctx 8192 + KV q8_0 are pins of the lever choice (``--ctx`` / ``--kv`` / ``NIGHT_CTX`` / ``NIGHT_KV`` replace them).
    ctx_choice: "Optional[int]" = int(os.environ.get("NIGHT_CTX", "8192"))
    kv_choice: "Optional[str]" = os.environ.get("NIGHT_KV", "q8_0")
    margin_mib: float = float(os.environ.get("NIGHT_MARGIN_MIB", "0"))
    job_reserve_mib: float = float(os.environ.get("NIGHT_JOB_RESERVE_MIB", "700"))
    cache_ram_mib: int = int(os.environ.get("NIGHT_CACHE_RAM_MIB", "512"))
    #: the live 4B's llama.cpp build (b11194; read, never edited): the sweep's winner ran on it. ``--binary`` / ``NIGHT_LLAMA_BINARY`` replace it; ``NIGHT_LLAMA_BINARY=parked`` = the parked unit's own (b9733).
    binary: "Optional[str]" = (None if os.environ.get("NIGHT_LLAMA_BINARY") == "parked" else os.environ.get("NIGHT_LLAMA_BINARY") or WINNER_BINARY)
    #: ``--fit off`` is the DEFAULT now: with full offload (``-ngl 99``) it died on cudaMalloc of the 6.6 GB buffer (2026-10-09 01:57), but at the measured ``-ngl 38`` the winner ran with it (every loading b11194 config of the
    #: sweep did; 26-row table). ``--fit-default`` / ``NIGHT_FIT_OFF=0`` omits the flag (llama.cpp's own default).
    fit_off: bool = os.environ.get("NIGHT_FIT_OFF", "1") != "0"
    #: the parked unit passes ``--mlock``: the model file is mapped, locked in RAM AND copied into the CUDA buffer, so loading needs about twice the file size at once. The window now runs the 12B
    #: WITHOUT it by default (2026-10-11: mmap+mlock + ngl 34 hit cudaMalloc OOM on 3 of 5 loads, even straight after drop_caches + compaction; without the lock it loaded first try and decoded
    #: faster, 6.96 / 201 tok/s). ``--mlock`` / ``NIGHT_MLOCK=1`` opt in again; ``--no-mlock`` stays accepted.
    mlock: bool = os.environ.get("NIGHT_MLOCK") == "1"
    #: ``--n-gpu-layers``: 34 of 48. The sweep's speed winner was 38 (6.89 tok/s against 6.13 at 34), but on 2026-10-09 ngl 38 was REFUSED twice (cudaMalloc of 159 MiB / load_model
    #: failed with 12.9 GB of MemFree and only 6.0-7.1 GB in free blocks of 2 MB and up after six compactions) and ngl 34 loaded the first time (MemAvailable 4,190 MiB after the
    #: load): a night that does not start measures nothing, so the default is the layer count that loads, at an 11 % speed cost. 38 stays selectable (``--ngl 38``). 42 and up die
    #: on cudaMalloc, full offload is refused by this JetPack. A partial offload keeps the other layers' weights in ordinary RAM, so the single 6,637 MiB CUDA allocation that failed
    #: on 2026-10-09 does not exist. ``--ngl N`` / ``NIGHT_NGL=N`` override; None would leave the parked unit's 99 (never loads).
    ngl: "Optional[int]" = int(os.environ.get("NIGHT_NGL", "34"))
    #: ``--batch-size`` / ``--ubatch-size``: 512 / 128 (the winner: b2048/ub512 gave prefill 237 but decode 6.65, b512/ub256 6.03). Written into the command explicitly.
    batch: int = int(os.environ.get("NIGHT_BATCH", "512"))
    ubatch: int = int(os.environ.get("NIGHT_UBATCH", "128"))
    #: ``GGML_CUDA_ENABLE_UNIFIED_MEMORY=1`` in the 12B's environment: ggml then allocates with cudaMallocManaged, which is not bound by the per-allocation limit that refused the
    #: 12B's single 6,637 MiB weight buffer on 2026-10-09 (the 4B's ~4.4 GB buffer loads) and pages on demand; some speed cost, no quality cost. Default ON on a Jetson
    #: (/etc/nv_tegra_release exists); ``--no-unified`` / ``NIGHT_NO_UNIFIED=1`` turns it off. Only the 12B gets it: the 4B at 32k stays exactly the live brain's configuration.
    unified: bool = os.path.exists("/etc/nv_tegra_release") and os.environ.get("NIGHT_NO_UNIFIED") != "1"
    #: ``--night-profile`` (the unit passes ``--night-profile=${ZOE_NIGHT_MODEL_PROFILE}``): a ``NIGHT_PROFILES`` key; an unknown name refuses the night in preflight, before any stop
    night_profile: str = DEFAULT_NIGHT_PROFILE
    #: after this many CONSECUTIVE windows (same boot) on which the 12B failed to load, a timer-started window refuses before stopping anything: Zoe is not put to sleep every night for a load that fails
    max_load_failures: int = 2
    retry_load: bool = False
    #: ``--speed-sweep``: one 12B per config of the grid (``speed_sweep.py``), measured, one restore at the end
    sweep: bool = False
    sweep_stages: tuple = tuple(range(9))
    sweep_fresh: bool = False                       # ignore the rows an earlier invocation left in ``sweep-state.json``
    sweep_b11194: str = WINNER_BINARY      # the live 4B's build (read, never edited)
    #: trial only: skip the 4B@32k phase (an exploratory attempt that is expected to fail fast should not also cost two minutes of silence for a baseline already measured)
    skip_4b: bool = False
    #: ``--cells-only`` (implies the trial's load / restore): the 12B is loaded, probed, and ONLY the night mind's own cells run on it. No ZMA-arm pass (a memory arm the bake-off rejected), no embeddings shim, no 4B phase.
    cells_only: bool = False
    #: ``--cells-only``: how many times the CLI runs the cells (``zoe-night-mind.py --runs``; the verdict of a cell is the MAJORITY over them) and, optionally, which cells (``--only``).
    #: 1 / "" = the window's historical behaviour (one run of everything that fits).
    cells_runs: int = 1
    cells_pick: str = ""
    cells_seed: int = 1000                  # ``--cell-seed`` of the CLI: run i of a window uses seed + i, so separate windows can take separate samples
    #: ``--cells-only``: the lab corpus the cells run on (the CLI's ``--seed``; "" = its default ``zmb-v1``): a held-out corpus is any other string
    cells_corpus: str = ""
    #: ``--cells-only``: record every model call's prompt + reply and each cell's final threads / changes (the CLI's ``--trace``) under ``logs/<run_id>-cells-trace.jsonl``. The lab's invented household only.
    cells_trace: bool = False
    busy_units: tuple = ("zoe-training.service", "zoe-backup.service", "zoe-backup-verify.service", "zoe-memory-export.service", "zoe-dreaming.service")
    busy_wait_max_min: float = 20.0
    #: The repo-wide test lane (agents run pytest, builds and labs under ``flock -x /tmp/zoe-test-lane.lock``). The window HOLDS it from before the stops until the restore, so no
    #: agent test run starts beside the 12B (2026-10-29..11-02: the box sat at 585-889 MiB MemAvailable before the stops, a floor breach killed a job twice). A test already
    #: running is waited for up to ``test_lane_wait_min`` (nothing is stopped yet); past that the window goes on without the lane and says so.
    test_lane_path: str = os.environ.get("NIGHT_TEST_LANE_LOCK", "/tmp/zoe-test-lane.lock")
    test_lane_wait_min: float = float(os.environ.get("NIGHT_TEST_LANE_WAIT_MIN", "10"))
    busy_poll_s: float = 30.0
    jobs: tuple = ("digest", "extract_prepass", "dreaming", "night_mind", "struggle_proposals", "self_review", "omi_cleanread", "omi_day_review")
    #: PRE-JOBS run after the stops and BEFORE the 12B loads, while the box is at its emptiest (the 4B, Kokoro, the router and zoe-data all stopped): CPU work in its own capped
    #: scope that must not sit beside the 12B (MemAvailable floor). Default none; the unit passes ``--pre-jobs omi_repass`` (docs/knowledge/omi-night-repass.md).
    pre_jobs: tuple = ()
    #: POST-JOBS run INSIDE the sleep, after the last 12B job, once the 12B is unloaded and memory compacted, BEFORE the restore (``router_train``: the router self-train on the graphics
    #: processor; docs/knowledge/router-selftrain-loop.md). They get what is left of the cap (net of the restore reserve and ``post_margin_min``) and are SKIPPED, with a line in the
    #: report, when that is under the job's own minimum. Default none; the unit passes ``--post-jobs router_train``. The stage never stops or starts a unit: the window's own restore wakes everything.
    post_jobs: tuple = ()
    #: ``--router-selftrain`` parsed (``parse_router_selftrain``): the router stages are built only when True. Default off: a run without the argument never self-trains.
    router_selftrain: bool = False
    post_margin_min: float = 2.0
    #: AFTER-RESTORE stages (docs/knowledge/night-flow-plan-2026-12-01.md), run in FLOW_STAGES order with the brain and zoe-data back: ``router_finish``, ``voice_regression``,
    #: ``serena_restart``, ``offbox_backup``, ``backup_verify``. Default none; the unit passes ``--after-stages``. Each is isolated (a failure never stops the next) and the plan drops the
    #: lowest-priority ones when ``flow_end`` leaves too little time.
    after_stages: tuple = ()
    #: the whole flow must be over by this local time (minutes after midnight): the household's awake-by. Voice itself is back at ``end_by`` (the restore); this only bounds the post stages.
    flow_end: int = _hhmm(os.environ.get("NIGHT_FLOW_END", "05:50"))
    #: where the stage leaves the candidate it trained and scored inside the sleep; the post-restore step (ratchet + replay gate + deploy) reads it
    selftrain_pending: Path = REPO / "data" / "router_selftrain" / "pending.json"
    selftrain_script: Path = REPO / "scripts" / "maintenance" / "router_selftrain.py"
    #: PRE-SLEEP units (``--presleep``): the nightly backup and the memory export, SEQUENCED by this program (backup first, then the export - "a copy BEFORE the digest mutates
    #: the store") while Zoe is still awake. Started with ``systemctl --user start --wait`` so the units' own Nice/IO class and logs are unchanged. docs/knowledge/night-window.md section 19.
    presleep_units: tuple = ("zoe-backup.service", "zoe-memory-export.service")
    presleep_timeout_s: float = float(os.environ.get("NIGHT_PRESLEEP_TIMEOUT_S", "1500"))
    #: pre-sleep work must leave the window proper this many minutes before ``end_by`` (35 a window needs + the 12 min restore reserve): past that the units are not started, and a unit's wait is clipped to it
    presleep_leave_min: float = 47.0
    #: ``--catchup`` (the boot timer): run the units unless one succeeded within this many hours
    catchup_fresh_h: float = 26.0
    #: ``--rehearse-repass``: the DAYTIME REHEARSAL of the pre-job (owner rule 2026-11-09: no night job's first run is unattended at night). The real stops, compaction and restore order,
    #: the real ``omi_repass`` job on ONE recording writing nothing, then the restore. Refuses 01:50-04:55 and while ``night_busy.sh voice`` says voice work must pause.
    rehearse: bool = False
    #: ``--repass-only``: the REAL pendant re-pass by day (honours ZOE_OMI_NIGHT_REPASS, writes what that mode writes): the night's stops / compaction / restore order and the omi_repass pre-job, NO 12B load and no 12B jobs.
    repass_only: bool = False
    #: ``--rehearse-night``: the DAYTIME REHEARSAL of the WHOLE night (owner rule 2026-11-09) through this program's own path: preflight, the stops, the night model's load with its
    #: fallbacks, the speed probe, every job in its practice mode (``REHEARSAL_ARGS``: --dry-run / shadow, nothing written to a live store), the restore and a report marked as a
    #: rehearsal (mode ``rehearse-night``: never "tonight's window already ran"). No 4B fallbacks, post-jobs or after-stages; the breaker file and the morning ALARM are left alone.
    rehearse_night: bool = False
    #: ``--rehearse-after``: the rehearsal of the stages AFTER the wake (``REHEARSE_AFTER_STAGES``), awake, through ``run_after_jobs``. Stops no household service, loads no model, writes no
    #: marker; its end is start + ``cap_min``, never ``flow_end``. The stages' units run FOR REAL (they have no practice mode).
    rehearse_after: bool = False
    night_busy_script: Path = REPO / "scripts" / "landing" / "night_busy.sh"
    #: minutes the pre-jobs must leave for everything after them (the 12B load + probe, the 12B jobs, a margin). 12 by default - the 12B jobs used 7 of the 28 minutes once reserved on
    #: 2026-11-08 - and ``configure`` replaces it with ``measured_keep_min`` (the last 7 nights' job wall times, floor 10) unless ``NIGHT_PRE_KEEP_MIN`` is a number.
    pre_keep_min: float = 12.0
    #: the HOUSEHOLD's dreaming window (services/zoe-data/dream_window.py; the mirror file ~/.zoe/dream-window.json, written by the settings API / a verified adult's voice): read each
    #: run by ``configure``, never from the env. ``dream_errors`` = why a stored value was rejected (the defaults are then in force); the morning report prints them at the top.
    dream_window: "dict[str, Any]" = dataclasses.field(default_factory=dict)
    dream_errors: "list[str]" = dataclasses.field(default_factory=list)
    dream_source: str = "default"
    omi_repass_script: Path = REPO / "scripts" / "maintenance" / "zoe-omi-repass.py"
    #: the re-pass runtime check, run BEFORE anything is stopped (``setup_omi_repass.sh --check``: venv, pinned packages, GPU, models) plus the database credential and reachability
    repass_setup_script: Path = REPO / "scripts" / "setup" / "setup_omi_repass.sh"
    repass_preflight: bool = True
    repass_check_timeout_s: float = 300.0
    #: the env file the night unit loads (``EnvironmentFile=``); a hand-run ``--rehearse-repass`` loads it too so the rehearsal reproduces the night
    unit_env_file: Path = REPO / "services" / "zoe-data" / ".env"
    night_mind_cmd: str = os.environ.get("NIGHT_MIND_CMD", "")
    #: the night-mind pass's standalone entry point (its contract: the docstring of ``zoe-night-mind.py`` on feat/night-mind-v1-reflection-pass): used by default as soon as the file exists
    night_mind_script: Path = REPO / "scripts" / "maintenance" / "zoe-night-mind.py"
    #: the pendant day review's standalone entry point (services/zoe-data/omi_day_review.py): the window's LAST, best-effort job
    omi_day_review_script: Path = REPO / "scripts" / "maintenance" / "zoe-omi-day-review.py"
    #: the struggle-proposals pass (services/zoe-data/struggle_proposals.py): clusters the week's struggle_events into proposals, the 12B rewords the counts
    struggle_proposals_script: Path = REPO / "scripts" / "maintenance" / "zoe-struggle-proposals.py"
    #: Zoe's review of her own real conversations (services/zoe-data/self_review.py): bounded, best effort, before the day review
    self_review_script: Path = REPO / "scripts" / "maintenance" / "zoe-self-review.py"
    #: the pendant CLEAN READ (services/zoe-data/omi_repass_clean.py): a display twin of each turn, bounded, best effort, before the day review
    omi_cleanread_script: Path = REPO / "scripts" / "maintenance" / "zoe-omi-cleanread.py"
    #: the shadow entity/relation pre-pass (services/zoe-data/night_extract.py, flag ZOE_NIGHT_EXTRACT): CPU-only in its own capped scope, right after the digest it is compared with
    night_extract_script: Path = REPO / "scripts" / "maintenance" / "zoe-night-extract.py"
    fallback_4b: bool = True
    #: ``--mode`` handed to zoe-night-mind.py. Its CLI default is enforce (the night has run in enforce since the window was installed); passing it explicitly means a changed CLI default can never silently change the night
    night_mind_mode: str = "enforce"
    #: a night whose steady 12B decode falls below this fraction of the trailing median of earlier nights writes a DECODE SLOW block into the morning ALARM file (never spoken)
    decode_drop_ratio: float = 0.5
    decode_history_nights: int = 7
    py: str = sys.executable
    trial: bool = False
    job_timeout_s: "dict[str, float]" = dataclasses.field(default_factory=lambda: {"digest": 1500.0, "dreaming": 1200.0, "night_mind": 1500.0, "struggle_proposals": 480.0, "self_review": 600.0, "omi_cleanread": 600.0, "omi_day_review": 2400.0, "omi_repass": 2400.0, "extract_prepass": 420.0, "compaction": 900.0})
    metrics_poll_s: float = 5.0
    live_health_port: int = 11434

    @property
    def marker(self) -> Path:
        return self.night_dir / "WINDOW_OPEN"

    @property
    def trial_mode(self) -> str:
        """What a trial run measures, for the dry-run table and the report: ``cells-only`` | ``full`` (ZMA pass + night-mind cells + 4B@32k) | ``-`` (not a trial)."""
        return "cells-only" if self.cells_only else "full" if self.trial else "-"

    @property
    def exploratory(self) -> bool:
        """A manual measurement run (the trial, the speed sweep): any hour, no jobs, no 4B fallbacks, no load-failure counting."""
        return self.trial or self.sweep or self.rehearse or self.repass_only

    @property
    def sweep_state_path(self) -> Path:
        return self.night_dir / "sweep-state.json"

    def sweep_model_path(self, key: str) -> str:
        return f"{self.home}/{ss.SWEEP_MODEL_FILES[key]}"

    @property
    def training_lock(self) -> str:
        return f"{self.home}/training/logs/.training.lock"

    def model_path(self, key: str) -> str:
        if key in NIGHT_PROFILES and NIGHT_PROFILES[key].model_file:          # a profile's fixed model file (its lever key is the profile's name)
            return f"{self.home}/{NIGHT_PROFILES[key].model_file}"
        return f"{self.home}/{MODEL_FILES[key]}"

    @property
    def blackout_list(self) -> tuple:
        return tuple(self.blackouts)


# ── the host: the bake-off's seam plus a watched long-running command ────────

def meminfo_mb(path: str, name: str) -> float:
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith(name + ":"):
                return int(line.split()[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return 0.0


class NightHost(bk.Host):
    """Real execution. ``run_watched`` is a long command that is polled (memory floor, hard cap) while it runs and killed on a timeout."""

    def mem_field_mb(self, path: str, name: str) -> float:
        return meminfo_mb(path, name)

    def run_watched(self, argv: "list[str]", timeout: float, env: "Optional[dict]", tick: "Callable[[], None]", log_path: Path, interval: float = 5.0, grace_s: float = KILL_GRACE_S) -> Result:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)       # a job's output may carry household text: private, never in the report
        try:
            try:
                proc = subprocess.Popen(argv, stdout=fd, stderr=subprocess.STDOUT, env=env, start_new_session=True)
            except OSError as exc:
                return Result(127, str(exc))
        finally:
            os.close(fd)
        t_end = self.mono() + timeout
        try:
            while proc.poll() is None:
                if self.mono() >= t_end:
                    self._kill(proc, grace_s)
                    return Result(124, f"timeout after {timeout:.0f}s")
                tick()
                self.sleep(interval)
            return Result(proc.returncode, "")
        except BaseException:
            self._kill(proc, grace_s)
            raise

    @staticmethod
    def _kill(proc: "subprocess.Popen", grace_s: float = KILL_GRACE_S) -> None:
        """SIGTERM, wait ``grace_s`` for the job's own handler to unwind (router_finish's rolls the swap back), then SIGKILL and wait 15 s."""
        for sig, wait_s in ((signal.SIGTERM, grace_s), (signal.SIGKILL, KILL_GRACE_S)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                proc.wait(timeout=wait_s)
                return
            except subprocess.TimeoutExpired:
                continue


class NightDryHost(bk.DryHost):
    def mem_field_mb(self, path: str, name: str) -> float:
        return meminfo_mb(path, name)

    def run_watched(self, argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0) -> Result:
        self.log("DRY-RUN would run (watched, timeout %.0fs): %s" % (timeout, shlex.join(argv)))
        return Result(0, "")


# ── the 12B and the 4B-at-32k, generated from unit TEXT ──────────────────────

def _set_flag(argv: "list[str]", flag: str, value: str) -> None:
    if flag in argv:
        argv[argv.index(flag) + 1] = value
    else:
        argv += [flag, value]


def translate_for_new_build(argv: "list[str]") -> "list[str]":
    """The parked unit is written for the old llama.cpp build (b9733: ``--mlock``, ``--chat-template-kwargs``). The live brain's b11194 build renamed both
    (``--load-mode mmap+mlock``, ``--reasoning off``; see llama-server.service). Used ONLY when --binary points at another build."""
    out, i = [], 0
    while i < len(argv):
        if argv[i] == "--mlock":
            out += ["--load-mode", "mmap+mlock"]
        elif argv[i] == "--chat-template-kwargs":
            out += ["--reasoning", "off"]
            i += 1
        else:
            out.append(argv[i])
        i += 1
    return out


def llm_spec(parked_text: str, cfg: NightCfg, lv: Levers, profile: "Optional[NightProfile]" = None) -> "dict[str, Any]":
    """The 12B command: the parked deep-brain unit's ExecStart (``bakeoff.deep_clone_command``: loopback, the port, ``--ctx-size``, ``--parallel 1``, no vision flags) with
    ONLY these further changes, each logged: the chosen model file, the KV cache types, the MEASURED DEFAULTS written explicitly (``--n-gpu-layers``, ``--batch-size``/``--ubatch-size``,
    ``--fit off``, the b11194 binary with its renamed flags, unified memory: ``NightCfg``), ``--cache-ram`` capped (the llama.cpp default of 8 GiB is an OOM hazard on 15.6 GB
    of unified memory), ``--metrics`` ensured (the job accounting reads it), MemorySwapMax=0, and ``--fit off`` only when asked for (``cfg.fit_off``)."""
    spec = bk.deep_clone_command(parked_text, cfg.home, cfg.port, lv.ctx)
    argv = list(spec["argv"])
    _set_flag(argv, "--model", cfg.model_path(lv.model))
    _set_flag(argv, "--cache-type-k", lv.kv)
    _set_flag(argv, "--cache-type-v", lv.kv)
    _set_flag(argv, "--cache-ram", str(cfg.cache_ram_mib))
    if cfg.fit_off:
        _set_flag(argv, "--fit", "off")
    if not cfg.mlock:
        argv = [a for a in argv if a != "--mlock"]
    if cfg.ngl is not None:
        _set_flag(argv, "--n-gpu-layers", str(cfg.ngl))
    _set_flag(argv, "--batch-size", str(cfg.batch))                  # explicit: the measured defaults are not left to whatever the parked unit's ExecStart says today
    _set_flag(argv, "--ubatch-size", str(cfg.ubatch))
    if "--metrics" not in argv:
        argv.append("--metrics")
    if cfg.binary:
        argv[0] = cfg.binary
        if "b9733" not in cfg.binary and "build-jetson-new" not in cfg.binary:
            argv = [argv[0]] + translate_for_new_build(argv[1:])
        spec["env"] = {**spec["env"], "LD_LIBRARY_PATH": str(Path(cfg.binary).parent)}
    props = {**spec["props"], "MemorySwapMax": "0"}
    if profile is not None and profile.model_file:          # a fixed profile (``NIGHT_PROFILES``); the 12b profile never enters here, so its command is unchanged
        if profile.n_cpu_moe is not None:
            _set_flag(argv, "--n-cpu-moe", str(profile.n_cpu_moe))
            _set_flag(argv, "--load-mode", "mmap")          # explicit: ``auto`` disables mmap on an integrated GPU, so the CPU experts would be read into RAM
            # llama.cpp maps the file with MAP_POPULATE before it allocates the CUDA buffer: the mapped expert pages leave no FREE memory and the Tegra allocation fails
            # (lab 2026-12-07). A soft ceiling makes the kernel reclaim the unit's own page cache as it populates; ``load_12b`` lifts it once /health answers.
            props["MemoryHigh"] = "5G"
        for flag, value in profile.server_args:
            _set_flag(argv, flag, value)
    if cfg.unified:
        spec["env"] = {**spec["env"], "GGML_CUDA_ENABLE_UNIFIED_MEMORY": "1"}
    return {**spec, "argv": argv, "props": props, "model": os.path.basename(cfg.model_path(lv.model)), "diff": argv_diff(spec["live_argv"], argv)}


def argv_flags(argv: "list[str]") -> "dict[str, str]":
    """``--flag value`` / bare ``--flag`` -> {flag: value}; the binary and positional values are skipped."""
    out: "dict[str, str]" = {}
    for i, a in enumerate(argv):
        if a.startswith("--"):
            nxt = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else ""
            out[a] = nxt
    return out


def argv_diff(before: "list[str]", after: "list[str]") -> "list[str]":
    """What a generated command changed against the unit text it came from: the audit line the log and the report print."""
    b, a = argv_flags(before), argv_flags(after)
    out = [f"{k} {b[k]} -> {a[k]}" for k in a if k in b and a[k] != b[k]]
    out += [f"+ {k} {a[k]}".rstrip() for k in a if k not in b]
    out += [f"- {k} {b[k]}".rstrip() for k in b if k not in a]
    if before and after and before[0] != after[0]:
        out.insert(0, f"binary {before[0]} -> {after[0]}")
    return out


def sweep_spec(parked_text: str, cfg: NightCfg, sc: "ss.SweepConfig") -> "dict[str, Any]":
    """One sweep config's 12B command: the same generator as the window's (``llm_spec``: the parked unit's ExecStart with the listed changes), then the config's own levers on top.
    Nothing is hand-written: the build, the locked-mmap spelling (``--mlock`` on b9733, ``--load-mode mmap+mlock`` on b11194), fit, offload, KV, batch, threads and the environment
    all come from ``sc``, and the audit diff against the parked ExecStart is recomputed."""
    b11194 = sc.build == "b11194"
    c = dataclasses.replace(cfg, binary=cfg.sweep_b11194 if b11194 else None, ngl=sc.ngl, mlock=sc.load_mode == "mlock", fit_off=sc.fit == "off", unified=sc.unified)
    spec = llm_spec(parked_text, c, Levers("qat", sc.ctx, sc.kv))
    argv = list(spec["argv"])
    _set_flag(argv, "--model", cfg.sweep_model_path(sc.model))
    if sc.ngl is None:
        i = argv.index("--n-gpu-layers") if "--n-gpu-layers" in argv else -1
        if i >= 0:
            del argv[i:i + 2]
    _set_flag(argv, "--batch-size", str(sc.batch))
    _set_flag(argv, "--ubatch-size", str(sc.ubatch))
    if sc.threads:
        _set_flag(argv, "--threads", str(sc.threads))
    if sc.fit == "on":
        _set_flag(argv, "--fit", "on")
    if sc.no_kv_offload:
        argv.append("--no-kv-offload")
    if sc.load_mode == "mmap" and b11194:
        _set_flag(argv, "--load-mode", "mmap")
    elif sc.load_mode == "none":
        if b11194:
            _set_flag(argv, "--load-mode", "none")
        else:
            argv.append("--no-mmap")
    if sc.draft:
        argv += ["--model-draft", sc.draft, "--spec-type", "draft-mtp", "--spec-draft-n-max", "4", "--spec-draft-p-min", "0.6", "--spec-draft-ngl", "99"]
    return {**spec, "argv": argv, "model": os.path.basename(cfg.sweep_model_path(sc.model)), "diff": argv_diff(spec["live_argv"], argv)}


def clone4_spec(live_unit_text: str, cfg: NightCfg) -> "dict[str, Any]":
    """The live 4B at ``--ctx-size 32768`` on port 11500, generated from ``systemctl --user cat llama-server.service`` (the bake-off's reflection clone)."""
    return bk.clone_command(live_unit_text, cfg.home, cfg.port, 32768)


# ── the jobs ─────────────────────────────────────────────────────────────────

@dataclasses.dataclass
class JobSpec:
    name: str
    argv: "list[str]"
    timeout_s: float
    fallback_4b: bool = False         # runs again on the live 4B after the restore when it did not finish on the 12B
    needs_loop_miss: bool = False     # the digest: only when zoe-data's own 03:00 loop will not run it tonight
    skip_reason: str = ""
    best_effort: bool = False         # the night is not failed when this job runs out of time ("no time" / "timeout"): the next night retries it
    keep_s: float = 0.0               # a PRE-job: seconds of the window it must leave for the phases after it (exec_job clips its timeout by this)
    budget_flag: str = ""             # when set, exec_job appends ``<flag> <seconds>`` = the job's clipped timeout less BUDGET_MARGIN_S, so the job can plan inside it
    min_s: float = 0.0                # a job that is useless below this many seconds is SKIPPED (status ``skipped``, a clear line) instead of started; 0 = the 120 s floor only
    priority: int = 0                 # POST stages only: 1 = kept first when the time left cannot hold every stage's plan_s (``plan_after`` drops the highest numbers first)
    plan_s: float = 0.0               # POST stages only: the typical wall time the plan counts (timeout_s is the cap)
    unit: str = ""                    # POST stages that run an existing systemd service: ``systemctl --user start --wait <unit>``; on a timeout the unit is stopped too
    grace_s: float = KILL_GRACE_S     # SIGTERM -> SIGKILL grace when the job is killed (a timeout or the window's abort); router_finish gets ROUTER_FINISH_GRACE_S


def build_jobs(cfg: NightCfg, ctx_tokens: int = 16384, decode_tps: "Optional[float]" = None, prefill_tps: "Optional[float]" = None,
               model_port: "Optional[int]" = None) -> "list[JobSpec]":
    """The night's jobs, in order: the digest first (reflection and dreaming read what it stores: ``zoe-nightly-dreaming`` documents its phase 1 as 'after fact
    extraction'), the dreaming cycle, then the night-mind pass. ``night_mind``: ``--night-mind-cmd`` / ``NIGHT_MIND_CMD`` wins (``{model_url}`` is the 12B's base URL,
    ``{model_url_v1}`` the same with /v1, ``{ctx_tokens}`` the served context, ``{decode_tps}`` / ``{prefill_tps}`` the measured decode / prefill speeds); otherwise ``zoe-night-mind.py --all-members`` when
    that file exists (its branch is not merged at the time of writing); otherwise it is reported as skipped, never faked."""
    t = cfg.job_timeout_s
    base = f"http://127.0.0.1:{cfg.port if model_port is None else model_port}"          # ``model_port``: the night proxy in front of the model (a profile with a proxy)
    jobs = {
        "digest": JobSpec("digest", [cfg.py, str(REPO / "scripts" / "night" / "jobs" / "night_digest.py")], t["digest"], fallback_4b=True, needs_loop_miss=True),
        "dreaming": JobSpec("dreaming", [cfg.py, str(REPO / "scripts" / "maintenance" / "zoe-nightly-dreaming.py"), "--skip-compaction"], t["dreaming"], fallback_4b=True),
    }
    # The shadow pre-pass: the GLiNEREL model in a separate venv process, capped at 1600M by its own systemd scope (so it cannot take the window down), CPU only, the 12B idle meanwhile.
    # Placed right after the digest (measured 2026-11-08: ~3.7 GB MemAvailable here, the extractor peaks ~1.2 GB, the floor is 1.2 GB). Best-effort, no 4B fallback, a no-op while ZOE_NIGHT_EXTRACT is off.
    jobs["extract_prepass"] = JobSpec("extract_prepass", [cfg.py, str(cfg.night_extract_script)] if cfg.night_extract_script.exists() else [], t.get("extract_prepass", 420.0),
                                      best_effort=True, budget_flag="--budget-s",
                                      skip_reason="" if cfg.night_extract_script.exists() else f"{cfg.night_extract_script.name} not found")
    tps = f"{decode_tps:.2f}" if decode_tps else "8.0"
    pps = f"{prefill_tps:.1f}" if prefill_tps else "650.0"                 # the 4B's rate: only when the probe gave none
    if cfg.night_mind_cmd.strip():
        cmd = (cfg.night_mind_cmd.replace("{model_url_v1}", base + "/v1").replace("{model_url}", base).replace("{ctx_tokens}", str(ctx_tokens)).replace("{decode_tps}", tps).replace("{prefill_tps}", pps))
        jobs["night_mind"] = JobSpec("night_mind", shlex.split(cmd), t["night_mind"])
    elif cfg.night_mind_script.exists():
        argv = [cfg.py, str(cfg.night_mind_script), "--model-url", base + "/v1", "--ctx-tokens", str(ctx_tokens), "--all-members", "--mode", cfg.night_mind_mode] + (["--decode-tok-s", tps] if decode_tps else []) + (["--prefill-tok-s", pps] if prefill_tps else [])
        jobs["night_mind"] = JobSpec("night_mind", argv, t["night_mind"])
    else:
        jobs["night_mind"] = JobSpec("night_mind", [], t["night_mind"], skip_reason=f"{cfg.night_mind_script.name} not found (night-mind v1 is not merged); set --night-mind-cmd / NIGHT_MIND_CMD to wire another entry point")
    # The struggle proposals (services/zoe-data/struggle_proposals.py): code clusters the week's struggle_events, the 12B only rewords the counts as one
    # sentence per proposal. Best-effort and quick (a no-op while ZOE_STRUGGLE_PROPOSALS is off); no 4B fallback - tomorrow night recomputes it all.
    spr = [cfg.py, str(cfg.struggle_proposals_script), "--model-url", base + "/v1", "--ctx-tokens", str(ctx_tokens)] + (["--decode-tok-s", tps] if decode_tps else []) + (["--prefill-tok-s", pps] if prefill_tps else [])
    jobs["struggle_proposals"] = JobSpec("struggle_proposals", spr if cfg.struggle_proposals_script.exists() else [], t.get("struggle_proposals", 480.0), best_effort=True,
                                         skip_reason="" if cfg.struggle_proposals_script.exists() else f"{cfg.struggle_proposals_script.name} not found")
    # The self-review (services/zoe-data/self_review.py): Zoe reads her own real turns, code flags the likely failures, the 12B writes a short
    # review of each inside the time it is handed (--budget-s) and a token cap. Best-effort, no 4B fallback (owner policy: never the daytime
    # 4B); a no-op while ZOE_SELF_REVIEW is off. Capped at 10 minutes so the day review behind it keeps its time.
    srv = [cfg.py, str(cfg.self_review_script), "--model-url", base + "/v1", "--ctx-tokens", str(ctx_tokens)] + (["--decode-tok-s", tps] if decode_tps else []) + (["--prefill-tok-s", pps] if prefill_tps else [])
    jobs["self_review"] = JobSpec("self_review", srv if cfg.self_review_script.exists() else [], t.get("self_review", 600.0), best_effort=True, budget_flag="--budget-s",
                                  skip_reason="" if cfg.self_review_script.exists() else f"{cfg.self_review_script.name} not found")
    # The pendant CLEAN READ (services/zoe-data/omi_repass_clean.py; docs/knowledge/omi-night-repass.md): one T=0 request per turn on the 12B, guarded in code. A DISPLAY layer:
    # best effort, capped at 10 minutes so the day review behind it keeps its time, no 4B fallback in the window (a 4B run is the CLI with --model-url on the 4B). A no-op
    # while ZOE_OMI_CLEAN_READ is off. Its NIGHT_JOB line carries an ALERT when the guard-violation rate passes 20%; the morning report prints it.
    ocr = [cfg.py, str(cfg.omi_cleanread_script), "--model-url", base + "/v1"]
    jobs["omi_cleanread"] = JobSpec("omi_cleanread", ocr if cfg.omi_cleanread_script.exists() else [], t.get("omi_cleanread", 600.0), best_effort=True, budget_flag="--budget-s",
                                    skip_reason="" if cfg.omi_cleanread_script.exists() else f"{cfg.omi_cleanread_script.name} not found")
    # The pendant day review (services/zoe-data/omi_day_review.py; owner 2026-10-18: the 12B overnight, not the 4B): LAST, with the time
    # the night has left (exec_job clips its timeout to the window, skips it under 2 min and hands it that time as --budget-s, so a day
    # that would not finish is not started: status no_time, logged). A no-op while ZOE_OMI_DAY_REVIEW is off; no 4B fallback - the
    # next night retries an unfinished day, oldest first (the 4B daytime lane runs only when the owner opts in: ZOE_OMI_DAY_REVIEW_LANE).
    odr = [cfg.py, str(cfg.omi_day_review_script), "--model-url", base + "/v1", "--ctx-tokens", str(ctx_tokens),
           "--all-members"] + (["--decode-tok-s", tps] if decode_tps else []) + (["--prefill-tok-s", pps] if prefill_tps else [])
    jobs["omi_day_review"] = JobSpec("omi_day_review", odr if cfg.omi_day_review_script.exists() else [], t.get("omi_day_review", 2400.0),
                                     best_effort=True, budget_flag="--budget-s",
                                     skip_reason="" if cfg.omi_day_review_script.exists() else f"{cfg.omi_day_review_script.name} not found")
    out = [jobs[j] for j in cfg.jobs if j in jobs]
    return [practice_job(j) for j in out] if cfg.rehearse_night else out


#: ``--rehearse-night``: each job's PRACTICE arguments (its own no-write mode: services/zoe-data/night_dry_run.py for the digest, dreaming and the clean read; each other CLI's
#: --dry-run, which writes nothing). The night mind's explicit ``--mode`` wins over its --dry-run, so its mode becomes ``shadow`` (every call and check, nothing written).
#: A job not listed here has no proven practice mode: the rehearsal SKIPS it (a clear line), it never runs it for real. Pinned by tests/unit/test_night_rehearsal.py.
REHEARSAL_ARGS: "dict[str, tuple]" = {j: ("--dry-run",) for j in ("digest", "dreaming", "extract_prepass", "night_mind", "struggle_proposals", "self_review", "omi_cleanread",
                                                                  "omi_day_review")}


def practice_job(job: "JobSpec") -> "JobSpec":
    """``job`` in its practice mode (``REHEARSAL_ARGS``); an unrunnable job (no argv) keeps its own skip reason; a job with no practice mode is skipped, never run."""
    if not job.argv:
        return job
    if job.name not in REHEARSAL_ARGS:
        return dataclasses.replace(job, argv=[], skip_reason="no practice (no-write) mode: not run in a rehearsal", fallback_4b=False)
    argv = list(job.argv)
    if job.name == "night_mind":
        if "--mode" in argv:
            argv[argv.index("--mode") + 1] = "shadow"
        else:
            argv += ["--mode", "shadow"]
    return dataclasses.replace(job, argv=argv + list(REHEARSAL_ARGS[job.name]), fallback_4b=False)


def scale_jobs(jobs: "list[JobSpec]", profile: "NightProfile", decode_tps: "Optional[float]", now: float) -> "list[JobSpec]":
    """A ``scale_caps`` profile's jobs (the 26B): every wall cap x ``cap_speed_factor`` (exec_job still clips it to the time left), struggle proposals' per-call and total
    model bounds the same (plus, on a night its calls think, the thinking room's decode time at the measured rate), and ``--think-tokens`` (the proxy's thinking room) for
    each job whose CLI plans with it and that thinks tonight. Any other profile: ``jobs`` itself, untouched (the 12b's caps are exactly ``NightCfg.job_timeout_s``)."""
    if not profile.scale_caps:
        return jobs
    f = cap_speed_factor(decode_tps)
    pp = nlp.PROFILES[profile.proxy] if profile.proxy else {}
    room = nlp.think_room(pp) if pp else 0
    rate = decode_tps if decode_tps and decode_tps > 0 else float(pp.get("decode_tps_floor") or 4.0)       # no measurement: the proxy's own slowest expected rate
    out = []
    for j in jobs:
        argv = list(j.argv)
        thinks = bool(room) and profile.thinks(j.name, now)
        if argv and thinks and j.name in THINK_TOKEN_JOBS:
            argv += ["--think-tokens", str(room)]
        if argv and j.name == "struggle_proposals":
            think_s = room / rate if thinks else 0.0
            argv += ["--per-call-s", f"{STRUGGLE_PER_CALL_S * f + think_s:.0f}", "--budget-s", f"{STRUGGLE_BUDGET_S * f:.0f}"]
        out.append(dataclasses.replace(j, argv=argv, timeout_s=j.timeout_s * f))
    return out


def presleep_path(cfg: NightCfg, host: "bk.Host") -> Path:
    return cfg.night_dir / f"presleep-{dt.datetime.fromtimestamp(host.now()):%Y-%m-%d}.json"


def run_presleep(cfg: NightCfg, host: "bk.Host", log: "Callable[[str], None]", catchup: bool = False) -> "dict[str, Any]":
    """Serialised across processes (the window's ExecStartPre and the boot catch-up are separate units): one holder at a time, the second waits then re-reads the checkpoint."""
    lock_fd = None
    try:
        cfg.night_dir.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(cfg.night_dir / "presleep.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except OSError as exc:
        log(f"presleep: could not take the pre-sleep lock ({exc}); going on without it")
    try:
        return _run_presleep(cfg, host, log, catchup)
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


def _run_presleep(cfg: NightCfg, host: "bk.Host", log: "Callable[[str], None]", catchup: bool = False) -> "dict[str, Any]":
    """The night's first phase, BEFORE the window's preflight: the backup, then the memory export, one after the other. It is a SEPARATE invocation (the unit's
    ``ExecStartPre=-``), so the backup never depends on the window being able to run: a refused or failed window still leaves tonight's backup taken. Idempotent per day (a unit
    that already succeeded today is not started again by the 03:05 / 03:15 retry slots). A failed unit is logged LOUDLY and recorded for the report; it never blocks the sleep
    (a backup that failed once is tonight's alarm, not a reason to skip the night's thinking). Never raises."""
    path = presleep_path(cfg, host)
    state: "dict[str, Any]" = {}
    try:
        state = json.loads(host.read(str(path)) or "{}")
    except (ValueError, OSError):
        state = {}
    t_now = dt.datetime.fromtimestamp(host.now())
    midnight = t_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    latest_epoch = midnight + (cfg.end_by - cfg.presleep_leave_min) * 60.0         # the window proper must be able to begin by here
    for unit in cfg.presleep_units:      # the backup always BEFORE the export
        if state.get(unit, {}).get("rc") == 0:
            log(f"presleep: {unit} already succeeded today; not started again")
            continue
        if catchup and (why := window_running(cfg, host)):     # the boot catch-up never runs the backup / export inside a running night window (the window's own pre-sleep already took its turn)
            log(f"presleep catch-up: {why}; {unit} NOT started - the window's own pre-sleep owns tonight, the next slot takes anything missing")
            break
        left_s = float("inf") if catchup else latest_epoch - host.now()
        if left_s < 300:
            log(f"presleep: {unit} NOT started - only {max(0, left_s) / 60:.0f} min before the window proper must begin (end-by {cfg.end_by // 60:02d}:{cfg.end_by % 60:02d}); the next night's pre-sleep takes it")
            continue
        t0 = host.mono()
        halt = ""
        timed_out = False
        try:
            res = host.run(["systemctl", "--user", "start", "--wait", unit], timeout=min(cfg.presleep_timeout_s, left_s), mutating=True)
            rc = res.rc
            timed_out = rc == 124                    # the real host (bk.Host.run) turns a TimeoutExpired into Result(124), it does not raise
        except Exception as exc:  # noqa: BLE001 - a hung or missing unit must not stop the night
            rc = 255
            timed_out = True
            log(f"presleep: {unit} could not be run ({type(exc).__name__})")
        if timed_out:
            try:      # `start --wait` timing out only ends the CLIENT: stop the unit so the next one never overlaps a still-running backup
                stopped = host.run(["systemctl", "--user", "stop", unit], timeout=120.0, mutating=True).rc == 0
            except Exception:  # noqa: BLE001
                stopped = False
            if not stopped:
                halt = f"{unit} may still be running (its stop failed)"
        state[unit] = {"rc": rc, "wall_s": round(host.mono() - t0), "at": dt.datetime.fromtimestamp(host.now()).isoformat(timespec="seconds")}
        log(f"presleep: {unit} {'ok' if rc == 0 else f'FAILED rc {rc} - see its journal / log; the night goes on'} in {state[unit]['wall_s']}s")
        try:      # a CHECKPOINT after each unit, atomically: a kill between the backup and the export must not make the next slot take the backup again
            cfg.night_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, sort_keys=True))
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError as exc:
            log(f"presleep: could not record the result ({exc})")
            halt = f"{unit}'s result could not be checkpointed"
        if halt:
            log(f"presleep: STOPPING the sequence: {halt}; the later units wait for the next slot rather than overlap it or repeat a finished one. The night goes on.")
            break
    return state


WINDOW_UNIT = "zoe-night-window.service"


def window_running(cfg: NightCfg, host: "bk.Host") -> str:
    """Why the night window is running right now, or "" when it is not: its systemd unit is active / activating (it covers the window's own pre-sleep phase and the waits
    before the marker exists), or the WINDOW_OPEN marker names a live night_window process other than this one. A stale marker (its writer is gone) does not count."""
    try:
        state = host.run(["systemctl", "--user", "is-active", WINDOW_UNIT], mutating=False).out.strip()
    except Exception:  # noqa: BLE001 - an unreadable unit state falls through to the marker check
        state = ""
    if state in ("active", "activating", "reloading"):
        return f"{WINDOW_UNIT} is {state}"
    try:
        pid = _json(host.read(str(cfg.marker)) or "{}").get("pid")
    except (ValueError, OSError):
        pid = None
    if isinstance(pid, int) and pid != os.getpid() and host.exists(f"/proc/{pid}"):
        try:
            cmd = host.read(f"/proc/{pid}/cmdline")
        except OSError:                                   # the process exited between the two reads: a stale marker, not a window
            return ""
        if "night_window" in cmd and "--presleep" not in cmd and "--restore-only" not in cmd:     # a pre-sleep / restore process that reuses the pid is not the window
            return f"{cfg.marker.name} names the running window (pid {pid})"
    return ""


def presleep_is_stale(cfg: NightCfg, host: "bk.Host") -> bool:
    """For the boot catch-up: True unless the backup succeeded within ``catchup_fresh_h`` hours (today's or yesterday's pre-sleep record)."""
    now = host.now()
    for back in (0, 1):
        day = dt.datetime.fromtimestamp(now - back * 86400)
        try:
            st = json.loads(host.read(str(cfg.night_dir / f"presleep-{day:%Y-%m-%d}.json")) or "{}")
        except (ValueError, OSError):
            continue
        r = st.get(cfg.presleep_units[0], {})
        if r.get("rc") == 0:
            try:
                if now - dt.datetime.fromisoformat(r["at"]).timestamp() < cfg.catchup_fresh_h * 3600:
                    return False
            except (KeyError, ValueError):
                continue
    return True


def load_unit_env(path: Path, environ: "Optional[dict]" = None) -> "list[str]":
    """Load ``KEY=VALUE`` lines of the unit's ``EnvironmentFile`` into ``environ`` (default ``os.environ``) the way systemd does (no ``export``, no shell expansion,
    one pair of surrounding quotes stripped, ``#`` comment lines). The file wins over the shell, as it does for the unit. Returns the NAMES loaded; never a value."""
    env = os.environ if environ is None else environ
    names: "list[str]" = []
    try:
        text = Path(path).read_text()
    except OSError:
        return names
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        env[key] = val
        names.append(key)
    return names


def tcp_reachable(url: str, timeout_s: float = 3.0) -> bool:
    """True when the host:port of a database URL accepts a TCP connection. Never raises, never logs the URL."""
    import socket
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
        with socket.create_connection((u.hostname or "localhost", u.port or 5432), timeout=timeout_s):
            return True
    except (OSError, ValueError):
        return False


REPASS_NOT_INSTALLED = "re-pass runtime not installed: run scripts/setup/setup_omi_repass.sh"


def classify_outcome(outcome: str, rc: int, jobs: "list[dict[str, Any]]", failing: "list[str]") -> str:
    """The headline of the report. ``outcome`` is what the run itself concluded (``ok`` means no exception reached the top); a non-zero exit, a failed job or a
    degraded one must never read ``ok`` (2026-11-11: a rehearsal headline said ``ok - exit 5`` with its job failed)."""
    if outcome != "ok":
        return outcome
    if rc == EXIT_RESTORE_FAILED:
        return "failed: the restore did not complete"
    if failing:
        return f"failed: job(s) {', '.join(failing)}"
    if rc != EXIT_OK:
        return f"failed: exit {rc}"
    degraded = [f"{j['name']}@{j['backend']}" for j in jobs if j.get("preflight_skip") or j.get("status") not in (*OK_JOB_STATUSES, "skipped")]   # covered, best-effort timeout / no time, a preflight skip
    if degraded:
        return f"degraded: {', '.join(degraded)}"
    return outcome


def build_pre_jobs(cfg: NightCfg) -> "list[JobSpec]":
    """The jobs that run BEFORE the 12B loads (``cfg.pre_jobs``). ``omi_repass``: the pendant night re-pass (``zoe-omi-repass.py``) - faster-whisper + ECAPA over the
    recordings since the last pass, CPU, in its own capped scope. Best effort (unfinished recordings carry to the next night), budgeted (``--budget-s``: the pass plans
    inside its own kill time) and clipped so the 12B stage keeps ``cfg.pre_keep_min``. A no-op while ``ZOE_OMI_NIGHT_REPASS`` is off."""
    t = cfg.job_timeout_s
    rh = cfg.rehearse or cfg.rehearse_night            # the night rehearsal's pre-job is the re-pass's own rehearsal (ONE recording, writing nothing)
    ro = cfg.repass_only
    specs = {"omi_repass": JobSpec("omi_repass", ([cfg.py, str(cfg.omi_repass_script)] + (["--rehearse"] if rh else [])) if cfg.omi_repass_script.exists() else [], t.get("omi_repass", 2400.0),
                                   best_effort=not (cfg.rehearse or ro), keep_s=0.0 if (cfg.rehearse or ro) else cfg.pre_keep_min * 60.0, budget_flag="--budget-s",
                                   skip_reason="" if cfg.omi_repass_script.exists() else f"{cfg.omi_repass_script.name} not found")}
    return [specs[j] for j in cfg.pre_jobs if j in specs]


#: the router-train stage needs a full round (~680 GPU steps at ~2.7 s + the model load = ~33 min; the count is fixed, a killed round yields nothing) plus ~15 min for the GGUF export and the
#: two scratch scorings: under this it is skipped, with a line in the report, not started. Must equal router_selftrain.NIGHT_MIN_TRAIN_S + NIGHT_AFTER_TRAIN_RESERVE_S + the 60 s budget margin (a test pins it)
ROUTER_TRAIN_MIN_S = 49 * 60.0


#: the flag registry's truthy set (its bool reader in services/zoe-data, ``_TRUTHY``) - a test pins the parse against ``router_selftrain.py --armed``.
_ARG_TRUTHY = frozenset({"1", "true", "yes", "on"})


def parse_router_selftrain(raw: "Optional[str]") -> bool:
    """The ``--router-selftrain`` VALUE (an argument the night unit expands from its EnvironmentFile: ``--router-selftrain=${ZOE_ROUTER_SELFTRAIN}``) as a bool, by
    the flag registry's bool rule (``env_bool``) with default False: 1/true/yes/on (case- and space-insensitive) = on; empty, 0/false/no/off, or anything unrecognised = off (env_bool
    returns its default, False, for an unrecognised value). Pure. This file never reads ZOE_ROUTER_SELFTRAIN from the environment: an argv value is not an env read."""
    return str(raw or "").strip().lower() in _ARG_TRUTHY


def build_post_jobs(cfg: NightCfg, router_armed: "Optional[bool]" = None) -> "list[JobSpec]":
    """The jobs that run INSIDE the sleep after the 12B jobs (``cfg.post_jobs``). ``router_train``: ``router_selftrain.py --night-train`` - GPU training of the router on the
    mined candidate, export, and offline scoring of candidate and incumbent on one scratch rig; it leaves ``pending.json`` and promotes NOTHING (the ratchet needs the brain and the live
    sidecar, so it runs after the restore: ``build_after_jobs``). Best effort, budgeted (``--budget-s``: it plans inside its own kill time), skipped under ``ROUTER_TRAIN_MIN_S``.
    Never built while ZOE_ROUTER_SELFTRAIN is off: ``router_armed=False`` (the unit passed --router-selftrain off) builds NOTHING - no job, no record, no event, the
    script's path untouched; the night carries no router trace at all. ``None`` (the dry-run plan) looks the script up as before."""
    t = cfg.job_timeout_s
    if router_armed is False:
        return []
    specs = {"router_train": JobSpec("router_train", [cfg.py, str(cfg.selftrain_script), "--night-train"] if cfg.selftrain_script.exists() else [], t.get("router_train", 3300.0),
                                     best_effort=True, keep_s=cfg.post_margin_min * 60.0, budget_flag="--budget-s", min_s=ROUTER_TRAIN_MIN_S,
                                     skip_reason="" if cfg.selftrain_script.exists() else f"{cfg.selftrain_script.name} not found")}
    return [specs[j] for j in cfg.post_jobs if j in specs]


@dataclasses.dataclass(frozen=True)
class FlowStage:
    """One stage of the single night flow (docs/knowledge/night-flow-plan-2026-12-01.md). ``needs`` is what the stage cannot run without; ``budget_s`` is the typical wall time the
    plan counts, ``cap_s`` the hard cap; a ``skippable`` stage is dropped, highest ``priority`` number first, when the time left cannot hold every stage's budget; a stage that fails
    NEVER blocks the restore or the stages after it."""
    name: str
    phase: str                  # pre | listen | think | learn | post
    order: int                  # strictly increasing along the night
    needs: "tuple[str, ...]"    # brain | zoe-data | 12b | gpu | quiet | network | nothing
    budget_s: float
    cap_s: float
    skippable: bool
    priority: int               # post stages: 1 = kept first; 0 = not a post stage / never dropped
    body: str                   # what runs (a unit, a script mode or a built-in phase)


#: The replay stage's cap = the service's own ``TimeoutStartSec`` with the documented quiet-box drop-in (scripts/setup/systemd/zoe-voice-regression.service.d/20-wait-quiet-box.conf:
#: 5400 s = 45 min wait (``--max-wait-s 2700``) + 5 min Postgres wait + 30 min replay + 10 min slack). The wait is part of the service, so the cap must cover it: 1800 s stopped the unit
#: after 30 min of waiting, before the replay began. Planned time (``budget_s``) stays 900 s: the wait only lasts when the box is busy, and the flow's end-by clips the cap anyway.
VOICE_REGRESSION_CAP_S = 5400.0

#: THE STAGE TABLE: the whole night, in order. Order 1-2 run awake (the pre-sleep phase, BEFORE the sleep: the off-box copy of the store happens before the digest mutates it), 3-5 inside the
#: one sleep (the 12B's jobs keep priority: the learn stage only gets what they leave), 6 is the single restore, 7-11 run awake again after it. One stop and one restore per night.
#: Between the restore and stage 7 the window's own CATCH-UP runs (``after_restore``, not a stage of its own): the 4B fallback of every job that did not finish on the 12B, then the weekly
#: index-compaction trigger. Each is a backend-"4B" job whose kill time is clipped to the start of the voice gate (``blackouts[0][0]``, 04:10), so the post stages always start by then
#: and ``plan_after`` - which measures the clock when it runs, AFTER the catch-up - counts their real time. tests/unit/test_night_flow_stages.py pins the worst case (see the flow doc).
FLOW_STAGES: "tuple[FlowStage, ...]" = (
    FlowStage("backup", "pre", 1, ("nothing",), 600.0, 1500.0, False, 0, "zoe-backup.service (presleep)"),
    FlowStage("memory_export", "pre", 2, ("nothing",), 300.0, 1500.0, False, 0, "zoe-memory-export.service (presleep): the copy BEFORE the digest mutates the store"),
    FlowStage("omi_repass", "listen", 3, ("gpu",), 1200.0, 2400.0, True, 0, "pre-job zoe-omi-repass.py (inside the sleep, before the 12B loads)"),
    FlowStage("twelve_b_jobs", "think", 4, ("12b",), 1500.0, 0.0, False, 0, "digest, extract_prepass, dreaming, night_mind, struggle_proposals, self_review, omi_cleanread, omi_day_review"),
    FlowStage("router_train", "learn", 5, ("gpu",), 2940.0, 3300.0, True, 0, "router_selftrain.py --night-train (skipped under 49 min left)"),
    FlowStage("restore", "wake", 6, ("nothing",), 720.0, 720.0, False, 0, "the window's own restore: brain, Kokoro, router sidecar, zoe-data"),
    FlowStage("router_finish", "post", 7, ("brain",), 600.0, 1500.0, True, 4, "router_selftrain.py --finish-pending (only with a candidate pending)"),
    FlowStage("voice_regression", "post", 8, ("brain", "zoe-data", "quiet"), 900.0, VOICE_REGRESSION_CAP_S, True, 2, "zoe-voice-regression.service"),
    FlowStage("serena_restart", "post", 9, ("nothing",), 60.0, 600.0, True, 3, "zoe-serena-pregate-restart.service (after the probe, never before)"),
    FlowStage("offbox_backup", "post", 10, ("nothing", "network"), 900.0, 3600.0, True, 1, "zoe-offbox-backup.service (only when off-box backup is configured on this box)"),
    FlowStage("backup_verify", "post", 11, ("nothing", "network"), 900.0, 2700.0, True, 5, "zoe-backup-verify.service"),
)
POST_STAGE_NAMES = tuple(s.name for s in FLOW_STAGES if s.phase == "post")
#: ``--rehearse-after``: every post stage except ``router_finish`` (its ratchet can deploy a router model: never in a rehearsal), and the run's default length in minutes
REHEARSE_AFTER_STAGES = tuple(n for n in POST_STAGE_NAMES if n != "router_finish")
REHEARSE_AFTER_CAP_MIN = 90.0
#: The stages whose own program exits 3 for "I refused to start" (quiet hours, a busy panel, another harness run, low memory): voice_regression_probe.py and zoe_offbox.py. ``systemctl
#: start --wait`` hides it (a plain 1 for the probe; 0 for the off-box unit, whose ``SuccessExitStatus=3``), so a rehearsal reads the unit's ExecMainStatus. Value = the unit's log.
STAGE_REFUSED_RC = 3
STAGE_REFUSAL_LOGS = {"voice_regression": "voice-regression.log", "offbox_backup": "offbox-backup.log"}
_REFUSAL_LINE = re.compile(r"^(?:REFUSED|refused|ABORT): ")
#: zoe-backup-verify.sh exits 0 for "not due" and for a quiet refusal too; the line it writes for every run says which
_VERIFY_RESULT = re.compile(r"^zoe-backup-verify: result (\S+) onbox=(\S+) offbox=(\S+)", re.M)
#: The POST stages that do not need the sleep, the brain or a quiet household (``needs`` is only nothing / network): the off-box copy of the backup and the restore drill. They run even when
#: the sleep was refused before anything was stopped. Left out on purpose: ``serena_restart`` (needs nothing, but it exists to clear the box for the replay and runs only behind it),
#: ``router_finish`` (needs the brain; swaps the sidecar), ``voice_regression`` (needs a quiet household, the very thing that was missing).
INDEPENDENT_AFTER_STAGES = tuple(s.name for s in FLOW_STAGES if s.phase == "post" and set(s.needs) <= {"nothing", "network"} and s.name != "serena_restart")
#: ``systemctl is-active`` answers that mean a post-stage unit is already running: the flow then skips that stage and never claims (or stops) the unit
UNIT_RUNNING_STATES = ("active", "activating", "deactivating", "reloading", "refreshing")
#: How a post stage starts its unit. NIGHT_FLOW_STAGE=1 (set in the user manager for the length of the stage, always unset after) tells the off-box backup and the restore drill that the
#: caller is the flow AFTER the sleep, so their "the night window owns the box" guards (clock band, night unit active) stand down; an OPEN sleep (the marker) still refuses them.
#: The wrapper asks ONCE MORE whether the unit is already running, as its last act before the start (review on #2778): the driver's own check and its t0 are a process
#: spawn and a set-environment call earlier, and a start someone else made in that gap would have left "inactive" after t0 and so looked like ours. Seen running here = it
#: is NOT started, NOT waited on, and the wrapper exits FLOW_STAGE_FOREIGN_RC (the driver then records the stage as skipped and drops its claim). What is left is the instant
#: between this check and the next command; a unit name shared with hand runs cannot close it from outside systemd (a second start merges into the first one's job).
FLOW_STAGE_FOREIGN_RC = 75
FLOW_STAGE_SCRIPT = ('systemctl --user set-environment NIGHT_FLOW_STAGE=1; '
                     'case "$(systemctl --user is-active "$1" 2>/dev/null)" in ' + "|".join(UNIT_RUNNING_STATES) + ') '
                     f'systemctl --user unset-environment NIGHT_FLOW_STAGE; exit {FLOW_STAGE_FOREIGN_RC};; esac; '
                     'systemctl --user start --wait "$1"; rc=$?; '
                     'systemctl --user unset-environment NIGHT_FLOW_STAGE; exit $rc')
#: the unit a post stage starts (``systemctl --user start --wait``): the unit files stay, their TIMERS are gone (one flow, 2026-12-01)
POST_STAGE_UNITS = {"voice_regression": "zoe-voice-regression.service", "serena_restart": "zoe-serena-pregate-restart.service",
                    "offbox_backup": "zoe-offbox-backup.service", "backup_verify": "zoe-backup-verify.service"}
#: A post stage asked a READ-ONLY question before its unit is started: ``(script, args, rc that means "not configured here", the report's reason)``. The off-box backup is an optional
#: add-on (its owner steps: docs/knowledge/offbox-backup.md); on a box without it the stage is SKIPPED with this reason and the unit is never started, so a box that never set it up gets no
#: failed unit every night. Any other answer (configured, or the question itself failing) starts the unit as before, and a real failure stays a failure.
OFFBOX_NOT_CONFIGURED_RC = 6          # zoe_offbox.py's EXIT_NOT_CONFIGURED (a test pins the two together)
OFFBOX_NOT_CONFIGURED_WHY = "off-box backup is not configured on this box"
POST_STAGE_PRECHECKS = {"offbox_backup": (REPO / "scripts" / "maintenance" / "zoe_offbox.py", ("configured",), OFFBOX_NOT_CONFIGURED_RC, OFFBOX_NOT_CONFIGURED_WHY)}


def flow_stage(name: str) -> FlowStage:
    return next(s for s in FLOW_STAGES if s.name == name)


def build_after_jobs(cfg: NightCfg, router_armed: "Optional[bool]" = None) -> "list[JobSpec]":
    """The POST stages the unit asked for (``cfg.after_stages``), in flow order, as jobs. Each runs AFTER the restore with the brain and zoe-data back: ``router_finish`` is the ratchet half of
    the router stage (live incumbent re-measure, replay gate, the UNCHANGED ratchet, deploy; only with a candidate pending); the others start their existing systemd service and wait for it."""
    t = cfg.job_timeout_s
    jobs: "list[JobSpec]" = []
    for st in (s for s in FLOW_STAGES if s.phase == "post" and s.name in cfg.after_stages):
        common = dict(best_effort=True, priority=st.priority, plan_s=st.budget_s)
        if st.name == "router_finish" and router_armed is False:     # self-training off: the stage is not built at all (no record, no event); the script's path is not looked up
            continue
        if st.name == "router_finish":
            ok = cfg.selftrain_script.exists()
            jobs.append(JobSpec("router_finish", [cfg.py, str(cfg.selftrain_script), "--finish-pending"] if ok else [], t.get(st.name, st.cap_s), min_s=10 * 60.0,
                                grace_s=ROUTER_FINISH_GRACE_S, skip_reason="" if ok else f"{cfg.selftrain_script.name} not found", **common))
        else:
            unit = POST_STAGE_UNITS[st.name]
            jobs.append(JobSpec(st.name, ["bash", "-c", FLOW_STAGE_SCRIPT, "night-flow-stage", unit], t.get(st.name, st.cap_s), min_s=min(st.budget_s, 300.0), unit=unit, **common))
    return jobs


def stage_cleanup_s(job: "JobSpec") -> float:
    """What a POST stage may still take AFTER its kill time, kept inside the flow end: the SIGTERM grace run_watched gives it, then (a unit stage) the driver's bounded
    `systemctl stop` + unset, or (router_finish) the recovery's floor."""
    return job.grace_s + ((STAGE_STOP_TIMEOUT_S + STAGE_UNSET_TIMEOUT_S) if job.unit else 0.0) + (NightWindow.RECOVER_FLOOR_S if job.name == "router_finish" else 0.0)


def plan_after(jobs: "list[JobSpec]", left_s: float) -> "tuple[list[JobSpec], list[JobSpec]]":
    """Which POST stages fit the time left: ``(kept, dropped)``, both in flow order. While the sum of the kept stages' ``plan_s`` exceeds ``left_s`` the stage with the HIGHEST priority number is
    dropped (priority 1 is kept longest). Pure."""
    kept = list(jobs)
    dropped: "list[JobSpec]" = []
    while kept and sum(j.plan_s for j in kept) > left_s:
        victim = max(kept, key=lambda j: j.priority)
        kept.remove(victim)
        dropped.append(victim)
    return kept, [j for j in jobs if j in dropped]


def reflect_summary(res: dict) -> dict:
    """What a ``mpa_window.py --arm ZMA --reflect-only`` JSON says, reduced to the trial table (verdict per K cell, items, wall, calls, prompt peak)."""
    r = (res or {}).get("reflect") or {}
    cells = [{"id": c.get("id"), "verdict": c.get("verdict"), "items": (c.get("evidence") or {}).get("items")} for c in r.get("k_cells") or []]
    graded = [c for c in cells if c["verdict"] in ("PASS", "FAIL", "ERROR")]
    ip = sum(int(c["items"][0]) for c in cells if isinstance(c["items"], (list, tuple)) and len(c["items"]) == 2)
    iN = sum(int(c["items"][1]) for c in cells if isinstance(c["items"], (list, tuple)) and len(c["items"]) == 2)
    why = res.get("error") or res.get("skipped") or res.get("aborted")
    return {"cells": cells, "pass": sum(1 for c in graded if c["verdict"] == "PASS"), "graded": len(graded), "items": [ip, iN], "wall_s": r.get("wall_s"),
            "model_calls": r.get("model_calls"), "prompt_tokens_max": r.get("prompt_tokens_max"), "error": str(why) if why and not r else ""}


def cell_key(k: str) -> bool:
    """A key of the night-mind CLI's ``cells`` object that is a cell verdict (K1 ... K12, K9f), not a counter."""
    return bool(re.fullmatch(r"K\d+f?", str(k)))


_NIGHT_CELL_LINE = re.compile(r"NIGHT_CELL id=(K\d+f?) verdict=(\w+)(?: wall_s=\S+)?(?: run=(\d+))?")


def rebuild_cell_votes(text: str, runs: int) -> "tuple[dict[str, str], dict[str, list[str]]]":
    """The cells' verdicts from the CLI's per-cell log lines alone (the run was killed or crashed before its JSON): ``(verdicts, votes)``.

    A line carries its run index (``run=N``); an older log without it counts the cell's n-th line as run n. The verdict is the MAJORITY over the ``runs`` the window asked for, by the CLI's rule
    (a strict majority passes, a tie fails, an ERROR is a vote against, a SKIP is not a vote), and a cell whose missing runs could still change the answer is ``INCOMPLETE`` - never the verdict
    of the runs that happened to finish. ``votes[k]`` lists the run slots in order, ``MISSING`` where the log has none."""
    runs = max(1, int(runs or 1))
    slots: "dict[str, dict[int, str]]" = {}
    seen: "dict[str, int]" = {}
    for m in _NIGHT_CELL_LINE.finditer(text):
        k, v, r = m.group(1), m.group(2), m.group(3)
        idx = int(r) if r is not None else seen.get(k, 0)
        seen[k] = seen.get(k, 0) + 1
        slots.setdefault(k, {})[idx] = v
    verdicts: "dict[str, str]" = {}
    votes: "dict[str, list[str]]" = {}
    for k, got in slots.items():
        votes[k] = [got.get(i, "MISSING") for i in range(max(runs, max(got) + 1))]
        cast = [v for v in votes[k] if v not in ("SKIP", "MISSING")]
        missing = votes[k].count("MISSING")
        passes = cast.count("PASS")
        total = len(votes[k]) - votes[k].count("SKIP")                  # the votes this cell would have if every missing run came in
        if not cast and not missing:
            verdicts[k] = "SKIP"
        elif passes * 2 > total:
            verdicts[k] = "PASS"                                         # decided: the missing runs cannot take the majority away
        elif (passes + missing) * 2 <= total:
            verdicts[k] = "ERROR" if cast.count("FAIL") == 0 and cast else "FAIL"      # decided against: even if every missing run passed it would not be a strict majority
        else:
            verdicts[k] = "INCOMPLETE"
    return verdicts, votes


SPEED_LINES = 60
#: the dry run's stand-in for the 12B's speed: the last real probe (run 20261009-182701, ngl 34); the real run measures its own
PLAN_DECODE_TPS, PLAN_PREFILL_TPS, PLAN_LOAD_S = 6.24, 158.7, 90.0
#: seconds the cap must still have (``time_left_s``, which is already net of the restore reserve and bounded by ``--end-by``) for the ONE retry of a failed 12B start to be
#: worth making: stop the failed server and compact (~2 min), load and probe again (``PLAN_LOAD_S``), and still leave the jobs' own minimum (``exec_job`` skips a job under 120 s).
LOAD_RETRY_MIN_LEFT_S = PLAN_LOAD_S + 120.0 + 120.0
#: 2026-11-02: attempt 2 failed too (the 4th night in 6 whose first start died on cudaMalloc / NvMap error 12 with 9 GB "available" but only ~4 GB in free blocks of 2 MB and up), and the
#: night was lost. Three attempts, the last with fewer GPU layers.
LOAD_MAX_ATTEMPTS = 3
LOAD_LAST_RESORT_NGL_DROP = 6
LOAD_MIN_NGL = 20
#: A MemAvailable dip under the floor is not an abort at once (2026-10-29 / 10-30: omi_day_review was killed at 1,156 and 1,193 MiB against a 1,200 floor, 9 and 22 minutes into its run, and
#: the rest of the night went with it). Between ``FLOOR_HARD_FRACTION`` x floor and the floor the window polls for ``FLOOR_GRACE_S`` for a recovery; under the hard fraction it aborts at once.
FLOOR_GRACE_S = 120.0
FLOOR_HARD_FRACTION = 0.6


def speed_prompt() -> str:
    """A fixed ~1.5k-token synthetic prompt (invented names) for the one speed probe: prefill and decode tok/s of whatever model just loaded."""
    notes = "\n".join(f"Note {i}: Aldo watered the ferns in Bergvik on day {i} and Tove practised the cello after tea." for i in range(1, SPEED_LINES + 1))
    return notes + "\nIn one sentence: who practised the cello, and what did Aldo water?"


# ── the box's clocks and heat, and a decode figure that means something ──────
# Finding of 2026-10-09 (docs/knowledge/night-window.md section 13): the "12B decode 6.24 tok/s at 18:27, 3.9 tok/s at 19:38 at identical levers" was NOT a slower
# machine. The probe's prompt ends "In one sentence: ...", so the model answers in 16 tokens, and tok/s over 16 tokens is dominated by one stall at the start of
# the first generation (3,845 ms for the 16 tokens against 2,402 ms an hour earlier). The same server, one request later, decoded 6.5-6.7 tok/s over 100-640 tokens
# in BOTH runs (journal: 54 calls of 64+ tokens at a median 6.89 / weighted 6.63; 18 calls at a median 6.56 / weighted 6.56). Every budget the window derives from
# the probe (the digest's timeout scale, the cells budget, the night mind's --decode-tok-s) therefore inherits that noise. Two changes: (1) a first sample under
# ``STEADY_MIN_TOKENS`` is followed by a steady probe that generates 96 tokens, and the steady figure is the one the window uses; (2) the box's heat, clocks, power mode and
# CPU load are logged before the load and at the probe, with a WARNING (never a refusal) when something is off, so a genuinely slow night names its cause.
STEADY_MIN_TOKENS = 48
STEADY_PROMPT = "List sixty different small jobs a gardener might do in spring, one per line, numbered, no commentary."
THROTTLE_WARN_C = 85.0              # the Orin's lowest throttle trip is 95 C (thermal_zone trip_point_*_temp: 95000, 99000, critical 104500): warn 10 C before it
BUSY_WARN_PCT = 30.0                # CPU busy before the 12B starts, with Zoe's own services stopped: something else is on the box (pytest, an agent, a build)
THERMAL_ZONES = tuple(range(12))
SYS_GPU = "/sys/devices/platform/17000000.gpu/devfreq/17000000.gpu"
SYS_CPU0 = "/sys/devices/system/cpu/cpu0/cpufreq"
SYS_THERMAL = "/sys/devices/virtual/thermal"


def _num(text: str) -> "Optional[float]":
    try:
        return float(str(text).strip().split()[0])
    except (ValueError, IndexError):
        return None


def parse_cpu_busy(a: str, b: str) -> "Optional[float]":
    """CPU busy % between two readings of the first line of /proc/stat (user nice system idle iowait irq softirq steal)."""
    def fields(text: str) -> "Optional[list[float]]":
        for line in str(text).splitlines():
            if line.startswith("cpu "):
                try:
                    return [float(x) for x in line.split()[1:9]]
                except ValueError:
                    return None
        return None
    fa, fb = fields(a), fields(b)
    if not fa or not fb or len(fa) < 5 or len(fb) < 5:
        return None
    total = sum(fb) - sum(fa)
    idle = (fb[3] + fb[4]) - (fa[3] + fa[4])
    if total <= 0:
        return None
    return round(100.0 * (1.0 - idle / total), 1)


def clock_warnings(state: "dict[str, Any]", phase: str) -> "list[str]":
    """What in a box reading could make the 12B slow. Pure. Warnings only: a slow night is still a night (the jobs' budgets follow the measured speed)."""
    out: "list[str]" = []
    t = state.get("temp_max_c")
    if t is not None and t >= THROTTLE_WARN_C:
        out.append(f"the SoC is at {t:.0f} C ({state.get('temp_zone')}): the Orin throttles from 95 C, so decode may be slow")
    mode = state.get("power_mode")
    if mode and not str(mode).upper().startswith("MAXN"):
        out.append(f"power mode is {mode}, not MAXN: the CPU / GPU clocks are capped")
    for what, cur, mx, lo, avail in (("GPU", state.get("gpu_cur_hz"), state.get("gpu_max_hz"), state.get("gpu_min_hz"), state.get("gpu_avail_max_hz")),
                                     ("CPU", state.get("cpu_cur_khz"), state.get("cpu_max_khz"), state.get("cpu_min_khz"), state.get("cpu_hw_max_khz"))):
        if mx and avail and mx < 0.95 * avail:
            out.append(f"{what} max clock is capped at {mx / avail * 100:.0f} % of the hardware maximum (a power or thermal cap)")
        if cur and mx and lo and lo >= 0.99 * mx and cur < 0.9 * mx:       # min == max (jetson_clocks): any dip is a throttle, not an idle governor
            out.append(f"{what} is running at {cur / mx * 100:.0f} % of its pinned clock")
    if state.get("governor") not in (None, "", "performance", "schedutil") :
        out.append(f"CPU governor is {state.get('governor')}")
    busy = state.get("cpu_busy_pct")
    if phase == "pre-load" and busy is not None and busy >= BUSY_WARN_PCT:
        out.append(f"the CPUs are {busy:.0f} % busy with Zoe's services stopped: something else is running and shares the memory bandwidth the 12B's CPU layers need")
    la = state.get("loadavg1")
    if phase == "pre-load" and la is not None and la >= 4.0:
        out.append(f"1-minute load average {la:.1f} on 8 cores before the 12B starts")
    return out


def describe_state(state: "dict[str, Any]") -> str:
    def mhz(x: "Optional[float]", div: float) -> str:
        return "?" if not x else f"{x / div:.0f}"
    return (f"tj {state.get('temp_max_c', '?')} C ({state.get('temp_zone', '?')}); GPU {mhz(state.get('gpu_cur_hz'), 1e6)}/{mhz(state.get('gpu_max_hz'), 1e6)} MHz; "
            f"CPU0 {mhz(state.get('cpu_cur_khz'), 1e3)}/{mhz(state.get('cpu_max_khz'), 1e3)} MHz {state.get('governor') or '?'}; power mode {state.get('power_mode') or '?'}; "
            f"load {state.get('loadavg1', '?')}" + (f"; CPU busy {state['cpu_busy_pct']} %" if state.get("cpu_busy_pct") is not None else ""))


def summary_line(rec: "dict[str, Any]") -> str:
    """ONE line for the journal: how the night went, in words and counts only (never a job's output). Each job reads ``name:status@backend``, except that a job whose outcome is
    ``off`` or ``idle`` (``job_outcome``) says so instead of its raw ``ok``; the counts ``ran= idle= off= skipped= failed=`` follow the same rule."""
    recs = rec.get("jobs") or []
    labels = []
    for j in recs:
        out = job_outcome(j)[0]
        labels.append(f"{j.get('name')}:{out if out in ('off', 'idle') else j.get('status')}@{j.get('backend')}")
    jobs = ",".join(labels) or "-"
    counts = " ".join(f"{k}={v}" for k, v in outcome_counts(recs).items())
    sp = (rec.get("speed") or {}).get("12B") or {}
    a = rec.get("arith") or {}
    outcome = re.sub(r"\s+", " ", str(rec.get("outcome", "?")))[:90]
    return (f"NIGHT_WINDOW_SUMMARY run={rec.get('run_id', '?')} outcome={outcome!r} exit={rec.get('exit', '?')} min={rec.get('elapsed_min', '?')}/{rec.get('cap_min', '?')} "
            f"levers={a.get('chosen', '-')!r} decode_tps={sp.get('decode_tps', '-')}{' DECODE_SLOW' if rec.get('decode_alert') else ''} {counts}"
            f" jobs={jobs} restore={str(rec.get('restore_status') or '-')[:60]!r}")


def latest_night_summary(report_dir: Path) -> str:
    """The summary line of the newest REAL night report (mode ``night``) in ``report_dir``, or a line saying there is none. Read-only."""
    best: "tuple[float, dict]" = (-1.0, {})
    try:
        for f in report_dir.glob("*.json"):
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("mode") == "night" and f.stat().st_mtime > best[0]:
                best = (f.stat().st_mtime, d)
    except OSError:
        pass
    return summary_line(best[1]) if best[1] else "NIGHT_WINDOW_SUMMARY none: no night report yet (refused before anything ran, or no run)"


#: THIS run's post-stage units (``NightWindow.own_stage``): one file per run, keyed by systemd's ``INVOCATION_ID`` (by hand: the driver's pid), ``{"stages": {unit: {"pre", "id"}}}``.
#: ``pre`` is the unit's systemd InvocationID read BEFORE the start (the unit was inactive then: a running unit is skipped, never recorded) and ``t0_us`` the driver's CLOCK_MONOTONIC
#: just before its start; ``id`` is filled only once the driver has SEEN the unit running under a NEW InvocationID whose ``InactiveExitTimestampMonotonic`` is at or after ``t0_us``
#: - proof that the run it is watching is the one it started (a start someone else made between the check and ours left "inactive" before t0 and is never claimed). The unit's exit net (``--stop-own-stages``, ExecStopPost, same
#: INVOCATION_ID) stops a unit ONLY while its current InvocationID still equals the recorded ``id``: never a backup, drill or replay someone else started (before, during or
#: after this run), never a unit whose start was never confirmed, nothing after a retry slot that skipped (no file). The accepted side of the crash window: a run killed between the
#: start and the confirmation (one poll, seconds) leaves its stage unit running UNOWNED - a backup that finishes beats a stopped foreign one. NIGHT_FLOW_STAGE is unset whenever the
#: file lists any unit, confirmed or not (the only setter is this run's stage wrapper, which unsets it itself whenever it returns). Files of other invocations are never acted on;
#: ones older than ``OWN_STAGES_STALE_H`` are deleted by the next exit net.
OWN_STAGES_PREFIX = "own-stages-"
OWN_STAGES_STALE_H = 48.0
#: the driver's bound on `systemctl --user stop <stage unit>` (the stage units keep systemd's 90 s default TimeoutStopSec) and on the unset that follows it
STAGE_STOP_TIMEOUT_S = 120.0
STAGE_UNSET_TIMEOUT_S = 30.0


def own_stages_key(invocation: "Optional[str]" = None) -> str:
    inv = os.environ.get("INVOCATION_ID", "") if invocation is None else invocation
    return inv or f"pid{os.getpid()}"


def own_stages_path(cfg: "NightCfg", key: str) -> Path:
    return cfg.night_dir / (OWN_STAGES_PREFIX + (re.sub(r"[^A-Za-z0-9_-]", "", key)[:64] or "none") + ".json")


def read_own_stages(path: Path) -> "dict[str, dict[str, str]]":
    """``{unit: {"pre", "id"}}`` from a run file, only names that are post-stage units (a damaged or foreign file can never make the net stop anything else). An entry without a
    confirmed ``id`` (including an old ``{"units": [...]}`` file) is never stopped."""
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    raw = d.get("stages")
    if not isinstance(raw, dict):
        raw = {u: {} for u in d.get("units", []) if isinstance(u, str)} if isinstance(d.get("units"), list) else {}
    return {u: {"pre": str((r or {}).get("pre") or ""), "id": str((r or {}).get("id") or ""), "t0_us": str((r or {}).get("t0_us") or "")} for u, r in raw.items()
            if u in POST_STAGE_UNITS.values() and isinstance(r, dict)}


def unit_invocation(host: "bk.Host", unit: str) -> str:
    """The unit's current systemd InvocationID ('' when unknown). Read-only."""
    try:
        return host.run(["systemctl", "--user", "show", "-p", "InvocationID", "--value", unit], mutating=False).out.strip()
    except Exception:  # noqa: BLE001 - unknown is never proof of ownership
        return ""


def unit_inactive_exit_us(host: "bk.Host", unit: str) -> "Optional[int]":
    """systemd's ``InactiveExitTimestampMonotonic`` for the unit: CLOCK_MONOTONIC microseconds of the moment it last left "inactive" (its start job began executing).
    None when it cannot be read, parsed, or was never set (0): unknown is never proof of ownership."""
    try:
        v = int(host.run(["systemctl", "--user", "show", "-p", "InactiveExitTimestampMonotonic", "--value", unit], mutating=False).out.strip())
    except Exception:  # noqa: BLE001
        return None
    return v if v > 0 else None


def owned_now(host: "bk.Host", unit: str, rec_id: str) -> bool:
    """True only when ``unit`` is running under exactly the InvocationID this run confirmed as its own start."""
    if not rec_id:
        return False
    try:
        state = host.run(["systemctl", "--user", "is-active", unit], mutating=False).out.strip()
    except Exception:  # noqa: BLE001
        return False
    return state in UNIT_RUNNING_STATES and unit_invocation(host, unit) == rec_id


def stop_own_stages(cfg: "NightCfg", invocation: str, host: "bk.Host", log: "Callable[[str], None]" = print) -> int:
    """The unit's exit net (``--stop-own-stages``): stop the post-stage units THIS invocation started and has not seen finish, unset NIGHT_FLOW_STAGE if it still had one open,
    remove its file, and delete stale files of other invocations (never stopping anything for them). No INVOCATION_ID (a hand run) = nothing to identify, nothing stopped. Exit 0."""
    if invocation:
        path = own_stages_path(cfg, invocation)
        recs = read_own_stages(path)
        stopped: "list[str]" = []
        for u, r in recs.items():
            if not owned_now(host, u, r["id"]):
                log(f"stop-own-stages: {u} left alone ({'its start was never confirmed' if not r['id'] else 'not running under the invocation this run started'})")
                continue
            try:
                host.run(["systemctl", "--user", "stop", u], timeout=STAGE_STOP_TIMEOUT_S)
                stopped.append(u)
            except Exception as exc:  # noqa: BLE001 - one unit never keeps the next running
                log(f"stop-own-stages: could not stop {u} ({type(exc).__name__})")
        if recs:
            try:
                host.run(["systemctl", "--user", "unset-environment", "NIGHT_FLOW_STAGE"], timeout=STAGE_UNSET_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001
                log(f"stop-own-stages: could not unset NIGHT_FLOW_STAGE ({type(exc).__name__})")
        log(f"stop-own-stages: {'stopped ' + ', '.join(stopped) if stopped else 'nothing of this run was left running'}")
        with contextlib.suppress(OSError):
            path.unlink()
    else:
        log("stop-own-stages: no INVOCATION_ID (not run by the unit); nothing to identify, nothing stopped")
    cutoff = time.time() - OWN_STAGES_STALE_H * 3600.0
    with contextlib.suppress(OSError):
        for f in cfg.night_dir.glob(OWN_STAGES_PREFIX + "*.json"):
            with contextlib.suppress(OSError):
                if f.stat().st_mtime < cutoff:
                    f.unlink()                       # an old file is only deleted, never acted on
    return EXIT_OK


#: ``--skip-if-done`` leaves this note when a retry slot (03:05, 03:15) did nothing; the unit's ExecStopPost ``--summary`` of THAT invocation (same systemd ``INVOCATION_ID``) then prints
#: one NIGHT_WINDOW_RETRY_SKIPPED line instead of a second (and third) copy of the night's NIGHT_WINDOW_SUMMARY. One summary line per night.
RETRY_SKIP_FILE = "retry-skipped.json"


def note_retry_skip(cfg: NightCfg, invocation: str, why: str) -> None:
    """Record that this invocation was a retry slot that skipped. Best effort: a note that cannot be written only means the old (duplicate) summary line."""
    reason = "already-ran" if "already ran" in why else "nothing-to-retry"
    try:
        cfg.night_dir.mkdir(parents=True, exist_ok=True)
        (cfg.night_dir / RETRY_SKIP_FILE).write_text(json.dumps({"invocation": invocation, "reason": reason, "why": why, "at": dt.datetime.now().isoformat(timespec="seconds")}))
    except OSError:
        pass


def summary_for_invocation(cfg: NightCfg, invocation: str) -> str:
    """The ``--summary`` line. Run by the unit's ExecStopPost (systemd gives it the unit's ``INVOCATION_ID``): when THIS invocation was a retry slot that skipped, a distinct
    ``NIGHT_WINDOW_RETRY_SKIPPED`` line - never a repeat of the night's summary. Otherwise (and always by hand, with no INVOCATION_ID) the newest real night's summary. Read-only."""
    if invocation:
        try:
            note = json.loads((cfg.night_dir / RETRY_SKIP_FILE).read_text())
        except (OSError, ValueError):
            note = {}
        if isinstance(note, dict) and note.get("invocation") == invocation:
            return f"NIGHT_WINDOW_RETRY_SKIPPED reason={note.get('reason', '?')} at={note.get('at', '?')}: this retry slot did nothing ({str(note.get('why', ''))[:120]}); tonight's summary is the earlier line"
    return latest_night_summary(cfg.report_dir)


# ── the window ───────────────────────────────────────────────────────────────

class NightWindow(bk.Window):
    """The bake-off's ``Window`` (lock, compaction, buddyinfo, quiet checks, blackout maths) with the night window's own preflight, stops, lever choice, jobs and restore."""

    def __init__(self, cfg: NightCfg, host: bk.Host, log: "Callable[[str], None]", *, dry: bool = False, run_id: str = "", mode: str = "night"):
        super().__init__(cfg, host, log, dry=dry, run_id=run_id)
        self.event_failures = 0
        self.attempt_errors: "list[str]" = []
        self.log = self.safe_log(self.log)             # a log write that fails never raises into a step (the restore's verdicts above all)
        self.test_lane_fd: "Optional[int]" = None
        self.cfg: NightCfg = cfg
        self.mode = mode
        self.job_extra_env: "dict[str, str]" = {}     # a scale_caps profile's measured rates for ITS jobs only (``run_jobs``); empty = main's job env
        self.cap_min = cfg.cap_min
        self.end_by_epoch: "Optional[float]" = None     # the absolute --end-by deadline, set once per preflight (``end_by_deadline``)
        self.floor_armed = False
        self.stack_stopped = False                     # the sleep/stop phase STARTED at least once (kept after the restore clears ``stopped``): a refusal after it is not a no-op night
        self.stopped: "list[str]" = []                 # units this window stopped and has not brought back yet (stop order)
        self.stop_set: "tuple[str, ...]" = ()
        self.t_down: "dict[str, float]" = {}
        self.stop_epoch: "dict[str, float]" = {}
        self.up_s: "dict[str, float]" = {}
        self.parked_text = ""
        self.sizes: "dict[str, int]" = {}
        self.levers: "Optional[Levers]" = None
        self.dry_refusals: "list[str]" = []
        self.jobs: "list[dict[str, Any]]" = []
        self.speed: "dict[str, Any]" = {}
        self.trial_results: "dict[str, Any]" = {}
        self.rec: "dict[str, Any]" = {"run_id": self.run_id, "mode": mode, "events": [], "arith": {}, "restore": {}, "notes": []}
        self.outcome = "not started"
        self.restore_ok: "Optional[bool]" = None
        self.refuse_start = ""                               # set by main() from --refuse-start: the launcher could not get the deploy's start lock; this run starts nothing
        self.started_iso = dt.datetime.fromtimestamp(host.now()).isoformat(timespec="seconds")
        self.report_paths: "list[Path]" = []
        self.marker_owner_alive = False
        self.marker_owner_proven = False
        self.marker_state = "open"
        self.fallback_allowed = True                   # False after a refusal for the HOUR: a manual run in daylight must not start the night's jobs
        self.last_load_why = ""                        # the diagnosis of the most recent failed 12B start
        self.load_ok = False                           # the 12B became healthy at least once on this run
        self.load_recorded = False                     # ``record_load`` has written this run's result to load_failures.json
        self.profile_name = cfg.night_profile or DEFAULT_NIGHT_PROFILE      # the profile being loaded: --night-profile, or 12b after a fallback
        self.profile_sizes: "dict[str, int]" = {}                            # a fixed profile's arithmetic entry (its RESIDENT bytes)
        #: the night proxy's constructor (a seam: the tests hand in a double); started only by a profile with a proxy, stopped on every way out of ``run_jobs``
        self.proxy_factory: "Callable[[str, str, str, float], Any]" = lambda upstream, profile, stats, speed: nlp.NightLLMProxy(upstream, profile, stats, speed_scale=speed)
        self.after_end_epoch: "Optional[float]" = None  # ``--rehearse-after``: when its stages must be over (start + cap); None = the night's ``flow_end``
        self.night_lost = ""                           # non-empty = the 12B never loaded on this night (after the one retry): the morning ALARM says why

    # ── bookkeeping ──
    def safe_log(self, fn: "Callable[..., None]") -> "Callable[..., None]":
        """``fn`` that never raises: a failed write falls back to one stderr line and is counted in ``event_failures`` (the restore's status says so)."""
        def wrapped(msg, *a, **k):
            try:
                return fn(msg, *a, **k)
            except Exception as exc:  # noqa: BLE001
                self.event_failures = getattr(self, "event_failures", 0) + 1
                try:
                    print(f"night_window: could not write a log line ({type(exc).__name__}): {str(msg)[:200]}", file=sys.stderr, flush=True)
                except Exception:  # noqa: BLE001
                    pass
        return wrapped

    def event(self, msg: str) -> None:
        """Log + remember one event. NEVER raises: an event is bookkeeping and must not decide any unit's fate (a log write that fails used to bubble into a restore step and mark a healthy
        brain failed). A failed write falls back to a plain stderr line and is counted in ``event_failures`` so the restore's status can say so."""
        try:
            self.log(msg)
        except Exception as exc:  # noqa: BLE001
            self.event_failures = getattr(self, "event_failures", 0) + 1
            try:
                print(f"night_window: could not write an event ({type(exc).__name__}): {msg[:200]}", file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001
                pass
        try:
            ev = self.rec["events"]
            if len(ev) < 400:
                ev.append({"t_min": round(self.elapsed_min(), 1), "msg": msg[:400]})
        except Exception:  # noqa: BLE001
            self.event_failures = getattr(self, "event_failures", 0) + 1

    def time_left_s(self) -> float:
        return max(0.0, (self.cap_min - self.cfg.reserve_min - self.elapsed_min()) * 60.0)

    def refuse(self, why: str) -> None:
        """A failed precondition: a refusal in a real run (nothing changed yet), a log line in the dry run (it goes on to print the plan)."""
        if self.dry:
            self.dry_refusals.append(why)
            self.log("DRY-RUN: a real run started now would be REFUSED: " + why)
            return
        raise Refused(why)

    def guard(self) -> None:
        if self.abort_flag:
            raise Aborted(self.abort_flag)
        if self.dry:
            return
        if self.elapsed_min() >= self.cap_min:
            raise Aborted(f"hard cap {self.cap_min:.0f} min reached")
        if self.floor_armed:
            m = self.mem()
            if m < self.cfg.min_avail_mb:
                self.floor_dip(m)

    def floor_dip(self, m: float) -> None:
        """MemAvailable is under the floor. Under ``FLOOR_HARD_FRACTION`` x floor: abort at once. Between that and the floor: poll for up to ``FLOOR_GRACE_S`` for a recovery (a
        transient dip from an agent or a job's burst ended two nights' omi_day_review, 7 and 44 MiB under the line), bounded by the hard cap; abort when it does not come back.
        Either way the largest resident programs are logged first, so the next abort names its cause."""
        floor = self.cfg.min_avail_mb
        hard = floor * FLOOR_HARD_FRACTION
        why = f"MemAvailable {m:.0f} MB < {floor:.0f} MB floor"
        self.event(f"{why}: " + self.who_holds_memory() + ("" if m < hard else f"; waiting up to {FLOOR_GRACE_S:.0f}s for it to recover before aborting"))
        t0 = self.host.mono()
        while m >= hard and m < floor:
            if self.host.mono() - t0 >= FLOOR_GRACE_S or self.time_left_s() <= 5.0:
                raise Aborted(f"{why} (still under it after {self.host.mono() - t0:.0f}s)")
            self.host.sleep(min(5.0, max(0.0, self.time_left_s())))
            m = self.mem()
        if m < hard:
            raise Aborted(f"MemAvailable {m:.0f} MB < {hard:.0f} MB (the hard floor, {FLOOR_HARD_FRACTION:.0%} of {floor:.0f})")
        self.event(f"MemAvailable back to {m:.0f} MB after {self.host.mono() - t0:.0f}s: carrying on")

    def who_holds_memory(self) -> str:
        """The largest resident programs by name and MiB (never arguments) plus swap in use: the evidence a floor dip leaves behind."""
        try:
            _rest, top = self.other_consumers({}, self.mem())
            swap = {}
            for line in self.host.read(self.cfg.meminfo).splitlines():
                k, _, v = line.partition(":")
                if k in ("SwapTotal", "SwapFree") and v.split():
                    swap[k] = int(v.split()[0]) / 1024.0
            used = f"; swap in use {swap['SwapTotal'] - swap['SwapFree']:.0f} MiB" if len(swap) == 2 else ""
            return "largest resident programs, name and MiB: " + ", ".join(top) + used
        except Exception as exc:  # noqa: BLE001 - diagnostics must never turn a dip into a crash
            return f"(holders unreadable: {type(exc).__name__})"

    def mark_restore_failed(self) -> None:
        """The restore gave up: say so IN the marker, so a retry that finds the lock held by someone else never mistakes this still-running (report-writing) owner for a window
        that will wake the house."""
        self.marker_state = "restore_failed"
        self.write_marker()

    def write_marker(self) -> None:
        """The restore-only safety net: written BEFORE each stop, so a window killed half way can still be undone (the shell wrapper reads it)."""
        if self.dry:
            return
        self.cfg.night_dir.mkdir(parents=True, exist_ok=True)
        try:
            starttime, boot_id = proc_starttime(Path("/proc/self/stat").read_text()), Path(BOOT_ID_PATH).read_text().strip()
        except OSError:
            starttime, boot_id = None, ""
        # ``state``: "open" while this window still owes (and will do) the restore; "restore_failed" once its restore gave up (``mark_restore_failed``). A retry may treat
        # ONLY an "open" marker of a proven-live owner as "nothing to do": after a failed restore the owner is still alive for a moment (it writes its report) but owes nothing more.
        write_atomic(self.cfg.marker, json.dumps({"pid": os.getpid(), "starttime": starttime, "boot_id": boot_id, "state": self.marker_state, "run_id": self.run_id, "mode": "rehearse-night" if self.cfg.rehearse_night else self.mode, "started": self.started_iso,
                                               "stopped": list(self.stopped), "transients": sorted(NIGHT_UNITS.values())}))

    # ── time ──
    def end_by_deadline(self) -> float:
        """The ABSOLUTE ``--end-by`` deadline (epoch seconds), fixed by the first call of a preflight and then never recomputed. A recomputed "next 03:00" slides a MISSED deadline
        a whole day forward (a run that waited from 02:20 to 03:05 for a quiet box would get a fresh cap against tomorrow's 03:00 and stop Zoe after the requested restore time)."""
        if self.end_by_epoch is None:
            now_e = self.host.now()
            now = dt.datetime.fromtimestamp(now_e)
            end_min = REHEARSE_NIGHT_QUIET[0] if self.cfg.rehearse_night else self.cfg.end_by       # a rehearsal's ONE end: the next 01:50, never the night's 03:55
            to_end = end_min - (now.hour * 60 + now.minute + now.second / 60.0)
            if to_end <= 0:
                to_end += 1440.0
            self.end_by_epoch = now_e + to_end * 60.0
        return self.end_by_epoch

    def compute_cap(self) -> float:
        """The cap in minutes: ``--cap-min``, bounded by the time left before the fixed absolute deadline (negative once that deadline has passed)."""
        return min(self.cfg.cap_min, (self.end_by_deadline() - self.host.now()) / 60.0)

    def blackout_conflict(self) -> str:
        """The voice-gate window this run (now .. now + cap) would overlap. Trial runs (and a zoe-data kept up) also avoid 03:00, when zoe-data's digest loop fires."""
        now = dt.datetime.fromtimestamp(self.host.now())
        start = now.hour * 60 + now.minute
        end = start + self.cap_min
        spans = list(self.cfg.blackout_list)
        if self.cfg.exploratory and self.cfg.stop_zoe_data:
            spans.append((179, 181))               # a trial / sweep has no digest job: zoe-data down across 03:00 would silently skip that night's digest
        if not self.cfg.stop_zoe_data:
            spans += [(179, 181)] + ([(239, 241)] if now.weekday() == 6 else [])    # zoe-data stays up: its 03:00 digest and Sunday 04:00 consolidation would hit a dead brain
        for a, b in spans:
            for shift in (0, 1440):
                if start < b + shift and end > a + shift:
                    return f"a {self.cap_min:.0f}-minute window from {now:%H:%M} would overlap {a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d} ({'the voice gate' if (a, b) in self.cfg.blackout_list else 'a zoe-data maintenance loop'})"
        return ""

    # ── units ──
    def unit_state(self, unit: str) -> str:
        return self.host.run(["systemctl", "--user", "is-active", unit], mutating=False).out.strip()

    def unit_held_mib(self, unit: str) -> float:
        """What the unit's cgroup holds (``memory.current``: anon + page cache + kernel + the pinned model), the number that comes back when it stops. Falls back to the
        summed PSS of its processes. Measured 2026-10-09: the brain's cgroup held 6,046 MiB while its smaps PSS was 2,835 (the model's pinned pages are in neither RSS nor PSS)."""
        cg = self.host.run(["systemctl", "--user", "show", "-p", "ControlGroup", "--value", unit], mutating=False).out.strip()
        cur = self.host.read(f"/sys/fs/cgroup{cg}/memory.current").strip() if cg else ""
        if cur.isdigit():
            return round(int(cur) / MIB, 1)
        procs = self.host.read(f"/sys/fs/cgroup{cg}/cgroup.procs") if cg else ""
        return round(sum(parse_pss_kb(self.host.read(f"/proc/{int(x)}/smaps_rollup")) for x in procs.split() if x.isdigit()) / 1024.0, 1)

    def other_consumers(self, held: "dict[str, float]", avail: float) -> "tuple[float, list[str]]":
        """Memory held by everything the window does NOT stop: MemTotal - MemAvailable - the stop set's cgroups; and the largest resident programs (name and RSS only, never arguments)."""
        total = 0.0
        for line in self.host.read(self.cfg.meminfo).splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) / 1024.0
        rest = max(0.0, total - avail - sum(held.values())) if total else 0.0
        by: "dict[str, float]" = {}
        for line in self.host.run(["ps", "-eo", "rss=,comm="], mutating=False).out.splitlines():
            kb, _, comm = line.strip().partition(" ")
            if kb.isdigit() and comm.strip():
                by[comm.strip()] = by.get(comm.strip(), 0.0) + int(kb) / 1024.0
        top = [f"{c} {v:.0f}" for c, v in sorted(by.items(), key=lambda kv: -kv[1])[:8]]
        return rest, top

    def busy_now(self) -> str:
        """A nightly timer job is running (they share the DB, the palace and, for training, the brain), or LoRA training holds its lock."""
        for u in self.cfg.busy_units:
            if self.unit_state(u) in ("active", "activating", "reloading"):
                return f"{u} is running"
        raw = self.host.read(self.cfg.training_lock).strip()
        if raw.isdigit() and self.host.exists(f"/proc/{raw}"):
            return f"the nightly training cycle holds {self.cfg.training_lock} (pid {raw})"
        return ""

    def wait_until_idle(self) -> str:
        deadline = self.host.mono() + self.cfg.busy_wait_max_min * 60.0
        while True:
            why = self.busy_now()
            if not why:
                return ""
            if self.dry:
                self.log(f"DRY-RUN: would WAIT, polling every {self.cfg.busy_poll_s:.0f}s: {why}")
                return why
            if self.host.mono() >= deadline:
                raise Refused(f"still busy after {self.cfg.busy_wait_max_min:.0f} min: {why}")
            self.log(f"waiting: {why}")
            self.host.sleep(max(0.0, min(self.cfg.busy_poll_s, deadline - self.host.mono())))

    def poll_health(self, url: str, ok: "Callable[[str], bool]", timeout_s: float, unit: "Optional[str]" = None, guard: bool = True) -> bool:
        """True once ``ok(body)`` holds at ``url``; False on the timeout or when ``unit`` has died (checked every third poll). Never raises except through ``guard``."""
        if self.dry:
            self.log(f"DRY-RUN: would poll {url} (up to {timeout_s:.0f}s)")
            return True
        t_end, n = self.host.mono() + timeout_s, 0
        while True:
            if guard:
                self.guard()
            r = self.host.run(["curl", "-sf", "-m", "3", url], mutating=False)
            if r.rc == 0 and ok(r.out):
                return True
            n += 1
            if unit and n % 3 == 0 and self.unit_state(unit) in ("failed", "inactive"):
                self.log(f"{unit} is {self.unit_state(unit)} while waiting for {url}")
                return False
            if self.host.mono() >= t_end:
                return False
            self.host.sleep(2.0)

    def probe_once(self, unit: str) -> bool:
        """ONE health request for ``unit`` (the same URL and expected answer as ``unit_healthy``, ``curl -m 3``): no loop, no sleep, so it costs at most about 3 s. True only on an answer
        ``HEALTH[unit].ok`` accepts. Boundary method: hand it to ``self.attempt``."""
        if self.dry:
            self.log(f"DRY-RUN: would probe {HEALTH[unit].url} once")
            return True
        r = self.host.run(["curl", "-sf", "-m", "3", HEALTH[unit].url], mutating=False)
        return bool(r.rc == 0 and HEALTH[unit].ok(r.out))

    # ── preflight ──
    def rehearsal_gate(self, nm: int) -> None:
        """``--rehearse-night`` (and ``--rehearse-after``) refuses BEFORE anything is stopped (the lock below is then taken like the night's, so a lander cannot start a probe mid-rehearsal): from 01:50
        to 07:00 (the night window, the voice gate and the morning voice-test slot), when the rehearsal's own cap would still be running at 01:50, and whenever
        ``night_busy.sh voice`` or ``night_busy.sh test`` says that work must pause (a voice landing / probe, the window or the backup)."""
        cfg = self.cfg
        what, holds = ("an after-wake rehearsal", "run") if cfg.rehearse_after else ("a night rehearsal", "hold the brain")
        if REHEARSE_NIGHT_QUIET[0] <= nm < REHEARSE_NIGHT_QUIET[1]:
            self.refuse(f"it is {nm // 60:02d}:{nm % 60:02d}: {what} never runs 01:50-07:00 (the night window, the voice gate and the voice-test slot own that time). Nothing was stopped.")
        to_quiet = (REHEARSE_NIGHT_QUIET[0] - nm) % 1440
        if to_quiet < cfg.cap_min:
            self.refuse(f"{what} can {holds} for {cfg.cap_min:.0f} min and only {to_quiet} min remain before 01:50: start it earlier, or pass a smaller --cap-min. Nothing was stopped.")
        for kind in ("voice", "test"):
            if self.host.run([str(cfg.night_busy_script), kind], mutating=False).rc == 0:
                self.refuse(f"night_busy.sh {kind} says that work must pause now (a voice landing or probe, the night window or the backup): {what} waits for it. "
                            "Nothing was stopped.")

    def preflight(self) -> None:
        cfg, host = self.cfg, self.host
        now = dt.datetime.fromtimestamp(host.now())
        nm = now.hour * 60 + now.minute
        if cfg.rehearse_night:
            self.rehearsal_gate(nm)
        if cfg.exploratory:        # a rehearsal, --trial / --cells-only or --speed-sweep: every hand-run model load is gated like a landing (2026-11-12: they collided with landings and the night)
            kind = "rehearsal" if cfg.rehearse else "repass-only run" if cfg.repass_only else "trial / sweep"
            if (cfg.rehearse or cfg.repass_only) and 110 <= nm < 295:       # trial / sweep keep their own 03:00-digest refusal; night_busy.sh below follows tonight's real window for them
                self.refuse(f"it is {now:%H:%M}: a {kind} never runs 01:50-04:55 (the night window and the voice gate own that time)")
            elif any(host.run([str(cfg.night_busy_script), k], mutating=False).rc == 0 for k in (("voice", "deploy", "test") if cfg.repass_only else ("voice",))):
                self.refuse(f"night_busy.sh voice/deploy/test says voice-sensitive work must pause now (the daytime pause, a lander or the 04:30 replay slot). A daytime {kind} needs the owner's OK: "
                            "`date +%F > ~/.zoe/agent-tools/voice-day-ok` lifts the daytime pause for today - remove the file afterwards")
        if self.profile_name not in NIGHT_PROFILES:
            self.refuse(f"--night-profile {self.profile_name!r} is not a night profile ({', '.join(NIGHT_PROFILES)}): check ZOE_NIGHT_MODEL_PROFILE in the unit's env file. Nothing was stopped")
            self.profile_name = DEFAULT_NIGHT_PROFILE                              # the dry run only (a real run raised above): it goes on to print the default plan
        elif self.profile_name != DEFAULT_NIGHT_PROFILE:
            self.rec["profile"] = {"asked": self.profile_name, "chosen": self.profile_name, "ran": None}      # ``ran`` is set only by a load that succeeded
        if cfg.night_only and not (cfg.night_hours[0] <= nm <= cfg.night_hours[1]):
            self.fallback_allowed = False
            self.refuse(f"it is {now:%H:%M}: a night window starts between 01:30 and 03:40 (a manual run at another hour needs --anytime: Zoe would go silent while the household is awake)")
        self.end_by_epoch = None
        self.cap_min = self.compute_cap()                                       # fixes the absolute deadline for this run
        need_min = min(30.0 if cfg.exploratory else 35.0, cfg.cap_min)         # an operator's own smaller --cap-min is not the end-by squeeze this check is about
        if self.cap_min < need_min:
            self.refuse(f"only {self.cap_min:.0f} min remain before {cfg.end_by // 60:02d}:{cfg.end_by % 60:02d} (zoe-data must be back before the 04:00 Sunday loop and the 04:10 voice gate); a window needs {need_min:.0f}")
        clash = self.blackout_conflict()
        if clash:
            self.refuse(clash)
        with self.capped_waits(need_min):
            waiting = self.wait_for_lock()
        self.parked_text = host.read(cfg.deep_unit)
        if not self.parked_text.strip():
            self.refuse(f"the parked 12B unit {cfg.deep_unit} is missing or empty: nothing to generate the 12B command from")
        else:
            spec = bk.deep_clone_command(self.parked_text, cfg.home, cfg.port, CTX_OPTIONS[0])        # a unit that is not the deep-brain unit is a Refused
            binary = cfg.binary or spec["binary"]
            if not host.exists(binary):
                self.refuse(f"the llama-server binary {binary} does not exist")
        self.sizes = {k: s for k in MODEL_FILES for s in [host.file_size(cfg.model_path(k))] if s}
        if not self.sizes:
            self.refuse("no 12B model file on disk: " + ", ".join(cfg.model_path(k) for k in MODEL_FILES))
        if cfg.model_choice in MODEL_FILES and cfg.model_choice not in self.sizes:
            self.refuse(f"--model {cfg.model_choice}: {cfg.model_path(cfg.model_choice)} does not exist")
        if cfg.cells_only:
            if not cfg.night_mind_script.exists():
                self.refuse(f"--cells-only needs {cfg.night_mind_script} (the night mind's own cells): not found")
        elif cfg.trial:
            for need in (cfg.hs_python, Path(bk.REPO) / "scripts/perf/zmb/mpa_window.py", cfg.bakeoff_dir / "mempalace-venv" / "bin" / "mempalace-mcp"):
                if not host.exists(str(need)):
                    self.refuse(f"the trial needs {need} (the bake-off install): not found")
        if self.profile_name in NIGHT_PROFILES and self.profile.model_file:
            why = self.profile_unusable()
            if why:
                self.fall_back_profile(why)                                        # BEFORE anything is stopped: tonight is the 12b's, with a loud line in the report
        if self.profile_name == DEFAULT_NIGHT_PROFILE and not cfg.exploratory and not cfg.retry_load and self.load_failures() >= cfg.max_load_failures:
            self.fallback_allowed = True
            self.refuse(f"the 12B failed to load on the last {self.load_failures()} windows on this boot (see {self.failures_path}); not putting Zoe to sleep for another try. "
                        "Fix the load (docs/knowledge/night-window.md 'when the 12B will not load'), then run once with --retry-load (or --trial); a reboot also resets this")
        active = {u: self.unit_state(u) == "active" for u in STOP_ORDER}
        if not active[BRAIN]:
            self.refuse(f"{BRAIN} is not active: there is no live brain to take over (and a dead brain at night is for the operator). Nothing was started.")
        self.stop_set = tuple(u for u in STOP_ORDER if active[u] and (u != ZOE_DATA or cfg.stop_zoe_data))
        for u in STOP_ORDER:
            if not active[u]:
                self.log(f"{u} is not active: left alone (it is not started afterwards either)")
        m = self.mem()
        frag0 = self.log_frag("at preflight")
        have_sudo = self.sudo_ok()
        if not self.contiguous_ok(frag=frag0) and not have_sudo:
            self.refuse("physical memory is fragmented and passwordless sudo is not available, so the window cannot compact it: the 12B would die on cudaMalloc / NvMap error 12. "
                        f"Run, then start again: {bk.operator_compact_command(cfg.drop_caches)}")
        self.repass_preflight()      # BEFORE the first stop, and BEFORE the idle / quiet clearance: the check is slow (up to 300 s), so a voice turn or a busy gate that starts during it must still be waited out
        with self.capped_waits(need_min):
            waiting = self.wait_until_idle() or waiting
        with self.capped_waits(need_min):                  # a fresh cap per wait: the remaining room shrinks as the first one spends it
            waiting = self.wait_until_quiet() or waiting
        left = self.compute_cap()            # against the SAME absolute deadline as above: the waits may have eaten the room the window needs (or the deadline itself)
        if left < need_min:
            end_txt = dt.datetime.fromtimestamp(self.end_by_deadline()).strftime("%H:%M")
            self.refuse(f"after waiting for a quiet box it is {dt.datetime.fromtimestamp(host.now()):%H:%M} and {max(0.0, left):.0f} min remain before the {end_txt} end-by deadline "
                        f"(zoe-data must be back by then); a window needs {need_min:.0f}. Nothing was stopped.")
        self.pre_stop_gate(m)
        if not self.dry:
            while True:
                waiting = self.take_lock_when_clear(waiting, need_min)
                if not self.hold_test_lane():
                    break
                # The lane wait (up to ``test_lane_wait_min``) happened AFTER the clearance checks: a timer job, backup, lander or panel turn may have started meanwhile.
                # Re-check; if busy, hand everything back and send the window through its waits again (nothing is stopped yet).
                busy = self.busy_now() or self.busy_reason()
                if not busy:
                    break
                self.release_lock()
                self.event(f"{busy} (it started while waiting for the test lane): lock and lane handed back, waiting again; nothing was stopped")
            # THE WINDOW'S CLOCK STARTS HERE, when it is cleared to stop the stack. Waiting for a quiet box (a running timer job, the voice harness, a recent voice turn) has its own
            # timeouts (``busy_wait_max_min`` / ``quiet_wait_max_min``) and costs Zoe nothing: nothing is stopped yet. Before this line it counted against the cap: the 2026-10-10 09:40 window
            # waited 20 min for the harness lock, the cells then had 932 s of a 50-minute cap, and four cells were skipped for budget.
            waited_min = self.elapsed_min()
            self.t0, self.t0_epoch = self.host.mono(), self.host.now()
            self.rec["waited_before_open_min"] = round(waited_min, 1)
            self.cap_min = self.compute_cap()             # the cap LENGTH restarts here, but never past the original absolute deadline
            if self.cap_min < need_min:
                raise Refused(f"not clear after taking the lock: only {max(0.0, self.cap_min):.0f} min remain before the end-by deadline; a window needs {need_min:.0f}")
            clash = self.blackout_conflict()
            if clash:
                raise Refused(f"not clear after taking the lock: {clash}")
            if cfg.rehearse_night:            # the waits above took time: the gate again, on the clock as it is NOW, immediately before anything is stopped
                t_now = dt.datetime.fromtimestamp(host.now())
                self.rehearsal_gate(t_now.hour * 60 + t_now.minute)
        self.event(f"preflight ok: lock {'free (dry-run: not taken)' if self.dry else 'held'}, MemAvailable {m:.0f} MB, cap {self.cap_min:.0f} min, "
                   f"will stop {', '.join(self.stop_set)}" + (f"; NOT idle right now ({waiting})" if waiting else ""))

    @contextlib.contextmanager
    def capped_waits(self, need_min: float, *, only_end_by: bool = False):
        """Every wait before the stops (lock, nightly job, quiet box) is capped at the time REMAINING to the absolute end-by deadline minus the ``need_min`` a window needs: no
        wait, and no sequence of re-waits, can run past the point where a window still fits. Already too late = refuse now, nothing stopped. Caps are restored on exit."""
        room_min = (self.end_by_deadline() - self.host.now()) / 60.0 - need_min
        if room_min <= 0:
            end_txt = dt.datetime.fromtimestamp(self.end_by_deadline()).strftime("%H:%M")
            raise Refused(f"it is {dt.datetime.fromtimestamp(self.host.now()):%H:%M}: under the {need_min:.0f} min a window needs before the {end_txt} end-by deadline. Nothing was stopped.")
        cfg, saved = self.cfg, (self.cfg.busy_wait_max_min, self.cfg.quiet_wait_max_min)
        if only_end_by:                                            # the late-lander re-waits: the end-by cutoff is the ONLY bound, not the first waits' 20/30 min
            cfg.busy_wait_max_min = cfg.quiet_wait_max_min = room_min
        else:
            cfg.busy_wait_max_min, cfg.quiet_wait_max_min = min(saved[0], room_min), min(saved[1], room_min)
        try:
            yield
        except Refused as exc:
            if only_end_by or room_min < max(saved):                                  # the end-by cap, not the per-wait bound, ended the wait: say so
                end_txt = dt.datetime.fromtimestamp(self.end_by_deadline()).strftime("%H:%M")
                raise Refused(f"{exc} (the {end_txt} end-by deadline left {room_min:.0f} min of room; a window needs {need_min:.0f} min after the wait). Nothing was stopped.") from exc
            raise
        finally:
            cfg.busy_wait_max_min, cfg.quiet_wait_max_min = saved

    def wait_for_lock(self) -> str:
        """Block (bounded by ``busy_wait_max_min``) until the brain-window lock is free. '' once free; a dry run reports instead of waiting.

        2026-10-27: this used to refuse at once, with nothing stopped - so a lander that grabbed the lock a few minutes before 02:50 (or one still waiting on CI with the probe's lock held)
        cost the whole night (2026-10-26: "a voice-PR landing is running", no digest / night mind / omi day review / 12B dreaming). Nothing is stopped yet, so waiting costs Zoe nothing;
        the end-by deadline still bounds the night, and the time-left check after the waits refuses when too little remains."""
        cfg = self.cfg
        why = f"{cfg.lock_path} is held: a landing, the samantha bar, the bake-off or another window has the brain. Nothing was stopped."
        if self.probe_lock():
            return ""
        started = self.host.mono()
        deadline = started + cfg.busy_wait_max_min * 60.0
        while True:
            if self.dry:
                self.refuse(why)                       # records the dry-run refusal (the plan still prints)
                return why
            if self.host.mono() >= deadline:
                self.refuse(why)
            self.event(f"waiting: {cfg.lock_path} is held (a landing, the samantha bar or the bake-off has the brain)")
            self.host.sleep(max(0.0, min(cfg.busy_poll_s, deadline - self.host.mono())))
            if self.probe_lock():
                return f"the brain-window lock was busy for {(self.host.mono() - started) / 60.0:.0f} min"

    def take_lock_when_clear(self, waiting: str, need_min: float) -> str:
        """Take the lock, then look ONCE MORE for a lander, harness, nightly job or recent panel turn. Something that started in the gap between the quiet check and the lock
        (2026-10-26: the queue spawned a ``land_voice_pr.sh`` a second before the window took the lock) no longer ends the night: the lock is handed back and the waits run again.
        The ONLY bound is the absolute end-by deadline (``capped_waits`` refuses once less than a window's minimum remains); every cycle sleeps at least one poll so time always advances
        and the loop always ends. Returns the updated ``waiting`` note."""
        attempt = 0
        while True:
            attempt += 1
            try:
                self.take_lock()
            except Refused:                                # another process (a lander) took the lock in the gap since wait_for_lock: wait for it too, do not end the night
                busy = f"{self.cfg.lock_path} was taken by another process"
                self.event(f"{busy} after the lock wait: waiting again (cycle {attempt}); nothing was stopped")
                with self.capped_waits(need_min, only_end_by=True):
                    waiting = self.wait_for_lock() or waiting
                continue
            busy = self.busy_now() or self.busy_reason()
            if not busy:
                return waiting
            self.release_lock()
            self.event(f"{busy} (it started after the quiet check): lock handed back, waiting again (cycle {attempt}); nothing was stopped")
            with self.capped_waits(need_min, only_end_by=True):              # bounded by the ABSOLUTE end-by: re-waits cannot add up past it
                self.host.sleep(min(self.cfg.busy_poll_s, self.cfg.busy_wait_max_min * 60.0))      # progress guarantee: every cycle spends time
                waiting = self.wait_until_idle() or waiting
            with self.capped_waits(need_min, only_end_by=True):              # recomputed: the idle wait above has spent part of the room
                waiting = self.wait_until_quiet() or waiting
            left = self.compute_cap()
            if left < need_min:
                end_txt = dt.datetime.fromtimestamp(self.end_by_deadline()).strftime("%H:%M")
                raise Refused(f"after waiting for {busy} it is {dt.datetime.fromtimestamp(self.host.now()):%H:%M} and {max(0.0, left):.0f} min remain before the {end_txt} end-by deadline; "
                              f"a window needs {need_min:.0f}. Nothing was stopped.")

    def hold_test_lane(self) -> bool:
        """Take (and keep until ``release_lock``) the test-lane flock, waiting up to ``test_lane_wait_min`` for a running test to finish. Never raises: no lane is a warning, not a lost night.
        Returns True when it had to WAIT (the caller's clearance checks are then stale and must be re-run), False when the lane was free at once or already held."""
        if self.test_lane_fd is not None:
            return False
        cfg = self.cfg
        try:
            fd = os.open(cfg.test_lane_path, os.O_CREAT | os.O_RDWR, 0o666)
        except OSError as exc:
            self.event(f"test lane {cfg.test_lane_path}: cannot open ({exc.__class__.__name__}); going on without it")
            return False
        deadline = self.host.mono() + cfg.test_lane_wait_min * 60.0
        announced = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.test_lane_fd = fd
                self.event("test lane held: no agent test run starts beside the 12B until the restore" if announced else "test lane taken for the window")
                return announced
            except BlockingIOError:
                if self.host.mono() < deadline:
                    if not announced:
                        self.event(f"waiting up to {cfg.test_lane_wait_min:.0f} min for a running test to leave the test lane (nothing is stopped yet)")
                        announced = True
                    self.host.sleep(15.0)
                    continue
                why = f"still held after {cfg.test_lane_wait_min:.0f} min: a test run is sharing the box with the window (going on without the lane)"
            except OSError as exc:                       # ENOLCK, EINTR...: the lane is an optimisation, never a reason to lose the night
                why = f"cannot be locked ({exc.__class__.__name__}); going on without the lane"
            try:
                os.close(fd)
            except OSError:
                pass
            self.event(f"test lane {cfg.test_lane_path} {why}")
            return announced

    def release_lock(self) -> None:
        """Free the test lane, then the brain lock. Each step is best-effort and independent: a lane teardown error must never skip the brain lock's release (or the restore after it)."""
        fd, self.test_lane_fd = self.test_lane_fd, None
        if fd is not None:
            for fn in (lambda: fcntl.flock(fd, fcntl.LOCK_UN), lambda: os.close(fd)):
                try:
                    fn()
                except OSError:
                    pass
        super().release_lock()

    def pre_stop_gate(self, avail_now: float) -> None:
        """Refuse BEFORE anything is stopped when even the optimistic prediction (every stopped unit frees ALL its PSS) cannot hold the smallest lever set."""
        held = {u: self.unit_held_mib(u) for u in self.stop_set}
        self.rec["pre_stop"] = {"avail_mib": round(avail_now, 0), "held_mib": held, "predicted_after_stops_mib": round(predict_avail(avail_now, held, self.stop_set)),}
        if not any(held.values()):
            self.log("pre-stop prediction skipped: the stop set's memory is unreadable here; the measurement after the stops decides")
            return
        pss = held
        rows = evaluate(self.sizes, predict_avail(avail_now, held, self.stop_set, 1.0), self.cfg.min_avail_mb, self.cfg.job_reserve_mib, self.cfg.margin_mib)
        best = max(rows, key=lambda r: r["margin_jobs"]) if rows else None
        if best and not best["fits"]:
            self.refuse(f"even if every stopped unit freed ALL of its memory ({sum(pss.values()):.0f} MiB), MemAvailable would be {best['avail']:.0f} MiB against {best['need_jobs']:.0f} MiB for the smallest "
                        f"12B ({best['levers'].label()}): margin {best['margin_jobs']:+.0f} MiB. Nothing was stopped.")

    # ── sleep ──
    def stop_one(self, unit: str) -> None:
        self.stack_stopped = True
        if unit not in self.stopped:
            self.stopped.append(unit)
        self.write_marker()                                  # the marker lists the unit BEFORE it is stopped
        self.event(f"sleep: stopping {unit}")
        r = self.host.run(["systemctl", "--user", "stop", unit], timeout=90)
        self.t_down[unit] = self.host.mono()
        self.stop_epoch[unit] = self.host.now()
        if r.rc != 0:
            raise Aborted(f"could not stop {unit}: {r.out.strip()[:200]}")

    def mem_free(self) -> float:
        return self.host.mem_field_mb(self.cfg.meminfo, "MemFree")

    def nvmap_free_mib(self) -> "Optional[float]":
        """NvMap's largest allocatable block (read-only, ``sudo -n cat`` of a debugfs file); None without sudo or on a kernel that has no such file."""
        if not self.sudo_ok():
            return None
        return parse_nvmap_free_mib(self.host.run(["sudo", "-n", "cat", NVMAP_FREE], mutating=False).out)

    def sleep_units(self) -> "tuple[float, float]":
        """Stop the units, wait for the processes to be gone and compact; returns (MemAvailable, MemFree) in MiB. Compaction is repeated (up to 4 times, as the June 2026 12B bring-up
        script did) until MemFree holds the smallest lever set's CUDA allocation: a 12B that finds 9.2 GB 'available' but fragmented / cached dies on cudaMalloc / NvMap error 12."""
        self.event("sleep: Zoe goes quiet (voice, Telegram brain replies and the app are down until the restore); stop order " + " > ".join(self.stop_set))
        for u in self.stop_set:
            self.stop_one(u)
        self.log_frag("after the stops")
        self.before_model_start("before the 12B start", BRAIN)
        floor_cuda = min((need_mib(sz, lv, 0.0)["need_cuda"] for lv in lever_order(tuple(self.sizes)) for sz in [self.sizes[lv.model]]), default=0.0)
        for i in range(1, 7):
            big = high_order_mib(self.fragmentation(), self.cfg.contig_order)
            self.rec.setdefault("frag_mib", []).append(round(big))
            if (self.mem_free() >= floor_cuda and big >= floor_cuda) or not self.sudo_ok():
                break
            self.event(f"MemFree {self.mem_free():.0f} MiB, {big:.0f} MiB in free blocks of 2 MB and up; the smallest 12B wants {floor_cuda:.0f} of each: compacting again ({i}/6)")
            self.host.sleep(3.0)
            self.compact_memory(f"retry {i} before the 12B start")
        nv = self.nvmap_free_mib()
        self.rec["nvmap_max_alloc_mib"] = None if nv is None else round(nv)
        if nv is not None:
            self.event(f"NvMap's largest allocatable IOVMM block: {nv:.0f} MiB (the smallest 12B asks for one buffer of {floor_cuda - 600 - kv_mib(16384, 'q4_0'):.0f} MiB)"
                       + ("" if nv >= floor_cuda - COMPUTE_MIB else " - LESS than the model buffer: the load is expected to fail on cudaMalloc"))
        first = self.mem()
        self.host.sleep(2.0)
        return min(first, self.mem()), self.mem_free()                 # two samples 2 s apart: the lower MemAvailable

    # ── choose + load ──
    def table_lines(self, rows: "list[dict[str, Any]]", chosen: "Optional[Levers]") -> "list[str]":
        out = [f"{'levers':<26}{'model':>7}{'KV':>6}{'compute':>8}{'floor':>6}{'NEED load':>10}{'+jobs':>7}{'avail':>8}{'margin':>8}  fits"
               + ("" if not rows or rows[0].get("free") is None else f"  (MemFree {rows[0]['free']:.0f}, CUDA needs listed per row)")]
        for r in rows:
            lv: Levers = r["levers"]
            mark = "CHOSEN" if chosen == lv else ("fits" if r["fits"] else ("load only" if r["fits_load_only"] else "NO"))
            out.append(f"{lv.label():<26}{r['model']:>7.0f}{r['kv']:>6.0f}{r['compute']:>8.0f}{r['floor']:>6.0f}{r['need_load']:>10.0f}{r['need_jobs']:>7.0f}{r['avail']:>8.0f}{r['margin_jobs']:>+8.0f}  {mark}")
        return out

    def choose(self, avail: float, free: "Optional[float]" = None) -> "dict[str, Any]":
        cfg, prof = self.cfg, self.profile
        if prof.model_file:      # a fixed profile: its one lever set, its RESIDENT bytes (the KV estimate is the 12B's formula; the floor guard watches the real MemAvailable)
            rows = evaluate(self.profile_sizes, avail, cfg.min_avail_mb, cfg.job_reserve_mib, cfg.margin_mib, models=(prof.name,), free_mib=free)
            pick = choose_levers(rows, model=prof.name, ctx=prof.ctx, kv=prof.kv)
            if not pick and self.may_fall_back():
                self.fall_back_profile(f"it does not fit: MemAvailable {avail:.0f} MiB, MemFree {0 if free is None else free:.0f} MiB after the stops")
                return self.choose(avail, free)
        else:
            rows = evaluate(self.sizes, avail, cfg.min_avail_mb, cfg.job_reserve_mib, cfg.margin_mib, free_mib=free)
            pick = choose_levers(rows, model=cfg.model_choice, ctx=cfg.ctx_choice, kv=cfg.kv_choice)
        pre = self.rec.get("pre_stop") or {}
        self.rec["arith"] = {"avail_measured_mib": round(avail, 0), "free_measured_mib": None if free is None else round(free, 0),
                             "predicted_after_stops_mib": pre.get("predicted_after_stops_mib"), "avail_before_mib": pre.get("avail_mib"), "floor_mib": cfg.min_avail_mb, "job_reserve_mib": cfg.job_reserve_mib,
                             "rows": [{"levers": r["levers"].label(), "need_load": round(r["need_load"]), "need_jobs": round(r["need_jobs"]), "margin_jobs": round(r["margin_jobs"]),
                                       "fits": r["fits"]} for r in rows], "chosen": pick["levers"].label() if pick else None}
        for line in self.table_lines(rows, pick["levers"] if pick else None):
            self.log("  " + line)
        if not pick:
            best = max((r for r in rows if r["levers"].model == (cfg.model_choice if cfg.model_choice in MODEL_FILES else "qat")), key=lambda r: r["margin_jobs"], default=None)
            raise Refused(f"no lever set fits: MemAvailable {avail:.0f} MiB and MemFree {0 if free is None else free:.0f} MiB after the stops and the compaction; the closest set is short by "
                          f"{-(min(best['margin_jobs'], best['margin_free'] if best['margin_free'] is not None else best['margin_jobs']) if best else 0):.0f} MiB. Everything is being put back.")
        self.levers = pick["levers"]
        self.event(f"levers: {self.levers.label()} (model {pick['model']:.0f} + KV {pick['kv']:.0f} + compute {pick['compute']:.0f} + floor {pick['floor']:.0f} "
                   f"+ jobs {pick['job_reserve']:.0f} = {pick['need_jobs']:.0f} MiB needed; {avail:.0f} MiB available, margin {pick['margin_jobs']:+.0f}; "
                   f"MemFree {0 if free is None else free:.0f} against {pick['need_cuda']:.0f} for the CUDA buffers)")
        return pick

    def start_transient(self, key: str, spec: "dict[str, Any]") -> None:
        r = self.host.run(bk.systemd_run(NIGHT_UNITS[key], spec["argv"], env=spec.get("env"), props=spec.get("props")))
        if r.rc != 0:
            raise Aborted(f"could not start {NIGHT_UNITS[key]}: {r.out.strip()[:200]}")
        self.started.append(NIGHT_UNITS[key])

    def stop_transient(self, key: str) -> None:
        self.host.run(["systemctl", "--user", "stop", NIGHT_UNITS[key]], timeout=90)
        self.host.run(["systemctl", "--user", "reset-failed", NIGHT_UNITS[key]])

    def box_state(self, *, sample_busy: bool = False) -> "dict[str, Any]":
        """Heat, clocks, power mode and load of the box, from read-only sysfs / procfs files and ``nvpmodel -q`` (no sudo). Every field is optional: a file that is absent
        or unreadable is simply missing from the dict. ``sample_busy`` takes two /proc/stat readings one second apart (CPU busy %)."""
        h = self.host
        st: "dict[str, Any]" = {}
        temps: "dict[str, float]" = {}
        for i in THERMAL_ZONES:
            name, raw = h.read(f"{SYS_THERMAL}/thermal_zone{i}/type").strip(), _num(h.read(f"{SYS_THERMAL}/thermal_zone{i}/temp"))
            if name and raw is not None:
                temps[name] = round(raw / 1000.0, 1)
        if temps:
            hot = max(temps, key=lambda k: temps[k])
            st.update(temp_max_c=temps[hot], temp_zone=hot, temps_c=temps)
        for key, path, div in (("gpu_cur_hz", f"{SYS_GPU}/cur_freq", 1), ("gpu_max_hz", f"{SYS_GPU}/max_freq", 1), ("gpu_min_hz", f"{SYS_GPU}/min_freq", 1),
                               ("cpu_cur_khz", f"{SYS_CPU0}/scaling_cur_freq", 1), ("cpu_max_khz", f"{SYS_CPU0}/scaling_max_freq", 1), ("cpu_min_khz", f"{SYS_CPU0}/scaling_min_freq", 1),
                               ("cpu_hw_max_khz", f"{SYS_CPU0}/cpuinfo_max_freq", 1)):
            v = _num(h.read(path))
            if v is not None:
                st[key] = v / div
        avail = [x for x in (_num(t) for t in h.read(f"{SYS_GPU}/available_frequencies").split()) if x]
        if avail:
            st["gpu_avail_max_hz"] = max(avail)
        gov = h.read(f"{SYS_CPU0}/scaling_governor").strip()
        if gov:
            st["governor"] = gov
        la = _num(h.read("/proc/loadavg"))
        if la is not None:
            st["loadavg1"] = la
        mode = h.run(["nvpmodel", "-q"], timeout=10.0, mutating=False).out
        m = re.search(r"NV Power Mode:\s*(\S+)", mode or "")
        if m:
            st["power_mode"] = m.group(1)
        if sample_busy and not self.dry:
            a = h.read("/proc/stat")
            h.sleep(1.0)
            busy = parse_cpu_busy(a, h.read("/proc/stat"))
            if busy is not None:
                st["cpu_busy_pct"] = busy
        return st

    def check_box(self, phase: str, *, sample_busy: bool = False) -> "dict[str, Any]":
        """Log the box's heat / clocks / load at ``phase`` (``pre-load``, ``probe``) into the run log and the report, and WARN (never refuse) about anything that could slow the 12B."""
        try:
            st = self.box_state(sample_busy=sample_busy)
        except Exception as exc:  # noqa: BLE001 - an instrument must never end a night
            self.event(f"box clocks ({phase}): could not read ({type(exc).__name__})")
            return {}
        warns = clock_warnings(st, phase)
        self.event(f"box clocks ({phase}): {describe_state(st)}")
        for w in warns:
            self.event(f"WARNING ({phase}): {w}")
        self.rec.setdefault("clocks", {})[phase] = {**{k: v for k, v in st.items() if k != "temps_c"}, "warnings": warns}
        if warns:
            self.rec["notes"].append(f"box ({phase}): " + "; ".join(warns))
        return st

    def _speed_request(self, label: str, prompt: str, max_tokens: int, tag: str) -> "Optional[dict[str, Any]]":
        """One watched completion request to the model on ``cfg.port``: prefill and decode tok/s (llama-server's own ``timings``) and the token counts. None = no time left."""
        payload = json.dumps({"model": "local", "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "temperature": 0, "stream": False})
        # Watched, not a bare blocking call: the memory floor and the hard cap are checked every poll, and the request is bounded by the time left before the restore
        # reserve (a stuck or RAM-hungry first request must never keep Zoe's brain down past the cap).
        left = self.time_left_s()
        if left < 60:
            self.event(f"speed {label}{tag}: probe skipped - no time left ({left:.0f}s before the restore reserve)")
            return None
        budget = min(900.0, left)
        log_path = self.cfg.night_dir / "logs" / f"{self.run_id}-speed-{label.replace('@', '-')}{tag}.log"
        if log_path.exists():
            log_path.unlink()
        r = self.host.run_watched(["curl", "-sf", "-m", f"{budget:.0f}", "-H", "Content-Type: application/json", "-d", payload, f"http://127.0.0.1:{self.cfg.port}/v1/chat/completions"],
                                  budget + 10.0, None, self.guard, log_path, self.cfg.metrics_poll_s)
        try:
            body = self.host.read(str(log_path))
        finally:
            log_path.unlink(missing_ok=True)                    # the probe's reply is synthetic text, but nothing needs to keep it
        d = _json(body)
        t, u = d.get("timings") or {}, d.get("usage") or {}
        return {"label": label, "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"),
                "prefill_tps": round(float(t["prompt_per_second"]), 1) if t.get("prompt_per_second") else None,
                "decode_tps": round(float(t["predicted_per_second"]), 2) if t.get("predicted_per_second") else None, "ok": r.rc == 0}

    def probe_speed(self, label: str) -> "dict[str, Any]":
        """One fixed ~1.5k-token completion: prefill and decode tok/s of the model that just loaded. The decode figure is only believed over >= ``STEADY_MIN_TOKENS`` generated tokens:
        the fixed prompt ends "in one sentence", so the first request usually generates ~16 tokens and its rate is dominated by one start-up stall (2026-10-09: 3.9 against a steady 6.6
        tok/s on the same server). A short first sample is followed by a steady probe (a short prompt, 96 tokens); ``decode_tps`` is then the steady figure and
        ``decode_tps_first`` keeps the first one. Prefill always comes from the first request (its prompt is the 1.6k one)."""
        if self.dry:
            return {}
        out = self._speed_request(label, speed_prompt(), 96, "")
        if out is None:
            return {}
        self.check_box("probe")
        self.event(f"speed {label}: prefill {out['prefill_tps']} tok/s, decode {out['decode_tps']} tok/s ({out['prompt_tokens']} prompt tokens, {out['completion_tokens']} generated)")
        n = out.get("completion_tokens") or 0
        if n < STEADY_MIN_TOKENS:
            self.event(f"speed {label}: only {n} tokens generated - a decode rate over so few is dominated by one start-up stall; measuring a steady 96-token sample")
            steady = self._speed_request(label, STEADY_PROMPT, 96, "-steady")
            if steady and steady.get("decode_tps") and (steady.get("completion_tokens") or 0) >= STEADY_MIN_TOKENS:
                out.update(decode_tps_first=out["decode_tps"], decode_tps=steady["decode_tps"], steady_tokens=steady["completion_tokens"], decode_basis="steady")
                self.event(f"speed {label}: steady decode {steady['decode_tps']} tok/s over {steady['completion_tokens']} tokens (the first request said {out['decode_tps_first']}); the jobs' budgets use the steady figure")
            else:
                out["decode_basis"] = "first-request-short"
                self.event(f"speed {label}: the steady probe did not return {STEADY_MIN_TOKENS}+ tokens; keeping the first figure ({out['decode_tps']} tok/s) - treat it as a LOWER bound")
        else:
            out["decode_basis"] = "first-request"
        return out

    # ── 12B load failures: diagnose, count, stop retrying every night ──
    @property
    def profile(self) -> NightProfile:
        return NIGHT_PROFILES[self.profile_name]

    def failures_path_for(self, name: str) -> Path:
        """The load-failure breaker's file, PER PROFILE: the 12b keeps ``load_failures.json``; a 26B failure never counts against the 12B."""
        return self.cfg.night_dir / ("load_failures.json" if name == DEFAULT_NIGHT_PROFILE else f"load_failures-{name}.json")

    @property
    def failures_path(self) -> Path:
        return self.failures_path_for(self.profile_name)

    def boot_id(self) -> str:
        return self.host.read("/proc/sys/kernel/random/boot_id").strip()

    def load_failures(self, name: "Optional[str]" = None) -> int:
        """Consecutive windows, on THIS boot, on which the profile's model (default: the one being loaded) failed to load (0 after a success or a reboot)."""
        d = _json(self.host.read(str(self.failures_path_for(name or self.profile_name))))
        return int(d.get("count", 0)) if d.get("boot_id") == self.boot_id() and self.boot_id() else 0

    def record_load(self, ok: bool, why: str = "", prior: "Optional[int]" = None) -> None:
        """``prior``: the count to add one to instead of the file's (a mid-night death adds to the count the night's successful load had reset)."""
        if self.dry:
            return
        self.load_recorded = True                      # this run is in load_failures.json exactly once (``load_12b_with_retry`` records only if nothing did)
        if self.cfg.rehearse_night:                    # a daytime rehearsal never moves tonight's breaker: its load result is in its own report only
            self.rec.setdefault("rehearsal_load", []).append({"ok": ok, "profile": self.profile_name, "why": why[:300]})
            return
        try:
            self.cfg.night_dir.mkdir(parents=True, exist_ok=True)
            if ok and self.profile.proxy:
                self.failures_before_ok = self.load_failures()      # what a mid-night death of this model adds to (``mid_night_fallback``; the 12b never dies mid-night)
            n = 0 if ok else (self.load_failures() if prior is None else prior) + 1
            self.failures_path.write_text(json.dumps({"count": n, "boot_id": self.boot_id(), "last": self.started_iso, "why": why[:300]}))
        except OSError as exc:
            self.log(f"could not record the load result: {exc}")

    def diagnose_load_failure(self) -> str:
        """What the 12B said before it died (the allocation line, never the prompt): the lines of its journal that name an allocation or a load error, plus the RAM state."""
        out = self.host.run(["journalctl", "--user", "-u", NIGHT_UNITS["llm"], "-n", "80", "--no-pager", "-o", "cat"], mutating=False).out
        keep = [ln.strip()[:220] for ln in out.splitlines() if re.search(r"cudaMalloc|NvMap|allocating|out of memory|error loading|failed to load|unknown argument|invalid argument", ln)]
        frag = self.fragmentation()
        nv = self.nvmap_free_mib()
        state = (f"MemFree {self.mem_free():.0f} MiB, MemAvailable {self.mem():.0f} MiB, {high_order_mib(frag, self.cfg.contig_order):.0f} MiB in free blocks of 2 MB and up"
                 + ("" if nv is None else f", NvMap largest allocatable block {nv:.0f} MiB"))
        for ln in keep[-5:]:
            self.event("12B said: " + ln)
        self.event("RAM when it failed: " + state)
        self.rec["load_diagnosis"] = {"lines": keep[-5:], "ram": state}
        return ("cuda_alloc" if any("cudaMalloc" in ln for ln in keep) else "died") + ": " + (keep[-1] if keep else "no error line in its journal")

    # ── named night profiles: the same-night fallback to the 12b ──
    def profile_unusable(self) -> str:
        """Why tonight's fixed profile cannot be tried ('' = it can): its model file is missing, the build cannot run it (or ``--version`` does not confirm b11194), its
        own breaker is tripped, or its tensor table is unreadable (an EMPTY file is malformed, not missing: it counts for the breaker). Called in preflight, BEFORE anything is stopped. Sets ``profile_sizes`` (the arithmetic's RESIDENT bytes) when usable."""
        cfg, prof = self.cfg, self.profile
        path = cfg.model_path(prof.name)
        try:
            size = self.host.file_size(path)
        except Exception as exc:  # noqa: BLE001 - a size probe that raises (not just returns None) still falls back, before anything is stopped (its type only)
            return f"its model file {path} could not be checked ({type(exc).__name__})"
        if size is None:
            return f"its model file {path} is not on disk"
        if not cfg.binary or "b9733" in cfg.binary or "build-jetson-new" in cfg.binary:
            return f"it needs the b11194 llama.cpp build (--reasoning, --n-cpu-moe); the binary is {cfg.binary or 'the parked unit binary'}"
        n = self.load_failures(prof.name)
        if not cfg.exploratory and not cfg.retry_load and n >= cfg.max_load_failures:
            return (f"BREAKER: it failed to load on the last {n} windows on this boot ({self.failures_path_for(prof.name).name}); starting on 12b directly. "
                    "--retry-load or a reboot tries it again")
        try:
            build = self.llama_build(cfg.binary)
        except Exception as exc:  # noqa: BLE001 - missing, hung, non-zero exit: the build is unconfirmed (its type only)
            build, err = None, type(exc).__name__
        else:
            err = "" if build is not None else "no build in its --version"
        if build != REQUIRED_BUILD:
            why = f"its llama.cpp build could not be confirmed as b{REQUIRED_BUILD} ({err or f'build {build}'}): {cfg.binary}"
            self.record_load(False, why)                   # a 26B failure for ITS breaker, as an unreadable tensor table is
            self.load_recorded = False
            return why
        try:
            if not size:
                raise ValueError("an empty GGUF")          # present but 0 bytes: MALFORMED (no tensor table), so it counts for the breaker, not as missing
            split = self.resident_split(path, prof.n_cpu_moe) if prof.n_cpu_moe is not None else None
        except Exception as exc:  # noqa: BLE001 - ANY failure of the probe falls back (its type only: a message could carry a path or file bytes)
            why = f"its tensor table could not be read ({type(exc).__name__})"
            self.record_load(False, why)                   # a 26B failure for ITS breaker (the profile is still 26b here) ...
            self.load_recorded = False                     # ... and not this run's record: the 12b's own load still records itself
            return why
        if split is None:                                  # no MoE split: the whole file counts
            self.profile_sizes = {prof.name: size}
            return ""
        self.profile_sizes = {prof.name: split["resident"]}
        self.event(f"night profile {prof.name}: {split['total'] / MIB:.0f} MiB file = {split['experts_cpu'] / MIB:.0f} MiB experts on the CPU (mmap'd page cache) "
                   f"+ {split['resident'] / MIB:.0f} MiB resident; the arithmetic counts the resident part")
        return ""

    def llama_build(self, binary: str) -> "Optional[int]":
        """The build number ``binary --version`` reports (None when it reports none). Raises on a missing binary, a hang past ``BUILD_CHECK_TIMEOUT_S`` or a non-zero
        exit. Runs the binary with its own directory as the library path (as the night unit does); ``--version`` loads no model. A seam: the tests replace it."""
        env = {**os.environ, "LD_LIBRARY_PATH": str(Path(binary).parent)}
        r = subprocess.run([binary, "--version"], capture_output=True, text=True, errors="replace", timeout=BUILD_CHECK_TIMEOUT_S, env=env, check=True)
        m = BUILD_RE.search(r.stdout + "\n" + r.stderr)
        return int(m.group(1)) if m else None

    def resident_split(self, path: str, n_cpu_moe: int) -> "dict[str, int]":
        """Seam over ``gguf_resident_split`` (it reads the file's header directly; the tests replace this)."""
        return gguf_resident_split(path, n_cpu_moe)

    def fall_back_profile(self, why: str) -> None:
        """Tonight runs on the 12b instead of the asked profile: loud in the log, the events and the report (``rec['profile']``)."""
        asked = self.profile_name
        self.rec["profile"] = {**self.rec.get("profile", {"asked": asked}), "chosen": DEFAULT_NIGHT_PROFILE, "ran": None, "fallback": why[:300]}
        self.event(f"NIGHT PROFILE FALLBACK: {asked} -> {DEFAULT_NIGHT_PROFILE}: {why[:300]}")
        self.profile_name = DEFAULT_NIGHT_PROFILE

    def may_fall_back(self) -> bool:
        """A fixed profile may hand the night to the 12b unless the 12b's OWN breaker is tripped (then the night is lost the old way: that load is failing too)."""
        return self.cfg.retry_load or self.cfg.exploratory or self.load_failures(DEFAULT_NIGHT_PROFILE) < self.cfg.max_load_failures

    def load_night_model(self, pick: "dict[str, Any]") -> None:
        """The night's load: the profile's model with its attempts (``load_12b_with_retry``); when a FIXED profile does not load, the 12b the same night (its own attempts, its
        own breaker), and the jobs get what actually loaded (no proxy). Its failure is counted in the profile's breaker file only."""
        try:
            self.load_12b_with_retry(pick)
            return
        except Aborted as exc:
            if self.load_ok or not self.profile.model_file or not self.may_fall_back():
                raise
            left = self.time_left_s()
            if left < LOAD_RETRY_MIN_LEFT_S:
                self.event(f"{self.profile_name} did not load and there is no room for the 12b fallback ({left:.0f}s left, it needs {LOAD_RETRY_MIN_LEFT_S:.0f}s)")
                raise
            failed = self.profile_name
            self.fall_back_profile(f"it did not load ({str(exc)[:240]})")
            self.rec["profile"]["failed_load"] = self.rec.pop("load_retry", None) or {"failures": [self.last_load_why[:300]]}
            self.night_lost, self.load_recorded, self.last_load_why = "", False, ""
        self.unload_llm()
        self.compact_memory(f"before the 12b after {failed} did not load")
        first = self.mem()
        self.host.sleep(2.0)
        self.load_12b_with_retry(self.choose(min(first, self.mem()), self.mem_free()))

    def load_12b_with_retry(self, pick: "dict[str, Any]") -> None:
        """``_load_12b_one_retry`` plus the lost-night bookkeeping: ANY exit before a load succeeded (a ``LoadFailed``, but also a refused ``systemd-run`` on either attempt, or the cap
        ending the wait) sets ``night_lost`` so the morning ALARM is written; keyed on ``load_ok``, not on which exception, so no failure shape can slip past it."""
        try:
            self._load_12b_one_retry(pick)
        except BaseException as exc:  # noqa: BLE001 - re-raised; only the bookkeeping happens here
            if not self.load_ok and not self.night_lost:
                self.night_lost = str(exc) if isinstance(exc, Aborted) else f"{type(exc).__name__}: {exc}"
            if not self.load_ok and not self.load_recorded:
                # a window that never started the 12B (a refused systemd-run, the cap ending the wait) is still a failed window for the breaker in preflight
                self.record_load(False, self.last_load_why or self.night_lost)
            raise

    def _load_12b_one_retry(self, pick: "dict[str, Any]") -> None:
        """The night's 12B start, up to ``LOAD_MAX_ATTEMPTS`` times: a cudaMalloc / NvMap OOM at the start (2026-10-11, and 4 of the 6 nights 2026-10-29..11-02, the last one twice in a row)
        used to end the window after ONE retry and the night ran nothing. Each retry = stop the failed server, compact (sudo when available), start again, provided ``time_left_s``
        still covers the load and the jobs' minimum (``LOAD_RETRY_MIN_LEFT_S``). The LAST attempt drops ``LOAD_LAST_RESORT_NGL_DROP`` layers off the GPU (a smaller device buffer
        that can still be allocated on a fragmented box; slower decode, but a slow 12B beats a lost night). A night with no successful load is recorded once (``record_load``
        counts it as ONE failed window, not one per attempt) and leaves ``night_lost`` for the morning ALARM."""
        attempts: "list[str]" = []
        step = self.profile.retry_cpu_moe_step if self.profile.n_cpu_moe is not None else 0     # a MoE profile: more experts on the CPU, not fewer GPU layers (a no-op at --ngl 99)
        for n in range(1, LOAD_MAX_ATTEMPTS + 1):
            last = n == LOAD_MAX_ATTEMPTS
            drop = LOAD_LAST_RESORT_NGL_DROP if last and not step else 0
            try:
                if n == 1:
                    self.load_12b(pick, last_attempt=False)
                else:
                    self.load_12b(pick, last_attempt=last, ngl_drop=drop, health_timeout_s=max(120.0, min(480.0, self.time_left_s() - 120.0)),
                                  **({"cpu_moe_add": step} if last and step else {}))
            except LoadFailed:
                attempts.append(self.last_load_why[:300])
                left = self.time_left_s()
                if last:
                    self.rec["load_retry"] = {**self.rec.get("load_retry", {}), "failures": attempts}
                    self.event(f"NIGHT LOST: the 12B did not load on any of {n} attempts ({self.last_load_why[:200]})")
                    raise
                if left < LOAD_RETRY_MIN_LEFT_S:
                    self.record_load(False, self.last_load_why)
                    self.event(f"12B start failed and there is no room for attempt {n + 1} ({left:.0f}s left before the restore reserve, a retry needs {LOAD_RETRY_MIN_LEFT_S:.0f}s)")
                    raise
                nxt = n + 1
                self.event(f"12B start {n} failed ({self.last_load_why[:160]}): attempt {nxt} of {LOAD_MAX_ATTEMPTS} inside the cap ({left:.0f}s left) - stopping it, compacting, starting again"
                           + ((f" with --n-cpu-moe raised by {step} (last resort)" if step else f" with {LOAD_LAST_RESORT_NGL_DROP} fewer GPU layers (last resort)") if nxt == LOAD_MAX_ATTEMPTS else ""))
                self.unload_llm()
                compacted = self.compact_memory(f"retry {n} after a failed 12B start")
                self.host.sleep(3.0)
                left = self.time_left_s()                  # the unload + compaction spent part of the room checked above: check again before the start, not only before the stop
                if left < LOAD_RETRY_MIN_LEFT_S:
                    self.record_load(False, self.last_load_why)
                    self.event(f"no room left for attempt {nxt} after the stop and compaction ({left:.0f}s left, a start needs {LOAD_RETRY_MIN_LEFT_S:.0f}s)")
                    raise LoadFailed(f"the 12B did not load ({self.last_load_why}); no time left for attempt {nxt}")
                self.rec["load_retry"] = {"first_failure": attempts[0], "compacted": compacted, "left_s": round(left), "attempts": nxt}
                continue
            if n > 1:
                self.rec["load_retry"]["loaded"] = True
                self.event(f"12B loaded on attempt {n}" + (f" at ngl {self.rec['arith'].get('ngl_used')} (last resort)" if drop else "")
                           + (f" at --n-cpu-moe {self.rec['arith'].get('n_cpu_moe_used')} (last resort)" if last and step else ""))
            return

    def load_12b(self, pick: "dict[str, Any]", *, last_attempt: bool = True, health_timeout_s: float = 480.0, ngl_drop: int = 0, cpu_moe_add: int = 0) -> None:
        """Start the 12B and wait for /health. ``last_attempt`` False = a failure is raised but NOT recorded in ``load_failures.json`` (the caller retries and records the night once).
        ``cpu_moe_add``: a MoE profile's last resort, ``--n-cpu-moe`` raised by this (``NightProfile.retry_cpu_moe_step``)."""
        prof = self.profile
        if cpu_moe_add and prof.n_cpu_moe is not None:
            prof = dataclasses.replace(prof, n_cpu_moe=prof.n_cpu_moe + cpu_moe_add)
            self.rec["arith"]["n_cpu_moe_used"] = prof.n_cpu_moe
        cfg = dataclasses.replace(self.cfg, ngl=prof.ngl) if prof.ngl is not None else self.cfg          # a fixed profile's GPU layers; the 12b keeps the unit's --ngl
        spec_cfg = dataclasses.replace(cfg, ngl=min(cfg.ngl, max(LOAD_MIN_NGL, cfg.ngl - ngl_drop))) if (ngl_drop and cfg.ngl) else cfg
        self.rec["arith"]["ngl_used"] = spec_cfg.ngl
        spec = llm_spec(self.parked_text, spec_cfg, pick["levers"], prof)
        if prof.model_file:
            self.event(f"night profile {prof.name}: {os.path.basename(cfg.model_path(prof.name))}, proxy {prof.proxy or 'none'}")
        self.event("12B command (generated from the parked unit's ExecStart, which is read and never edited): " + shlex.join(spec["argv"]))
        self.event("12B differs from the parked ExecStart in: " + "; ".join(spec["diff"]))
        self.event(f"12B environment: GGML_CUDA_ENABLE_UNIFIED_MEMORY={'1 (set: cudaMallocManaged)' if 'GGML_CUDA_ENABLE_UNIFIED_MEMORY' in spec['env'] else 'NOT set (plain cudaMalloc)'}; levers ngl={cfg.ngl or 'parked 99'}, batch={cfg.batch}/{cfg.ubatch}, fit_off={cfg.fit_off}, mlock={cfg.mlock}, binary={spec['argv'][0]}")
        self.rec["arith"]["unified_memory"] = "GGML_CUDA_ENABLE_UNIFIED_MEMORY" in spec["env"]
        self.check_box("pre-load", sample_busy=True)
        self.rec["arith"]["load_started_s"] = self.host.mono()
        self.start_transient("llm", spec)
        url = f"http://127.0.0.1:{cfg.port}/health"
        if not self.poll_health(url, _status_ok, health_timeout_s, unit=NIGHT_UNITS["llm"]):
            why = self.diagnose_load_failure()
            self.last_load_why = why
            if last_attempt:
                self.record_load(False, why)
            raise LoadFailed(f"the 12B did not load ({why}); see `journalctl --user -u {NIGHT_UNITS['llm']}` and docs/knowledge/night-window.md 'when the 12B will not load'")
        self.record_load(True)
        self.load_ok = True
        if "profile" in self.rec:
            self.rec["profile"]["ran"] = self.profile_name                      # only now: the model of this profile answered /health
        self.floor_armed = True
        if prof.n_cpu_moe is not None:             # the load-time ceiling (``llm_spec``) has done its job: lift it so the page cache may hold as many experts as there is room for
            r = self.host.run(["systemctl", "--user", "set-property", "--runtime", NIGHT_UNITS["llm"], "MemoryHigh=infinity"])
            self.event("load-time MemoryHigh ceiling lifted" if r.rc == 0 else f"could NOT lift the load-time MemoryHigh ceiling ({r.out.strip()[:120]}); decode will page harder")
        m = self.mem()
        self.rec["arith"]["load_s"] = round(self.host.mono() - self.rec["arith"].pop("load_started_s", self.host.mono()), 1)
        self.rec["arith"]["avail_after_load_mib"] = round(m, 0)
        self.event(f"12B healthy; MemAvailable {m:.0f} MiB (floor {cfg.min_avail_mb:.0f})")
        self.guard()
        props = _json(self.host.run(["curl", "-sf", "-m", "5", f"http://127.0.0.1:{cfg.port}/props"], mutating=False).out)
        n_ctx = ((props.get("default_generation_settings") or {}).get("n_ctx")) or props.get("n_ctx")
        self.rec["arith"]["served_ctx"] = n_ctx
        if n_ctx and int(n_ctx) < pick["levers"].ctx:
            raise Aborted(f"the 12B serves --ctx-size {n_ctx}, below the {pick['levers'].ctx} the arithmetic was done for")
        self.speed = self.probe_speed("12B")
        self.rec["speed"] = {"12B": self.speed}

    def unload_llm(self) -> None:
        self.floor_armed = False
        for key in ("llm", "clone4"):
            self.stop_transient(key)
        self.wait_pid_gone(NIGHT_UNITS["llm"])
        self.wait_pid_gone(NIGHT_UNITS["clone4"])

    # ── jobs ──
    def job_env(self, backend_port: int, model_name: str, scale: int) -> dict:
        """The job's environment: this process's (the unit's EnvironmentFile; never printed or logged) plus the model it must talk to."""
        env = dict(os.environ)
        env.update({"GEMMA_SERVER_URL": f"http://127.0.0.1:{backend_port}/v1", "ZOE_DIGEST_LLM_TIMEOUT_SCALE": str(scale), "MALLOC_ARENA_MAX": "2", "PYTHONDONTWRITEBYTECODE": "1"})
        if model_name:
            env["MEMORY_DIGEST_MODEL"] = model_name
        env.update(self.job_extra_env)               # empty except while a scale_caps profile's jobs run (its measured decode / prefill rates)
        return env

    def metrics(self, port: int) -> "dict[str, float]":
        return parse_metrics(self.host.run(["curl", "-sf", "-m", "5", f"http://127.0.0.1:{port}/metrics"], mutating=False).out)

    def exec_job(self, job: JobSpec, backend: str, port: int, model_name: str, scale: int, on_tick: "Optional[Callable[[], None]]" = None) -> "dict[str, Any]":
        rec: "dict[str, Any]" = {"name": job.name, "backend": backend, "status": "not run", "rc": None, "wall_s": None, "tokens_prompt": None, "tokens_predicted": None,
                                 "mem_low_mib": None, "notes": [], "best_effort": job.best_effort}
        self.jobs.append(rec)
        if job.skip_reason:
            rec.update(status="skipped", notes=[job.skip_reason])
            self.event(f"job {job.name}: skipped - {job.skip_reason}")
            return rec
        reserve = 0.0
        if backend == "after":
            reserve = stage_cleanup_s(job)                                     # its kill, grace, stop and cleanup (or recovery) also end before the flow's end
            left = self.flow_left_s() - 60.0 - reserve       # a POST stage (the box is awake again) must end before the flow's end
        else:
            left = self.time_left_s() if backend in ("12B", "pre", "post") else (self.cfg.blackout_list[0][0] - self.minutes_now()) * 60.0     # a 4B fallback must end before the voice gate
        left -= job.keep_s                                                          # a pre-job leaves the 12B stage its share of the window; a post-job its report margin
        if job.min_s and left < job.min_s:
            why = (f"only {max(0.0, left) / 60:.0f} min left before the {'restore' if backend == 'post' else 'end of the flow' if backend == 'after' else 'voice gate'}"
                   + (f" after {reserve:.0f}s kept for stopping and cleaning up the stage" if reserve else "") + f"; this job needs {job.min_s / 60:.0f}")
            rec.update(status="skipped", notes=[why])                              # "skipped" = a clear, deliberate line in the report; the next night retries it
            self.event(f"job {job.name}: skipped - {why}")
            return rec
        if left < 120:
            rec.update(status="no time", notes=[f"no time left ({left:.0f}s before the restore reserve)"])      # NOT "skipped": a requested job that never ran is unfinished work (exit 5 unless the 4B covered it)
            self.event(f"job {job.name}: skipped - no time left")
            return rec
        timeout = min(job.timeout_s, left)
        if job.budget_flag:          # the job plans inside its own kill time (a day review that would overrun is not started, not killed half way)
            job = dataclasses.replace(job, argv=list(job.argv) + [job.budget_flag, f"{max(30.0, timeout - BUDGET_MARGIN_S):.0f}"])
        m0 = self.metrics(port)
        low = [self.mem()]
        rec["mem_at_start_mib"] = round(low[0], 0)
        log_path = self.cfg.night_dir / "logs" / f"{self.run_id}-{job.name}-{backend}.log"

        def tick() -> None:
            low[0] = min(low[0], self.mem())
            if backend in ("12B", "pre"):          # "post" runs with the 12B unloaded and the floor disarmed: the trainer has its own memory guard
                self.guard()
            if on_tick is not None:
                on_tick()

        self.event(f"job {job.name} on the {backend}: {os.path.basename(job.argv[1]) if len(job.argv) > 1 else job.argv[0]} (timeout {timeout:.0f}s)")
        t0 = self.host.mono()
        try:
            extra = {} if job.grace_s == KILL_GRACE_S else {"grace_s": job.grace_s}          # only a stage that asked for a longer grace passes it (host doubles keep the old signature)
            res = self.host.run_watched(job.argv, timeout, self.job_env(port, model_name, scale), tick, log_path, self.cfg.metrics_poll_s, **extra)
        except Aborted as exc:
            rec.update(status="killed", notes=[str(exc)], wall_s=round(self.host.mono() - t0, 1), mem_low_mib=round(low[0], 0))
            if "profile" in self.rec:     # only a non-default profile's report reads them (its thinking line): a 12b night's abort is unchanged, no extra request
                try:                      # the calls it made before the kill still count; best effort: a dead model leaves them None
                    m1 = self.metrics(port)
                    if "prompt_tokens_total" in m0 and "prompt_tokens_total" in m1:
                        rec["tokens_prompt"] = int(m1["prompt_tokens_total"] - m0["prompt_tokens_total"])
                    if "tokens_predicted_total" in m0 and "tokens_predicted_total" in m1:
                        rec["tokens_predicted"] = int(m1["tokens_predicted_total"] - m0["tokens_predicted_total"])
                except Exception:         # noqa: BLE001 - never mask the abort
                    pass
            raise
        rec["wall_s"], rec["rc"], rec["mem_low_mib"] = round(self.host.mono() - t0, 1), res.rc, round(min(low[0], self.mem()), 0)
        m1 = self.metrics(port)
        if m0 and m1:
            rec["tokens_prompt"] = int(m1.get("prompt_tokens_total", 0) - m0.get("prompt_tokens_total", 0))
            rec["tokens_predicted"] = int(m1.get("tokens_predicted_total", 0) - m0.get("tokens_predicted_total", 0))
        rec["status"] = "ok" if res.rc == 0 else "timeout" if res.rc == 124 else "degraded" if res.rc == 3 else f"failed(rc {res.rc})"
        log_text = self.host.read(str(log_path))
        rec["notes"] = [ln[:300] for ln in log_text.splitlines() if ln.startswith("NIGHT_JOB ")][-3:]
        why = ""
        if self.cfg.rehearse_night and job.name == "omi_repass" and res.rc == 4 and any(_REPASS_IDLE_LINE.match(n) for n in rec["notes"]):
            # the re-pass's own rehearsal exits 4 for anything but a pass; with no recording waiting there is nothing to rehearse (``--rehearse-repass`` keeps it a failure)
            rec["status"], why = "idle", "no input: no pendant recording to rehearse"
            rec["notes"].append(why)
        if rec["status"] == "ok" and job.name in MODEL_JOBS and rec["tokens_predicted"] == 0:
            # exit 0 and the model generated NOTHING: only a job that says it had no input may call that success (2026-10-27: idle nights and a silent no-op both read "ok, 5 s, 0 tokens")
            evidence = job_idle_evidence(job.name, log_text)
            if evidence:
                rec["status"], why = "idle", f"no input: {evidence}"
            else:
                rec["status"] = "degraded"
                why = "SILENT NO-OP: exit 0 but zero generated tokens and the job did not report that it had nothing to do (the model never answered, or the job swallowed a failure)"
            rec["notes"].append(why)
        self.event(f"job {job.name} {rec['status']} on the {backend}: {rec['wall_s']}s, {rec['tokens_prompt']} prompt / {rec['tokens_predicted']} generated tokens, MemAvailable low {rec['mem_low_mib']} MiB"
                   + (f" ({why})" if why else ""))
        return rec

    def note_presleep(self) -> None:
        """Tonight's pre-sleep result (written by ``--presleep`` before this process started) goes into the report, so a failed backup is in the morning's page."""
        try:
            st = json.loads(self.host.read(str(presleep_path(self.cfg, self.host))) or "{}")
        except (ValueError, OSError):
            return
        for unit, r in sorted(st.items()):
            self.rec["notes"].append(f"presleep {unit}: " + ("ok" if r.get("rc") == 0 else f"FAILED rc {r.get('rc')}") + f" in {r.get('wall_s')}s")

    @staticmethod
    def repass_flag() -> str:
        """``ZOE_OMI_NIGHT_REPASS`` (off | shadow | on) through the typed registry reader, like every other flag read."""
        sys.path.insert(0, str(REPO / "services" / "zoe-data"))
        try:
            from typed_env import env_str
        finally:
            sys.path.remove(str(REPO / "services" / "zoe-data"))
        return env_str("ZOE_OMI_NIGHT_REPASS", "off").strip().lower()

    def repass_preflight(self) -> None:
        """Before any service is stopped: is the pendant re-pass runtime there (venv + pinned models, as ``setup_omi_repass.sh --check`` defines them) and can the
        process reach its database? A rehearsal has nothing else to do, so it is REFUSED (exit 2, nothing stopped). A real night SKIPS the omi_repass slot, loudly,
        and the other jobs proceed. With the flag off (night only) the pre-job is a no-op and needs no runtime."""
        cfg = self.cfg
        if "omi_repass" not in cfg.pre_jobs or not cfg.repass_preflight or self.dry:
            return
        if cfg.repass_only and self.repass_flag() in ("", "off", "0", "false"):
            self.refuse("--repass-only needs ZOE_OMI_NIGHT_REPASS=shadow (or on) in the unit's environment: with it off the pre-job is a no-op and nothing would be proven. Nothing was stopped.")
        if not (cfg.rehearse or cfg.repass_only) and self.repass_flag() in ("", "off", "0", "false"):
            return
        why = ""
        if not cfg.omi_repass_script.exists():
            why = f"{cfg.omi_repass_script.name} not found"
        elif not cfg.repass_setup_script.exists():
            why = f"{cfg.repass_setup_script.name} not found"
        else:
            r = self.host.run(["bash", str(cfg.repass_setup_script), "--check"], timeout=cfg.repass_check_timeout_s, mutating=False)
            if r.rc != 0:
                bad = [ln.strip()[:120] for ln in r.out.splitlines() if re.match(r"\s*(venv|package|gpu|imports|speaker|model)\s+(MISSING|DRIFT|NO|FAILED|MISMATCH)", ln)]
                why = f"{REPASS_NOT_INSTALLED} (check rc {r.rc}" + (f": {'; '.join(bad[:3])}" if bad else "") + ")"
        if not why:
            url = os.environ.get("POSTGRES_URL", "")
            if not url:
                why = "re-pass cannot reach its database: POSTGRES_URL is not set in this process's environment (the unit's EnvironmentFile: services/zoe-data/.env)"
            elif not tcp_reachable(url):
                why = "re-pass cannot reach its database: the POSTGRES_URL host does not accept connections"
        if not why:
            self.event("omi_repass preflight: runtime and database credential present")
            return
        if cfg.rehearse or cfg.repass_only:
            self.refuse(why)
        self.event(f"omi_repass SKIPPED before any stop: {why}")
        self.rec["notes"].append(f"omi_repass SKIPPED (nothing was stopped for it): {why}")
        self.jobs.append({"name": "omi_repass", "backend": "pre", "status": "skipped", "rc": None, "wall_s": None, "tokens_prompt": None, "tokens_predicted": None,
                          "mem_low_mib": None, "notes": [why], "best_effort": True, "preflight_skip": True})
        cfg.pre_jobs = tuple(j for j in cfg.pre_jobs if j != "omi_repass")

    def run_pre_jobs(self) -> bool:
        """The pre-jobs, after the stops and before the choice of levers. True when one did real work (> 20 s): the box is then re-settled (compaction + a fresh
        MemAvailable / MemFree) before the 12B's arithmetic, because the levers are chosen on what is free NOW, not on what was free before the pass."""
        worked = False
        for job in build_pre_jobs(self.cfg):
            self.guard()
            rec = self.exec_job(job, "pre", 0, "", 1)
            worked = worked or (rec.get("wall_s") or 0) > 20.0
        return worked

    def resettle(self) -> "tuple[float, float]":
        """After a pre-job: give the fragmentation a chance to heal (a 2.5 GB process came and went) and measure again."""
        self.event("pre-jobs done: compacting and measuring again before the 12B's lever choice")
        if self.sudo_ok():
            self.compact_memory("after the pre-jobs")
        self.log_frag("after the pre-jobs")
        first = self.mem()
        self.host.sleep(2.0)
        return min(first, self.mem()), self.mem_free()

    def run_jobs(self, only: "Optional[list[str]]" = None) -> None:
        """The night's model jobs. ``only``: the names still to run, in that order (the rest of the night after a mid-night fallback to the 12b)."""
        model_name = os.path.basename(self.cfg.model_path(self.levers.model)) if self.levers else ""
        scale = digest_timeout_scale(self.speed.get("decode_tps"))
        prof = self.profile
        if not prof.proxy:                # the 12b: no proxy, nothing new started
            self.event(f"model-call timeouts scaled x{scale} for the 12B's measured decode speed ({self.speed.get('decode_tps')} tok/s)")
            jobs = build_jobs(self.cfg, self.levers.ctx if self.levers else 16384, self.speed.get("decode_tps"), self.speed.get("prefill_tps"))
            if only is not None:
                jobs = [j for n in only for j in jobs if j.name == n]
            for job in jobs:
                self.guard()
                self.exec_noted(job, self.cfg.port, model_name, scale, None)
            return
        stats = self.cfg.night_dir / f"{self.run_id}-proxy-stats.json"
        px = self.proxy_factory(f"http://127.0.0.1:{self.cfg.port}", prof.proxy, str(stats), scale)    # the speed scale reaches the proxy's upstream deadlines too
        rest: "list[JobSpec]" = []
        try:
            px.start()                    # inside the try: start() has its serving thread up before it writes the stats file, and a failed write must still stop it
            jscale = math.ceil(scale * px.timeout_scale * 10) / 10            # the measured decode speed times the proxy's thinking room + one retry
            self.event(f"night proxy ({prof.proxy}) on port {px.port} in front of the model; model-call timeouts scaled x{jscale} (x{scale} for {self.speed.get('decode_tps')} tok/s, "
                       f"x{px.timeout_scale} for the thinking room and one retry)")
            dtps, ptps = self.speed.get("decode_tps"), self.speed.get("prefill_tps")
            rest = prof.ordered(scale_jobs(build_jobs(self.cfg, self.levers.ctx if self.levers else 16384, dtps, ptps, model_port=px.port), prof, dtps, self.host.now()))
            if prof.scale_caps:
                # the measured rates reach the jobs through their env (the digest's rate-derived timeouts read them; unmeasured = its own defaults), for THIS model's jobs only
                self.job_extra_env = {k: v for k, v in (("ZOE_DIGEST_DECODE_TOK_S", f"{dtps:.2f}" if dtps else ""), ("ZOE_DIGEST_PREFILL_TOK_S", f"{ptps:.1f}" if ptps else "")) if v}
                self.event(f"job wall caps x{cap_speed_factor(dtps):.2f} for {prof.name}'s measured decode speed ({dtps} tok/s; the caps were sized on {CAP_REF_DECODE_TPS} tok/s), "
                           f"each still clipped to the time the window has left")
            while rest:
                self.guard()
                if not self.model_answers():          # the night model died or hung between jobs: the rest of the night goes to the 12b (``mid_night_fallback``)
                    break
                px.job_thinking = prof.thinks(rest[0].name, self.host.now())
                self.exec_noted(rest.pop(0), px.port, model_name, jscale, px)
        finally:                          # EVERY way out (a job's abort, the floor guard, the cap): the proxy stops and its counts reach the report
            self.job_extra_env = {}       # the 12b after a mid-night switch, and the 4B fallbacks after the restore, get main's job env
            px.stop()
            self.rec["proxy"] = {**px.stats(), "stats_file": str(stats)}
            self.event("night proxy stopped: " + ", ".join(f"{k} {v}" for k, v in self.rec["proxy"].items() if isinstance(v, int) and v))
        if rest:
            self.mid_night_fallback(rest)

    def exec_noted(self, job: JobSpec, port: int, model_name: str, scale: float, px: Any) -> None:
        """``exec_job`` on the night model, then, on EVERY way out (its outcome, a guard's abort, any exception), the job's line in the report's profile section
        (only a non-default profile has one; a 12b night's report is unchanged): which model ran it, its status and whether its calls thought. A job that did not
        start (skipped, no time) is not listed."""
        n0, c0 = len(self.jobs), (px.stats() if px is not None else None)
        try:
            self.exec_job(job, "12B", port, model_name, scale)
        finally:
            rec = self.jobs[n0] if len(self.jobs) > n0 else None
            if rec is not None and "profile" in self.rec and rec["status"] not in ("skipped", "no time"):
                exc = sys.exc_info()[1]
                status = rec["status"]
                if exc is not None and not (status == "killed" and isinstance(exc, Aborted)):      # a kill is already its own status; any other exception is said
                    status = f"raised {type(exc).__name__}" if status == "not run" else f"{status}, then raised {type(exc).__name__}"
                self.rec["profile"].setdefault("jobs", []).append({"job": rec["name"], "model": self.profile_name, "status": status,
                                                                   "thinking": job_thinking(rec, c0, px.stats() if px is not None else None)})

    def model_answers(self) -> bool:
        """ONE /health request to the night model (``curl -m 3``, no loop): the cheap check between jobs."""
        r = self.host.run(["curl", "-sf", "-m", "3", f"http://127.0.0.1:{self.cfg.port}/health"], mutating=False)
        return r.rc == 0 and _status_ok(r.out)

    def mid_night_fallback(self, rest: "list[JobSpec]") -> None:
        """The profile's model stopped answering between jobs: counted in ITS breaker, then the 12b loads for the jobs not yet run (in tonight's order) when its own breaker allows
        and a load fits in the time left; otherwise those jobs are recorded ``model down`` (a failed job, so the night reads failed unless the 4B fallback after the restore
        covers it, as it does for the digest and dreaming), each with the reason. ONE switch a night: the 12b has no proxy, so this check never runs on it. A 12b that does not load ends the night the old way (abort, restore, night-lost alarm)."""
        failed, names = self.profile_name, [j.name for j in rest]
        why = f"the {failed} model stopped answering /health before job {names[0]}"
        self.event(f"NIGHT MODEL DOWN: {why}")
        self.record_load(False, why, prior=getattr(self, "failures_before_ok", 0))       # a failed window for ITS breaker, ON TOP of the count tonight's load reset
        left = self.time_left_s()
        if not self.may_fall_back() or left < LOAD_RETRY_MIN_LEFT_S:
            skip = "the 12b's own breaker is tripped" if not self.may_fall_back() else f"no time for the 12b ({left:.0f}s left, a load needs {LOAD_RETRY_MIN_LEFT_S:.0f}s)"
            self.rec["profile"]["model_down"] = f"{why}; the rest did NOT run: {skip}"
            for job in rest:
                if job.skip_reason:                        # not runnable tonight anyway: its own reason, as always
                    self.exec_job(job, "12B", self.cfg.port, "", 1)
                    continue
                n = job.name
                self.jobs.append({"name": n, "backend": "12B", "status": "model down", "rc": None, "wall_s": None, "tokens_prompt": None, "tokens_predicted": None,
                                  "mem_low_mib": None, "notes": [f"{why}; {skip}"], "best_effort": False})
                self.event(f"job {n}: not run - {why}; {skip}")
            return
        self.fall_back_profile(why)
        self.unload_llm()
        self.compact_memory(f"before the 12b after {failed} stopped answering")
        self.load_ok, self.load_recorded, self.last_load_why = False, False, ""
        first = self.mem()
        self.host.sleep(2.0)
        self.load_12b_with_retry(self.choose(min(first, self.mem()), self.mem_free()))
        self.rec["profile"]["mid_night"] = names           # only once the 12b answered: a 12b that does not load leaves "ran: none loaded"
        self.run_jobs(only=names)

    def run_post_jobs(self) -> None:
        """INSIDE the sleep, after the last 12B job and BEFORE the restore: unload the 12B, compact, then the post-jobs (the router self-train on the graphics processor).

        The units the window stopped STAY stopped: the stage never stops, starts or restores anything, and the window's own restore (brain, Kokoro, router, zoe-data) follows
        whatever happens here. Nothing in here may raise past this method: a stage failure is recorded and the restore proceeds. Skipped (a line in the report, the 12B is not even
        unloaded) when less than the job's minimum is left before the restore reserve; a flag that is off is the script's own no-op (see ``build_post_jobs``)."""
        cfg = self.cfg
        # The ONE armed question comes FIRST, before the router stage's script path is even looked up; its answer is reused for the rest of the run.
        armed = self.router_armed() if "router_train" in cfg.post_jobs else None
        specs = build_post_jobs(cfg, armed)
        if not specs:
            return
        try:
            for job in specs:                     # self-training off: specs is empty - no 12B unload, no sudo, no compaction, no record, no event, no file looked at
                left = self.time_left_s() - job.keep_s
                if job.min_s and left < job.min_s:
                    self.exec_job(job, "post", 0, "", 1)            # records the clear 'skipped - only N min left' line without touching the 12B
                    continue
                self.event(f"post-jobs: the 12B jobs are done; unloading the 12B and compacting for {job.name} ({left / 60:.0f} min left before the restore reserve)")
                self.unload_llm()
                if self.sudo_ok():
                    self.compact_memory("before the post-jobs")
                self.log_frag("before the post-jobs")
                self.exec_job(job, "post", 0, "", 1)
        except Exception as exc:  # noqa: BLE001 - a stage failure never prevents the restore (Aborted included: the cap's own guard)
            self.event(f"post-jobs: FAILED with {type(exc).__name__}: {exc}; the restore goes ahead")
            self.rec["notes"].append(f"post-jobs failed: {type(exc).__name__}: {exc}")

    def router_armed(self) -> bool:
        """Is the router stage armed tonight? The value the unit handed in (``--router-selftrain=${ZOE_ROUTER_SELFTRAIN}``, parsed by ``parse_router_selftrain`` into
        ``cfg.router_selftrain``): nothing is read from the environment, nothing imported, nothing router-related launched or looked at to learn it. Off: the router stages are not
        built and the night records nothing about the router at all - its report is main's. A hand run without the argument is off."""
        return bool(self.cfg.router_selftrain)       # off writes NOTHING: no report field, no summary token, no markdown line (flag off = one value read, like main's night)

    def _after_record(self, job: "JobSpec", status: str, why: str) -> None:
        self.jobs.append({"name": job.name, "backend": "after", "status": status, "rc": None, "wall_s": None, "tokens_prompt": None, "tokens_predicted": None,
                          "mem_low_mib": None, "notes": [why], "best_effort": True})
        self.event(f"job {job.name}: {status} - {why}")

    def flow_left_s(self) -> float:
        """Seconds until the post stages must be over: the night's ``flow_end``, or a ``--rehearse-after`` run's own end (absolute, so a run across midnight is counted right)."""
        if self.after_end_epoch is not None:
            return self.after_end_epoch - self.host.now()
        return (self.cfg.flow_end - self.minutes_now()) * 60.0

    def flow_end_text(self) -> str:
        if self.after_end_epoch is not None:
            return f"{dt.datetime.fromtimestamp(self.after_end_epoch):%H:%M}"
        return f"{self.cfg.flow_end // 60:02d}:{self.cfg.flow_end % 60:02d}"

    def stage_precheck(self, name: str) -> str:
        """The reason a post stage is SKIPPED before its unit starts ('' = start it). Only a stage in ``POST_STAGE_PRECHECKS`` asks, and only its documented "not configured here" exit
        skips it: any other answer - configured, a refusal, or the question itself failing - starts the unit, whose own exit then decides (a real failure stays loud)."""
        pre = POST_STAGE_PRECHECKS.get(name)
        if not pre:
            return ""
        script, args, rc_not_configured, why = pre
        try:
            res = self.host.run([self.cfg.py, str(script), *args], timeout=60.0, mutating=False)
        except Exception as exc:  # noqa: BLE001 - an unanswerable question never skips a stage: the unit decides
            self.event(f"job {name}: could not ask whether it is configured ({type(exc).__name__}); starting it")
            return ""
        return why if res.rc == rc_not_configured else ""

    def run_after_jobs(self, only: "Optional[tuple[str, ...]]" = None) -> None:
        """AFTER the restore, the rest of the night: the POST stages of FLOW_STAGES, in flow order, with the brain and zoe-data back, until ``flow_end``.

        The plan (``plan_after``) drops the lowest-priority stages first when the time left cannot hold every stage's budget, and says so per stage. A stage that needs the brain is skipped
        (not run blind) if the brain is not healthy. Every stage is isolated: whatever one does (fail, time out, raise) the next still runs - and none of this can touch the restore, which
        has already happened. A stage that runs a systemd unit stops it again when it hits its timeout (``start --wait`` only ends the client)."""
        cfg = self.cfg
        # armed FIRST (the run's one answer, reused), before the stage's script path or pending.json is looked at; a call that does not include router_finish never asks
        wanted = [n for n in cfg.after_stages if only is None or n in only]
        armed = self.router_armed() if "router_finish" in wanted else False
        jobs = [j for j in build_after_jobs(cfg, armed) if j.name in wanted]
        if not jobs:
            return
        brain_ok = self.poll_health(HEALTH[BRAIN].url, HEALTH[BRAIN].ok, 5.0, guard=False)
        runnable: "list[JobSpec]" = []
        for job in jobs:
            # self-training OFF: router_finish was never built - nothing planned, recorded or launched, not even pending.json looked at (an earlier candidate stays as it is)
            if job.name == "router_finish" and not cfg.selftrain_pending.exists():
                self._after_record(job, "idle", "no candidate is pending (a candidate exists only if the router stage ran tonight or on an earlier night)")
            elif not brain_ok and "brain" in flow_stage(job.name).needs:
                self._after_record(job, "skipped", "the brain is not answering after the restore")
            elif why := self.stage_precheck(job.name):
                self._after_record(job, "skipped", why)
            else:
                runnable.append(job)
        left_s = self.flow_left_s() - 60.0
        kept, dropped = plan_after(runnable, left_s)
        for job in dropped:
            self._after_record(job, "skipped", f"dropped for time (priority {job.priority}): {max(0.0, left_s) / 60:.0f} min left before {self.flow_end_text()}, "
                                              f"the remaining stages need {sum(j.plan_s for j in runnable) / 60:.0f}")
        for i, job in enumerate(kept):
            # A stage's kill time leaves the plan_s of every LATER kept stage with a higher priority (a lower number): an early low-priority stage that overruns its typical time must
            # not eat the off-box backup's (priority 1) share. exec_job clips the timeout by keep_s (and skips the stage when what is left is under its min_s).
            reserve_s = sum(j.plan_s for j in kept[i + 1:] if j.priority < job.priority)
            if reserve_s:
                job = dataclasses.replace(job, keep_s=job.keep_s + reserve_s)
            confirmed = [""]
            confirm = None
            if job.unit:
                pre = unit_invocation(self.host, job.unit)
                if (state := self.unit_state(job.unit)) in UNIT_RUNNING_STATES:
                    # someone else started it (by hand, a landing, a rehearsal): `start --wait` would only wait on THEIR run and the timeout / exit net would then stop it - skip, never claim
                    self._after_record(job, "skipped", f"{job.unit} is already {state} (started outside the flow): not started, not claimed, never stopped by the flow")
                    continue
                t0_us = int(self.host.mono() * 1_000_000)          # CLOCK_MONOTONIC us, taken right after the last "not running" read and before our start (the stage wrapper)
                self.own_stage(job.unit, started=True, pre=pre, t0_us=t0_us)    # "starting": the net unsets NIGHT_FLOW_STAGE for it, but stops it only once confirmed below

                def confirm(unit=job.unit, pre=pre, t0_us=t0_us) -> None:
                    # OURS only when running under a NEW InvocationID that left "inactive" at or after t0: a start someone else made between the check and ours left it
                    # earlier (InactiveExit < t0), our start then no-oped, and that unit is never claimed. Unreadable timestamp = not ours.
                    if confirmed[0]:
                        return
                    try:
                        if (self.unit_state(unit) in UNIT_RUNNING_STATES and (cur := unit_invocation(self.host, unit)) and cur != pre
                                and (left_at := unit_inactive_exit_us(self.host, unit)) is not None and left_at >= t0_us):
                            confirmed[0] = cur
                            self.own_stage(unit, started=True, pre=pre, confirmed=cur, t0_us=t0_us)
                    except Exception:  # noqa: BLE001 - a missed confirmation only means the unit is never stopped by the flow
                        pass
            started = self.host.now()
            try:
                rec = self.exec_job(job, "after", cfg.live_health_port, "", 1, on_tick=confirm)
                if cfg.rehearse_after:
                    try:
                        self.read_stage_verdict(job, rec, started)
                    except Exception as exc:  # noqa: BLE001 - an unread verdict is never a pass
                        rec.update(status="degraded", notes=[f"the stage's own verdict could not be read ({type(exc).__name__})"])
            except Exception as exc:  # noqa: BLE001 - one stage never stops the next
                self.event(f"job {job.name}: raised {type(exc).__name__}: {exc}; the next stage goes on")
                rec = {"status": "killed"}
            if job.unit and rec.get("rc") == FLOW_STAGE_FOREIGN_RC:
                # the wrapper's last look found the unit already running: someone else started it after the driver's own check. Nothing was started or waited on by the flow.
                rec.update(status="skipped", notes=[f"{job.unit} was started outside the flow between the driver's check and its start: not started, not claimed, never stopped by the flow"])
                self.event(f"job {job.name}: skipped - {job.unit} was started outside the flow just before this stage's start")
                confirmed[0] = ""                                 # whatever a tick saw in between was THEIR run: the claim is dropped below, and nothing is stopped
            if job.name == "router_finish" and str(rec.get("status")) not in ("ok", "idle", "degraded", "skipped", "no time", "not run"):
                self.recover_router(job, rec)                  # every timeout / kill / failure path: the deploy may have been cut off mid-swap
            if job.unit and rec.get("status") in ("timeout", "killed"):
                try:
                    if owned_now(self.host, job.unit, confirmed[0]):
                        self.host.run(["systemctl", "--user", "stop", job.unit], timeout=STAGE_STOP_TIMEOUT_S)
                    else:
                        self.event(f"job {job.name}: {job.unit} not stopped - it is not running under the invocation this run started")
                    self.host.run(["systemctl", "--user", "unset-environment", "NIGHT_FLOW_STAGE"], timeout=STAGE_UNSET_TIMEOUT_S)
                    self.own_stage(job.unit, started=False)   # stopped by the driver itself: nothing left for the exit net
                except Exception as exc:  # noqa: BLE001 - the record stays, so the unit's exit net stops it
                    self.event(f"job {job.name}: could not stop {job.unit} after its timeout ({type(exc).__name__})")
            elif job.unit:
                self.own_stage(job.unit, started=False)       # `start --wait` returned (or the stage never started): the unit is finished, the wrapper unset the variable

    def read_stage_verdict(self, job: "JobSpec", rec: "dict[str, Any]", started: float) -> None:
        """``--rehearse-after`` only: a green (or plain red) unit that in truth REFUSED to start, or had nothing to do, must not read as rehearsed. Corrects ``rec`` from what the
        stage's own program says; an answer that cannot be read is ``degraded``, never ``ok``."""
        status = str(rec.get("status"))
        if not job.unit or not (status == "ok" or status.startswith("failed(")) or rec.get("rc") == FLOW_STAGE_FOREIGN_RC:
            return
        logs = Path(self.cfg.home) / ".zoe-logs"
        new, why = "", ""
        if job.name in STAGE_REFUSAL_LOGS:
            code = self.host.run(["systemctl", "--user", "show", "-p", "ExecMainStatus", "--value", job.unit], mutating=False).out.strip()
            if code == str(STAGE_REFUSED_RC):
                said = [ln for ln in self.host.read(str(logs / STAGE_REFUSAL_LOGS[job.name])).splitlines() if _REFUSAL_LINE.match(ln)]
                new, why = "skipped", "refused to start: " + (said[-1].split(": ", 1)[1][:240] if said else f"exit {STAGE_REFUSED_RC}, see ~/.zoe-logs/{STAGE_REFUSAL_LOGS[job.name]}")
            elif status == "ok" and not code.isdigit():
                new, why = "degraded", f"{job.unit} ended clean but its own exit code could not be read: a refusal cannot be ruled out"
        elif job.name == "backup_verify" and status == "ok":
            lines = _VERIFY_RESULT.findall(self.host.read(str(logs / "backup-verify.log")))
            try:
                fresh = bool(lines) and dt.datetime.fromisoformat(lines[-1][0]).timestamp() >= int(started)      # the line has whole seconds
            except ValueError:
                fresh = False
            onbox = lines[-1][1] if fresh else ""
            if onbox == "not-due":
                new, why = "idle", "the restore drill is not due (it passed within the last week)"
            elif onbox.startswith("refused"):
                new, why = "skipped", "the restore drill refused to start (see ~/.zoe-logs/backup-verify.log)"
            elif onbox != "pass":
                new, why = "degraded", "the restore drill wrote no result for this run: it cannot be called rehearsed"
        if new:
            rec.update(status=new, notes=[why])
            self.event(f"job {job.name}: {new} - {why}")

    def own_stage(self, unit: str, *, started: bool, pre: str = "", confirmed: str = "", t0_us: int = 0) -> None:
        """Keep this run's record of the post-stage units it started (``own_stages_path``): add ``unit`` with its pre-start InvocationID before the start, add the
        ``confirmed`` InvocationID once the driver has seen its own start running, drop it once the driver has seen it finish or stopped it. The unit's exit net
        (``--stop-own-stages``) stops only what is left AND still runs under the confirmed id. Never raises: a record that cannot be written is an event, and the stage still runs."""
        if self.dry:
            return
        path = own_stages_path(self.cfg, own_stages_key())
        try:
            recs = read_own_stages(path)
            if started:
                recs[unit] = {"pre": pre, "id": confirmed, "t0_us": str(t0_us)}
            else:
                recs.pop(unit, None)
            if recs:
                self.cfg.night_dir.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"stages": recs}))
                os.replace(tmp, path)
            elif path.exists():
                path.unlink()
        except OSError as exc:
            self.event(f"could not record the post-stage unit {unit} ({type(exc).__name__}); the exit net will not know about it (it is then never stopped by the net)")

    RECOVER_CAP_S = 900.0     #: the recovery's own cap (what the removed zoe-data scheduler gave it)
    RECOVER_FLOOR_S = 120.0   #: ...and the least it is ever given, even at or past the flow end: it is idempotent and normally takes seconds

    def recover_timeout_s(self) -> float:
        """The recovery runs even when the stage's timeout ate the flow, but its kill time is bounded by the flow end (never past it by more than the floor), so the unit - and with it
        every lander / deploy pause that follows the unit - ends at ``flow_end`` and not 15 minutes after. A recovery cut off by this bound is safe: it keeps the deploy marker on disk
        (see router_selftrain.py), so the next ``--recover`` or the next night's finish stage completes it, and the failure is loud (see ``recover_router``)."""
        left = self.flow_left_s()
        return max(self.RECOVER_FLOOR_S, min(self.RECOVER_CAP_S, left))

    def recover_router(self, job: "JobSpec", rec: "dict[str, Any]") -> None:
        """``router_selftrain.py --recover`` after a router_finish that did not end cleanly (timeout, kill, raise, failure). The stage can be cut off AFTER the served model was swapped
        but BEFORE the new one passed its live checks, which leaves the sidecar on an UNVERIFIED model; --recover is the idempotent cleanup (brain up, restore the last-known-good GGUF if
        the on-disk deploy marker says a swap was in flight; safe when nothing is broken). A recovery that itself fails is LOUD: an event, a report note and an operator alarm file."""
        cfg = self.cfg
        why = f"router_finish ended {rec.get('status')}: running --recover (the served router model may be unverified)"
        self.event(why)
        try:
            res = self.host.run([cfg.py, str(cfg.selftrain_script), "--recover"], timeout=self.recover_timeout_s(), mutating=True)
            ok = res.rc == 0
            detail = f"rc {res.rc}"
        except Exception as exc:  # noqa: BLE001 - nothing here may stop the next stage
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        if ok:
            self.event("router_finish: --recover ok")
            rec.setdefault("notes", []).append("router --recover ran after the stage ended " + str(rec.get("status")))
            return
        msg = (f"ROUTER RECOVERY FAILED ({detail}) after router_finish ended {rec.get('status')}: OPERATOR ACTION REQUIRED - the router sidecar may be serving an UNVERIFIED model; "
               f"run: python3 {cfg.selftrain_script} --recover")
        self.event(msg)
        self.rec["notes"].append(msg)
        rec.setdefault("notes", []).append(msg)
        if not self.dry:
            try:
                cfg.report_dir.mkdir(parents=True, exist_ok=True)
                (cfg.report_dir / "ALARM-router-recovery").write_text(msg + "\n")
            except OSError as exc:
                self.log(f"could not write the router recovery alarm: {exc}")

    # ── the trial ──
    def start_shim(self) -> None:
        cfg = self.cfg
        shim = [str(cfg.hs_python), str(bk.REPO / "scripts/perf/zmb/embed_shim.py"), "--serve", "--port", str(cfg.shim_port), "--model", "minilm"]
        env = {"HF_HUB_OFFLINE": "1", "ORT_DISABLE_TELEMETRY": "1", "ZMB_ORT_OPT": "all", "MALLOC_ARENA_MAX": "1"}
        self.start_transient("shim", {"argv": shim, "env": env, "props": {"MemoryMax": "300M", "MemorySwapMax": "0"}})
        if not self.poll_health(f"http://127.0.0.1:{cfg.shim_port}/health", lambda t: "minilm" in t.lower(), 90.0, unit=NIGHT_UNITS["shim"], guard=False):
            raise Aborted("the MiniLM embeddings shim did not become healthy (ZMA refuses any other embedder)")

    def trial_phase(self, label: str, timeout_s: float) -> "dict[str, Any]":
        cfg = self.cfg
        out = cfg.night_dir / f"trial-{self.run_id}-{label.replace('@', '-')}.json"
        argv = [cfg.py, str(bk.REPO / "scripts/perf/zmb/mpa_window.py"), "--arm", "ZMA", "--reflect-only", "--out", str(out), "--clone-url", f"http://127.0.0.1:{cfg.port}",
                "--seed", "zmb-v1", "--box-s", "300", "--ctx", str(self.levers.ctx if label == "12B" and self.levers else 32768), "--model-name", label]
        env = {**os.environ, "MALLOC_PERTURB_": "85", "PYTHONMALLOC": "malloc", "ORT_DISABLE_TELEMETRY": "1", "ZMB_HM_EMBEDDER_URL": f"http://127.0.0.1:{cfg.shim_port}"}
        m0, t0, low = self.metrics(cfg.port), self.host.mono(), [self.mem()]

        def tick() -> None:
            low[0] = min(low[0], self.mem())
            self.guard()

        self.event(f"trial {label}: the ZMA reflection pass + K1-K5 on the bench's synthetic household (seed zmb-v1), timeout {timeout_s:.0f}s")
        res = self.host.run_watched(argv, timeout_s, env, tick, cfg.night_dir / "logs" / f"{self.run_id}-trial-{label.replace('@', '-')}.log", cfg.metrics_poll_s)
        raw = self.host.read(str(out))
        summ = reflect_summary(json.loads(raw)) if raw.strip() else {"cells": [], "pass": 0, "graded": 0, "items": [0, 0], "error": f"the driver wrote no result (rc {res.rc})"}
        m1 = self.metrics(cfg.port)
        summ.update({"label": label, "driver_rc": res.rc, "wall_total_s": round(self.host.mono() - t0, 1), "mem_low_mib": round(min(low[0], self.mem()), 0),
                     "tokens_prompt": int(m1.get("prompt_tokens_total", 0) - m0.get("prompt_tokens_total", 0)) if m0 and m1 else None,
                     "tokens_predicted": int(m1.get("tokens_predicted_total", 0) - m0.get("tokens_predicted_total", 0)) if m0 and m1 else None})
        summ["night_mind_cells"] = self.night_mind_cells(label)
        self.event(f"trial {label}: K cells {summ['pass']}/{summ['graded']} pass, items {summ['items']}, {summ['wall_total_s']}s, {summ['tokens_prompt']} prompt / {summ['tokens_predicted']} generated tokens"
                   + (f", {summ['error']}" if summ.get("error") else ""))
        return summ

    def cells_room_s(self, label: str) -> float:
        """Seconds the cap leaves for the night-mind cells: the cap, minus the restore reserve (``reserve_min``), minus what has elapsed, minus what a LATER phase of this
        run still needs (the 12B's cells in a full trial leave the 4B@32k phase its 300 s; a cells-only run and the 4B's own cells have none after them)."""
        later = 300.0 if (label == "12B" and self.cfg.trial and not self.cfg.cells_only and not self.cfg.skip_4b) else 0.0
        return max(0.0, self.time_left_s() - later)

    def night_mind_cells(self, label: str) -> "dict[str, Any]":
        """When the night-mind entry point exists: its own cell scoring (``--cells``: K1-K12, lab stores, no member touched) against the model on :11500; its one-JSON-object stdout is read from the job log.

        EVERY budget here derives from the MEASURED speed and the time the cap leaves (``zmb.cells_budget``, the formula family of the member pass): ``plan`` picks the cells that fit, the CLI
        gets ``--cell-budget`` (it stops STARTING a cell that would overrun and still prints its verdicts), and the watchdog around it is that budget plus a grace, never past the cap's room.
        A fixed 420 s killed the 12B run of 2026-10-09 after two members' passes (each ~150-200 s at 6.24 tok/s) with 'no cells object'."""
        cfg = self.cfg
        if not cfg.night_mind_script.exists():
            return {}
        log = cfg.night_dir / "logs" / f"{self.run_id}-trial-nm-{label.replace('@', '-')}.log"
        ctx = self.levers.ctx if label == "12B" and self.levers else 32768
        speed = self.speed if label == "12B" else (self.rec.get("speed") or {}).get(label) or {}
        decode, prefill = float(speed.get("decode_tps") or 0.0), float(speed.get("prefill_tps") or 0.0)
        if not decode or not prefill:            # a failed probe: the CLI's own defaults (the 4B's), logged, never silently a 12B's
            self.event(f"night-mind cells {label}: no measured speed ({decode or '-'} / {prefill or '-'} tok/s): budgeting with the CLI's defaults ({'/'.join(str(x) for x in cb.default_rates())} tok/s)")
            d0, p0 = cb.default_rates()
            decode, prefill = decode or d0, prefill or p0
        room = self.cells_room_s(label)
        picked = [k.strip() for k in (cfg.cells_pick or "").replace(" ", "").split(",") if k.strip()]
        keys = [k for k in cb.CELL_ORDER if k.upper() in {x.upper() for x in picked}] if picked else list(cb.CELL_ORDER)
        plan = cb.plan(decode, prefill, room, keys=keys, runs=cfg.cells_runs)
        self.event(cb.describe(plan))
        self.rec.setdefault("cells_plan", {})[label] = plan
        if not plan["selected"]:
            return {"error": f"no night-mind cell fits the {room:.0f} s the cap leaves ({plan['needed_s']:.0f} s for the first; run --cells-only, or a bigger --cap-min)", "plan": plan}
        argv = [cfg.py, str(cfg.night_mind_script), "--model-url", f"http://127.0.0.1:{cfg.port}/v1", "--ctx-tokens", str(ctx), "--cells", "--model-name", label,
                "--decode-tok-s", f"{decode:.2f}", "--prefill-tok-s", f"{prefill:.1f}", "--cell-budget", f"{plan['cell_budget_s']:.0f}",
                "--runs", str(cfg.cells_runs), "--cell-seed", str(cfg.cells_seed)] + (["--only", ",".join(plan["selected"])] if (picked or cfg.cells_runs > 1 or not plan["fits_all"]) else [])      # repeated runs budgeted for the selected set must run exactly that set
        if cfg.cells_corpus:
            argv += ["--seed", cfg.cells_corpus]
        if cfg.cells_trace:
            trace = cfg.night_dir / "logs" / f"{self.run_id}-cells-trace.jsonl"
            argv += ["--trace", str(trace)]
            self.rec["cells_trace"] = str(trace)
            self.event(f"night-mind cells {label}: tracing every call to {trace}")
        res = self.host.run_watched(argv, plan["watchdog_s"], {**os.environ, "ZOE_HARNESS": "1"}, lambda: self.guard(), log, cfg.metrics_poll_s)
        text = self.host.read(str(log))
        for d in reversed(list(_json_objects(text))):          # the whole object, compact or indented: the CLI's stdout is not guaranteed one line
            if isinstance(d.get("cells"), dict) and d["cells"]:
                c = d["cells"]
                out: "dict[str, Any]" = {k: v for k, v in c.items() if isinstance(v, (str, int))}
                out.update({"reasons": c.get("reasons") if isinstance(c.get("reasons"), dict) else {}, "skipped_budget": c.get("skipped_budget") or [],
                            "model_totals": c.get("model_totals") if isinstance(c.get("model_totals"), dict) else {}, "plan": plan, "rc": res.rc})
                for extra in ("votes", "evidence", "cell_calls", "runs"):                 # --runs N: the per-run votes, what each failed vote scored, the measured call counts (the report and the JSON keep them)
                    if c.get(extra):
                        out[extra] = c[extra]
                if out["skipped_budget"]:
                    out["note"] = f"{len(out['skipped_budget'])} cell(s) not started: they would have overrun the {plan['cell_budget_s']:.0f} s budget ({','.join(out['skipped_budget'])})"
                return out
        # no JSON (the watchdog killed it, or it crashed): the per-cell lines it logged as it went still hold every verdict it reached
        got, got_votes = rebuild_cell_votes(text, cfg.cells_runs)      # every run's own lines, not the last run's: a killed 3-run window keeps each cell's MAJORITY (or says INCOMPLETE)
        why = f"no cells object in the output (rc {res.rc}{', killed by the ' + format(plan['watchdog_s'], '.0f') + ' s watchdog' if res.rc == 124 else ''})"
        if got:
            n_inc = list(got.values()).count("INCOMPLETE")
            return {**got, "pass": list(got.values()).count("PASS"), "fail": list(got.values()).count("FAIL"), "skip": list(got.values()).count("SKIP"),
                    "error": list(got.values()).count("ERROR"), "incomplete": n_inc, "votes": got_votes, "plan": plan, "rc": res.rc, "partial": True,
                    "why": f"{why}; {len(got)} verdict(s) recovered from the per-cell log lines" + (f", {n_inc} INCOMPLETE (a run they needed never finished)" if n_inc else "")}
        return {"error": why, "plan": plan, "rc": res.rc}

    def trial_timeout_12b(self) -> float:
        """720 s at the 4B-like speed the phase was sized for; longer in proportion when the measured decode is slower (2026-10-09: 5.4 tok/s with 24 layers on the GPU timed out at 720 s),
        never beyond what the cap leaves after reserving the restore and the 4B phase."""
        tps = self.speed.get("decode_tps") or 11.0
        want = 720.0 * max(1.0, 11.0 / tps)
        room = (self.cap_min - self.cfg.reserve_min) * 60.0 - self.elapsed_min() * 60.0 - 300.0
        return max(300.0, min(want, room))

    def cells_only_phase(self, label: str = "12B") -> "dict[str, Any]":
        """``--cells-only``: the night mind's own cells (K1-K12) on the loaded model and nothing else. Shaped like a ``trial_phase`` result so the report and the JSON read it the same way;
        the cell verdicts, the plan, the reasons and the model counters are in ``night_mind_cells``."""
        cfg = self.cfg
        m0, t0, low = self.metrics(cfg.port), self.host.mono(), [self.mem()]
        nm_cells = self.night_mind_cells(label)
        m1 = self.metrics(cfg.port)
        verdicts = {k: v for k, v in nm_cells.items() if cell_key(k)}
        ps, fl, er = (int(nm_cells.get(k) or 0) for k in ("pass", "fail", "error"))
        summ = {"label": label, "mode": "cells-only", "cells": [], "pass": ps, "graded": ps + fl + er, "items": [0, 0], "driver_rc": nm_cells.get("rc"),
                "wall_total_s": round(self.host.mono() - t0, 1), "mem_low_mib": round(min(low[0], self.mem()), 0), "night_mind_cells": nm_cells,
                "tokens_prompt": int(m1.get("prompt_tokens_total", 0) - m0.get("prompt_tokens_total", 0)) if m0 and m1 else None,
                "tokens_predicted": int(m1.get("tokens_predicted_total", 0) - m0.get("tokens_predicted_total", 0)) if m0 and m1 else None,
                "error": next((x for x in (nm_cells.get("error"), nm_cells.get("why")) if isinstance(x, str) and x), "" if verdicts else "the night-mind CLI returned no cell verdicts")}
        self.event(f"cells-only {label}: night-mind cells {ps}/{ps + fl + er} pass, {int(nm_cells.get('skip') or 0)} skip, {summ['wall_total_s']}s" + (f", {summ['error']}" if summ["error"] else "")
                   + (f"; {nm_cells['note']}" if nm_cells.get("note") else ""))
        return summ

    def run_cells_only(self, pick: "dict[str, Any]") -> None:
        """Load the 12B (the speed probe is part of the load), run the night-mind cells, return: no ZMA-arm pass, no embeddings shim, no 4B phase. The restore is the window's ``finally``."""
        self.rec["trial"] = self.trial_results                  # filled as it goes: a phase that dies half way still reaches the report
        try:
            self.load_12b(pick)
            self.trial_results["12B"] = self.cells_only_phase("12B")
        except LoadFailed as exc:
            self.trial_results["12B"] = {"label": "12B", "mode": "cells-only", "error": str(exc), "cells": [], "pass": 0, "graded": 0, "items": [0, 0], "load_failed": True}
            raise
        self.raise_if_empty_trial()

    def run_trial(self, pick: "dict[str, Any]") -> None:
        """12B first; a 12B that does not load is recorded and the 4B at 32k is STILL measured (the baseline is worth having), then the failure is raised so the exit code says so."""
        if self.cfg.cells_only:
            return self.run_cells_only(pick)
        self.rec["trial"] = self.trial_results
        self.start_shim()
        failed: "Optional[LoadFailed]" = None
        try:
            self.load_12b(pick)
            self.trial_results["12B"] = self.trial_phase("12B", self.trial_timeout_12b())
        except LoadFailed as exc:
            failed = exc
            self.trial_results["12B"] = {"label": "12B", "error": str(exc), "cells": [], "pass": 0, "graded": 0, "items": [0, 0], "load_failed": True}
        if self.cfg.skip_4b:
            self.rec["trial"] = self.trial_results
            if failed:
                raise failed
            self.raise_if_empty_trial()
            return
        self.event("trial: unloading the 12B, loading the live 4B at --ctx-size 32768 on the same port")
        self.unload_llm()
        self.before_model_start("before the 4B@32k clone", NIGHT_UNITS["llm"])
        spec = clone4_spec(self.cfg.live_unit_text, self.cfg)
        self.event("4B@32k command (generated from `systemctl --user cat llama-server.service`): " + shlex.join(spec["argv"]))
        self.start_transient("clone4", spec)
        if not self.poll_health(f"http://127.0.0.1:{self.cfg.port}/health", _status_ok, 240.0, unit=NIGHT_UNITS["clone4"], guard=False):
            raise Aborted("the 4B at 32k was not healthy")
        self.floor_armed = True
        self.rec.setdefault("speed", {})["4B@32k"] = self.probe_speed("4B@32k")
        self.trial_results["4B@32k"] = self.trial_phase("4B@32k", 420.0)
        self.rec["trial"] = self.trial_results
        if failed:
            raise failed
        self.raise_if_empty_trial()

    def raise_if_empty_trial(self) -> None:
        empty = [k for k, t in self.trial_results.items() if t.get("error")]
        if empty:                                              # the box is fine, the measurement is not: say so in the outcome and the exit code (the restore still runs)
            raise Aborted("trial phase(s) without a result: " + ", ".join(f"{k} ({self.trial_results[k]['error'][:80]})" for k in empty))

    # ── the speed sweep ──
    def nvmap_client_mib(self, pid: "Optional[int]") -> "Optional[float]":
        """NvMap's own size for the 12B's process (read-only ``sudo -n cat`` of a debugfs file): what the GPU side of the process holds, whatever the load mode."""
        if not self.sudo_ok():
            return None
        return ss.parse_nvmap_client_mib(self.host.run(["sudo", "-n", "cat", "/sys/kernel/debug/nvmap/iovmm/clients"], mutating=False).out, pid)

    def llm_journal(self) -> str:
        return self.host.run(["journalctl", "--user", "-u", NIGHT_UNITS["llm"], "-n", "1500", "--no-pager", "-o", "cat"], mutating=False).out

    def sweep_probe(self, label: str, prompt: str, max_tokens: int, low: "list[float]") -> "dict[str, Any]":
        """One fixed completion against the 12B on the sweep port: prefill and decode tok/s from llama-server's own ``timings``. Watched like the speed probe (the memory floor kills
        THIS config, not the box; the hard cap ends the sweep); the request is bounded by the time left before the restore reserve."""
        left = self.time_left_s()
        if left < 60:
            self.event(f"sweep probe {label}: skipped - no time left ({left:.0f}s before the restore reserve)")
            return {}
        budget = min(900.0, left)
        log_path = self.cfg.night_dir / "logs" / f"{self.run_id}-sweep-{label}.log"
        if log_path.exists():
            log_path.unlink()

        def tick() -> None:
            m = self.mem()
            low[0] = min(low[0], m)
            if self.abort_flag:
                raise Aborted(self.abort_flag)
            if self.elapsed_min() >= self.cap_min:
                raise Aborted(f"hard cap {self.cap_min:.0f} min reached")
            if m < self.cfg.min_avail_mb:
                raise FloorBreach(f"MemAvailable {m:.0f} MiB < {self.cfg.min_avail_mb:.0f} MiB floor")

        t0 = self.host.mono()
        r = self.host.run_watched(["curl", "-sf", "-m", f"{budget:.0f}", "-H", "Content-Type: application/json", "-d", ss.chat_payload(prompt, max_tokens),
                                   f"http://127.0.0.1:{self.cfg.port}/v1/chat/completions"], budget + 10.0, None, tick, log_path, self.cfg.metrics_poll_s)
        try:
            body = self.host.read(str(log_path))
        finally:
            log_path.unlink(missing_ok=True)
        out = ss.parse_probe(body)
        out.update({"wall_s": round(self.host.mono() - t0, 1), "rc": r.rc})
        return out

    def sweep_one(self, sc: "ss.SweepConfig") -> "dict[str, Any]":
        """Start the 12B with ``sc``'s command, wait for /health, measure, stop it, compact. A config that does not load is a ROW, not a failure of the sweep."""
        cfg = self.cfg
        row: "dict[str, Any]" = {"name": sc.name, "family": sc.family, "desc": sc.desc(), "note": sc.note, "config": dataclasses.asdict(sc), "loaded": False, "status": "", "why": "",
                                 "load_s": None, "nvmap_mib": None, "mem_low_mib": None, "avail_after_load_mib": None}
        spec = sweep_spec(self.parked_text, cfg, sc)
        row["command_diff"] = spec["diff"]
        self.event(f"sweep {sc.name}: {sc.desc()}")
        self.event(f"sweep {sc.name} command (generated from the parked unit's ExecStart, never edited): {shlex.join(spec['argv'])}")
        if not self.host.exists(spec["argv"][0]):
            row.update(status="not run", why=f"the binary {spec['argv'][0]} does not exist")
            return row
        if sc.draft and not self.host.exists(sc.draft):
            row.update(status="not run", why=f"the draft file {sc.draft} does not exist")
            return row
        low = [self.mem()]
        t0 = self.host.mono()
        try:
            self.start_transient("llm", spec)
            ok = self.poll_health(f"http://127.0.0.1:{cfg.port}/health", _status_ok, 150.0, unit=NIGHT_UNITS["llm"])
            journal = self.llm_journal()
            if not ok:
                self.diagnose_load_failure()                 # events only: what the 12B said and the RAM state when it died
                row.update(status="did not load", why=ss.failure_reason(journal), buffers=ss.parse_buffers(journal))
                self.event(f"sweep {sc.name}: DID NOT LOAD - {row['why']}")
                return row
            row.update(loaded=True, load_s=round(self.host.mono() - t0, 1), avail_after_load_mib=round(self.mem(), 0), buffers=ss.parse_buffers(journal))
            pid = ss.parse_main_pid(self.host.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", NIGHT_UNITS["llm"]], mutating=False).out)
            row["nvmap_mib"] = self.nvmap_client_mib(pid)
            props = _json(self.host.run(["curl", "-sf", "-m", "5", f"http://127.0.0.1:{cfg.port}/props"], mutating=False).out)
            row["served_ctx"] = ((props.get("default_generation_settings") or {}).get("n_ctx")) or props.get("n_ctx")
            self.event(f"sweep {sc.name}: healthy in {row['load_s']} s, MemAvailable {row['avail_after_load_mib']:.0f} MiB, nvmap client {row['nvmap_mib']} MiB, buffers {row['buffers']}")
            a = self.sweep_probe("A", speed_prompt(), ss.SPEED_ANSWER_TOKENS, low)
            b = self.sweep_probe("B", ss.night_prompt(), ss.NIGHT_ANSWER_TOKENS, low) if a else {}
            row.update(a_prefill=a.get("prefill_tps"), a_decode=a.get("decode_tps"), a_prompt_tokens=a.get("prompt_tokens"),
                       b_prefill=b.get("prefill_tps"), b_decode=b.get("decode_tps"), b_prompt_tokens=b.get("prompt_tokens"), b_completion_tokens=b.get("completion_tokens"), b_wall_s=b.get("wall_s"))
            row["status"] = "ok" if (b.get("decode_tps") or a.get("decode_tps")) else "no probe result"
            row["why"] = "" if row["status"] == "ok" else "loaded, but the probe returned no timings (cap / curl error)"
            self.event(f"sweep {sc.name}: 1.6k prefill {row['a_prefill']} / decode {row['a_decode']} tok/s; night shape ({row['b_prompt_tokens']} in, {row['b_completion_tokens']} out) "
                       f"prefill {row['b_prefill']} / decode {row['b_decode']} tok/s in {row['b_wall_s']} s")
            return row
        except FloorBreach as exc:
            row.update(status="floor breach", why=str(exc))
            self.event(f"sweep {sc.name}: {exc} - this config is stopped, the sweep goes on")
            return row
        finally:
            row["mem_low_mib"] = round(min(low[0], self.mem()), 0)
            self.unload_llm()
            self.before_model_start(f"after sweep config {sc.name}", NIGHT_UNITS["llm"])
            if self.unit_state(NIGHT_UNITS["llm"]) == "active":
                raise Aborted(f"{NIGHT_UNITS['llm']} is still active after the stop: ending the sweep (the restore stops it)")

    def find_draft(self) -> "Optional[str]":
        r = self.host.run(["sh", "-c", f"ls {self.cfg.home}/models/gemma4-12b*/*.gguf 2>/dev/null"], mutating=False)
        found = ss.draft_candidates(r.out)
        return found[0] if found else None

    def save_sweep_state(self, rows: "list[dict[str, Any]]", best: "Optional[dict[str, Any]]") -> None:
        if self.dry:
            return
        try:
            self.cfg.night_dir.mkdir(parents=True, exist_ok=True)
            self.cfg.sweep_state_path.write_text(json.dumps({"rows": rows, "best": best, "updated": dt.datetime.fromtimestamp(self.host.now()).isoformat(timespec="seconds")}, indent=1, default=str))
        except OSError as exc:
            self.log(f"could not write the sweep state: {exc}")

    def run_sweep(self) -> None:
        """The grid, stage by stage. The best DEFAULT-ELIGIBLE config so far (the QAT or Q4_K_M file, highest decode on the night shape) seeds the next stage; a config that does not load ends
        its ascending family; a config that loses by more than a quarter ends its family; when the time is short the rest is recorded as 'not run'. One restore at the very end."""
        cfg = self.cfg
        prior = [] if cfg.sweep_fresh else ss.load_state(self.host.read(str(cfg.sweep_state_path)))["rows"]
        have = {k for k in ss.SWEEP_MODEL_FILES if self.host.file_size(cfg.sweep_model_path(k))}
        draft = self.find_draft()
        self.rec["sweep"] = {"rows": [], "draft": draft, "models_on_disk": sorted(have), "stages": list(cfg.sweep_stages), "prior_rows": len(prior)}
        self.event(f"speed sweep: stages {list(cfg.sweep_stages)}; models on disk {sorted(have)}; 12B draft GGUF: {draft or 'none'}; {len(prior)} row(s) from earlier invocations")
        rows: "list[dict[str, Any]]" = []
        merged = lambda: ss.merge_rows(prior, rows)  # noqa: E731
        best_row = ss.pick_best(merged())
        best = ss.config_from_row(best_row) if best_row else ss.CONTROL
        out_of_time = False
        for stage in cfg.sweep_stages:
            ended: "set[str]" = set()
            prev_loaded: "Optional[bool]" = None
            for sc in ss.stage_configs(stage, best, draft, have):
                skip = ""
                if out_of_time or self.time_left_s() < 240:
                    out_of_time = True
                    skip = "not run: the time cap (restore reserve) was reached"
                elif sc.family in ended:
                    skip = f"not run: an earlier config of the {sc.family} family ended it"
                elif sc.only_if_prev_failed and prev_loaded:
                    skip = "not run: the config before it loaded"
                if skip:
                    rows.append({"name": sc.name, "family": sc.family, "desc": sc.desc(), "note": sc.note, "config": dataclasses.asdict(sc), "loaded": False, "status": "not run", "why": skip})
                    continue
                self.guard()
                row = self.sweep_one(sc)
                rows.append(row)
                prev_loaded = bool(row.get("loaded"))
                self.rec["sweep"]["rows"] = rows
                nb = ss.pick_best(merged())
                if not row.get("loaded") and sc.stop_family_on_fail:
                    ended.add(sc.family)
                best_decode = ss.decode_of(nb) if nb else None
                if ss.clearly_loses(row, best_decode):
                    ended.add(sc.family)
                    self.event(f"sweep {sc.name}: decode {ss.decode_of(row)} tok/s is below {ss.LOSE_RATIO:.0%} of the best ({best_decode}): the {sc.family} family ends here")
                if nb and nb is not best_row:
                    best_row, best = nb, ss.config_from_row(nb)
                    self.event(f"sweep: new best default-eligible config {nb['name']}: {nb['desc']} at {ss.decode_of(nb)} tok/s")
                self.save_sweep_state(merged(), best_row)
            if stage == 8 and not draft:
                self.event("sweep stage 8: no 12B draft GGUF on disk (ls ~/models/gemma4-12b*): nothing to test")
        final = merged()
        best_row = ss.pick_best(final)
        self.rec["sweep"].update(best=best_row, best_overall=ss.pick_best(final, tuple(ss.SWEEP_MODEL_FILES)), all_rows=len(final))
        self.save_sweep_state(final, best_row)
        self.event("speed sweep done: " + (f"best default-eligible {best_row['name']} ({best_row['desc']}) at {ss.decode_of(best_row)} tok/s" if best_row else "no config produced a decode figure"))

    # ── the minutes helper ──
    def minutes_now(self) -> float:
        now = dt.datetime.fromtimestamp(self.host.now())
        m = now.hour * 60 + now.minute + now.second / 60.0
        return m if m <= 600 else m - 1440        # a late-evening clock reads as 'before' the early-morning end_by

    # ── wake ──
    def cold_start_guard(self) -> None:
        """Before the 4B starts: the page-cache drop loop that keeps a cold start off NvMap error 12 (``scripts/maintenance/brain_cold_start.sh``). When the installed unit already
        wires it as ``ExecStartPre`` (the tracked drop-in ``llama-server.service.d/50-cold-start.conf``) systemd runs it on this very start, so this does nothing (no double work); on a
        host without the drop-in it runs the same helper here, which returns at once and leaves its bounded loop running while ``systemctl start`` loads the model. Never raises."""
        try:
            # What the NEXT start will run is the LOADED ExecStartPre (`show`), not the files on disk (`cat` also prints comments, a drop-in copied but not yet
            # daemon-reloaded, and an ExecStartPre= that a later drop-in then resets).
            shown = self.host.run(["systemctl", "--user", "show", "-p", "ExecStartPre", BRAIN], mutating=False)
            if shown.rc == 0 and re.search(r"argv\[\]=[^;]*brain_cold_start\.sh", shown.out):
                self.log("RESTORE: the brain unit runs the cold-start helper itself (loaded ExecStartPre)")
                return
            r = self.host.run(["bash", str(COLD_START_HELPER)], timeout=60)
            self.log(f"RESTORE: the brain unit has no cold-start drop-in; ran {COLD_START_HELPER.name} here (rc {r.rc}): {r.out.strip()[:200]}")
        except Exception as exc:  # noqa: BLE001 - restore never raises; the start proceeds as it did before this helper existed
            self.log(f"RESTORE: cold-start helper errored ({type(exc).__name__}: {exc}); starting the brain without it")

    def bring_back(self, unit: str) -> "dict[str, Any]":
        """Start ``unit`` and require its OWN health answer. ``spec.attempts`` tries (a start, then restarts after ``spec.backoff_s``; a fresh compaction before each try for the brain's retry and for every try of a ``spec.compact`` unit); then the failure is reported, not hidden."""
        spec = HEALTH[unit]
        info: "dict[str, Any]" = {"ok": False, "attempts": 0, "what": spec.what}
        t0 = self.host.mono()
        for attempt in range(1, max(1, spec.attempts) + 1):
            verb = "start" if attempt == 1 else "restart"
            pause = spec.backoff_s[min(attempt - 2, len(spec.backoff_s) - 1)] if (attempt >= 2 and spec.backoff_s) else 0.0
            if attempt >= 2 and spec.budget_s and self.host.mono() - t0 + pause + spec.wait_s > spec.budget_s:
                self.event(f"RESTORE: {unit} out of time ({spec.budget_s:.0f}s budget) after {attempt - 1} try(s): the units behind it must still be woken")
                break
            info["attempts"] = attempt

            def step(what: str, fn: "Callable[..., Any]", *args: Any, **kwargs: Any) -> Any:
                """One command of this try, through the one wrapper: a RAISED command is a failed command (recorded in ``info["errors"]``), never an exit from the retry loop."""
                r = self.attempt(f"{unit} {what} (try {attempt})", fn, *args, **kwargs)
                if not r.ok:
                    info.setdefault("errors", []).append(f"try {attempt} {what}: {r.error}")
                return r.value if r.ok else None

            if attempt >= 2:
                self.event(f"RESTORE: {unit} not healthy after {spec.wait_s:.0f}s - retrying with a restart (try {attempt}/{spec.attempts})")
                if pause:
                    step("backoff", self.host.sleep, pause)
                step("reset-failed", self.host.run, ["systemctl", "--user", "reset-failed", unit], timeout=30)     # a start-limit-hit would refuse the next start outright
            if unit == BRAIN:
                if attempt >= 2:
                    step("compaction", self.compact_before_brain)
                step("cold-start guard", self.cold_start_guard)
            elif spec.compact:
                step("compaction", self.compact_memory, f"before {unit} try {attempt}")
            step(verb, self.host.run, ["systemctl", "--user", verb, unit], timeout=spec.wait_s + 60)
            if step("health poll", self.poll_health, spec.url, spec.ok, spec.wait_s, unit=unit, guard=False):
                info["ok"] = True
                info["down_s"] = round(self.host.mono() - self.t_down[unit], 0) if unit in self.t_down else None
                self.up_s[unit] = self.host.now()
                break
        self.event(f"RESTORE: {unit} {'HEALTHY' if info['ok'] else 'NOT HEALTHY'} ({spec.what}; {info['attempts']} attempt(s)"
                   + (f"; down {info['down_s']:.0f}s" if info.get("down_s") is not None else "") + ")")
        return info

    def load_marker(self) -> bool:
        """Read the marker a window leaves while it is open. ``self.marker_owner_alive`` is True when the process that wrote it is still a running night_window: a second
        instance (a refused start, the shell trap) must not 'restore' units the first one is about to wake itself (2026-10-09: two restores raced and one raised a false ALARM)."""
        raw = self.host.read(str(self.cfg.marker))
        if not raw.strip():
            return False
        data = _json(raw)
        pid = data.get("pid")
        self.marker_owner_alive = bool(isinstance(pid, int) and pid != os.getpid() and self.host.exists(f"/proc/{pid}") and "night_window" in self.host.read(f"/proc/{pid}/cmdline"))
        # PROVEN = the very process that wrote the marker (pid AND start time match): a pid reused by ANOTHER night_window run passes the check above but not this one. A marker
        # without a start time (written by an older build) is never proven. Used only where "alive" must not be guessed (a refused retry reporting success).
        # The two predicates differ ON PURPOSE; do not unify them. ``marker_owner_alive`` (pid + command line) guards "do not restore under a running window": being wrong in
        # the alive direction only DELAYS a restore. ``marker_owner_proven`` lets a refused retry report SUCCESS, so it must not be guessable: the same boot, the same process
        # (pid + start time; start time counts from boot, hence the boot id) and a marker still in state "open" (the owner has not given up its restore).
        want, boot = data.get("starttime"), str(data.get("boot_id") or "")
        self.marker_owner_proven = bool(self.marker_owner_alive and data.get("state") == "open" and isinstance(want, int) and boot
                                        and self.host.read(BOOT_ID_PATH).strip() == boot and proc_starttime(self.host.read(f"/proc/{pid}/stat")) == want)
        self.stopped = [u for u in RESTORE_ORDER if u in (data.get("stopped") or [])]
        # The RUN's identity comes from the marker, never from this process's defaults: the wrapper's trap and the retry timer call --restore-only without --rehearse-night,
        # and a rehearsal's recovery must still write and clear only ALARM-rehearsal (and keep the mode if it rewrites the marker). No "mode" (an older build) = a real night.
        if data.get("mode") == "rehearse-night":
            self.cfg.rehearse_night = True
        self.opened = True
        return True

    def alarm(self, failed: "list[str]") -> None:
        lines = ["*** NIGHT WINDOW RESTORE FAILED ***", f"run {self.run_id}: still down or unhealthy: {', '.join(failed)}", "",
                 "Put them back, in this order, then check each /health:",
                 *[f"  systemctl --user start {u}    # {HEALTH[u].url}" for u in RESTORE_ORDER if u in failed],
                 "or re-run:  scripts/night/night_window.sh --restore-only", "",
                 f"If the brain fails on cudaMalloc / NvMap error 12:  {bk.operator_compact_command(self.cfg.drop_caches)}"]
        for ln in lines:
            self.log(ln)
        if not self.dry:
            try:
                self.cfg.report_dir.mkdir(parents=True, exist_ok=True)
                (self.cfg.report_dir / self.alarm_name()).write_text("\n".join(lines) + "\n")
            except OSError as exc:
                self.log(f"could not write the {self.alarm_name()} file: {exc}")

    def alarm_name(self) -> str:
        """The restore alarm's file: a daytime rehearsal's failed restore is just as loud (same lines, same exit) but goes to its OWN ``ALARM-rehearsal``, never over a real night's
        ``ALARM`` (scripts/AGENTS.md: the night's alarm evidence survives a rehearsal)."""
        return "ALARM-rehearsal" if self.cfg.rehearse_night else "ALARM"

    def night_lost_alarm(self) -> None:
        """A night in which the 12B never loaded (after the one retry) leaves the same morning ALARM file a failed restore does, so it cannot pass as a quiet night. Zoe herself is back
        (the restore ran); what is lost is the night's work on the 12B. Appended to an existing ALARM (a failed restore) rather than replacing it. Never raises."""
        if not self.night_lost or self.dry:
            return
        if self.cfg.rehearse_night:                    # a daytime rehearsal's failed load is in ITS report; the morning ALARM belongs to real nights
            self.rec["night_lost"] = self.night_lost[:300]
            return
        lines = ["*** NIGHT LOST: the 12B did not load ***", f"run {self.run_id} ({self.started_iso}): {self.night_lost[:300]}",
                 "Nothing ran on the 12B tonight (the 4B fallbacks in the report may have covered the digest / dreaming).",
                 f"Why and what to try: docs/knowledge/night-window.md 'when the 12B will not load'; the run log ~/.zoe/night-window/run-*.log; if RAM is fragmented: {bk.operator_compact_command(self.cfg.drop_caches)}",
                 "This file is removed by the next window or by --restore-only that finishes cleanly."]
        self.log("NIGHT LOST: " + self.night_lost[:300])
        try:
            self.cfg.report_dir.mkdir(parents=True, exist_ok=True)
            path = self.cfg.report_dir / "ALARM"
            prior = path.read_text() + "\n" if path.exists() else ""
            path.write_text(prior + "\n".join(lines) + "\n")
            self.rec["night_lost"] = self.night_lost[:300]
        except OSError as exc:
            self.log(f"could not write the ALARM file: {exc}")

    # ── the restore: EVERY external call goes through ``attempt`` (one wrapper that never raises); no try/except below decides which unit runs next ──
    # tests/unit/test_night_window.py::test_the_restore_path_makes_every_external_call_through_the_one_wrapper scans this block.
    def attempt(self, what: str, fn: "Callable[..., Any]", *args: Any, **kwargs: Any) -> Res:
        """Call ``fn`` and return a ``Res``; an exception is recorded (event + ``attempt_errors``) and becomes ``Res(ok=False)``. THE wrapper: nothing else in the restore path catches."""
        try:
            return Res(True, fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001
            err = f"{what} raised {type(exc).__name__}: {exc}"
            self.attempt_errors.append(err)
            self.event(f"RESTORE: {err}; going on")
            return Res(False, None, err)

    def unit_healthy(self, unit: str, wait_s: float = 20.0) -> bool:
        """THE health question, for every unit: True only on a real, answering /health. A probe that raises, or cannot be read, is False - and False always leads to the unit's full
        ``bring_back`` (the brain: ``restore_brain``) with its retries."""
        r = self.attempt(f"the {unit} health probe", self.poll_health, HEALTH[unit].url, HEALTH[unit].ok, wait_s, guard=False)
        return bool(r.ok and r.value)

    def stop_speech(self) -> bool:
        """The restore's EXPLICIT speech stop (before the compaction and the brain's start): checked, one retry; a raised command is a failed try. True = stopped."""
        for n in (1, 2):
            r = self.attempt(f"stopping {KOKORO} (try {n}/2)", self.host.run, ["systemctl", "--user", "stop", KOKORO], timeout=90)
            if r.ok and r.value.rc == 0:
                self.event(f"RESTORE: {KOKORO} stopped before the brain ({n} try{'' if n == 1 else 's'})")
                return True
            if r.ok:
                self.event(f"RESTORE: stopping {KOKORO} failed (try {n}/2)")
        return False

    def compact_before_brain(self) -> None:
        """Before the 4B starts again: the 12B that just died may have left RAM fragmented, and a brain that fails on NvMap error 12 is the worst morning. Every step is an ``attempt``."""
        self.attempt("the fragmentation log", self.log_frag, "before restarting the brain")
        if self.attempt("the sudo check", self.sudo_ok).value is True:
            self.attempt("the wait for the 12B to exit", self.wait_pid_gone, NIGHT_UNITS["llm"])
            self.attempt("the compaction", self.compact_memory, "before restarting the brain")
        else:
            r = self.attempt("the contiguity check", self.contiguous_ok)
            if not (r.ok and r.value):
                self.event(f"RESTORE ALARM: RAM is fragmented and passwordless sudo is not available: {BRAIN} is likely to fail with cudaMalloc out of memory / NvMap error 12. "
                           f"Run: {bk.operator_compact_command(self.cfg.drop_caches)} and then: systemctl --user start {BRAIN}")

    def restore_brain(self, failed: "list[str]") -> "dict[str, Any]":
        """Stop speech (checked), compact, then start the brain with its retries until /health answers. Used for the brain's own step AND whenever the brain is not healthy before
        speech starts. A speech stop that FAILED is recorded and the brain is still tried (better than nothing); it is named in the report if the brain then fails."""
        if BRAIN not in self.stopped and self.unit_healthy(BRAIN):
            info = {"ok": True, "attempts": 0, "what": HEALTH[BRAIN].what, "note": "answered the re-probe: not restarted"}        # a brain that answers is NEVER restarted
            self.book_woken(BRAIN, info, failed)
            return info
        if KOKORO in self.stopped and not self.stop_speech():
            self.speech_stop_failed = True
            self.attempt("the speech-stop report entry", self.record_restore, "speech_stop", {"ok": False, "attempts": 2, "what": f"stopping {KOKORO} before the brain's compaction FAILED twice: it may still be running"})
            self.event(f"RESTORE: {KOKORO} could NOT be stopped - the brain is tried anyway")
        self.attempt("compaction before the brain", self.compact_before_brain)
        info = self.bring_back(BRAIN)
        self.book_woken(BRAIN, info, failed)
        return info

    def mark_marker(self) -> None:
        """The marker is BOOKKEEPING: a write that fails is noted (report + status) and never decides whether a service starts or flips a healthy unit to failed."""
        r = self.attempt("the marker write", self.write_marker)
        if not r.ok:
            self.marker_note = f"the marker could not be updated ({r.error})"
            self.rec["notes"].append(self.marker_note)

    def event_note(self) -> str:
        """``"; N event(s) could not be written (stderr has them)"`` when the restore lost any, else empty."""
        n = getattr(self, "event_failures", 0)
        return f"; {n} event(s) could not be written (stderr has them)" if n else ""

    def book_woken(self, unit: str, info: "dict[str, Any]", failed: "list[str]") -> None:
        """Record one unit's restore result. The VERDICT (the in-memory ``failed`` / ``stopped`` lists, from ``info["ok"]``) is settled FIRST; the report entry and the marker rewrite
        come after it and can never change it."""
        if info["ok"]:
            if unit in self.stopped:
                self.stopped.remove(unit)
            if unit in failed:
                failed.remove(unit)
        elif unit not in failed:
            failed.append(unit)
        self.attempt(f"the {unit} report entry", self.record_restore, unit, info)
        if info["ok"]:
            self.mark_marker()

    def start_speech(self, failed: "list[str]") -> bool:
        """THE ONLY place speech is started (and the only caller of ``bring_back(KOKORO)``): it asks the brain's ACTUAL health itself, every time. A brain that is not healthy gets the brain's
        FULL path (``restore_brain``: it re-probes first and never restarts a brain that answers, then compaction + retries) - one transient failed probe cannot skip speech, and a brain that really
        is down is never beside speech. If the brain's full path already ran and failed in this restore there is no second round of retries, only ONE late probe (a single short health request, no polling): a brain that answers it is corrected to healthy and gets speech. Refusals are recorded as skips."""
        if BRAIN in failed:
            # the brain's full path already ran and failed in this restore: ONE late probe: a single ~3 s health request (no polling, no new retries), so a brain that stays down delays the later units by seconds, not by a 20 s poll. A brain that came back after its last retry still gets speech, and its verdict is corrected.
            late = self.attempt(f"the {BRAIN} late probe", self.probe_once, BRAIN)
            brain_ok = bool(late.ok and late.value)
            if brain_ok:
                self.event(f"RESTORE: {BRAIN} answered one late health request after its retries failed: its verdict is corrected to healthy")
                self.book_woken(BRAIN, {"ok": True, "attempts": 0, "what": HEALTH[BRAIN].what, "note": "answered the late probe after its retries failed"}, failed)
        else:
            brain_ok = self.unit_healthy(BRAIN) or bool(self.restore_brain(failed)["ok"])
        if not brain_ok:
            self.event(f"RESTORE: {KOKORO} NOT started - {BRAIN} is not healthy (speech is only started once the brain answers)")
            if KOKORO not in failed:
                failed.append(KOKORO)
            self.attempt("the speech skip report entry", self.record_restore, KOKORO, {"ok": False, "attempts": 0, "what": HEALTH[KOKORO].what, "skipped": "the brain is not healthy"
                                                                                      + ("; its stop FAILED, it may still be running" if self.speech_stop_failed else "")})
            return False
        self.book_woken(KOKORO, self.bring_back(KOKORO), failed)
        return True

    def restore_unit(self, unit: str, failed: "list[str]") -> None:
        """One unit's restore step. Brain: not in the marker -> probe; ANY not-healthy answer (including a probe that raised) -> ``restore_brain`` with its full retries."""
        if unit == BRAIN:
            if BRAIN not in self.stopped and self.unit_healthy(BRAIN):
                return                                 # marker drift: the brain is not listed but IS healthy
            if BRAIN not in self.stopped:
                self.event(f"RESTORE: {BRAIN} is not in the marker but does not answer: restoring it before speech")
            self.restore_brain(failed)
            return
        if unit == KOKORO:
            self.start_speech(failed)
            return
        self.book_woken(unit, self.bring_back(unit), failed)

    def settle_after_error(self, unit: str, failed: "list[str]", err: str) -> None:
        """A step that raised past every ``attempt`` (a bug, not a command). ``unit_healthy`` False only ENTERS the unit's full path (brain: ``restore_brain``; speech: ``start_speech``, which
        holds the brain gate; the rest: ``bring_back``), which books its own verdict; a probe that says healthy books the unit as it stands."""
        if self.unit_healthy(unit):
            self.book_woken(unit, {"ok": True, "attempts": 0, "what": HEALTH[unit].what, "error": err}, failed)
            return
        if unit == BRAIN:
            r = self.attempt("the brain's full restore", self.restore_brain, failed)
        elif unit == KOKORO:
            r = self.attempt("the speech start", self.start_speech, failed)       # the brain gate lives in start_speech: never bring_back(KOKORO) from here
        else:
            r = self.attempt(f"the {unit} full bring-back", self.bring_back, unit)
            if r.ok:
                self.book_woken(unit, r.value, failed)
        if not r.ok:
            self.book_woken(unit, {"ok": False, "attempts": 0, "what": HEALTH[unit].what, "error": r.error}, failed)

    def handle_unit(self, unit: str, failed: "list[str]") -> None:
        """EVERYTHING one unit needs, as ONE call the loop makes through ``attempt``: its step, then the error settlement if the step raised. Nothing inside can break the loop over units."""
        r = self.attempt(f"the {unit} step", self.restore_unit, unit, failed)
        if not r.ok:
            self.settle_after_error(unit, failed, r.error)

    def restore_all(self) -> bool:
        cfg = self.cfg
        self.floor_armed = False
        failed: "list[str]" = []
        self.speech_stop_failed = False
        self.marker_note = None
        self.event_failures = 0
        self.event("RESTORE: stopping the 12B / 4B@32k clone / shim, then waking: " + (" > ".join(u for u in RESTORE_ORDER if u in self.stopped) or "(nothing was stopped)"))
        for key in ("llm", "clone4", "shim"):
            self.attempt(f"stopping the {key} transient", self.stop_transient, key)
        for unit in RESTORE_ORDER:
            if unit not in self.stopped and not (unit == BRAIN and KOKORO in self.stopped):
                continue                  # (the brain is also checked when only speech is left to wake)
            self.attempt(f"the {unit} handling", self.handle_unit, unit, failed)
        for unit in RESTORE_ORDER:                    # a unit still listed as stopped without a verdict (its handling blew up before booking one) is NOT healthy
            if unit in self.stopped and unit not in failed:
                self.event(f"RESTORE: {unit} ended without a verdict: counted as NOT healthy")
                failed.append(unit)
        if failed:
            self.restore_status = "NOT HEALTHY: " + ", ".join(failed) + ("; " + KOKORO + " could not be stopped" if self.speech_stop_failed else "") + (f"; {self.marker_note}" if self.marker_note else "") + self.event_note()
            if not self.dry:                              # BEFORE the alarm: while the alarm writes its files this owner is still alive, and its marker must not read "open"
                self.attempt("marking the marker restore_failed", self.mark_restore_failed)
            self.attempt("the restore alarm", self.alarm, failed)
            self.restore_ok = False
            return False
        if not self.dry:
            for stale in (cfg.marker, cfg.report_dir / self.alarm_name()):      # a rehearsal clears only its own ALARM-rehearsal, never a real night's ALARM
                self.attempt(f"removing {stale.name}", self.remove_file, stale)
        self.restore_status = "everything back and healthy" + (f"; {self.marker_note}" if self.marker_note else "") + self.event_note()
        self.restore_ok = True
        self.event("RESTORE: " + self.restore_status)
        return True

    def record_restore(self, unit: str, info: "dict[str, Any]") -> None:
        self.rec["restore"][unit] = info

    def remove_file(self, path: Path) -> None:
        if path.exists():
            path.unlink()

    def restore(self) -> bool:
        """Put everything back. Idempotent; wakes ONLY what this window stopped, and only the units that were active before; never raises. Order: brain, Kokoro, router, zoe-data.
        Speech is stopped explicitly, RAM compacted, the brain started with retries until its /health answers, and ONLY THEN speech, the router, zoe-data. Speech is never started on a brain
        whose ACTUAL health was not confirmed in this restore (whatever the marker lists). EVERY external call goes through ``attempt``; ``restore_status`` is always set."""
        r = self.attempt("the restore", self.restore_all)
        if r.ok:
            return bool(r.value)
        self.restore_ok = False                              # the safety net: only a bug in the restore's own code gets here
        left = list(self.stopped) or [BRAIN]
        self.restore_status = "NOT HEALTHY: " + ", ".join(left)
        if not self.dry:                                  # before the alarm, as in ``restore_all``
            self.attempt("marking the marker restore_failed", self.mark_restore_failed)
        self.attempt("the restore alarm", self.alarm, left)
        return False

    # ── the night reports, and a slow night ──
    def night_reports(self) -> "list[dict[str, Any]]":
        """Every REAL night report (mode ``night``) in the report dir, oldest first, each with ``started`` parsed to a datetime. Unreadable files are skipped; never raises."""
        out: "list[dict[str, Any]]" = []
        try:
            files = sorted(self.cfg.report_dir.glob("*.json"))
        except OSError:
            return out
        for f in files:
            try:
                d = json.loads(f.read_text())
                started = dt.datetime.fromisoformat(str(d.get("started")))
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if isinstance(d, dict) and d.get("mode") == "night" and d.get("run_id") != self.run_id:
                out.append({**d, "_started": started})
        return sorted(out, key=lambda d: d["_started"])

    def decode_history(self) -> "list[float]":
        """The steady 12B decode (tok/s) of the last ``decode_history_nights`` earlier real nights that measured one, newest last."""
        speeds: "list[float]" = []
        for d in self.night_reports():
            v = ((d.get("speed") or {}).get("12B") or {}).get("decode_tps")
            if isinstance(v, (int, float)) and v > 0:
                speeds.append(float(v))
        return speeds[-self.cfg.decode_history_nights:]

    def decode_drop_alarm(self) -> None:
        """Tonight's steady decode under ``decode_drop_ratio`` of the trailing median (needs 3 earlier nights) is a sick night (2026-10-18 decoded 1.86 tok/s against a ~5.9 median and still reported ok):
        append a DECODE SLOW block to the morning ALARM file (the window's existing notification path; nothing is ever spoken). Never raises."""
        cfg = self.cfg
        try:
            if self.dry or self.mode != "night" or cfg.exploratory:
                return
            now = (self.speed or {}).get("decode_tps")
            hist = self.decode_history()
            if not isinstance(now, (int, float)) or now <= 0 or len(hist) < 3:
                return
            ordered = sorted(hist)
            mid = len(ordered) // 2
            median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
            if now >= median * cfg.decode_drop_ratio:
                return
            msg = f"12B steady decode {now:g} tok/s tonight against a median of {median:.2f} over the last {len(hist)} nights (alert below {cfg.decode_drop_ratio:.0%})"
            lines = ["*** DECODE SLOW: the 12B is much slower than usual ***", f"run {self.run_id} ({self.started_iso}): {msg}",
                     "The jobs' time budgets scaled to the slow rate; a night mind that generated nothing on this run is not a quiet day. Look for thermal throttling, a power-mode change, a leftover process or a fragmented-RAM load (the run log, docs/knowledge/night-window.md).",
                     "This file is removed by the next window or by --restore-only that finishes cleanly."]
            self.log("DECODE SLOW: " + msg)
            self.rec["decode_alert"] = msg
            cfg.report_dir.mkdir(parents=True, exist_ok=True)
            path = cfg.report_dir / "ALARM"
            prior = path.read_text() + "\n" if path.exists() else ""
            path.write_text(prior + "\n".join(lines) + "\n")
        except Exception as exc:  # noqa: BLE001 - an alert must never fail a night
            self.log(f"decode-drop alert failed: {type(exc).__name__}: {exc}")

    def digest_loop_missed(self) -> bool:
        """True when zoe-data was down across 03:00 (so its in-process digest loop sleeps until tomorrow): this window's digest, or its fallback, is then the night's only one."""
        t0 = self.stop_epoch.get(ZOE_DATA)
        if t0 is None:
            return False
        d0 = dt.datetime.fromtimestamp(t0)
        nxt = d0.replace(hour=3, minute=0, second=0, microsecond=0)
        if nxt <= d0:
            nxt += dt.timedelta(days=1)
        return nxt.timestamp() <= self.up_s.get(ZOE_DATA, self.host.now())

    def retry_slot_ahead(self) -> "Optional[int]":
        """The next retry slot of the timer still ahead TONIGHT (minutes after midnight), or None. Same night only: an evening run's report is dated the day before the slots."""
        if self.mode != "night":
            return None
        now = self.minutes_now()
        return next((m for m in RETRY_SLOTS_MIN if 0 <= now < m), None)

    def after_restore(self) -> None:
        """With the box awake again: the weekly index-compaction trigger (it asks zoe-data) and the 4B fallback for every job that did not finish on the 12B."""
        cfg = self.cfg
        if self.mode != "night" or self.dry:
            return
        if self.refuse_start:
            self.event("start refused (the deploy's start lock): no fallback and no stage runs; the next retry slot tries again")
            return
        if not self.restore_ok:
            if self.restore_ok is None and not self.opened and not self.stopped:
                # The sleep was REFUSED before anything was stopped (household activity through the retry slots, the lock held, ...) and no 4B fallback was cleared: nothing is down, but the
                # restore-gated stages must not run on a box that is not known quiet. The stages that do not depend on the sleep still run - their timers are gone, so this is their only run tonight.
                nxt = self.retry_slot_ahead()
                ahead = [nxt] if nxt is not None else []
                if ahead and str(self.outcome).startswith("refused"):          # a plain refusal: the report reads `refused`, so the next slot WILL run (retry_decision)
                    self.event(f"the sleep was refused before any stop: the sleep-independent stages ({', '.join(INDEPENDENT_AFTER_STAGES)}) wait for the "
                               f"{ahead[0] // 60:02d}:{ahead[0] % 60:02d} retry slot, which runs them if it is refused too or after its restore")
                    self.rec["notes"].append("sleep-independent stages deferred to the next retry slot")
                    return
                self.event("the sleep was refused before any stop: running the sleep-independent stages " + ", ".join(INDEPENDENT_AFTER_STAGES))
                self.run_after_jobs(only=INDEPENDENT_AFTER_STAGES)
            return
        brain_ok = self.poll_health(HEALTH[BRAIN].url, HEALTH[BRAIN].ok, 5.0, guard=False)
        planned = build_jobs(cfg)
        ran_full_dreaming = False
        for job in planned:
            if not job.fallback_4b or not cfg.fallback_4b:
                continue
            done = any(r["name"] == job.name and r["backend"] == "12B" and r["status"] in OK_JOB_STATUSES for r in self.jobs)
            if done:
                continue
            if job.needs_loop_miss and not self.digest_loop_missed():
                self.rec["notes"].append(f"{job.name}: not done on the 12B; zoe-data's own 03:00 loop will run it (zoe-data was up across 03:00)")
                continue
            if not brain_ok:
                self.rec["notes"].append(f"{job.name}: not done on the 12B and the 4B brain is not answering: no fallback")
                continue
            argv = [a for a in job.argv if a != "--skip-compaction"]            # zoe-data is up: the full dreaming script, compaction trigger included
            ran_full_dreaming = ran_full_dreaming or job.name == "dreaming"
            self.event(f"fallback: {job.name} did not finish on the 12B; running it on the live 4B")
            self.exec_job(dataclasses.replace(job, argv=argv), "4B", cfg.live_health_port, "", 1)
        dreamt = any(r["name"] == "dreaming" and r["backend"] == "12B" and r["status"] in OK_JOB_STATUSES for r in self.jobs)
        if dreamt and not ran_full_dreaming:
            comp = JobSpec("index_compaction", [cfg.py, str(REPO / "scripts" / "maintenance" / "zoe-nightly-dreaming.py"), "--only-compaction"], cfg.job_timeout_s["compaction"])
            self.exec_job(comp, "4B", cfg.live_health_port, "", 1)
        self.run_after_jobs()                       # LAST: the router's replay gate + ratchet + deploy, with the brain and the live sidecar back, before the voice-gate blackout

    def fallback_clearance(self) -> str:
        """A refused window may still run the night's jobs on the live 4B, but ONLY with the same guarantees as a real window: the brain-window lock is ours (a landing, the
        samantha bar, the bake-off or another window may hold it), the nightly timer jobs / LoRA training are not running, and the panel is quiet. '' when clear, else why not."""
        if self.lock_fd is None:
            try:
                self.take_lock()
            except Refused as exc:
                return f"the brain-window lock is held by someone else ({exc})"
        return self.busy_now() or self.busy_reason()

    # ── the run ──
    def after_rehearsal_gate(self) -> None:
        """Everything that refuses a ``--rehearse-after`` before its first stage. Never waits for the box: the operator starts it again."""
        now = dt.datetime.fromtimestamp(self.host.now())
        self.rehearsal_gate(now.hour * 60 + now.minute)
        if self.cfg.marker.exists():
            self.refuse(f"{self.cfg.marker} is there: a window is open or its restore failed (night_window.sh --restore-only). Nothing was started.")
        busy = self.busy_now() or self.busy_reason()
        if busy:
            self.refuse(f"{busy}. Nothing was started.")

    def run_rehearse_after(self) -> int:
        """``--rehearse-after``: the night's own post stages (``run_after_jobs``: plan, wrapper, ownership record, timeouts), awake. Nothing is put to sleep, so there is no marker and no
        restore. The brain-window lock and the test lane are HELD throughout, as in the real flow: ``run`` releases both only after ``after_restore``, and no stage takes either (the
        replay takes the voice-harness lock). Ctrl-C, SIGTERM and a closed terminal stop the stage this run started (``stop_own_stages``, the night unit's exit net)."""
        cfg, rc = self.cfg, EXIT_OK

        def leave(signum, _frame):
            raise SystemExit(f"signal {signum}")

        old = {}
        try:
            if self.refuse_start:
                raise Refused(self.refuse_start)
            if not self.dry:
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    with contextlib.suppress(ValueError):           # not the main thread
                        old[sig] = signal.signal(sig, leave)
            self.after_rehearsal_gate()
            if self.dry:
                if not self.probe_lock():
                    self.refuse(f"{cfg.lock_path} is held: a landing, a lab or a window has the brain")
                self.after_end_epoch = self.host.now() + cfg.cap_min * 60.0
                self.dry_plan_after()
                return EXIT_REFUSED if self.dry_refusals else EXIT_OK
            self.take_lock()
            if self.hold_test_lane():
                self.after_rehearsal_gate()                          # the lane wait took time: everything again, on the clock as it is now
            self.t0, self.t0_epoch, self.cap_min = self.host.mono(), self.host.now(), cfg.cap_min
            self.after_end_epoch = self.t0_epoch + cfg.cap_min * 60.0
            self.event(f"after-wake rehearsal: {', '.join(cfg.after_stages)}; over by {self.flow_end_text()}; no household service is stopped")
            self.run_after_jobs()
            short = [f"{j['name']} ({out})" for j in self.jobs for out in [job_outcome(j)[0]]
                     if out == "failed" or (out == "skipped" and OFFBOX_NOT_CONFIGURED_WHY not in j["notes"])]      # not configured here = what the night does too
            self.outcome, rc = ("not rehearsed: " + ", ".join(short), EXIT_JOBS_FAILED) if short else ("ok", EXIT_OK)
        except Refused as exc:
            self.event(f"REFUSED: {exc}")
            self.outcome, rc = f"refused: {exc}", EXIT_REFUSED
        except BaseException as exc:  # noqa: BLE001 - Ctrl-C and a signal too: the finally below stops what this run started
            for j in self.jobs:
                if j["status"] == "not run":                         # the stage it was in
                    j.update(status="killed", notes=[f"cut off: {type(exc).__name__}"])
            self.event("FAILED: " + "".join(traceback.format_exception_only(type(exc), exc)).strip())
            self.outcome, rc = f"failed: {type(exc).__name__}: {exc}", EXIT_ABORTED
        finally:
            if not self.dry:
                if self.after_end_epoch is not None:
                    stop_own_stages(cfg, own_stages_key(), self.host, self.log)
                self.release_lock()
                self.write_report(rc)
                for sig, handler in old.items():
                    signal.signal(sig, handler)
        return rc

    def dry_plan_after(self) -> None:
        """What ``--rehearse-after`` would do now; starts nothing."""
        self.log(f"  MODE rehearse-after: awake, no household service stopped, no model loaded; over by {self.flow_end_text()} (cap {self.cfg.cap_min:.0f} min)")
        jobs, runnable = build_after_jobs(self.cfg), []
        for job in jobs:
            why = self.stage_precheck(job.name)
            if why:
                self.log(f"  stage {job.name}: SKIPPED ({why})")
            else:
                runnable.append(job)
        kept, _dropped = plan_after(runnable, self.flow_left_s() - 60.0)
        for job in runnable:
            self.log(f"  stage {job.name}: " + (f"start {job.unit} FOR REAL and wait [plan {job.plan_s / 60:.0f} min, cap {job.timeout_s / 60:.0f}]" if job in kept else "DROPPED for time"))
        self.log("DRY-RUN: nothing was changed." + (f" A real run started now would be REFUSED ({len(self.dry_refusals)} reason(s) above)." if self.dry_refusals else ""))

    def run(self) -> int:
        if self.cfg.rehearse_after:
            return self.run_rehearse_after()
        if self.dry:
            return self.run_dry()
        rc = EXIT_OK
        try:
            if self.refuse_start:                # the deploy's start lock was never free: nothing is read, asked or started; the report below reads `refused`
                raise Refused(self.refuse_start)
            self.note_presleep()                 # BEFORE the preflight: a REFUSED window's report carries a failed backup too
            self.preflight()
            if self.cfg.trial:
                self.cfg.live_unit_text = self.host.run(["systemctl", "--user", "cat", BRAIN], mutating=False).out
            self.opened = True
            self.write_marker()
            avail, free = self.sleep_units()
            if self.cfg.rehearse or self.cfg.repass_only:
                self.event("rehearsal: the real pre-job on ONE recording, writing nothing; no 12B is loaded" if self.cfg.rehearse
                           else "repass-only: the real omi_repass pre-job under the night's stops; no 12B is loaded and no 12B job runs")
                self.run_pre_jobs()
                self.resettle()
            elif self.cfg.pre_jobs and not self.cfg.exploratory and self.run_pre_jobs():
                avail, free = self.resettle()
            if self.cfg.rehearse or self.cfg.repass_only:
                pass
            elif self.cfg.sweep:
                self.event(f"speed sweep: MemAvailable {avail:.0f} MiB, MemFree {free:.0f} MiB after the stops and the compaction")
                self.run_sweep()
            else:
                pick = self.choose(avail, free)
                if self.cfg.trial:
                    self.run_trial(pick)
                else:
                    self.load_night_model(pick)
                    self.guard()
                    self.run_jobs()
                    if not self.cfg.exploratory:
                        self.run_post_jobs()
            self.outcome = "ok"
        except Refused as exc:
            self.event(f"REFUSED: {exc}")
            self.outcome, rc = f"refused: {exc}", EXIT_REFUSED
        except Aborted as exc:
            self.event(f"ABORTED: {exc}")
            self.outcome, rc = f"aborted: {exc}", EXIT_ABORTED
        except BaseException as exc:  # noqa: BLE001 - ANY failure still restores
            self.event("FAILED: " + "".join(traceback.format_exception_only(type(exc), exc)).strip())
            self.log(traceback.format_exc()[-1500:])
            self.outcome, rc = f"failed: {type(exc).__name__}: {exc}", EXIT_ABORTED
        finally:
            restored = True
            if self.opened or self.stopped:
                restored = self.restore()
            elif self.refuse_start:
                pass                                                # start-locked: no fallback, no stage - a deploy is restarting zoe-data
            elif self.retry_slot_ahead() is not None and str(self.outcome).startswith("refused"):
                # A sleep refused before any stop, with a retry slot still ahead: do NOT clear the 4B fallbacks now. They, and the after-restore stages behind them, would keep
                # this unit active across the slot, and systemd leaves a running unit alone - the refused sleep would use up its own retry (review on #2778). The slot runs the
                # night instead; the last slot, with none ahead, takes this path's `else` and runs the fallbacks then.
                pass
            elif self.cfg.fallback_4b and self.mode == "night" and self.fallback_allowed:
                why = self.fallback_clearance()
                if why:
                    self.event(f"no 4B fallback jobs: {why}")
                    self.rec["notes"].append(f"no 4B fallback jobs: {why}")
                else:
                    self.restore_ok = True                          # nothing was stopped, the lock is ours and the box is idle: the fallbacks below may run
            if not restored:
                rc = EXIT_RESTORE_FAILED
            self.decode_drop_alarm()                        # also after the restore, for the same reason
            self.night_lost_alarm()                         # AFTER the restore: a clean restore deletes a stale ALARM, and this one must survive until the morning
            try:
                self.after_restore()
            except Exception as exc:  # noqa: BLE001
                self.event(f"after-restore step failed: {type(exc).__name__}: {exc}")
            for j in self.jobs:                                  # a covered failure keeps the unit green (as every covered failure does) but NEVER disappears: it stays `degraded` in jobs, log and report
                if j["status"] == "degraded" and j["backend"] == "12B" and self.fallback_covered(j) and any("SILENT NO-OP" in n for n in j["notes"]):
                    self.event(f"job {j['name']}: SILENT NO-OP on the 12B (exit 0, zero tokens, no sign of idleness); the 4B fallback finished it - still reported degraded")
                    self.rec["notes"].append(f"{j['name']}: SILENT NO-OP on the 12B, covered by the 4B fallback")
            failing = [j["name"] for j in self.jobs if j["status"] not in (*OK_JOB_STATUSES, "skipped") and not (j["backend"] == "12B" and self.fallback_covered(j))
                       and not (j.get("best_effort") and j["status"] in ("no time", "timeout"))
                       and not j["backend"] == "after"        # an AWAKE stage (router finish, the replay, Serena, off-box, verify) that fails, times out or raises is `degraded` in the headline and the report, never a red unit: only a failed restore or a failed 12B stage reddens the night
                       and not (j["backend"] == "post" and j["status"] == "degraded")        # the router stage's exit 3 = "nothing to train / no CUDA / a candidate still pending": visible in the report, never a red night
                       and not (j["backend"] == "pre" and j["status"] == "degraded" and not self.cfg.rehearse and any(n.startswith("NIGHT_JOB omi_repass DEGRADED") for n in j["notes"]))]          # a re-pass that ran with a voter MISSING keeps the night green but reads `degraded` in the headline (a missing RUNTIME, exit 3 without that line, still fails); a rehearsal must be whole
            if rc == EXIT_OK and failing:
                rc = EXIT_JOBS_FAILED
            self.outcome = classify_outcome(self.outcome, rc, self.jobs, failing)
            self.release_lock()
            self.write_report(rc)
        return rc

    def dry_plan_cells_only(self, default_pick: "Optional[dict[str, Any]]") -> None:
        """The dry run's table for ``--cells-only``: the mode, what runs and what does not, and the cells budget at the last MEASURED speed (the real run re-plans on its own probe)."""
        cfg = self.cfg
        d, p = PLAN_DECODE_TPS, PLAN_PREFILL_TPS
        room = max(0.0, (self.cap_min - cfg.reserve_min) * 60.0 - PLAN_LOAD_S)
        plan = cb.plan(d, p, room)
        self.log("  MODE cells-only: load the 12B (ngl %s), one speed probe, the night mind's own cells (zoe-night-mind.py --cells, K1-K12 on lab stores), unload, restore" % (cfg.ngl or "parked"))
        self.log("    NOT run: the ZMA-arm reflection pass (mpa_window.py), the embeddings shim, the 4B@32k phase")
        self.log(f"    cells budget at the last measured speed ({d} decode / {p} prefill tok/s, run 20261009-182701 at ngl 34), assuming {PLAN_LOAD_S:.0f} s to stop, load and probe: " + cb.describe(plan))
        self.log("    the real run re-plans from its own probe and the time the cap has left; a budget that cannot fit all cells runs a prefix and says so (--cell-budget)")

    def run_dry(self) -> int:
        """Reads for real (units, memory, files, the panel), prints the plan and the arithmetic, executes nothing that changes anything."""
        try:
            self.preflight()
            self.dry_plan()
            return EXIT_OK
        except Refused as exc:
            self.log(f"DRY-RUN: a real run started now would be REFUSED: {exc}")
            return EXIT_REFUSED

    def fallback_covered(self, job_rec: "dict[str, Any]") -> bool:
        """A 12B job that failed is not a failure of the night when its 4B fallback finished."""
        return any(r["name"] == job_rec["name"] and r["backend"] == "4B" and r["status"] in OK_JOB_STATUSES for r in self.jobs)

    # ── the report ──
    def report_lines(self, rc: int) -> "list[str]":
        r = self.rec
        L = [f"# Night window {self.started_iso[:10]} ({self.mode}{', ' + self.cfg.trial_mode if self.cfg.trial else ''})", "",
             f"**Outcome: {self.outcome}** · exit {rc} · started {self.started_iso[11:]} · {self.elapsed_min():.1f} min of a {self.cap_min:.0f}-minute cap · restore: {getattr(self, 'restore_status', 'not needed')}", ""]
        if self.cfg.rehearse_night:            # never mistaken for a real night: the mode in the title and the JSON, and this line
            L += ["**REHEARSAL, NOT A NIGHT:** every job ran in its practice mode (--dry-run / shadow): nothing was written to a live store; the breaker and the morning ALARM were "
                  "left alone; tonight's window still runs.", ""]
        if self.cfg.rehearse_after:
            L += ["**REHEARSAL, NOT A NIGHT:** the stages after the wake only, started for real; nothing was put to sleep. Tonight's window still runs.", ""]
            L += [f"- {j['name']}: **{out}**" + (f", {j['wall_s'] / 60:.1f} min" if j["wall_s"] is not None else "") + (f" ({why})" if why else "")
                  for j in self.jobs for out, why in [job_outcome(j)]] + [""]
        for e in self.cfg.dream_errors:        # a rejected household setting is loud, and the defaults that replaced it are named
            L += [f"**ALERT (dreaming window):** {e[:240]} (using the defaults)", ""]
        if self.cfg.dream_window:
            w = self.cfg.dream_window
            L += [f"Dreaming window ({self.cfg.dream_source}): start {w.get('earliest')}-{w.get('latest')} once quiet {w.get('quiet_min')} min, awake by {w.get('awake_by')}.", ""]
        for j in self.jobs:                    # an ALERT in any job's own NIGHT_JOB line is surfaced at the top (the clean read's guard-violation rate)
            for n in j["notes"]:
                if "ALERT" in n:
                    L += [f"**ALERT ({j['name']}):** {n[:280]}", ""]
        pr = r.get("profile") or {}
        if pr:                                 # only a non-default profile writes this: a 12b night's report is unchanged
            L += ["## Night model profile", "", f"- asked: {pr.get('asked')}; chosen: {pr.get('chosen')}; **ran: {pr.get('ran') or 'none loaded'}**" + (f"; **FELL BACK to 12b:** {pr['fallback']}" if pr.get("fallback") else "")]
            if pr.get("model_down"):
                L.append(f"- **night model down mid-night:** {pr['model_down']}")
            if pr.get("mid_night"):
                L.append(f"- **mid-night switch to 12b** for: {', '.join(pr['mid_night'])}")
            if pr.get("jobs"):
                L.append("- each job ran on: " + "; ".join(f"{j['job']} = {j['model']} (thinking {j['thinking']}, {j['status']})" for j in pr["jobs"]))
            px = r.get("proxy") or {}
            if px:
                L += [f"- night proxy ({px.get('profile')}): calls {px.get('calls')}, ok {px.get('calls_ok')}, failed {px.get('calls_failed')}, retries {px.get('retries')} "
                      f"(leaked {px.get('leaked')}, empty after thinking {px.get('empty_after_thinking')}, length cut {px.get('length_cut')}), upstream errors {px.get('upstream_errors')}, "
                      f"timeout scale x{px.get('timeout_scale')}; counts only: `{px.get('stats_file')}`"]
            L.append("")
        a = r.get("arith") or {}
        if a.get("chosen"):
            L += ["## Levers (chosen by arithmetic on the MEASURED MemAvailable after the stops)", "",
                  f"- chosen: **{a['chosen']}**; MemAvailable measured {a.get('avail_measured_mib')} MiB; after the 12B loaded {a.get('avail_after_load_mib')} MiB (floor {a.get('floor_mib'):.0f}); served ctx {a.get('served_ctx')}"]
            L += ["- " + (f"{x['levers']}: need {x['need_jobs']} (+{x['need_jobs'] - x['need_load']} for the jobs), margin {x['margin_jobs']:+d}, {'fits' if x['fits'] else 'NO'}") for x in a["rows"][:8]]
            L.append("")
        elif a:
            L += ["## Levers", "", f"- nothing fit at {a.get('avail_measured_mib')} MiB; see the table in the log", ""]
        if r.get("speed"):
            L += ["## Speed (one fixed ~1.5k-token probe)", ""] + [
                f"- {k}: prefill {v.get('prefill_tps')} tok/s, decode {v.get('decode_tps')} tok/s"
                + (f" (steady, {v.get('steady_tokens')} tokens; the first request said {v.get('decode_tps_first')} over {v.get('completion_tokens')} tokens)" if v.get("decode_basis") == "steady" else
                   " (LOWER BOUND: only %s tokens generated, no steady sample)" % v.get("completion_tokens") if v.get("decode_basis") == "first-request-short" else "")
                for k, v in r["speed"].items()] + [""]
            for phase, c in (r.get("clocks") or {}).items():
                L.append(f"- box at {phase}: {describe_state(c)}" + ("; **WARNINGS: " + "; ".join(c.get("warnings") or []) + "**" if c.get("warnings") else ""))
            L.append("")
        if self.jobs:
            c = outcome_counts(self.jobs)
            L += ["## Jobs", "", "Outcome counts: " + ", ".join(f"{k} {v}" for k, v in c.items()) + " (ran = did work; idle = nothing to do; off = its flag is off; skipped = not started; failed = anything else)", "",
                  "| job | on | outcome | status | wall | prompt tok | generated tok | MemAvailable low | note |", "|---|---|---|---|---|---|---|---|---|"]
            for j in self.jobs:
                out, why = job_outcome(j)
                L.append(f"| {j['name']} | {j['backend']} | {out}{(': ' + why) if why and out != 'failed' else ''} | {j['status']} | {j['wall_s']} s | {j['tokens_prompt']} | {j['tokens_predicted']} | {j['mem_low_mib']} MiB | {'; '.join(j['notes'])[:160]} |")
            L.append("")
        if r.get("trial"):
            L += self.trial_report_lines(r)
        if r.get("sweep"):
            sw = r["sweep"]
            L += [f"## 12B speed sweep (stages {sw.get('stages')}, models on disk {sw.get('models_on_disk')}, 12B draft GGUF: {sw.get('draft') or 'none'})", ""]
            L += ss.table_lines(sw.get("rows") or []) + [""]
            b = sw.get("best")
            L += [f"- best default-eligible config: **{b['name']}** {b['desc']}: night-shape decode {ss.decode_of(b)} tok/s, prefill {b.get('b_prefill')} tok/s" if b else "- no config produced a decode figure", ""]
        if r.get("restore"):
            L += ["## Wake", "", "| unit | healthy | attempts | down |", "|---|---|---|---|"] + [f"| {u} | {i['ok']} | {i['attempts']} | {i.get('down_s')} s |" for u, i in r["restore"].items()] + [""]
        if r.get("notes"):
            L += ["## Notes", ""] + [f"- {n}" for n in r["notes"]] + [""]
        L += ["## Timeline (last 30 events)", ""] + [f"- +{e['t_min']} min: {e['msg']}" for e in r["events"][-30:]]
        return L

    def trial_report_lines(self, r: "dict[str, Any]") -> "list[str]":
        """The trial section: the mode, the ZMA-arm K table (a full trial only), then the night mind's own cell verdicts per model, each with the reason of every ERROR / SKIP."""
        t12, t4 = r["trial"].get("12B") or {}, r["trial"].get("4B@32k") or {}
        L = [f"## Trial ({self.cfg.trial_mode}): " + ("the night mind's own cells (K1-K12, `zoe-night-mind.py --cells`, lab stores) on the 12B; no ZMA-arm pass, no 4B phase"
                                                       if self.cfg.cells_only else "K cells, 12B vs the 4B at 32k (ZMA reflection pass, bench household `zmb-v1`), then the night mind's own cells"), ""]
        zma = [t for t in (t12, t4) if t.get("cells")]
        if zma:
            L += ["### ZMA-arm reflection cells", "", "| cell | 12B | 4B@32k |", "|---|---|---|"]
            ids = [c["id"] for c in (t12.get("cells") or [])] + [c["id"] for c in (t4.get("cells") or []) if c["id"] not in [x["id"] for x in (t12.get("cells") or [])]]
            v = lambda t, i: next((c["verdict"] for c in (t.get("cells") or []) if c["id"] == i), "-")  # noqa: E731
            L += [f"| {i} | {v(t12, i)} | {v(t4, i)} |" for i in ids] + [""]
        nm12, nm4 = t12.get("night_mind_cells") or {}, t4.get("night_mind_cells") or {}
        if nm12 or nm4:
            keys = [k for k in cb.CELL_ORDER if k in nm12 or k in nm4] + sorted((set(k for k in list(nm12) + list(nm4) if cell_key(k))) - set(cb.CELL_ORDER))
            why = lambda nm, k: (nm.get("reasons") or {}).get(k, "")  # noqa: E731
            vote = lambda nm, k: (f"{nm.get(k, '-')} ({'/'.join(str(x)[0] for x in (nm.get('votes') or {}).get(k, []))})" if (nm.get("votes") or {}).get(k) and len(nm["votes"][k]) > 1 else nm.get(k, "-"))  # noqa: E731
            L += ["### Night-mind cells (K1-K12)", "", "| cell | 12B | 4B@32k | why (ERROR / SKIP) |", "|---|---|---|---|"]
            L += [f"| {k} | {vote(nm12, k)} | {vote(nm4, k)} | {(why(nm12, k) or why(nm4, k))[:200]} |" for k in keys]
            for lab, nm in (("12B", nm12), ("4B@32k", nm4)):
                if not nm:
                    continue
                L.append("")
                L.append(f"- **{lab}**: PASS {nm.get('pass', 0)} / FAIL {nm.get('fail', 0)} / SKIP {nm.get('skip', 0)} / ERROR {nm.get('error', 0) if isinstance(nm.get('error'), int) else 1}"
                         + (f"; k1 {nm['k1']}" if isinstance(nm.get("k1"), dict) else "") + (f"; model calls {nm['model_totals'].get('calls')}, {nm['model_totals'].get('prompt_tokens')} prompt / "
                                                                                              f"{nm['model_totals'].get('completion_tokens')} generated tokens" if nm.get("model_totals") else ""))
                if isinstance(nm.get("error"), str):
                    L.append(f"- **{lab} error**: {nm['error']}")
                if nm.get("why"):
                    L.append(f"- **{lab}**: {nm['why']}")
                if nm.get("note"):
                    L.append(f"- **{lab}**: {nm['note']}")
            L.append("")
        for lab, nm in (("12B", nm12), ("4B@32k", nm4)):
            if nm and not any(cell_key(k) for k in nm):
                L += [f"- **{lab}** night-mind cells: no verdicts. {nm.get('error') or nm.get('why') or ''}", ""]
        plans = r.get("cells_plan") or {}
        L += [f"- cells budget ({lab}): " + cb.describe(pl) for lab, pl in plans.items()] + ([""] if plans else [])
        for lab, t in (("12B", t12), ("4B@32k", t4)):
            if not t:
                continue
            L.append(f"- **{lab}**: " + (f"ZMA cells {t.get('pass')}/{t.get('graded')}, items {t.get('items')}, " if t.get("cells") else "") +
                     f"{t.get('wall_total_s')} s, {t.get('tokens_prompt')} prompt / {t.get('tokens_predicted')} generated tokens, MemAvailable low {t.get('mem_low_mib')} MiB"
                     + (f", model calls {t.get('model_calls')}" if t.get("model_calls") is not None else "") + (f", ERROR {t['error']}" if t.get("error") else ""))
        return L + [""]

    def write_report(self, rc: int) -> None:
        if self.dry:
            return
        try:
            self.cfg.report_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.cfg.report_dir, 0o700)
            base = self.cfg.report_dir / (self.started_iso[:10] + ("-cells" if self.cfg.cells_only else "-trial" if self.cfg.trial else "-sweep" if self.cfg.sweep else "-rehearse" if self.cfg.rehearse else "-rehearse-night" if self.cfg.rehearse_night else "-rehearse-after" if self.cfg.rehearse_after else "-repass-only" if self.cfg.repass_only else ""))
            if base.with_suffix(".md").exists():
                base = Path(str(base) + "-" + self.started_iso[11:16].replace(":", ""))
            md, js = Path(str(base) + ".md"), Path(str(base) + ".json")
            md.write_text("\n".join(self.report_lines(rc)) + "\n")
            jobs_out = [{**j, "outcome": job_outcome(j)[0], "outcome_why": job_outcome(j)[1]} for j in self.jobs]       # the report's words; ``status`` is untouched
            js.write_text(json.dumps({**self.rec, "trial_mode": self.cfg.trial_mode, "outcome": self.outcome, "exit": rc, "jobs": jobs_out, "outcome_counts": outcome_counts(self.jobs), "elapsed_min": round(self.elapsed_min(), 1), "cap_min": self.cap_min,
                                      "stack_stopped": self.stack_stopped, "fallback_4b_ran": any(j.get("backend") == "4B" for j in self.jobs),
                                      "restore_status": getattr(self, "restore_status", ""), "started": self.started_iso}, indent=1, default=str))
            for p in (md, js):
                os.chmod(p, 0o600)
            self.report_paths = [md, js]
            self.log(f"report: {md} and {js.name}")
            if self.mode == "night":
                self.log(summary_line({**self.rec, "outcome": self.outcome, "exit": rc, "jobs": self.jobs, "elapsed_min": round(self.elapsed_min(), 1), "cap_min": self.cap_min,
                                       "restore_status": getattr(self, "restore_status", ""), "run_id": self.run_id}))
        except OSError as exc:
            self.log(f"could not write the report: {exc}")

    def dry_plan_sweep(self) -> None:
        """The sweep's config list (stages 2+ are derived from the winner at run time, so they are shown from the seed) and the first commands, generated from the parked unit."""
        cfg = self.cfg
        have = {k for k in ss.SWEEP_MODEL_FILES if self.host.file_size(cfg.sweep_model_path(k))}
        prior = ss.load_state(self.host.read(str(cfg.sweep_state_path)))["rows"] if not cfg.sweep_fresh else []
        best_row = ss.pick_best(prior)
        seed = ss.config_from_row(best_row) if best_row else ss.CONTROL
        draft = self.find_draft()
        self.log(f"  SPEED SWEEP: stages {list(cfg.sweep_stages)}, cap {self.cap_min:.0f} min (restore reserve {cfg.reserve_min:.0f}), models on disk {sorted(have)}, {len(prior)} earlier row(s), seed {seed.name}")
        for ln in ss.plan_text(seed, cfg.sweep_stages, draft, have):
            self.log("    " + ln)
        self.log("  per config: start the 12B on :%d from the generated command, poll /health (150 s), read NvMap's client size and llama.cpp's buffer lines, run the 1.6k/96 and the 2.8k/320 probes, "
                 "stop, compact; the live units stay asleep until the single restore at the end" % cfg.port)
        for sc in ss.stage_configs(0, seed, draft, have)[:1] + ss.stage_configs(1, seed, draft, have)[:1]:
            try:
                sp = sweep_spec(self.parked_text, cfg, sc)
                self.log(f"  command {sc.name}: " + shlex.join(sp["argv"]))
                self.log(f"    differs from the parked ExecStart in: " + "; ".join(sp["diff"]))
            except Refused as exc:
                self.log(f"  could not generate the command for {sc.name}: {exc}")

    # ── the dry run ──
    def dry_plan(self) -> None:
        cfg = self.cfg
        avail = self.mem()
        pss = {u: self.unit_held_mib(u) for u in STOP_ORDER}
        rest, top = self.other_consumers(pss, avail)
        self.log("")
        self.log(f"THE ARITHMETIC, TODAY ({dt.datetime.fromtimestamp(self.host.now()):%Y-%m-%d %H:%M}), in MiB")
        self.log(f"  MemAvailable now {avail:.0f}; held by the units a window stops (cgroup memory.current): " + ", ".join(f"{u.removesuffix('.service')} {v:.0f}" for u, v in pss.items()))
        self.log(f"  everything ELSE holds about {rest:.0f} MiB right now (kernel, pinned pages, agents, tests); largest resident programs, name and MiB: " + ", ".join(top))
        self.log(f"  predicted MemAvailable after the stops = now + {FREED_FACTOR:.1f} x what the stopped units hold (the real run MEASURES it after the stops and chooses on that); "
                 f"floor once loaded {cfg.min_avail_mb:.0f}; night jobs beside the 12B {cfg.job_reserve_mib:.0f}; KV = (8192 x ctx + 189e6) x bytes/elem; file sizes from disk")
        sets = [("stop all (default)", tuple(u for u in STOP_ORDER if u in self.stop_set or u == ZOE_DATA)),
                ("keep zoe-data", tuple(u for u in STOP_ORDER if u != ZOE_DATA)),
                ("keep zoe-data + router", tuple(u for u in STOP_ORDER if u not in (ZOE_DATA, ROUTER)))]
        default_pick = None
        for name, stop in sets:
            pred = predict_avail(avail, pss, stop)
            rows = evaluate(self.sizes, pred, cfg.min_avail_mb, cfg.job_reserve_mib, cfg.margin_mib)
            pick = choose_levers(rows, model=cfg.model_choice, ctx=cfg.ctx_choice, kv=cfg.kv_choice)
            self.log("")
            self.log(f"  stop set: {name} -> {', '.join(u.removesuffix('.service') for u in stop)}; predicted MemAvailable {pred:.0f}")
            for line in self.table_lines(rows, pick["levers"] if pick else None):
                self.log("    " + line)
            if name.startswith("stop all"):
                default_pick = pick
        self.log("")
        if default_pick:
            lv = default_pick["levers"]
            self.log(f"FITS TODAY (predicted, default stop set): {lv.label()}, margin {default_pick['margin_jobs']:+.0f} MiB with the jobs beside it")
            try:
                spec = llm_spec(self.parked_text, cfg, lv)
                self.log("the 12B command, generated from the parked unit (never edited): " + shlex.join(spec["argv"]))
                self.log("  differs from the parked ExecStart in: " + "; ".join(spec["diff"]))
                self.log("  transient unit properties: " + ", ".join(f"{k}={v}" for k, v in spec["props"].items()))
                prof = self.profile
                if prof.model_file:
                    pspec = llm_spec(self.parked_text, dataclasses.replace(cfg, ngl=prof.ngl) if prof.ngl is not None else cfg, Levers(prof.name, prof.ctx, prof.kv), prof)
                    self.log(f"night profile {prof.name} (tried first; the 12B command above is its same-night fallback), proxy {prof.proxy or 'none'}, model-call timeouts "
                             f"x{prof.timeout_scale()} on top of the speed scale: " + shlex.join(pspec["argv"]))
            except Refused as exc:
                self.log(f"could not generate the 12B command: {exc}")
        else:
            self.log("DOES NOT FIT TODAY (predicted, default stop set): no lever set clears the floor with the jobs beside it; a real run would stop, measure, refuse and restore")
        self.log("")
        try:
            st = self.box_state()
            self.log("the box right now (read-only; the real run logs the same before the load and at the probe): " + describe_state(st))
            for w in clock_warnings(st, "now"):
                self.log("  WARNING: " + w)
        except Exception as exc:  # noqa: BLE001
            self.log(f"the box right now: could not read ({type(exc).__name__})")
        self.log("")
        self.log(f"PLAN: cap {self.cap_min:.0f} min, must end by {cfg.end_by // 60:02d}:{cfg.end_by % 60:02d}; sleep {' > '.join(self.stop_set)}; wake {' > '.join(u for u in RESTORE_ORDER if u in self.stop_set)}")
        for u in RESTORE_ORDER:
            if u in self.stop_set:
                self.log(f"  wake {u}: poll {HEALTH[u].url} up to {HEALTH[u].wait_s:.0f}s ({HEALTH[u].what}); one retry; then an ALARM file and exit {EXIT_RESTORE_FAILED}")
        if cfg.sweep:
            self.dry_plan_sweep()
        elif cfg.cells_only:
            self.dry_plan_cells_only(default_pick)
        elif cfg.trial:
            self.log("  trial (full): 12B K1-K5 (ZMA reflection pass, shim on :%d) + the night mind's cells, unload, 4B at --ctx-size 32768, same cells, restore" % cfg.shim_port)
        else:
            for job in build_pre_jobs(cfg):
                self.log(f"  pre-job {job.name} (BEFORE the 12B loads, 4B and Kokoro asleep): " + (shlex.join(job.argv) if job.argv else f"SKIPPED ({job.skip_reason})")
                         + f" [timeout {job.timeout_s:.0f}s, leaves {job.keep_s / 60:.0f} min for the 12B stage]")
            for job in build_jobs(cfg, default_pick["levers"].ctx if default_pick else 16384):
                self.log(f"  job {job.name}: " + (shlex.join(job.argv) if job.argv else f"SKIPPED ({job.skip_reason})") + f" [timeout {job.timeout_s:.0f}s; 4B fallback {'yes' if job.fallback_4b and cfg.fallback_4b else 'no'}]")
            for job in build_post_jobs(cfg):
                self.log(f"  post-job {job.name} (INSIDE the sleep after the last 12B job; 12B unloaded + memory compacted; BEFORE the restore; built ONLY with --router-selftrain=on): "
                         + (shlex.join(job.argv) if job.argv else f"SKIPPED ({job.skip_reason})") + f" [timeout {job.timeout_s:.0f}s; skipped under {job.min_s / 60:.0f} min left]")
            for job in build_after_jobs(cfg):
                st = flow_stage(job.name)
                self.log(f"  after-restore stage {st.order} {job.name} (needs {'+'.join(st.needs)}; plan {job.plan_s / 60:.0f} min, cap {job.timeout_s / 60:.0f}; drop priority {job.priority}): "
                         + (shlex.join(job.argv) if job.argv else f"SKIPPED ({job.skip_reason})"))
            if "router_train" in cfg.post_jobs or "router_finish" in cfg.after_stages:
                self.log(f"  router_train / router_finish: --router-selftrain={'on' if cfg.router_selftrain else 'off'} (the unit passes ZOE_ROUTER_SELFTRAIN from its EnvironmentFile; "
                         "without the argument it is off): built only when on; when off neither exists - no record, no event, nothing in the report")
            self.log(f"  the post stages end by {cfg.flow_end // 60:02d}:{cfg.flow_end % 60:02d}")
            self.log("  every job gets GEMMA_SERVER_URL=http://127.0.0.1:%d/v1, ZOE_DIGEST_LLM_TIMEOUT_SCALE=<from the measured decode speed>, MALLOC_ARENA_MAX=2 (nothing else is added; the environment is never printed)" % cfg.port)
        self.log("DRY-RUN: nothing was changed." + (f" A real run started now would be REFUSED ({len(self.dry_refusals)} reason(s) above)." if self.dry_refusals else ""))


# ── logging and the CLI ──────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print the arithmetic for every lever combination, which fits today, the generated 12B command and the plan; change nothing")
    ap.add_argument("--trial", action="store_true", help="load the 12B only; score K1-K5 on it and on the 4B at 32k; restore (manual, any hour)")
    ap.add_argument("--cells-only", action="store_true", help="a trial that scores ONLY the night mind's own cells (K1-K12) on the 12B: load, speed probe, `zoe-night-mind.py --cells` with a budget "
                    "derived from the measured speed and the time the cap leaves, restore. No ZMA-arm pass, no 4B phase. Manual, any hour, cap 40 min (docs/knowledge/night-window.md)")
    ap.add_argument("--cells-runs", type=int, default=1, help="with --cells-only: run the night-mind cells N times (zoe-night-mind.py --runs) and report the MAJORITY verdict + per-run votes; the budget plan is N times longer "
                    "(give --cap-min accordingly). Default 1 = one run")
    ap.add_argument("--cells-seed", type=int, default=1000, help="with --cells-only: seed of the first run (run i uses seed + i); use a different one per window so the samples differ")
    ap.add_argument("--cells-corpus", default="", help="with --cells-only: the lab corpus seed the cells run on (zoe-night-mind.py --seed; default zmb-v1): any other string is a held-out household, e.g. zmb-nightheldout-20261010")
    ap.add_argument("--cells-trace", nargs="?", const="on", default="off", choices=("on", "off"),
                    help="with --cells-only: write every model call's prompt + reply and each cell's final threads / changes to logs/<run>-cells-trace.jsonl (the CLI's --trace; the lab's invented household only)")
    ap.add_argument("--cells-pick", default="", help="with --cells-only: only these cells, comma separated (K9,K9f,K10); default all that fit")
    ap.add_argument("--speed-sweep", action="store_true", help="measure the 12B across the config grid (build, load mode, offload, quant, KV, batch, threads): one 12B per config, a fixed speed probe each, "
                    "one restore at the end; manual, any hour, hard cap 45 min (docs/knowledge/night-window.md '12B speed sweep')")
    ap.add_argument("--sweep-stages", default="all", help="stages of the grid to run: all | 0-4 | 5,6,7 (0 control, 1 offload, 2 q4km, 3 quant, 4 ngl, 5 kv, 6 batch, 7 threads, 8 draft); later stages start from the best row an earlier run saved")
    ap.add_argument("--sweep-fresh", action="store_true", help="ignore the rows an earlier invocation saved in sweep-state.json")
    ap.add_argument("--summary", action="store_true", help="print ONE line about the newest real night (outcome, exit, minutes, jobs, restore) from its report and exit; read-only (the timer unit pipes it to the journal)")
    ap.add_argument("--stop-own-stages", action="store_true", help="the unit's exit net: stop only the post-stage units THIS invocation (systemd INVOCATION_ID) started and did not see finish, then exit 0")
    ap.add_argument("--restore-only", action="store_true", help="put back whatever the marker file says a window stopped (idempotent)")
    ap.add_argument("--refuse-start", default="", metavar="WHY",
                    help="(the launcher passes this when the deploy's start lock was never free) start NOTHING: the night is recorded as refused with this reason - an ordinary "
                         "refused report, so the timer's retry slots see it - and no stage, fallback or pre-sleep unit runs")
    ap.add_argument("--skip-if-done", action="store_true", help="exit 0 at once when a real night window already RAN today, whatever its outcome (the timer's retry slots only make up for a REFUSED night)")
    ap.add_argument("--anytime", action="store_true", help="allow a start outside 01:30-03:40 (manual runs)")
    ap.add_argument("--keep-zoe-data", action="store_true", help="do NOT stop zoe-data (needs ~2 GB of other headroom; refused if the window would cross 03:00 / the Sunday 04:00 loop)")
    ap.add_argument("--night-profile", default=DEFAULT_NIGHT_PROFILE, help="the night model profile (" + ", ".join(NIGHT_PROFILES) + "): ZOE_NIGHT_MODEL_PROFILE as the unit expands it "
                    "(--night-profile=${ZOE_NIGHT_MODEL_PROFILE}); empty = 12b; an unknown name refuses the night before anything is stopped; 26b-tuned falls back to 12b the same night "
                    "when its file is missing, its breaker is tripped, it does not fit or it does not load")
    ap.add_argument("--model", choices=("auto", "qat", "q4km"), default="auto", help="auto = the QAT q4_0 file (smaller and trained for q4_0)")
    ap.add_argument("--ctx", type=int, choices=CTX_OPTIONS, default=None, help="pin --ctx-size (default: 8192, the measured winner; NIGHT_CTX)")
    ap.add_argument("--kv", choices=KV_OPTIONS, default=None, help="pin the KV cache type (default: q8_0, the measured winner: q4_0 OOMs at -ngl 38; NIGHT_KV)")
    ap.add_argument("--cap-min", type=float, default=None, help="hard cap in minutes (default 95; never past --end-by)")
    ap.add_argument("--end-by", default=None, help="HH:MM local; the window must be over (zoe-data back) by then (default 03:55)")
    ap.add_argument("--catchup", action="store_true", help="with --presleep, any hour: the boot timer's catch-up for the removed Persistent=true backup / export timers - runs only if no backup succeeded in the last 26 h")
    ap.add_argument("--presleep", action="store_true", help="run the pre-sleep phase only (backup, then memory export, sequenced; idempotent per day) and exit 0; the unit's ExecStartPre=-")
    ap.add_argument("--repass-only", action="store_true", help="DAYTIME REAL re-pass: the night's stops / compaction / restore order and the real omi_repass pre-job (ZOE_OMI_NIGHT_REPASS=shadow|on, writes what that mode writes), cap ~25 min, NO 12B load and no 12B jobs (refuses 01:50-04:55 and while night_busy.sh voice/deploy/test is busy)")
    ap.add_argument("--rehearse-repass", action="store_true", help="DAYTIME REHEARSAL of the pendant re-pass: the real stops / compaction / restore order and the real omi_repass job on ONE recording, writing nothing (refuses 01:50-04:55 and while night_busy.sh voice is busy)")
    ap.add_argument("--rehearse-night", action="store_true", help="DAYTIME REHEARSAL of the WHOLE night for --night-profile: the real preflight, stops, model load (with its fallbacks), speed probe, "
                    "every job in its practice mode (writing nothing), restore and a report marked as a rehearsal; never counts as tonight's window. Refuses 01:50-07:00, when its cap "
                    "would reach 01:50, and while night_busy.sh voice or test is busy; holds the brain-window lock like the night")
    ap.add_argument("--rehearse-after", action="store_true", help="REHEARSAL of the stages AFTER the wake, awake and through the flow's own code: voice_regression, serena_restart, "
                    "offbox_backup, backup_verify, started for real. Stops no household service, loads no model; over by start + --cap-min (default 90). Its own run; refuses 01:50-07:00, when its "
                    "cap would reach 01:50, and while night_busy.sh voice or test is busy. Run it after 22:00: the voice check refuses earlier")
    ap.add_argument("--pre-jobs", default=None, help="comma list of jobs that run after the stops and BEFORE the 12B loads (omi_repass; default none)")
    ap.add_argument("--after-stages", default=None, help="comma list of POST stages run AFTER the restore, in flow order, until the flow's end (router_finish, voice_regression, serena_restart, offbox_backup, backup_verify; default none)")
    ap.add_argument("--router-selftrain", default="off", help="ZOE_ROUTER_SELFTRAIN as the unit expands it from its EnvironmentFile (--router-selftrain=${ZOE_ROUTER_SELFTRAIN}); the flag registry's bool rule, "
                    "anything unrecognised or empty = off; default off (hand runs and rehearsals pass --router-selftrain=on to rehearse the router stages)")
    ap.add_argument("--post-jobs", default=None, help="comma list of jobs that run INSIDE the sleep after the last 12B job (12B unloaded, memory compacted) and BEFORE the restore (router_train; default none; a no-op while ZOE_ROUTER_SELFTRAIN is off)")
    ap.add_argument("--jobs", default=None, help="comma list, in order (default digest,extract_prepass,dreaming,night_mind,struggle_proposals,self_review,omi_cleanread,omi_day_review)")
    ap.add_argument("--night-mind-cmd", default=None, help="the night-mind pass command line; {model_url} / {model_url_v1} are the 12B's base URL")
    ap.add_argument("--night-mind-mode", choices=("shadow", "enforce"), default=None, help="--mode handed to zoe-night-mind.py (default enforce: what the night has always run; shadow = calls and checks, nothing written)")
    ap.add_argument("--no-fallback", action="store_true", help="do not run a job on the live 4B after the restore when it did not finish on the 12B")
    ap.add_argument("--binary", default=None, help="llama-server binary other than the default b11194 build (flags are translated for any build but the parked unit's b9733)")
    ap.add_argument("--fit-off", action="store_true", help="add --fit off to the 12B command (the default since the 2026-10-09 sweep; see NightCfg.fit_off)")
    ap.add_argument("--fit-default", action="store_true", help="do NOT add --fit off: leave llama.cpp's own fit at its default")
    ap.add_argument("--no-mlock", action="store_true", help="no mlock on the 12B (the DEFAULT since 2026-10-11: the locked mmap of the file plus the CUDA copy is about 2x the file at load, and it OOMed 3 of 5 loads); wins over --mlock")
    ap.add_argument("--mlock", action="store_true", help="opt IN to the mlock'd mmap for the 12B (the parked unit's old setting; also NIGHT_MLOCK=1)")
    ap.add_argument("--ngl", type=int, default=None, help="--n-gpu-layers for the 12B (default 34 of 48: it loaded first time where 38, the sweep's faster winner at +11 %% decode, was refused twice on 2026-10-09; 38 stays selectable; NIGHT_NGL); fewer layers = a smaller single CUDA allocation, the rest stays in RAM")
    ap.add_argument("--batch-size", type=int, default=None, help="--batch-size for the 12B (default 512; NIGHT_BATCH)")
    ap.add_argument("--ubatch-size", type=int, default=None, help="--ubatch-size for the 12B (default 128; NIGHT_UBATCH)")
    ap.add_argument("--no-unified", action="store_true", help="do NOT set GGML_CUDA_ENABLE_UNIFIED_MEMORY=1 for the 12B (default ON on a Jetson: cudaMallocManaged avoids the per-allocation limit)")
    ap.add_argument("--skip-4b", action="store_true", help="trial only: do not run the 4B@32k phase (exploratory attempts)")
    ap.add_argument("--retry-load", action="store_true", help="ignore the 'the 12B failed to load on the last N windows' guard")
    ap.add_argument("--job-reserve-mib", type=float, default=None, help="resident size budgeted for the job processes beside the 12B (default 700)")
    ap.add_argument("--margin-mib", type=float, default=None, help="extra margin demanded by the lever choice (default 0)")
    ap.add_argument("--report-dir", type=Path, default=None)
    ap.add_argument("--night-dir", type=Path, default=None)
    return ap


def load_dream_window(path: "Optional[Path]" = None) -> "tuple[dict, list, str]":
    """(window, errors, source) from the household setting's mirror file (``dream_window.load_mirror``). Never raises: a missing module or file is the defaults."""
    try:
        sys.path.insert(0, str(REPO / "services" / "zoe-data"))
        import dream_window as dw
        return dw.load_mirror(path)
    except Exception as exc:  # noqa: BLE001
        return {"earliest": "00:30", "latest": "02:30", "awake_by": "05:15", "quiet_min": 30}, [f"the dreaming window could not be read ({type(exc).__name__}); using the defaults"], "default"


def configure(args: argparse.Namespace, cfg: "Optional[NightCfg]" = None) -> NightCfg:
    cfg = cfg or NightCfg()
    cfg.dream_window, cfg.dream_errors, cfg.dream_source = load_dream_window()
    raw_keep = os.environ.get("NIGHT_PRE_KEEP_MIN", "auto").strip().lower()
    try:
        cfg.pre_keep_min = float(raw_keep)
    except ValueError:
        cfg.pre_keep_min = measured_keep_min(cfg.report_dir)          # "auto" (the default): measured need plus a margin
    cfg.cells_only = bool(args.cells_only)
    cfg.cells_runs = max(1, int(args.cells_runs or 1))
    cfg.cells_pick = str(args.cells_pick or "")
    cfg.cells_seed = int(args.cells_seed)
    cfg.cells_corpus = str(args.cells_corpus or "")
    cfg.cells_trace = args.cells_trace == "on"
    if (cfg.cells_corpus or cfg.cells_trace) and not cfg.cells_only:
        raise Refused("--cells-corpus and --cells-trace belong to --cells-only (the night mind's own cells on the lab's household)")
    cfg.trial = bool(args.trial) or cfg.cells_only          # --cells-only IS a trial (same load, probe, restore, any hour, no jobs); it only drops the phases around the cells
    cfg.sweep = bool(args.speed_sweep)
    if cfg.sweep and cfg.trial:
        raise Refused("--speed-sweep and --trial / --cells-only are two different measurements: run them one at a time")
    try:
        cfg.sweep_stages = ss.parse_stages(args.sweep_stages)
    except ValueError as exc:
        raise Refused(str(exc))
    cfg.sweep_fresh = bool(args.sweep_fresh)
    cfg.night_only = not (args.anytime or cfg.trial or args.speed_sweep or args.rehearse_repass or args.repass_only or args.rehearse_night or args.rehearse_after)
    cfg.stop_zoe_data = not args.keep_zoe_data
    cfg.model_choice = args.model
    cfg.ctx_choice = args.ctx if args.ctx is not None else cfg.ctx_choice          # an absent flag keeps the measured default (ctx 8192, KV q8_0)
    cfg.kv_choice = args.kv if args.kv is not None else cfg.kv_choice
    if args.cap_min:
        cfg.cap_min = args.cap_min
    elif cfg.trial:
        cfg.cap_min = min(cfg.cap_min, 40.0)
    if cfg.sweep:
        cfg.cap_min = min(cfg.cap_min, 45.0)
        cfg.reserve_min = 6.0                          # the unload, four restarts (about 100 s measured) and the report; the sweep has no jobs to finish
    if args.end_by:
        cfg.end_by = _hhmm(args.end_by)
    if cfg.end_by > cfg.blackouts[0][0]:
        raise Refused(f"--end-by {cfg.end_by // 60:02d}:{cfg.end_by % 60:02d} is inside the voice gate ({cfg.blackouts[0][0] // 60:02d}:{cfg.blackouts[0][0] % 60:02d}-)")
    if args.jobs is not None:
        cfg.jobs = tuple(j.strip() for j in args.jobs.split(",") if j.strip())
    cfg.router_selftrain = parse_router_selftrain(args.router_selftrain)      # an argv value, not an env read (the flag ratchet forbids a raw ZOE_* read in this file)
    cfg.night_profile = str(args.night_profile or "").strip() or DEFAULT_NIGHT_PROFILE      # validated in preflight (a refusal with a report, not an argparse exit)
    if args.post_jobs is not None:
        cfg.post_jobs = tuple(j.strip() for j in args.post_jobs.split(",") if j.strip())
    bad_post = [j for j in cfg.post_jobs if j not in ("router_train",)]
    if bad_post:
        raise Refused(f"unknown post-job(s) {', '.join(bad_post)} (router_train)")
    if args.after_stages is not None:
        cfg.after_stages = tuple(j.strip() for j in args.after_stages.split(",") if j.strip())
    bad_after = [j for j in cfg.after_stages if j not in POST_STAGE_NAMES]
    if bad_after:
        raise Refused(f"unknown after-stage(s) {', '.join(bad_after)} ({', '.join(POST_STAGE_NAMES)})")
    if args.pre_jobs is not None:
        cfg.pre_jobs = tuple(j.strip() for j in args.pre_jobs.split(",") if j.strip())
    bad_pre = [j for j in cfg.pre_jobs if j not in ("omi_repass",)]
    if bad_pre:
        raise Refused(f"unknown pre-job(s) {', '.join(bad_pre)} (omi_repass)")
    if args.repass_only and (args.rehearse_repass or cfg.trial or cfg.sweep):
        raise Refused("--repass-only is its own run: not with --rehearse-repass, --trial or --speed-sweep")
    if args.repass_only:
        cfg.repass_only = True
        cfg.pre_jobs = ("omi_repass",)
        load_unit_env(cfg.unit_env_file)             # the unit's EnvironmentFile (names only, never printed): ZOE_OMI_NIGHT_REPASS and the database credential come from it, as at night
        cfg.cap_min = min(cfg.cap_min, 25.0)
        cfg.reserve_min = 10.0
    if args.rehearse_repass:
        cfg.rehearse = True
        cfg.pre_jobs = ("omi_repass",)
        load_unit_env(cfg.unit_env_file)             # a hand-run rehearsal gets the unit's EnvironmentFile (names only, never printed): it must reproduce the night
        cfg.cap_min = min(cfg.cap_min, 25.0)
        cfg.reserve_min = 10.0
    if cfg.exploratory:
        cfg.jobs = ()
    if args.night_mind_cmd is not None:
        cfg.night_mind_cmd = args.night_mind_cmd
    if args.rehearse_night:
        if args.rehearse_repass or args.repass_only or cfg.trial or cfg.sweep:
            raise Refused("--rehearse-night is its own run: not with --rehearse-repass, --repass-only, --trial or --speed-sweep")
        if cfg.night_mind_cmd.strip():
            raise Refused("--rehearse-night cannot prove a custom --night-mind-cmd / NIGHT_MIND_CMD writes nothing: unset it for the rehearsal")
        cfg.rehearse_night = True
        load_unit_env(cfg.unit_env_file)             # the unit's EnvironmentFile (names only, never printed): the rehearsal must reproduce the night
        cfg.post_jobs, cfg.after_stages = (), ()     # the router stages write a candidate and deploy: never in a rehearsal
    if args.rehearse_after:
        other = [f"--{n.replace('_', '-')}" for n in ("rehearse_night", "rehearse_repass", "repass_only", "trial", "cells_only", "speed_sweep", "presleep", "catchup", "restore_only",
                                                     "stop_own_stages", "summary", "skip_if_done") if getattr(args, n)]
        other += [f"--{n.replace('_', '-')}" for n in ("jobs", "pre_jobs", "post_jobs", "after_stages") if getattr(args, n) is not None]
        if other:
            raise Refused(f"--rehearse-after is its own run with its own fixed stages: not with {', '.join(other)}")
        cfg.rehearse_after = True
        cfg.jobs, cfg.pre_jobs, cfg.post_jobs, cfg.after_stages = (), (), (), REHEARSE_AFTER_STAGES
        cfg.cap_min = args.cap_min or REHEARSE_AFTER_CAP_MIN
    cfg.fallback_4b = not args.no_fallback and not cfg.exploratory and not cfg.rehearse_night and not cfg.rehearse_after
    cfg.night_mind_mode = args.night_mind_mode or cfg.night_mind_mode
    cfg.binary = args.binary or cfg.binary
    cfg.fit_off = (cfg.fit_off or args.fit_off) and not args.fit_default
    cfg.mlock = (cfg.mlock or args.mlock) and not args.no_mlock
    cfg.ngl = args.ngl if args.ngl is not None else cfg.ngl
    cfg.batch = args.batch_size if args.batch_size is not None else cfg.batch
    cfg.ubatch = args.ubatch_size if args.ubatch_size is not None else cfg.ubatch
    cfg.retry_load = cfg.retry_load or args.retry_load
    cfg.unified = cfg.unified and not args.no_unified
    cfg.skip_4b = args.skip_4b or cfg.cells_only
    if args.job_reserve_mib is not None:
        cfg.job_reserve_mib = args.job_reserve_mib
    if args.margin_mib is not None:
        cfg.margin_mib = args.margin_mib
    if args.report_dir:
        cfg.report_dir = args.report_dir
    if args.night_dir:
        cfg.night_dir = args.night_dir
    unknown = [j for j in cfg.jobs if j not in ("digest", "extract_prepass", "dreaming", "night_mind", "struggle_proposals", "self_review", "omi_cleanread", "omi_day_review")]
    if unknown:
        raise Refused(f"unknown job(s) {', '.join(unknown)} (digest, extract_prepass, dreaming, night_mind, struggle_proposals, self_review, omi_cleanread, omi_day_review)")
    return cfg


def run_mode(cfg: NightCfg, restore_only: bool = False) -> str:
    """The run's ``mode`` (the report's title and JSON ``mode``): ONLY ``night`` counts as tonight's window (``night_report_state``); every rehearsal, trial or sweep is named."""
    return ("restore" if restore_only else "trial" if cfg.trial else "sweep" if cfg.sweep else "rehearse" if cfg.rehearse else "rehearse-night" if cfg.rehearse_night else "rehearse-after" if cfg.rehearse_after
            else "repass-only" if cfg.repass_only else "night")


def main(argv: "Optional[list[str]]" = None, host_factory: "Optional[Callable[[Callable], bk.Host]]" = None, cfg: "Optional[NightCfg]" = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = configure(args, cfg)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.summary:
        print(summary_for_invocation(cfg, os.environ.get("INVOCATION_ID", "")))
        return EXIT_OK
    if args.stop_own_stages:
        lg = bk.Logger(None)
        return stop_own_stages(cfg, os.environ.get("INVOCATION_ID", ""), (host_factory or (lambda l: NightHost(l)))(lg), lg)
    if args.presleep:
        if args.refuse_start:
            print(f"presleep: REFUSED, nothing started: {args.refuse_start}", file=sys.stderr)
            return EXIT_START_LOCKED
        if cfg.night_only and not args.anytime and not args.catchup and not (60 <= (lambda n: n.hour * 60 + n.minute)(dt.datetime.now()) < cfg.end_by):
            print("presleep: outside the night hours; not started (pass --anytime to force)", file=sys.stderr)
            return EXIT_OK
        lg = bk.Logger(None)
        if args.dry_run:
            lg("DRY-RUN presleep: would run, in order: " + ", ".join(cfg.presleep_units))
            return EXIT_OK
        ph = (host_factory or (lambda l: NightHost(l)))(lg)
        if args.catchup and not presleep_is_stale(cfg, ph):
            lg("presleep catch-up: a backup succeeded within the last 26 h; nothing to make up")
            return EXIT_OK
        run_presleep(cfg, ph, lg, catchup=args.catchup)
        return EXIT_OK
    if args.skip_if_done and not args.dry_run and not args.restore_only:
        go, why = retry_decision(cfg.report_dir, dt.datetime.now())
        if not go:
            print(f"[{dt.datetime.now():%H:%M:%S}] skip-if-done: {why}; a retry only makes up for a refused night", flush=True)
            note_retry_skip(cfg, os.environ.get("INVOCATION_ID", ""), why)
            return EXIT_OK
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    mode = run_mode(cfg, args.restore_only)
    if not args.dry_run:
        cfg.night_dir.mkdir(parents=True, exist_ok=True)
    log = bk.Logger(None if args.dry_run else cfg.night_dir / f"{'restore' if args.restore_only else 'run'}-{stamp}.log")
    make_host = host_factory or (lambda lg: NightDryHost(lg) if args.dry_run else NightHost(lg))
    host = make_host(log)
    w = NightWindow(cfg, host, log, dry=args.dry_run, run_id=stamp, mode=mode)
    w.refuse_start = str(args.refuse_start or "")
    if args.restore_only:
        if not args.dry_run:
            try:
                w.take_lock()                  # BEFORE the marker is read, and held through the restore: two recoveries (or a recovery and a new window) must never overlap
            except Refused as exc:
                log(f"restore-only: {exc}; a window (or another recovery) holds the brain lock and owns the wake-up, so this one does nothing")
                # A LIVE window holding the lock is the normal case for the 10-minute retry timer during a daytime trial or a long night: nothing is stuck, so it is not a
                # failure (2026-12-07: three trials left the retry unit failed and the health check exiting 1 every five minutes). Reading the marker takes no lock and
                # changes nothing. Any other lock holder (a landing, a bake-off) with a marker whose owner is DEAD stays a refusal: that restore really is waiting. The owner
                # must be PROVEN (same boot, pid and start time) and its marker still "open": a reused pid is not the owner, and an owner whose restore FAILED owes nothing more.
                try:
                    waiting_on_live_window = w.load_marker() and w.marker_owner_proven
                except Exception:  # noqa: BLE001 - an unreadable marker must not turn a refusal into a success
                    waiting_on_live_window = False
                return EXIT_OK if waiting_on_live_window else EXIT_REFUSED
        try:
            return restore_only(w, log)
        finally:
            w.release_lock()
    log(("DRY-RUN " if args.dry_run else "") + f"night window {stamp} ({mode}): cap {cfg.cap_min:.0f} min, stages {','.join(cfg.after_stages)}" if cfg.rehearse_after else
        ("DRY-RUN " if args.dry_run else "") + f"night window {stamp} ({mode}{', ' + cfg.trial_mode if cfg.trial else ''}): cap {cfg.cap_min:.0f} min, end by {cfg.end_by // 60:02d}:{cfg.end_by % 60:02d}, "
        f"jobs {','.join(cfg.jobs) or '-'}, zoe-data {'stopped' if cfg.stop_zoe_data else 'kept up'}")
    return w.run()


def restore_only(w: NightWindow, log: "Callable[[str], None]") -> int:
    if not w.load_marker():
        log("restore-only: no marker file, so this tool has stopped nothing; stopping any leftover night units only")
    elif w.marker_owner_alive:
        log("restore-only: the window that wrote the marker is still running and will wake everything itself; doing nothing")
        return EXIT_OK
    return EXIT_OK if w.restore() else EXIT_RESTORE_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
