#!/usr/bin/env python3
"""Router self-training loop — TRAIN → EVAL → RATCHET-PROMOTE → DEPLOY.

Zoe's two-stage router retrains itself on real-traffic mistakes (the candidate
dataset mined by the traffic-mining lane) and promotes the retrained model ONLY
if it is provably better than the model currently in the sidecar. The promotion
ratchet is what makes this safe rather than drift-prone: a candidate that
regresses accuracy, invents a tool call on a chat turn, blows the latency
budget, or fails the voice replay gate is DISCARDED and the incumbent stays.

There is deliberately NO override flag. Any "force promote" would defeat the
only thing standing between a self-training loop and silent quality collapse.

Stages (each recorded in the run journal, data/router_selftrain/runs/<stamp>.json):

  1. PRE-FLIGHT  candidate dataset + held-out guard, disk/mem, and a LIVE
                 re-measurement of the incumbent (never a stale results file —
                 the incumbent is whatever the sidecar is actually serving).
  2. TRAIN       warm-start from the production checkpoint lineage on
                 (existing training sets + the candidate), nice'd,
                 oom_score_adj=1000. DEVICE: the graphics processor when it is
                 usable (~20x faster than CPU), else CPU. The GPU path runs the
                 guards, then stop brain+speech -> compact -> train -> restore
                 (scripts/maintenance/gpu_train_window.py); the restore is in
                 a `finally` and the run exits non-zero if the brain is not
                 healthy at the end. The CPU path stops llama-server only if
                 the box is too tight, and ALWAYS restores it.
  3. EXPORT      merged checkpoint → GGUF, via the pristine-tokenizer recipe
                 (transformers' re-serialized tokenizer breaks the converter).
  4. EVAL        the frozen 81-case corpus through the real production router,
                 pointed at a SCRATCH sidecar on :11437. The live :11436
                 sidecar is never disturbed during eval.
  5. RATCHET     promote iff EVERY gate holds (see decide_promotion). Else the
                 candidate is discarded and the incumbent keeps serving.
  6. DEPLOY      archive the outgoing GGUF as last-known-good, swap the served
                 model file, restart the sidecar unit, verify health + identity,
                 then RE-RUN the eval against the LIVE sidecar to confirm the
                 promoted numbers in situ. Any post-deploy failure →
                 AUTO-ROLLBACK to last-known-good, restart, verify, exit loud.
  7. REPORT      append to the scoreboard so the loop's history is auditable.

The loop's ONLY production mutation is swapping the sidecar's model file and
restarting that one unit. It never edits the live routing code path.

Usage (repo root):
    # full loop (the scheduled job runs exactly this)
    python3 scripts/maintenance/router_selftrain.py

    # mine + train + eval, never promote — safe to run any time
    python3 scripts/maintenance/router_selftrain.py --dry-run

    # rehearse the GPU stop/compact/short-train/restore path; promotes nothing
    python3 scripts/maintenance/router_selftrain.py --rehearse

    # the night window's two halves (run by scripts/night/night_window.py, never by hand; both no-ops unless the flag is on)
    #   --night-train     INSIDE the sleep: GPU train + export + offline scoring -> pending.json. Stops/starts nothing, promotes nothing.
    #   --finish-pending  AFTER the restore: live incumbent re-measure + replay gate + the unchanged ratchet + deploy.

Flag: ZOE_ROUTER_SELFTRAIN (default off) arms the night window's router stage (and zoe-data's
weekly in-process job, which the stage replaces). See docs/knowledge/router-selftrain-loop.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gpu_train_window as gw  # noqa: E402 - stdlib-only: the one stop/compact/restore sequence

REPO = Path(__file__).resolve().parents[2]
LABS = REPO / "labs"
FINETUNE = LABS / "functiongemma-finetune"
CAMPAIGN = LABS / "router-90-campaign"

# --- data / journal ---------------------------------------------------------
SELFTRAIN_DIR = REPO / "data" / "router_selftrain"
RUNS_DIR = SELFTRAIN_DIR / "runs"
SCOREBOARD = SELFTRAIN_DIR / "scoreboard.jsonl"
# Crash-safety intent record. Written to disk BEFORE the served model file is
# swapped and removed only once the new model is verified live (or rolled back).
# If this file exists, a deploy was interrupted and the sidecar may be serving an
# UNVERIFIED model — recover() undoes it. This cannot live in memory: the
# scheduler's timeout kills the child with SIGKILL, which no in-process handler
# can catch, so the only thing that survives is what is on disk.
DEPLOY_MARKER = SELFTRAIN_DIR / "deploy_in_progress.json"
# Same idea for the GPU window: written before the brain/speech are stopped, removed
# only once both are healthy again; --recover heals a SIGKILLed run from it.
GPU_MARKER = SELFTRAIN_DIR / "gpu_window_open.json"
# One run at a time (the weekly in-process job and the nightly unit are the same script).
RUN_LOCK = Path(os.environ.get("ROUTER_SELFTRAIN_LOCK", "/tmp/zoe-router-selftrain.lock"))

# --- the frozen eval corpus (NEVER a training input) ------------------------
FROZEN_CORPUS = LABS / "needle-benchmark" / "corpus.jsonl"

# --- models -----------------------------------------------------------------
BASE_HF = Path(os.environ.get(
    "ZOE_ROUTER_BASE_HF", "/home/zoe/models/lab/functiongemma-270m-it-hf"))
# The checkpoint the CURRENT production model descends from. Warm-starting from
# the production lineage is what keeps each generation a small step rather than
# a fresh model with unknown behaviour.
WARM_START = Path(os.environ.get(
    "ZOE_ROUTER_WARM_START",
    str(FINETUNE / "runs" / "functok-r2" / "merged")))
SERVED_DIR = Path(os.environ.get(
    "ZOE_ROUTER_MODEL_DIR", "/home/zoe/models/functiongemma-router"))
# The systemd unit hardcodes this filename — swapping the FILE at this path (not
# editing the unit) is how a new model goes live.
SERVED_GGUF = SERVED_DIR / "functiongemma-270m-zoe-functok-r2-Q8_0.gguf"
ARCHIVE_DIR = SERVED_DIR / "archive"
PROVENANCE = SERVED_DIR / "provenance.json"
SIDECAR_UNIT = "functiongemma-router.service"
BRAIN_UNIT = os.environ.get("ZOE_BRAIN_UNIT", "llama-server.service")
# The TRAINER's interpreter, not this script's. zoe-data (which schedules this
# job) moved to the py312 venv (B0.7), and that venv has no peft / datasets:
# train_lora.py under sys.executable would die at import. The host python3
# carries torch + transformers + peft + datasets (measured 2026-10-19).
TRAIN_PYTHON = os.environ.get("ZOE_ROUTER_TRAIN_PYTHON", "/usr/bin/python3")

LIVE_PORT = 11436
SCRATCH_PORT = int(os.environ.get("ZOE_ROUTER_SCRATCH_PORT", "11437"))
BRAIN_HEALTH = "http://127.0.0.1:11434/health"
# The replay probe must run against the LIVE service dir: it loads that .env for
# the voice path, and measure_voice silently takes a skip path (exit 0, no
# output) when the dir has no .env — which a git worktree never does. Pointing it
# at a worktree makes the gate quietly un-passable.
LIVE_SERVICE_DIR = Path(os.environ.get(
    "ZOE_LIVE_SERVICE_DIR", "/home/zoe/assistant/services/zoe-data"))

# --- ratchet gates ----------------------------------------------------------
CHAT_FP_MAX_PCT = 0.0
P50_MAX_MS = 600.0
# The incumbent is measured on BOTH the live sidecar and the scratch rig. If the
# two disagree by more than this, the box is too contended for the corpus to mean
# anything and the run is INCONCLUSIVE (see check_measurement_validity).
MAX_RIG_DRIFT_PCT = 10.0
# Post-deploy the live numbers are re-measured on a box that is no longer
# running a trainer; allow a small measurement band before calling it a
# regression, but never allow a hard gate (chat-FP / p50) to fail.
POST_DEPLOY_TOLERANCE_PCT = 2.0

# --- training device ---------------------------------------------------------
# Measured 2026-12-01: GPU ~2.7 s/optimizer step vs ~53 s on CPU (batch 8, accum 2).
# 8 x 2 = 16 keeps the effective batch of the CPU defaults (4 x 4).
GPU_BATCH = 8
GPU_ACCUM = 2
GPU_PLANNED_MIN = 120      # a manual GPU run's budget: ~30 min training + export + 4 evals + replay
# The rehearsal's planned window. It only trains REHEARSE_STEPS steps, but its clock must still pass the SAME guards as a real
# run: planned minutes - the voice margin - the window's restore reserve (gpu_train_window.RESTORE_BUDGET_S, ~21 min) must
# leave the guards' 20-minute training floor. 45 left 19 min once the reserve covered every brain try (every --rehearse then
# refused before training); 60 leaves ~34. Pinned against the real guard by test_the_rehearsal_and_manual_windows_pass_the_real_guards.
REHEARSE_PLANNED_MIN = 60
REHEARSE_VOICE_MARGIN_MIN = 5
REHEARSE_STEPS = 8         # optimizer steps in a rehearsal
CPU_UNATTENDED_HOURS = 10  # a CPU round at ~53 s/step: what an unattended CPU run is assumed to need (the night-band check)
VOICE_MARGIN_MIN = 20      # a manual GPU run: voice (brain + speech) must be back this long before its planned end
DEVICES = ("auto", "gpu", "cpu")

# --- the night window's two halves (docs/knowledge/router-selftrain-loop.md "Inside the night window") ---
# INSIDE the sleep (--night-train): train + export + offline scoring -> PENDING. AFTER the restore (--finish-pending): live
# incumbent re-measure + replay gate + the unchanged ratchet + deploy. PENDING is the hand-off between them.
PENDING = SELFTRAIN_DIR / "pending.json"
PENDING_MAX_AGE_H = 48         # a candidate whose replay gate could not run for two nights is stale: dropped, a fresh round may start
PENDING_MAX_ATTEMPTS = 3       # finish attempts (inconclusive rig / replay did not run) before the candidate is dropped
NIGHT_AFTER_TRAIN_RESERVE_S = 15 * 60   # of the stage's budget: the GGUF export + two scratch scorings + the pending record
NIGHT_MIN_TRAIN_S = 33 * 60             # under this much training time the stage does not start: a round is a FIXED ~680 steps (~31 min at ~2.7 s + load), a killed one yields nothing

MIN_FREE_DISK_MB = 4096
MIN_TRAIN_MEM_MB = 2048  # train_lora.py refuses to start below this
MIN_EVAL_MEM_MB = 1600   # prod_path_eval aborts below 1500; fail fast before that

# Nothing is ever copied onto the LIVE served model path without passing this.
# Learned the hard way: a stale marker pointing at a stray file let a 9-BYTE file
# be written over the live 292 MB router GGUF, taking the sidecar down. Any file
# heading for the served path must be a real GGUF of a plausible size, and any
# last-known-good must come from OUR archive dir — never an arbitrary path.
GGUF_MAGIC = b"GGUF"
MIN_GGUF_BYTES = 50 * 1024 * 1024  # the 270M Q8_0 is ~292 MB
ARCHIVE_KEEP = int(os.environ.get("ZOE_ROUTER_ARCHIVE_KEEP", "3"))


# ===========================================================================
# Pure ratchet logic — no I/O, no heavy imports. Unit-tested directly.
# ===========================================================================
@dataclass
class EvalScore:
    """A frozen-corpus measurement of one model through the production router."""
    overall_pct: float
    chat_fp_pct: float
    p50_ms: float
    n: int
    source: str = ""  # where the numbers came from (live sidecar / scratch)

    @classmethod
    def from_summary(cls, summary: dict, source: str = "") -> "EvalScore":
        return cls(
            overall_pct=float(summary["accuracy_overall_pct"] or 0.0),
            chat_fp_pct=float(summary["chat_false_positive_pct"] or 0.0),
            p50_ms=float(summary["latency_ms_p50"]),
            n=int(summary["n"]),
            source=source,
        )


@dataclass
class ReplayVerdict:
    """Outcome of the voice replay gate.

    `ran` is tracked separately from `passed` on purpose: the probe exits 0 when
    it SKIPS (e.g. the box is too tight to replay safely). A skip is not a pass —
    treating it as one would let a model through the gate having never been
    replayed. Only ran-and-passed counts.
    """
    ran: bool
    passed: bool
    detail: str = ""


@dataclass
class PromotionDecision:
    promote: bool
    checks: dict = field(default_factory=dict)
    reasons: list = field(default_factory=list)


def decide_promotion(incumbent: EvalScore,
                     candidate: EvalScore,
                     replay: ReplayVerdict) -> PromotionDecision:
    """The ratchet. Promote ONLY if every condition holds.

    - no accuracy regression vs the incumbent (>=, so a tie promotes: the
      candidate has strictly more training signal at equal measured quality)
    - zero chat false positives (a tool call on a chat turn is the worst
      failure mode this router has — it hijacks a conversational turn)
    - p50 under the latency budget
    - the voice replay gate actually ran and passed
    - the corpus was not truncated (same case count both sides)

    There is no bypass parameter, and callers must not add one.
    """
    checks = {
        "no_accuracy_regression": candidate.overall_pct >= incumbent.overall_pct,
        "chat_fp_zero": candidate.chat_fp_pct <= CHAT_FP_MAX_PCT,
        "p50_under_budget": candidate.p50_ms < P50_MAX_MS,
        "replay_gate_passed": bool(replay.ran and replay.passed),
        "corpus_intact": candidate.n == incumbent.n and candidate.n > 0,
    }
    reasons = []
    if not checks["no_accuracy_regression"]:
        reasons.append(
            f"accuracy regression: candidate {candidate.overall_pct}% < "
            f"incumbent {incumbent.overall_pct}%")
    if not checks["chat_fp_zero"]:
        reasons.append(
            f"chat false positives: {candidate.chat_fp_pct}% > 0 — the router "
            "would hijack conversational turns with tool calls")
    if not checks["p50_under_budget"]:
        reasons.append(
            f"latency: p50 {candidate.p50_ms}ms >= {P50_MAX_MS}ms budget")
    if not checks["replay_gate_passed"]:
        why = "did not run (a skip is NOT a pass)" if not replay.ran else "failed"
        reasons.append(f"voice replay gate {why}: {replay.detail}")
    if not checks["corpus_intact"]:
        reasons.append(
            f"corpus mismatch: candidate scored {candidate.n} cases vs "
            f"incumbent {incumbent.n} — refusing to compare different corpora")
    return PromotionDecision(promote=all(checks.values()),
                             checks=checks, reasons=reasons)


def decide_rollback(post: EvalScore, baseline_live: EvalScore) -> PromotionDecision:
    """Post-deploy confirmation, on the LIVE sidecar.

    The comparison is against the INCUMBENT'S OWN LIVE SCORE — the model this one
    just replaced, measured on the same rig. (Comparing a live number against the
    candidate's scratch-rig number would be apples-to-oranges; see
    check_measurement_validity.) The production question is simply: is the live
    system at least as good as it was before the swap?

    `promote` here means "the deploy is good". False ⇒ roll back.
    """
    checks = {
        "chat_fp_zero": post.chat_fp_pct <= CHAT_FP_MAX_PCT,
        "p50_under_budget": post.p50_ms < P50_MAX_MS,
        "accuracy_holds": post.overall_pct >= baseline_live.overall_pct - POST_DEPLOY_TOLERANCE_PCT,
        "corpus_intact": post.n == baseline_live.n and post.n > 0,
    }
    reasons = []
    if not checks["chat_fp_zero"]:
        reasons.append(f"post-deploy chat-FP {post.chat_fp_pct}% > 0")
    if not checks["p50_under_budget"]:
        reasons.append(f"post-deploy p50 {post.p50_ms}ms >= {P50_MAX_MS}ms")
    if not checks["accuracy_holds"]:
        reasons.append(
            f"post-deploy accuracy {post.overall_pct}% below the incumbent's own "
            f"live {baseline_live.overall_pct}% - {POST_DEPLOY_TOLERANCE_PCT}% tolerance")
    if not checks["corpus_intact"]:
        reasons.append(f"post-deploy corpus mismatch: {post.n} vs {baseline_live.n}")
    return PromotionDecision(promote=all(checks.values()),
                             checks=checks, reasons=reasons)


def check_measurement_validity(live: EvalScore, scratch: EvalScore,
                               max_drift_pct: float = MAX_RIG_DRIFT_PCT) -> tuple:
    """Is the box quiet enough right now for the numbers to mean anything?

    MEASURED on this Jetson: the SAME GGUF scores 86.4% / 488 ms on the live
    warm sidecar, 87.7% / 590 ms on a quiet scratch sidecar — and 71.6% / 796 ms
    on a CONTENDED one. Decode latency crosses the router's 1.5 s timeout and the
    turns become error_fallbacks, so frozen-corpus accuracy swings ~16 points
    with load alone.

    That noise is bigger than any improvement a retrain is likely to produce. So
    the incumbent is measured on BOTH rigs and the two are compared: if they
    disagree by more than max_drift_pct the box is too loaded to rule on, and the
    run aborts INCONCLUSIVE rather than promoting or rejecting on noise. The
    incumbent keeps serving either way.
    """
    drift = abs(live.overall_pct - scratch.overall_pct)
    if drift > max_drift_pct:
        return False, (
            f"measurement rig is unreliable right now: the SAME incumbent model "
            f"scored {live.overall_pct}% live but {scratch.overall_pct}% on the "
            f"scratch rig ({drift:.1f} pts > {max_drift_pct} pt tolerance). The box "
            "is too contended for the frozen corpus to mean anything — refusing to "
            "rule on noise. Re-run in a quiet window.")
    return True, ""


# --- dataset guard (pure) ---------------------------------------------------
def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (text or "").lower()).strip()


def frozen_corpus_texts(corpus_path: Path) -> set:
    out = set()
    for line in corpus_path.read_text().splitlines():
        if line.strip():
            out.add(_normalize(json.loads(line).get("text", "")))
    out.discard("")
    return out


def check_heldout_guard(meta: dict, candidate_texts: list, frozen: set) -> tuple:
    """Verify the candidate never trains on the frozen eval corpus.

    Two independent checks — we do NOT simply trust the miner's own meta:
      1. the miner must SAY its held-out guard ran (contract with lane A)
      2. we INDEPENDENTLY recompute the overlap against the frozen corpus

    Returns (ok, reasons).
    """
    reasons = []
    # The miner (labs/router-selftrain/mine_candidates.py) writes:
    #   "held_out_guard": {"result": "pass", "corpus": ..., "collisions": 0}
    # `heldout_guard: {ran: true}` is also accepted so the contract is not brittle
    # to that one key. The guard must POSITIVELY assert a pass — a merely-present
    # key, or a recorded collision, is not good enough.
    meta = meta or {}
    guard = meta.get("held_out_guard") or meta.get("heldout_guard") or {}
    passed = (str(guard.get("result", "")).lower() == "pass") or bool(guard.get("ran"))
    collisions = guard.get("collisions")
    if not passed:
        reasons.append(
            "candidate meta does not record a PASSING held-out guard "
            "(meta.held_out_guard.result == 'pass') — refusing to train on an "
            "unguarded set")
    elif collisions not in (None, 0):
        reasons.append(
            f"candidate meta records {collisions} held-out guard collision(s) — "
            "the miner itself says the eval corpus leaked into the training set")
    leaked = [t for t in candidate_texts if _normalize(t) in frozen]
    if leaked:
        reasons.append(
            f"{len(leaked)} candidate example(s) collide with the FROZEN eval "
            f"corpus (e.g. {leaked[0]!r}) — training on the eval set would make "
            "every downstream number a lie")
    return (not reasons), reasons


# ===========================================================================
# I/O helpers
# ===========================================================================
def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def mem_available_mb() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return 0


def free_disk_mb(path: Path) -> int:
    st = os.statvfs(str(path))
    return (st.f_bavail * st.f_frsize) // (1024 * 1024)


def http_ok(url: str, timeout: int = 5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except OSError:
        return False


def sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_env_var(env_file: Path, key: str) -> str | None:
    """Read one KEY=value out of a .env file (no shell, no export semantics)."""
    try:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{key}=") and not line.startswith("#"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def systemctl(*args: str, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    # This runs from a scheduled zoe-data subprocess with no login session, so the
    # user bus must be pointed at explicitly or `systemctl --user` fails — and the
    # brain-restore path would then only log a warning while leaving the brain
    # stopped. (scripts/AGENTS.md: "Scripts run by timers/CI have no login
    # session: prefix user-service systemctl calls with XDG_RUNTIME_DIR".)
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return subprocess.run(["systemctl", "--user", *args],
                          capture_output=True, text=True, check=check, env=env, timeout=timeout)


def unit_active(unit: str) -> bool:
    return systemctl("is-active", "--quiet", unit, check=False).returncode == 0


def wait_for(fn, timeout: int = 90, interval: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


# ===========================================================================
# Training device + run-level guards
# ===========================================================================
def cuda_visible(python: str | None = None) -> tuple:
    """(ok, why): does the trainer's interpreter see a CUDA device? Read-only; needs neither sudo nor any service change."""
    py = python or TRAIN_PYTHON
    try:
        p = subprocess.run([py, "-c", "import torch,sys; sys.exit(0 if torch.cuda.is_available() else 3)"],
                           capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not ask {py} about CUDA ({type(exc).__name__})"
    if p.returncode != 0:
        return False, f"{py} reports no usable CUDA device (rc={p.returncode})"
    return True, "CUDA visible"


def gpu_usable(python: str | None = None) -> tuple:
    """(ok, why) for a MANUAL GPU run (which opens its own stop/compact window): CUDA visible AND passwordless sudo for the
    compaction. Read-only; stops nothing. (The night window's stage needs only cuda_visible: the window already compacted.)"""
    ok, why = cuda_visible(python)
    if not ok:
        return ok, why
    if not gw.can_compact():
        return False, "the compaction privilege (zoe-mem-compact, or passwordless sudo before the helper is installed) is not available, so memory cannot be compacted (the GPU run needs it)"
    try:
        gw.compact_script()
    except Exception as exc:  # noqa: BLE001 - an unimportable compaction helper must read as "GPU unavailable", never crash a night
        return False, f"the shared compaction command could not be loaded ({type(exc).__name__})"
    return True, "CUDA visible, compaction privilege available"


def choose_device(requested: str, *, probe=None) -> tuple:
    """-> (device, why) for a manual run. 'auto' = GPU when usable else CPU; 'gpu' = GPU or abort; 'cpu' = CPU."""
    if requested not in DEVICES:
        raise SystemExit(f"ABORT: unknown --device {requested!r} (use one of {', '.join(DEVICES)})")
    if requested == "cpu":
        return "cpu", "--device cpu"
    ok, why = (probe or gpu_usable)()
    if ok:
        return "gpu", why
    if requested == "gpu":
        raise SystemExit(f"ABORT: GPU training unavailable: {why}")
    return "cpu", f"GPU unavailable ({why}); CPU fallback"


def scheduled_flag_on(env=None) -> bool:
    """ZOE_ROUTER_SELFTRAIN (default off): arms zoe-data's weekly in-process job (if still installed) and the night window's router stage.
    The ONE reader lives in scripts/lib/router_selftrain_flag.py, shared with the night window (which reads it in-process, never via --armed)."""
    if str(REPO / "scripts" / "lib") not in sys.path:
        sys.path.insert(0, str(REPO / "scripts" / "lib"))  # the sibling-import convention (scripts/AGENTS.md lib/)
    import router_selftrain_flag  # noqa: PLC0415 - stdlib-only, side-effect free at import
    return router_selftrain_flag.selftrain_armed(env)


def require_before_end_by(clock, stage: str, now: datetime | None = None) -> None:
    """Past the wall-clock cap: stop here, loudly. Nothing is promoted by a run that overran (the incumbent keeps serving).
    `clock` is None for a manual CPU run, which has no cap."""
    if clock is not None and clock.expired(now or datetime.now()):
        raise SystemExit(f"ABORT: past the end-by {clock.end_by:%H:%M} before the {stage} stage — stopping; "
                         "nothing is promoted, the incumbent keeps serving")


def rehearse(args, journal: dict, stamp: str, clock) -> int:
    """Daytime rehearsal of the GPU path: candidate + held-out guard -> merged set -> guards -> stop/compact -> REHEARSE_STEPS
    optimizer steps -> restore. No incumbent eval, no export, no ratchet, no deploy, no scoreboard row. Promotes nothing."""
    log("=== REHEARSAL (GPU stop -> compact -> a few steps -> restore; promotes nothing) ===")
    try:
        _candidate_path, rows, _meta = check_candidate(args)
        require_warm_start(True)
        merged = build_training_set(_candidate_path, stamp)
        merged_ckpt = train(merged, stamp, journal, device="gpu", clock=clock,
                            max_steps=REHEARSE_STEPS, run_name=f"rehearse_{stamp}")
        journal["outcome"] = "rehearsed"
        log(f"REHEARSAL OK: {REHEARSE_STEPS} steps on the GPU, brain and speech restored; checkpoint at {merged_ckpt} "
            "(discarded, never exported)")
        shutil.rmtree(merged_ckpt.parent, ignore_errors=True)
        merged.unlink(missing_ok=True)
        return 0
    except SystemExit as e:
        journal["outcome"] = "rehearsal_failed"
        journal["error"] = str(e)
        raise
    finally:
        journal["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        log(f"journal: {write_journal(journal)}")


def load_pending() -> dict | None:
    """The candidate the night stage left for the post-restore step, or None. Unreadable = None (never raises)."""
    try:
        return json.loads(PENDING.read_text())
    except (OSError, ValueError):
        return None


def write_pending(rec: dict) -> None:
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    tmp = PENDING.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1, default=str))
    os.replace(tmp, PENDING)


def night_train(args) -> int:
    """INSIDE the night window's sleep: GPU train -> export -> offline scoring (candidate and incumbent on ONE scratch rig, back to back)
    -> PENDING. Exit 0 = a candidate is pending; 3 = nothing to do tonight (degraded, visible in the report); anything else = failed.

    The window already stopped the brain, speech, router sidecar and zoe-data, unloaded the 12B and compacted memory. So this stage
    stops and starts NOTHING (the window's own restore brings everything back) and never touches the live sidecar. It also never
    promotes: the ratchet needs the live sidecar and the replay gate needs the brain, so that half is `--finish-pending`, after the restore.
    `--budget-s` is the wall clock the window hands it; the trainer is capped so the export and the scoring still fit."""
    if not scheduled_flag_on():
        print("NIGHT_JOB router_train SKIPPED ZOE_ROUTER_SELFTRAIN is off - no router training tonight", flush=True)   # the window's report picks up NIGHT_JOB lines
        return 0
    up = [u for u in (BRAIN_UNIT, gw.KOKORO_UNIT, SIDECAR_UNIT) if unit_active(u)]
    if up:
        raise SystemExit(f"ABORT: {', '.join(up)} is running - --night-train runs only inside the night window's sleep "
                         "(it never stops a service itself; use --rehearse or a plain run by hand)")
    _lock = take_run_lock()  # noqa: F841 - held until exit
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    journal = {"stamp": stamp, "stage": "night_train", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    try:
        pend = load_pending()
        if pend:
            age_h = (time.time() - float(pend.get("created", 0))) / 3600.0
            if age_h < PENDING_MAX_AGE_H:
                log(f"a candidate from {pend.get('stamp')} is still waiting for its replay gate + ratchet ({age_h:.1f} h) - not training another")
                journal["outcome"] = "pending_unfinished"
                return 3
            log(f"the pending candidate {pend.get('stamp')} is {age_h:.0f} h old and never got through the replay gate: dropped")
            PENDING.unlink(missing_ok=True)
        try:
            candidate_path, rows, _meta = check_candidate(args)
            require_warm_start(True)
        except SystemExit as exc:               # no mined candidate / no warm-start lineage: not a failure of the night
            log(str(exc))
            journal["outcome"] = "nothing_to_train"
            return 3
        ok, why = cuda_visible()
        if not ok:
            log(f"no GPU training tonight: {why}")
            journal["outcome"] = "no_cuda"
            return 3
        avail = mem_available_mb()
        if avail < MIN_TRAIN_MEM_MB:
            log(f"MemAvailable {avail} MB < {MIN_TRAIN_MEM_MB} MB even inside the sleep - not training")
            journal["outcome"] = "no_memory"
            return 3
        # The same free-disk floor the manual preflight() holds, checked on the filesystem the trainer's checkpoints and the GGUF export
        # are written to (SELFTRAIN_DIR/work), BEFORE any of those large writes: a low-disk night is degraded, never a full filesystem.
        disk_at = next((p for p in (SELFTRAIN_DIR / "work", *(SELFTRAIN_DIR / "work").parents) if p.exists()), REPO)
        disk = free_disk_mb(disk_at)
        if disk < MIN_FREE_DISK_MB:
            log(f"only {disk} MB free disk at {disk_at} (< {MIN_FREE_DISK_MB} MB) - not training")
            journal["outcome"] = "no_disk"
            return 3
        budget = args.budget_s if args.budget_s else 40 * 60.0
        train_s = budget - NIGHT_AFTER_TRAIN_RESERVE_S
        if train_s < NIGHT_MIN_TRAIN_S:
            log(f"only {budget / 60:.0f} min handed to the stage; training needs {NIGHT_MIN_TRAIN_S / 60:.0f} + {NIGHT_AFTER_TRAIN_RESERVE_S / 60:.0f} min for export and scoring - not starting")
            journal["outcome"] = "no_time"
            return 3
        merged = build_training_set(candidate_path, stamp)
        run_dir = SELFTRAIN_DIR / "work" / f"run_{stamp}"
        log("=== NIGHT TRAIN (GPU, inside the sleep; nothing is stopped or started here) ===")
        mins = run_trainer(trainer_command("gpu", merged, run_dir), train_s)
        journal["train"] = {"device": "gpu", "run_dir": str(run_dir), "minutes": round(mins, 1), "in_window": True}
        merged_ckpt = run_dir / "merged"
        if not merged_ckpt.exists():
            raise SystemExit(f"ABORT: no merged checkpoint at {merged_ckpt}")
        candidate_gguf = export_gguf(merged_ckpt, stamp, journal)
        log("=== NIGHT SCORE (scratch sidecar; candidate and incumbent back to back on the same rig) ===")
        incumbent_scratch = run_eval(SERVED_GGUF, SCRATCH_PORT, RUNS_DIR / f"{stamp}-incumbent-scratch.json",
                                     launch=True, label="incumbent-scratch")
        candidate = run_eval(candidate_gguf, SCRATCH_PORT, RUNS_DIR / f"{stamp}-candidate.json",
                             launch=True, label="candidate")
        write_pending({"stamp": stamp, "created": time.time(), "attempts": 0,
                       "candidate_gguf": str(candidate_gguf), "candidate_dataset": candidate_path.name, "examples": len(rows),
                       "incumbent_sha256": sha256(SERVED_GGUF),
                       "incumbent_scratch": asdict(incumbent_scratch), "candidate": asdict(candidate)})
        journal["outcome"] = "pending"
        log(f"candidate {stamp} scored inside the sleep ({(time.time() - t0) / 60:.1f} min); the replay gate + ratchet run after the restore")
        return 0
    except SystemExit as exc:
        journal["outcome"] = "aborted"
        journal["error"] = str(exc)
        raise
    finally:
        journal["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        log(f"journal: {write_journal(journal)}")


def finish_pending(args) -> int:
    """AFTER the restore (brain + live router sidecar healthy): re-measure the incumbent LIVE, check the rig, run the voice replay gate on
    the CANDIDATE, apply the UNCHANGED ratchet (`decide_promotion`) and deploy on promote. Exit 0 = decided (promoted or rejected) or
    nothing pending; 3 = could not decide tonight (kept pending, or dropped as stale/inconclusive)."""
    if not scheduled_flag_on():
        return 0
    pend = load_pending()
    if not pend:
        log("no candidate is pending - nothing to finish")
        return 0
    _lock = take_run_lock()  # noqa: F841 - held until exit
    if DEPLOY_MARKER.exists():
        log("stale deploy marker found - a previous run was interrupted mid-deploy")
        if recover() != 0:
            raise SystemExit("ABORT: could not recover the sidecar from an interrupted deploy; refusing to promote on top of it")
    stamp = pend["stamp"]
    journal = {"stamp": stamp, "stage": "finish_pending", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    candidate_gguf = Path(pend["candidate_gguf"])
    try:
        ok, why = validate_gguf(candidate_gguf)
        if not ok:
            log(f"the pending candidate is not a usable GGUF ({why}): dropped")
            PENDING.unlink(missing_ok=True)
            journal["outcome"] = "dropped_invalid"
            return 3
        if not SERVED_GGUF.exists() or sha256(SERVED_GGUF) != pend.get("incumbent_sha256"):
            log("the served model changed since the candidate was scored (a promotion or rollback happened): the scoring is stale, dropped")
            PENDING.unlink(missing_ok=True)
            journal["outcome"] = "dropped_stale"
            return 3
        if not (unit_active(SIDECAR_UNIT) and http_ok(BRAIN_HEALTH)):
            log("the router sidecar or the brain is not healthy: cannot measure or replay - the candidate stays pending")
            journal["outcome"] = "kept_pending_unhealthy"
            return 3
        pend["attempts"] = int(pend.get("attempts", 0)) + 1
        write_pending(pend)
        incumbent = run_eval(SERVED_GGUF, LIVE_PORT, RUNS_DIR / f"{stamp}-incumbent.json", launch=False, label="incumbent")
        incumbent_scratch = EvalScore(**pend["incumbent_scratch"])
        candidate = EvalScore(**pend["candidate"])
        ok, why = check_measurement_validity(incumbent, incumbent_scratch)
        journal["measurement_validity"] = {"ok": ok, "reason": why, "incumbent_live": asdict(incumbent),
                                           "incumbent_scratch": asdict(incumbent_scratch)}
        if not ok:
            log(f"INCONCLUSIVE: {why}")
            journal["outcome"] = "inconclusive"
            if pend["attempts"] >= PENDING_MAX_ATTEMPTS:
                PENDING.unlink(missing_ok=True)
            return 3
        replay = replay_gate(journal, candidate_gguf=candidate_gguf)
        if not replay.ran:
            log(f"the replay gate did not run ({replay.detail}): the candidate stays pending (a skip is not a pass)")
            journal["outcome"] = "replay_did_not_run"
            if pend["attempts"] >= PENDING_MAX_ATTEMPTS:
                PENDING.unlink(missing_ok=True)
            return 3
        log("=== 5. RATCHET (candidate vs incumbent, same rig) ===")
        decision = decide_promotion(incumbent_scratch, candidate, replay)
        journal["ratchet"] = {"checks": decision.checks, "reasons": decision.reasons, "incumbent_live": asdict(incumbent),
                              "incumbent_scratch": asdict(incumbent_scratch), "candidate": asdict(candidate), "replay": asdict(replay)}
        for name, ok in decision.checks.items():
            log(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        for r in decision.reasons:
            log(f"  reason: {r}")
        rc = 0
        if not decision.promote:
            log("REJECTED - incumbent keeps serving. Candidate discarded.")
            journal["outcome"] = "rejected"
        else:
            try:
                rc = deploy(candidate_gguf, stamp, incumbent, journal)
                journal["outcome"] = "promoted" if rc == 0 else "rolled_back"
            except SystemExit as exc:
                # deploy() refuses BEFORE touching any file ("ABORT: refusing to deploy - ..."; e.g. the swap guard: policy not legacy, or the
                # served file is not the r2 lineage). That is "skipped: swap refused", not a failure of the night: the candidate is dropped
                # (it can never swap while the guard refuses) and the stage ends exit 3 (degraded, no --recover). Any other abort stays fatal.
                if not str(exc).startswith("ABORT: refusing to deploy"):
                    raise
                log(f"skipped: swap refused ({exc})")
                journal["outcome"] = "skipped_swap_refused"
                journal["swap_refused"] = str(exc)
                PENDING.unlink(missing_ok=True)
                return 3
        scoreboard_append({
            "stamp": stamp, "outcome": journal["outcome"], "examples": pend.get("examples"),
            "candidate_dataset": pend.get("candidate_dataset"),
            "incumbent_live_overall": incumbent.overall_pct, "incumbent_scratch_overall": incumbent_scratch.overall_pct,
            "candidate_overall": candidate.overall_pct, "delta_overall": round(candidate.overall_pct - incumbent_scratch.overall_pct, 1),
            "candidate_chat_fp": candidate.chat_fp_pct, "candidate_p50_ms": candidate.p50_ms,
            "replay_ran": replay.ran, "replay_passed": replay.passed, "checks": decision.checks, "in_night_window": True})
        PENDING.unlink(missing_ok=True)
        return rc
    except SystemExit as exc:
        journal["outcome"] = "aborted"
        journal["error"] = str(exc)
        raise
    finally:
        journal["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        log(f"journal: {write_journal(journal)}")


def take_run_lock(path: Path = RUN_LOCK):
    """One self-train run at a time (the weekly in-process job, a manual run and the night window's two halves are the same script). Returns the open fd."""
    import fcntl
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(f"ABORT: another router self-train run holds {path}")
    return fd


# ===========================================================================
# Stages
# ===========================================================================
def latest_candidate(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise SystemExit(f"ABORT: candidate dataset not found: {p}")
        return p
    cands = sorted(SELFTRAIN_DIR.glob("candidate_*.jsonl"))
    if not cands:
        raise SystemExit(
            f"ABORT: no candidate dataset in {SELFTRAIN_DIR} — the traffic-mining "
            "lane produces candidate_<UTCSTAMP>.jsonl. Nothing to train on.")
    return cands[-1]


def run_eval(gguf: Path, port: int, out: Path, launch: bool,
             label: str, corpus: Path | None = None) -> EvalScore:
    """Run the production-path eval against a sidecar serving `gguf` on `port`.

    The real prod router (`semantic_router.route_two_stage`) is pointed at the
    sidecar via ZOE_ROUTER_SIDECAR_URL, so this measures the model exactly as
    production would use it — while leaving the live :11436 sidecar alone.
    `corpus` swaps the frozen 81 cases for another cases file in the same
    shape (the struggle-fed retrain's held-out failures); default unchanged.
    """
    env = dict(os.environ)
    env["ZOE_ROUTER_SIDECAR_URL"] = f"http://127.0.0.1:{port}"
    env["ZOE_ROUTER_SIDECAR_PORT"] = str(port)
    env["GGUF_R2"] = str(gguf)
    cmd = [sys.executable, str(CAMPAIGN / "prod_path_eval.py"),
           "--out", str(out), "--no-assert"]
    if corpus is not None:
        cmd += ["--corpus", str(corpus)]
    if launch:
        cmd.append("--launch-sidecar")
    log(f"EVAL[{label}]: {gguf.name} on :{port}")
    # A result file from an EARLIER attempt (a candidate that stays pending is re-measured under the same `<stamp>-incumbent.json`) must never stand in for this
    # run: remove it first, then require a clean exit AND a file this run wrote. An evaluation that aborted (e.g. exit 2 at its memory floor) is an ABORT, not a score.
    out.unlink(missing_ok=True)
    proc = subprocess.run(cmd, cwd=str(REPO), env=env,
                          capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        raise SystemExit(
            f"ABORT: eval [{label}] produced no results (exit {proc.returncode}).\n"
            f"stdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-3000:]}")
    summary = json.loads(out.read_text())["summary"]
    score = EvalScore.from_summary(summary, source=label)
    log(f"EVAL[{label}]: overall {score.overall_pct}%  chat-FP {score.chat_fp_pct}%  "
        f"p50 {score.p50_ms}ms  (n={score.n})")
    return score


def check_candidate(args) -> tuple:
    """The candidate dataset + its held-out guard (recomputed against the frozen corpus). -> (path, rows, meta)."""
    candidate_path = latest_candidate(args.candidate)
    meta_path = candidate_path.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    if not meta_path.exists():
        raise SystemExit(
            f"ABORT: no {meta_path.name} beside the candidate — the held-out "
            "guard cannot be verified, so the candidate is not trainable.")

    rows = [json.loads(l) for l in candidate_path.read_text().splitlines() if l.strip()]
    if not rows:
        raise SystemExit(f"ABORT: candidate dataset {candidate_path} is empty")

    ok, reasons = check_heldout_guard(
        meta, [r.get("text", "") for r in rows], frozen_corpus_texts(FROZEN_CORPUS))
    if not ok:
        raise SystemExit("ABORT: held-out guard failed:\n  - " + "\n  - ".join(reasons))
    log(f"candidate: {candidate_path.name} ({len(rows)} examples) — "
        "held-out guard OK, no frozen-corpus leakage")
    return candidate_path, rows, meta


def require_warm_start(will_train: bool = True) -> None:
    if will_train and not WARM_START.exists():
        raise SystemExit(
            f"ABORT: warm-start checkpoint {WARM_START} is missing.\n"
            "The loop warm-starts from the PRODUCTION lineage; cold-starting "
            "from base would produce an unrelated model wearing the incumbent's "
            "name. It will NOT do that silently.\n"
            "NOTE: the merged HF checkpoint behind the live r2 GGUF was not "
            "preserved (a Q8_0 GGUF cannot be converted back into a trainable "
            "checkpoint). Re-establish the lineage once — retrain from "
            f"{BASE_HF} on the committed datasets, KEEP runs/<gen>/merged — then "
            "point ZOE_ROUTER_WARM_START at it. See "
            "docs/knowledge/router-selftrain-loop.md.")


def preflight(args, journal: dict, will_train: bool = True) -> tuple:
    log("=== 1. PRE-FLIGHT ===")
    candidate_path, rows, meta = check_candidate(args)
    require_warm_start(will_train)

    disk = free_disk_mb(SERVED_DIR if SERVED_DIR.exists() else REPO)
    if disk < MIN_FREE_DISK_MB:
        raise SystemExit(f"ABORT: only {disk} MB free disk (< {MIN_FREE_DISK_MB} MB)")

    # The eval harness enforces its own memory floor deep inside the run; check it
    # here so a tight box fails fast with an actionable message instead of dying
    # halfway through a stage.
    avail = mem_available_mb()
    if avail < MIN_EVAL_MEM_MB:
        raise SystemExit(
            f"ABORT: MemAvailable {avail} MB < {MIN_EVAL_MEM_MB} MB — the box is "
            "too tight to stand up a scratch sidecar and measure anything "
            "trustworthy. This loop is scheduled for a quiet window (default "
            "sat 01:00) for exactly this reason; re-run when the box is idle.")

    if not unit_active(SIDECAR_UNIT):
        raise SystemExit(
            f"ABORT: {SIDECAR_UNIT} is not active — there is no incumbent to "
            "measure, and this loop must never be the thing that starts one.")

    # Re-measure the incumbent LIVE. A stale results file may describe a model
    # that is no longer the one being served.
    incumbent = run_eval(SERVED_GGUF, LIVE_PORT,
                         RUNS_DIR / f"{journal['stamp']}-incumbent.json",
                         launch=False, label="incumbent")

    journal["preflight"] = {
        "candidate": str(candidate_path), "examples": len(rows),
        "meta": meta, "warm_start": str(WARM_START),
        "free_disk_mb": disk, "mem_available_mb": mem_available_mb(),
        "incumbent": asdict(incumbent),
    }
    return candidate_path, rows, incumbent


def build_training_set(candidate_path: Path, stamp: str) -> Path:
    """Existing training sets + the new candidate → one merged jsonl."""
    # train_misses.jsonl = hand-committed REAL misroutes (e.g. the Samantha-bar
    # S1 ask) — its own file because build_sibling_dataset.py regenerates
    # train_round2.jsonl and would silently drop them.
    sources = [FINETUNE / "data" / "train.jsonl",
               FINETUNE / "data" / "train_sibling.jsonl",
               FINETUNE / "data" / "train_round2.jsonl",
               FINETUNE / "data" / "train_misses.jsonl"]
    merged = SELFTRAIN_DIR / "work" / f"train_{stamp}.jsonl"
    merged.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with merged.open("w") as out:
        for src in sources + [candidate_path]:
            if not src.exists():
                log(f"  (skip missing training set {src.name})")
                continue
            for line in src.read_text().splitlines():
                if line.strip():
                    out.write(line + "\n")
                    n += 1
            log(f"  + {src.name}")
    log(f"merged training set: {merged.name} ({n} examples)")
    return merged


def _deprioritize() -> None:
    # first OOM-killed if the box gets tight — the live services matter
    # more than this training run, which can simply be re-run.
    with open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")


def trainer_command(device: str, merged: Path, run_dir: Path, max_steps: int | None = None) -> list:
    """The train_lora.py command line. GPU: batch 8 x accum 2 and --require-gpu (a silent CPU fallback with the brain
    stopped would be an hours-long outage). CPU: --cpu, the trainer's own defaults."""
    cmd = ["nice", "-n", "10", TRAIN_PYTHON, str(FINETUNE / "train_lora.py"), "--variant", "functok"]
    if device == "gpu":
        cmd += ["--require-gpu", "--batch", str(GPU_BATCH), "--accum", str(GPU_ACCUM)]
    else:
        cmd += ["--cpu"]
    cmd += ["--model-dir", str(WARM_START), "--data", str(merged), "--out", str(run_dir),
            "--epochs", str(args_epochs())]
    if max_steps:
        cmd += ["--max-steps", str(int(max_steps))]
    return cmd


def run_trainer(cmd: list, timeout_s: float | None = None) -> float:
    """Run the trainer; return minutes. A timeout kills it and aborts (the GPU window's `finally` then restores the brain)."""
    log("train: " + " ".join(cmd))
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), preexec_fn=_deprioritize, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise SystemExit("ABORT: training hit the voice-back deadline and was killed — the brain and speech are being "
                         "restored; nothing was exported or promoted")
    mins = (time.time() - t0) / 60
    if proc.returncode != 0:
        raise SystemExit(f"ABORT: training failed rc={proc.returncode}")
    log(f"training done in {mins:.1f} min")
    return mins


def cpu_fallback_refusal(clock: "gw.RunClock | None", now: datetime | None = None) -> str:
    """Why a CPU round must NOT start now, or ''. With a clock (a GPU run's deadline): it must finish, brain restored, before the clock's voice-back time. Without one, unattended
    (no terminal): it must not run into the night band (the same check main() makes for a plain CPU run). A run by hand with a terminal and no clock is the operator's call."""
    now = now or datetime.now()
    need = timedelta(hours=CPU_UNATTENDED_HOURS)
    if clock is not None:
        if now + need > clock.voice_back_by:
            return (f"a CPU round needs ~{CPU_UNATTENDED_HOURS} h and voice must be back by {clock.voice_back_by:%H:%M} "
                    f"({(clock.voice_back_by - now).total_seconds() / 3600:.1f} h left)")
        return ""
    if not sys.stdout.isatty():
        clash = gw.band_conflict(now, now + need)
        if clash:
            return f"unattended, {clash}"
    return ""


def train(merged: Path, stamp: str, journal: dict, *, device: str = "cpu",
          clock: "gw.RunClock | None" = None, max_steps: int | None = None,
          run_name: str | None = None, allow_cpu_fallback: bool = False) -> Path:
    log(f"=== 2. TRAIN ({device.upper()}) ===")
    run_dir = SELFTRAIN_DIR / "work" / (run_name or f"run_{stamp}")
    if device == "gpu":
        if clock is None:
            raise SystemExit("ABORT: internal error — a GPU run needs a clock (end-by / voice-back-by)")
        # Guards FIRST: they raise with nothing stopped. Locks next (a held lock refuses, nothing stopped).
        gw.check_guards(clock, log=log)
        try:
            with gw.HeldLocks():
                with gw.GpuWindow(marker=GPU_MARKER, log=log):
                    # the brain, speech and compaction are in place; whatever happens in here, __exit__ restores them
                    avail = mem_available_mb()
                    if avail < MIN_TRAIN_MEM_MB:
                        raise SystemExit(f"ABORT: MemAvailable {avail} MB < {MIN_TRAIN_MEM_MB} MB even with the brain and "
                                         "speech stopped — not starting a doomed training run")
                    budget = clock.train_budget_s(datetime.now())
                    if budget < 10 * 60:
                        raise SystemExit(f"ABORT: only {budget / 60:.0f} min left before voice must be back — not training")
                    mins = run_trainer(trainer_command("gpu", merged, run_dir, max_steps), budget)
            journal["train"] = {"device": "gpu", "run_dir": str(run_dir), "minutes": round(mins, 1),
                                "steps_cap": max_steps, "stopped_brain": True, "stopped_speech": True}
        except gw.WindowUnavailable as exc:
            # raised by __enter__ AFTER it restored everything it had stopped
            if not allow_cpu_fallback:
                raise SystemExit(f"ABORT: could not open the GPU window ({exc}); everything was restored")
            # The CPU round (CPU_UNATTENDED_HOURS) is checked AGAIN here against the SAME clock: the check in main() was made for a GPU job's two hours, not for ten of CPU.
            # A fallback that cannot finish before end-by (or, unattended, that runs into the night band) is refused: skipping a night's training beats a long CPU run.
            why = cpu_fallback_refusal(clock)
            if why:
                raise SystemExit(f"ABORT: could not open the GPU window ({exc}); everything was restored; the CPU fallback is refused: {why}")
            log(f"GPU window could not open ({exc}); everything restored — falling back to CPU")
            return train(merged, stamp, journal, device="cpu", clock=clock, max_steps=max_steps, run_name=run_name)
    else:
        brain_was_up = unit_active(BRAIN_UNIT)
        stopped_brain = False
        try:
            if mem_available_mb() < MIN_TRAIN_MEM_MB and brain_was_up:
                log(f"MemAvailable {mem_available_mb()} MB < {MIN_TRAIN_MEM_MB} MB — "
                    f"stopping {BRAIN_UNIT} for the training window")
                systemctl("stop", BRAIN_UNIT)
                stopped_brain = True
                time.sleep(3)
            avail = mem_available_mb()
            if avail < MIN_TRAIN_MEM_MB:
                raise SystemExit(
                    f"ABORT: MemAvailable {avail} MB < {MIN_TRAIN_MEM_MB} MB even "
                    "after freeing the brain — not starting a doomed training run")
            mins = run_trainer(trainer_command("cpu", merged, run_dir, max_steps),
                               clock.train_budget_s(datetime.now()) if clock is not None else None)       # a clock = a hard deadline (killed, brain restored by the finally below)
            journal["train"] = {"device": "cpu", "run_dir": str(run_dir), "minutes": round(mins, 1),
                                "stopped_brain": stopped_brain}
        finally:
            # NEVER leave the brain stopped.
            if stopped_brain:
                log(f"restoring {BRAIN_UNIT}")
                systemctl("start", BRAIN_UNIT, check=False)
                if wait_for(lambda: http_ok(BRAIN_HEALTH), timeout=180):
                    log("brain healthy again")
                else:
                    raise gw.RestoreFailed(f"ALARM: {BRAIN_UNIT} did not report healthy after the CPU training window — CHECK THE BOX")

    merged_ckpt = run_dir / "merged"
    if not merged_ckpt.exists():
        raise SystemExit(f"ABORT: no merged checkpoint at {merged_ckpt}")
    return merged_ckpt


_EPOCHS = 2.0


def args_epochs() -> float:
    return _EPOCHS


# The tokenizer files transformers re-serializes on save_pretrained break
# convert_hf_to_gguf (assert max token id < vocab_size). Copy the PRISTINE
# originals from the base model over the merged checkpoint before converting.
PRISTINE_TOKENIZER_FILES = (
    "tokenizer.json", "tokenizer.model", "tokenizer_config.json",
    "special_tokens_map.json", "added_tokens.json", "generation_config.json",
    "chat_template.jinja",
)


def export_gguf(merged_ckpt: Path, stamp: str, journal: dict,
                out: Path | None = None) -> Path:
    log("=== 3. EXPORT ===")
    for name in PRISTINE_TOKENIZER_FILES:
        src = BASE_HF / name
        if src.exists():
            shutil.copy2(src, merged_ckpt / name)
    log(f"restored pristine tokenizer files from {BASE_HF}")

    out = out or SELFTRAIN_DIR / "work" / f"candidate_{stamp}-Q8_0.gguf"
    out.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.setdefault("LLAMA_CPP", "/home/zoe/llama.cpp")
    proc = subprocess.run(
        ["bash", str(FINETUNE / "export_gguf.sh"), str(merged_ckpt), str(out)],
        cwd=str(REPO), env=env, capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        raise SystemExit(
            f"ABORT: GGUF export failed rc={proc.returncode}\n"
            f"{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    log(f"exported {out.name} ({out.stat().st_size // (1024*1024)} MB)")
    journal["export"] = {"gguf": str(out), "sha256": sha256(out)}
    return out


#: the replay gate's OWN results artifact. Never the shared voice-gate slot
#: (~/.cache/zoe/voice_regression_last.json): the deploy gate reads that one as
#: evidence for the code being deployed, and a replay of a CANDIDATE router is
#: evidence for nothing that is deployed (it would also bump the shared
#: non-pass streak and its owner alert on a model that was simply rejected).
REPLAY_RESULTS = SELFTRAIN_DIR / "replay" / "voice_regression_candidate.json"
REPLAY_TREND = SELFTRAIN_DIR / "replay" / "voice_regression_candidate_trend.jsonl"


def _start_scratch_sidecar(gguf: Path, port: int):
    """Serve `gguf` on the scratch port with the eval harness's own launcher
    (memory gate, port-free check, /props identity). Returns the Popen."""
    sys.path.insert(0, str(LABS / "two-stage-router-eval"))
    from run_two_stage import start_server  # noqa: E402 - lab helper, stdlib only
    return start_server(str(gguf), port)


def replay_gate(journal: dict, candidate_gguf: Path | None = None,
                results: Path | None = None, trend: Path | None = None) -> ReplayVerdict:
    """The voice replay gate — mandatory for anything on the voice path.

    The probe writes its results JSON on a real run and exits 0 on a SKIP, so a
    zero exit code alone does not prove it ran. We require a FRESH results file
    with samples in it; anything else is 'did not run' → no promotion.

    `candidate_gguf`: the replay must exercise the CANDIDATE, not the live
    sidecar. The replay harness routes through `semantic_router`, which reads
    `ZOE_ROUTER_SIDECAR_URL` (its `.env` loader only `setdefault`s), so the
    candidate is served on the scratch port for the length of the probe and the
    probe is pointed at it. Without this the gate replayed the INCUMBENT and
    passed any candidate. Results go to this loop's own artifact
    (REPLAY_RESULTS), never the shared voice-gate slot.
    """
    log("=== voice replay gate ===")
    if not http_ok(BRAIN_HEALTH):
        return ReplayVerdict(False, False,
                             "brain not healthy — replay cannot run")
    results = results or REPLAY_RESULTS
    trend = trend or REPLAY_TREND
    results.parent.mkdir(parents=True, exist_ok=True)
    before = results.stat().st_mtime if results.exists() else 0.0

    env = dict(os.environ)
    # The probe's artifact cleanup reads POSTGRES_URL from the environment; a
    # failed sweep is a warning-level non-zero exit, which would make this gate
    # permanently un-passable (⇒ nothing ever promotes). Load it from the live
    # service .env.
    env.setdefault("POSTGRES_URL", read_env_var(LIVE_SERVICE_DIR / ".env",
                                                "POSTGRES_URL") or "")
    cmd = ["flock", "/tmp/zoe-voice-harness.lock",
           sys.executable, str(REPO / "scripts" / "maintenance" / "voice_regression_probe.py"),
           "--service-dir", str(LIVE_SERVICE_DIR),
           "--results", str(results), "--trend", str(trend)]
    sidecar = None
    if candidate_gguf is not None:
        try:
            sidecar = _start_scratch_sidecar(candidate_gguf, SCRATCH_PORT)
        except (SystemExit, Exception) as exc:  # noqa: BLE001 - a replay that could not start is "did not run", never a pass
            return ReplayVerdict(False, False, f"candidate sidecar did not start: {exc}")
        env["ZOE_ROUTER_SIDECAR_URL"] = f"http://127.0.0.1:{SCRATCH_PORT}"
        log(f"replaying the CANDIDATE {candidate_gguf.name} on :{SCRATCH_PORT}")
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True,
                              text=True, timeout=3600)
    finally:
        if sidecar is not None:
            sidecar.kill()
            sidecar.wait()
    log((proc.stdout or "")[-2000:])
    if proc.returncode != 0 and proc.stderr:
        # never swallow the probe's stderr — a silent failure here reads as a
        # skip, and a skip must be diagnosable.
        log("probe stderr: " + proc.stderr[-1000:])

    fresh = results.exists() and results.stat().st_mtime > before
    if not fresh or "SKIP:" in (proc.stdout or ""):
        return ReplayVerdict(
            False, False,
            "probe skipped or failed to run (no fresh results file) — "
            "a skip is not a pass")
    payload = json.loads(results.read_text())
    summary = payload.get("summary", {})
    if not summary.get("n_samples"):
        return ReplayVerdict(False, False, "probe replayed 0 samples")
    passed = proc.returncode == 0
    journal["replay"] = {"returncode": proc.returncode, "summary": summary,
                         "status": payload.get("status"),
                         "candidate": str(candidate_gguf) if candidate_gguf else None}
    return ReplayVerdict(
        True, passed,
        f"n={summary.get('n_samples')} ok_rate={summary.get('ok_rate')} rc={proc.returncode}")


def validate_gguf(path: Path) -> tuple:
    """Is this plausibly a real router model? (ok, reason)

    Cheap structural check, deliberately paranoid — it guards the one write this
    loop makes to a live production path.
    """
    if not path.exists():
        return False, f"{path} does not exist"
    size = path.stat().st_size
    if size < MIN_GGUF_BYTES:
        return False, (f"{path.name} is {size} bytes — far below the {MIN_GGUF_BYTES} "
                       "byte floor for this model. Refusing to serve a truncated or "
                       "placeholder file.")
    try:
        with path.open("rb") as f:
            magic = f.read(4)
    except OSError as e:
        return False, f"cannot read {path}: {e}"
    if magic != GGUF_MAGIC:
        return False, f"{path.name} is not a GGUF (magic {magic!r})"
    return True, ""


def validate_lkg(lkg: Path) -> tuple:
    """A last-known-good must be a real GGUF that WE archived. (ok, reason)

    The containment check matters: the recovery marker is read off disk and could
    be stale, hand-edited, or written by a different checkout. Restoring from an
    arbitrary path is how a stray file ends up being served as the router.
    """
    try:
        resolved = lkg.resolve()
        archive = ARCHIVE_DIR.resolve()
    except OSError as e:
        return False, f"cannot resolve {lkg}: {e}"
    if not str(resolved).startswith(str(archive) + os.sep):
        return False, (f"last-known-good {resolved} is not inside the archive dir "
                       f"{archive} — refusing to restore from an arbitrary path")
    return validate_gguf(resolved)


def restart_and_verify_sidecar(expect: Path) -> bool:
    """Restart the sidecar unit and prove it is serving exactly `expect`."""
    systemctl("restart", SIDECAR_UNIT, check=False)
    if not wait_for(lambda: http_ok(f"http://127.0.0.1:{LIVE_PORT}/health"),
                    timeout=120):
        log("sidecar did not come back healthy")
        return False
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{LIVE_PORT}/props", timeout=10) as r:
            served = json.load(r).get("model_path", "")
    except OSError as e:
        log(f"cannot read /props: {e}")
        return False
    if Path(served).resolve() != SERVED_GGUF.resolve():
        log(f"sidecar serves {served!r}, expected {SERVED_GGUF}")
        return False
    if sha256(SERVED_GGUF) != sha256(expect):
        log("served file is not byte-identical to the intended model")
        return False
    return True


def restore_lkg(lkg: Path) -> bool:
    """Put the last-known-good GGUF back and restart onto it.

    The FILE is restored before the restart, so even an interrupt during the
    restart leaves the good model on disk for the next start (or for --recover).
    """
    ok, why = validate_lkg(lkg)
    if not ok:
        log(f"REFUSING to restore: {why}")
        log("OPERATOR ACTION REQUIRED — the sidecar was NOT modified.")
        return False
    tmp = SERVED_GGUF.with_suffix(".rollback.tmp")
    shutil.copy2(lkg, tmp)
    os.replace(tmp, SERVED_GGUF)  # atomic
    ok = restart_and_verify_sidecar(lkg)
    if ok:
        # Clear the marker ONLY once the rollback is verified. If the restart did
        # not come back healthy on the last-known-good, the sidecar is still in a
        # bad state — and this marker is the only durable record that lets a later
        # `--recover` retry the restore. Deleting it here would strand production.
        DEPLOY_MARKER.unlink(missing_ok=True)
    else:
        log("rollback did not verify — KEEPING the deploy marker so --recover can "
            "retry the restore.")
    return ok


def recover() -> int:
    """Idempotent crash recovery — safe to run at any time, even with nothing broken.

    The scheduler kills a timed-out run with SIGKILL, which no in-process handler
    can catch. If that lands after the served model file was swapped but before
    the new model passed its live checks, the sidecar is left serving an
    UNVERIFIED model. The on-disk DEPLOY_MARKER is what survives to say so.

    This: (1) makes sure the brain is up, and (2) if a deploy was in flight,
    restores the last-known-good GGUF and restarts the sidecar onto it.
    """
    log("=== RECOVER ===")
    rc = 0
    # A GPU window left open by a killed run: brain AND speech were stopped. Restore in the measured order
    # (stop speech, compact, brain, THEN speech) - but never under a run that is still alive and holding the lock.
    if GPU_MARKER.exists():
        try:
            fd = take_run_lock()
        except SystemExit:
            log("a GPU window marker exists but another run holds the run lock - leaving the window to that run")
            return 1
        try:
            log("a GPU training window was left open - restoring the brain and speech from its marker")
            if not gw.recover_from_marker(GPU_MARKER, log=log):
                log("OPERATOR ACTION REQUIRED: the brain/speech restore from the GPU window marker did not verify")
                rc = 1
        finally:
            os.close(fd)
    if not http_ok(BRAIN_HEALTH):
        log(f"brain not healthy — starting {BRAIN_UNIT}")
        systemctl("start", BRAIN_UNIT, check=False)
        if wait_for(lambda: http_ok(BRAIN_HEALTH), timeout=180):
            log("brain restored")
        else:
            log(f"OPERATOR ACTION REQUIRED: {BRAIN_UNIT} did not come back healthy")
            rc = 1

    if not DEPLOY_MARKER.exists():
        log("no deploy was in flight — sidecar model untouched, nothing to undo")
        return rc

    marker = json.loads(DEPLOY_MARKER.read_text())
    lkg = Path(marker["last_known_good"])
    log(f"INTERRUPTED DEPLOY detected (run {marker.get('stamp')}) — the sidecar may "
        f"be serving an UNVERIFIED model. Restoring {lkg.name}")

    # The marker is untrusted input: it is read off disk and may be stale, from a
    # different checkout, or point at a file that is no longer a model. Validate
    # BEFORE copying anything onto the live served path.
    marker_served = marker.get("served")
    if marker_served and Path(marker_served).resolve() != SERVED_GGUF.resolve():
        log(f"REFUSING to recover: marker targets {marker_served}, but this loop "
            f"serves {SERVED_GGUF}. Stale or foreign marker — the sidecar was NOT "
            "modified. Remove the marker by hand if it is junk.")
        return 1
    ok, why = validate_lkg(lkg)
    if not ok:
        log(f"OPERATOR ACTION REQUIRED: cannot auto-restore — {why}")
        return 1
    if restore_lkg(lkg):
        log("RECOVERED — last-known-good restored and verified live.")
        return rc
    log("OPERATOR ACTION REQUIRED: restore of last-known-good did not verify.")
    return 1


_POLICY_KEY = "ZOE_ROUTER_POLICY"
_ZOE_DATA_UNIT = "zoe-data.service"


def _systemctl_show(prop: str) -> str | None:
    try:
        # through systemctl(): a scheduled run has no login session, and without its XDG_RUNTIME_DIR the query fails and the
        # guard would refuse every swap, legacy included
        r = systemctl("show", _ZOE_DATA_UNIT, "-p", prop, "--value", check=False, timeout=10)
        out = getattr(r, "stdout", None)
        return out if getattr(r, "returncode", None) == 0 and isinstance(out, str) else None
    except Exception:  # noqa: BLE001 - NEVER raises: any failure is "unreadable", which the guard refuses on
        return None


def _read_environ(pid: int) -> bytes:
    return Path(f"/proc/{pid}/environ").read_bytes()


def _policy_in(assignments) -> str:
    """The router policy a list of KEY=VALUE strings leaves in force (last wins;
    absent = the code default, legacy). Only the two policy words ever leave here."""
    val = "legacy"
    for a in assignments:
        k, sep, v = a.partition("=")
        if sep and k.strip() == _POLICY_KEY:
            val = v.strip().strip('"').strip("'").strip().lower() or "legacy"
    return "legacy" if val == "legacy" else "not-legacy"


def zoe_data_policy() -> dict:
    """ZOE_ROUTER_POLICY as zoe-data REALLY has it, per source ("legacy" | "not-legacy"
    | None = unreadable). Not this process's own environment, which can differ:
      running  /proc/<MainPID>/environ of the running zoe-data (what it decides with)
      unit     the unit's Environment= then its EnvironmentFile list in systemd's own
               order, later files winning (the switch-on file is a drop-in's; what a
               restart would load). The value itself is never logged."""
    out: dict = {"running": None, "unit": None}
    pid = (_systemctl_show("MainPID") or "").strip()
    if pid.isdigit() and int(pid) > 0:
        try:
            raw = _read_environ(int(pid))
            out["running"] = _policy_in(x.decode("utf-8", "replace") for x in raw.split(b"\0"))
        except OSError:
            pass
    env, files = _systemctl_show("Environment"), _systemctl_show("EnvironmentFiles")
    if env is not None and files is not None:
        try:
            assigns = env.split()
            for line in files.splitlines():
                path = line.split(" (", 1)[0].strip()
                if not path:
                    continue
                f = Path(path)
                if f.exists():
                    assigns += [x.strip() for x in f.read_text(errors="replace").splitlines()
                                if x.strip() and not x.lstrip().startswith("#")]
                elif "ignore_errors=yes" not in line:
                    raise OSError(f"environment file {f.name} missing")
            out["unit"] = _policy_in(assigns)
        except OSError:
            pass
    return out


def swap_refusal() -> str | None:
    """Why this loop must NOT swap the served stage-2 model, or None.

    It trains, evaluates and swaps the r2 lineage (21 routing tokens, the r2
    file name) under the legacy decision policy. Under ZOE_ROUTER_POLICY=agree the
    sidecar must serve the gen3-r5 GGUF (25 tools + chat), and a swap would put a
    21-token model under the agree grammar (docs/knowledge/router-promotion-2026-12.md).
    So: refuse unless zoe-data's policy is legacy AND the sidecar serves SERVED_GGUF.
    The policy is read where zoe-data gets it (zoe_data_policy), never from this
    process's environment; unreadable everywhere, or sources that disagree, refuse."""
    src = {k: v for k, v in zoe_data_policy().items() if v is not None}
    if not src:
        return f"cannot read {_POLICY_KEY} for zoe-data (no running process, no unit environment)"
    if len(set(src.values())) > 1:
        return (f"{_POLICY_KEY} differs between the running zoe-data and its unit environment "
                "(a change pending a restart) — not swapping")
    if set(src.values()) != {"legacy"}:
        return f"zoe-data's {_POLICY_KEY} is not legacy — self-train only promotes the r2 lineage under legacy"
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{LIVE_PORT}/props", timeout=10) as r:
            served = json.load(r).get("model_path", "")
    except (OSError, ValueError) as exc:
        return f"cannot read the sidecar /props ({exc}) — the served lineage is unknown"
    if not served or Path(served).resolve() != SERVED_GGUF.resolve():
        return (f"the sidecar serves {Path(served).name or '?'!r}, not the r2-lineage file "
                f"{SERVED_GGUF.name} this loop swaps")
    return None


def deploy(candidate_gguf: Path, stamp: str, baseline_live: EvalScore,
           journal: dict) -> int:
    """Swap the served model file, restart, verify, re-eval live. Rollback on any failure."""
    log("=== 6. DEPLOY ===")
    # Before ANY file is touched: this loop may only swap the r2 lineage under legacy.
    why = swap_refusal()
    if why:
        log(f"REFUSED swap: {why}")
        journal["deploy"] = {"promoted": False, "rolled_back": False, "refused": why}
        raise SystemExit(f"ABORT: refusing to deploy — {why}")
    # Never write anything but a real model onto the live served path.
    ok, why = validate_gguf(candidate_gguf)
    if not ok:
        raise SystemExit(f"ABORT: refusing to deploy — {why}")

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    lkg = ARCHIVE_DIR / f"lkg_{stamp}_{SERVED_GGUF.name}"
    shutil.copy2(SERVED_GGUF, lkg)  # copy, never move — LKG must always exist
    ok, why = validate_gguf(lkg)
    if not ok:  # a bad archive is a rollback we could never perform
        raise SystemExit(f"ABORT: archived last-known-good is unusable — {why}")
    log(f"archived last-known-good → {lkg.name}")

    def _restart_and_verify(expect: Path) -> bool:
        return restart_and_verify_sidecar(expect)

    def _rollback(why: str) -> int:
        log(f"!!! POST-DEPLOY FAILURE: {why}")
        log("!!! AUTO-ROLLBACK to last-known-good")
        ok = restore_lkg(lkg)
        journal["deploy"] = {"promoted": False, "rolled_back": True,
                             "rollback_verified": ok, "reason": why,
                             "last_known_good": str(lkg)}
        if ok:
            log("ROLLBACK OK — incumbent restored and verified. Candidate DISCARDED.")
        else:
            log("ROLLBACK FAILED TO VERIFY — SIDECAR MAY BE DEGRADED. OPERATOR NEEDED.")
        return 1

    # Record the intent BEFORE touching the served file. If we are SIGKILLed
    # between here and a verified promotion, this marker is the only evidence the
    # sidecar may be serving an unverified model — `--recover` reads it and undoes
    # the swap. (The scheduler's timeout kill is a SIGKILL; no handler survives it.)
    DEPLOY_MARKER.write_text(json.dumps({
        "stamp": stamp, "last_known_good": str(lkg),
        "served": str(SERVED_GGUF), "candidate": str(candidate_gguf),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }, indent=1))

    tmp = SERVED_GGUF.with_suffix(".new.tmp")
    shutil.copy2(candidate_gguf, tmp)
    os.replace(tmp, SERVED_GGUF)  # atomic swap of the served file
    log(f"swapped served model ← {candidate_gguf.name}")

    # ---- CROSSED THE RUBICON ------------------------------------------------
    # The served file is now the candidate. From here EVERY exit path must end
    # with either a verified promotion or a rollback — including SIGTERM (the
    # scheduler's timeout kill, which our own handler turns into SystemExit) and
    # KeyboardInterrupt. Without this, an interrupt during restart/verify or the
    # post-deploy eval would unwind straight past _rollback() and leave the
    # sidecar serving a model that never passed its live checks. Hence
    # BaseException, not Exception.
    try:
        if not _restart_and_verify(candidate_gguf):
            return _rollback("sidecar health/identity check failed after restart")

        post = run_eval(SERVED_GGUF, LIVE_PORT,
                        RUNS_DIR / f"{stamp}-post-deploy.json",
                        launch=False, label="post-deploy-live")
        verdict = decide_rollback(post, baseline_live)
        if not verdict.promote:
            return _rollback("; ".join(verdict.reasons))
    except BaseException as exc:
        _rollback(f"interrupted or errored mid-deploy ({exc!r}) — the sidecar must "
                  "never be left serving an unverified model")
        raise

    PROVENANCE.write_text(json.dumps({
        "promoted_at": stamp, "gguf_sha256": sha256(SERVED_GGUF),
        "source_gguf": str(candidate_gguf),
        "scores": {"incumbent_live_before": asdict(baseline_live),
                   "post_deploy_live": asdict(post)},
        "last_known_good": str(lkg),
    }, indent=1))
    # verified live — the swap is complete, so the interrupted-deploy marker goes
    DEPLOY_MARKER.unlink(missing_ok=True)
    journal["deploy"] = {"promoted": True, "rolled_back": False,
                         "post_deploy": asdict(post),
                         "last_known_good": str(lkg)}
    log(f"PROMOTED — live sidecar confirmed at {post.overall_pct}% "
        f"(chat-FP {post.chat_fp_pct}%, p50 {post.p50_ms}ms)")
    prune_archive()
    return 0


def prune_archive() -> None:
    """Keep the most recent ARCHIVE_KEEP last-known-good GGUFs. Never zero."""
    lkgs = sorted(ARCHIVE_DIR.glob("lkg_*.gguf"), key=lambda p: p.stat().st_mtime)
    for old in lkgs[:-max(ARCHIVE_KEEP, 1)]:
        log(f"pruning old archive {old.name}")
        old.unlink()


def scoreboard_append(row: dict) -> None:
    SCOREBOARD.parent.mkdir(parents=True, exist_ok=True)
    with SCOREBOARD.open("a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def write_journal(journal: dict) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    p = RUNS_DIR / f"{journal['stamp']}.json"
    p.write_text(json.dumps(journal, indent=1, default=str))
    return p


# ===========================================================================
def _install_signal_handlers() -> None:
    """Make SIGTERM unwind the stack so the brain-restore `finally` actually runs.

    Python's default SIGTERM disposition terminates the process WITHOUT running
    `finally` blocks. The scheduled job SIGTERMs this script on timeout — so
    without this, a timeout during a training window (when llama-server has been
    stopped) would leave the brain DOWN. Raising SystemExit instead lets train()'s
    `finally` restore it. (SIGKILL cannot be caught; the scheduler has its own
    belt-and-braces restore for that case.)
    """
    def _bail(signum, _frame):
        raise SystemExit(f"ABORT: received signal {signum} — unwinding so the "
                         "brain and sidecar are restored")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _bail)


def main() -> int:
    global _EPOCHS
    _install_signal_handlers()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--candidate", help="candidate dataset (default: newest)")
    ap.add_argument("--dry-run", action="store_true",
                    help="train + eval, report the ratchet verdict, NEVER promote")
    ap.add_argument("--epochs", type=float, default=2.0)
    ap.add_argument("--skip-train", metavar="GGUF",
                    help="evaluate an already-exported candidate GGUF (debug)")
    ap.add_argument("--recover-if-marked", action="store_true",
                    help="the night unit's ExecStopPost net: run --recover ONLY when a deploy or GPU-window marker is on disk "
                         "(a stage was cut off mid-swap / mid-window); otherwise exit 0 at once, touching nothing (self-train off = no work)")
    ap.add_argument("--armed", action="store_true",
                    help="exit 0 when ZOE_ROUTER_SELFTRAIN is on, 10 when it is off - the night window asks this BEFORE it unloads "
                         "the 12B for the router stage (the script stays the one reader of its own flag)")
    ap.add_argument("--recover", action="store_true",
                    help="idempotent crash recovery: ensure the brain is up and, if a "
                         "deploy was interrupted, restore the last-known-good GGUF")
    ap.add_argument("--device", choices=DEVICES,
                    default=os.environ.get("ROUTER_TRAIN_DEVICE", "auto"),
                    help="training device: auto = the graphics processor when usable (CUDA visible, passwordless sudo "
                         "for compaction) else CPU; gpu = GPU or abort; cpu = CPU only")
    ap.add_argument("--night-train", action="store_true",
                    help="the night window's INSIDE-THE-SLEEP stage (run by night_window.py, never by hand): GPU train + export + "
                         "offline scoring of candidate and incumbent on one scratch rig -> pending.json. Stops/starts nothing "
                         "(the window owns the box), promotes nothing. A no-op unless ZOE_ROUTER_SELFTRAIN is on")
    ap.add_argument("--finish-pending", action="store_true",
                    help="the night window's AFTER-THE-RESTORE step: live incumbent re-measure, replay gate on the candidate, "
                         "the unchanged ratchet, deploy on promote. A no-op unless ZOE_ROUTER_SELFTRAIN is on and a candidate is pending")
    ap.add_argument("--budget-s", type=float, default=None,
                    help="with --night-train: the wall-clock seconds this stage may use (the window passes what is left before the restore)")
    ap.add_argument("--rehearse", action="store_true",
                    help="daytime rehearsal: guards -> stop -> compact -> a few training steps on the GPU -> restore. "
                         "No export, no eval, no promotion, no scoreboard row")
    args = ap.parse_args()
    _EPOCHS = args.epochs

    if args.armed:
        return 0 if scheduled_flag_on() else 10
    if args.recover_if_marked:
        if not (DEPLOY_MARKER.exists() or GPU_MARKER.exists()):
            return 0                              # nothing was in flight: no brain check, no unit touched
        return recover()
    if args.recover:
        return recover()

    # --force-promote is deliberately NOT implemented. The ratchet is the entire
    # safety story of this loop; a bypass flag would quietly delete it.
    if any(a.startswith("--force") for a in sys.argv[1:]):
        raise SystemExit(
            "There is no force/override flag. A candidate that cannot pass the "
            "ratchet is not safe to serve — fix the model, not the gate.")

    if args.night_train or args.finish_pending:
        if args.skip_train or args.rehearse or args.dry_run or (args.night_train and args.finish_pending):
            raise SystemExit("ABORT: --night-train / --finish-pending are the night window's stages; they combine with nothing else")
        return night_train(args) if args.night_train else finish_pending(args)
    if args.skip_train and args.rehearse:
        raise SystemExit("ABORT: --skip-train is a manual debug mode; it cannot be combined with --rehearse")

    # one run at a time, held for the whole process (released when it exits)
    _run_lock_fd = take_run_lock()  # noqa: F841 - kept open on purpose

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    journal = {"stamp": stamp, "dry_run": args.dry_run or args.rehearse, "rehearse": args.rehearse,
               "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    log(f"router self-train run {stamp}{' (DRY RUN — will not promote)' if args.dry_run else ''}"
        f"{' (REHEARSAL — trains a few steps, promotes nothing)' if args.rehearse else ''}")

    # A GPU window left open by a killed run means the brain / speech may still be down:
    # restore them before anything else (this process holds the run lock, so no run is alive).
    if GPU_MARKER.exists():
        log("stale GPU window marker found — a previous run was killed while the brain/speech were stopped")
        if not gw.recover_from_marker(GPU_MARKER, log=log):
            raise gw.RestoreFailed("ALARM: could not restore the brain/speech left stopped by a previous run — "
                                   "OPERATOR ACTION REQUIRED (see the restore command in the log above)")

    device, device_why = choose_device("gpu" if args.rehearse else args.device)
    log(f"training device: {device} ({device_why})")
    clock = None
    if device == "gpu":
        planned = REHEARSE_PLANNED_MIN if args.rehearse else GPU_PLANNED_MIN
        margin = REHEARSE_VOICE_MARGIN_MIN if args.rehearse else VOICE_MARGIN_MIN
        clock = gw.plan_clock(datetime.now(), end_by=None, planned_min=planned, voice_margin_min=margin)
        log(f"clock: end-by {clock.end_by:%H:%M}, brain+speech back by {clock.voice_back_by:%H:%M}")
        gw.check_guards(clock, log=log)      # refuse NOW, before the incumbent re-measure - nothing is stopped by this
    elif not args.skip_train and not sys.stdout.isatty():
        # An UNATTENDED CPU run (zoe-data's weekly in-process job, whose Sat 01:00 slot now sits beside the night window) is ~10 h of
        # CPU: it must not start where it would run into the 01:50-05:00 night band. A run by hand (a terminal) is unaffected.
        clash = gw.band_conflict(datetime.now(), datetime.now() + timedelta(hours=CPU_UNATTENDED_HOURS))
        if clash:
            raise SystemExit(f"ABORT: an unattended CPU training run ({CPU_UNATTENDED_HOURS} h) is refused: {clash}. "
                             "The night window trains the router on the GPU (--post-jobs router_train); run this by hand to override the hour")

    if args.rehearse:
        return rehearse(args, journal, stamp, clock)

    # A marker left behind means a previous run was killed mid-deploy and the
    # sidecar may be serving an unverified model. Heal that before measuring
    # anything — otherwise this run would "re-measure the incumbent" against a
    # model that was never promoted.
    if DEPLOY_MARKER.exists():
        log("stale deploy marker found — a previous run was interrupted mid-deploy")
        if recover() != 0:
            raise SystemExit(
                "ABORT: could not recover the sidecar from an interrupted deploy. "
                "Refusing to train or promote on top of an unverified model.")

    rc = 0
    try:
        candidate_path, rows, incumbent = preflight(
            args, journal, will_train=not args.skip_train)

        if args.skip_train:
            candidate_gguf = Path(args.skip_train)
            log(f"=== 2-3. TRAIN/EXPORT skipped — using {candidate_gguf}")
        else:
            merged = build_training_set(candidate_path, stamp)
            merged_ckpt = train(merged, stamp, journal, device=device, clock=clock,
                                allow_cpu_fallback=(args.device == "auto"))
            require_before_end_by(clock, "export")
            candidate_gguf = export_gguf(merged_ckpt, stamp, journal)

        require_before_end_by(clock, "eval")
        log("=== 4. EVAL (scratch sidecar — live :11436 untouched) ===")
        # Both models are measured on the SAME scratch rig, back to back, one
        # sidecar at a time. Comparing a candidate measured on scratch against an
        # incumbent measured live would inject ~16 points of rig noise into a
        # ratchet whose job is to detect much smaller real differences.
        incumbent_scratch = run_eval(SERVED_GGUF, SCRATCH_PORT,
                                     RUNS_DIR / f"{stamp}-incumbent-scratch.json",
                                     launch=True, label="incumbent-scratch")
        ok, why = check_measurement_validity(incumbent, incumbent_scratch)
        journal["measurement_validity"] = {
            "ok": ok, "reason": why,
            "incumbent_live": asdict(incumbent),
            "incumbent_scratch": asdict(incumbent_scratch)}
        if not ok:
            raise SystemExit(f"ABORT (inconclusive): {why}")

        candidate = run_eval(candidate_gguf, SCRATCH_PORT,
                             RUNS_DIR / f"{stamp}-candidate.json",
                             launch=True, label="candidate")

        require_before_end_by(clock, "replay")
        replay = replay_gate(journal, candidate_gguf=candidate_gguf)

        log("=== 5. RATCHET (candidate vs incumbent, same rig) ===")
        decision = decide_promotion(incumbent_scratch, candidate, replay)
        journal["ratchet"] = {"checks": decision.checks,
                              "reasons": decision.reasons,
                              "incumbent_live": asdict(incumbent),
                              "incumbent_scratch": asdict(incumbent_scratch),
                              "candidate": asdict(candidate),
                              "replay": asdict(replay)}
        for name, ok in decision.checks.items():
            log(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        for r in decision.reasons:
            log(f"  reason: {r}")

        if args.dry_run:
            log(f"DRY RUN — ratchet says {'PROMOTE' if decision.promote else 'REJECT'}; "
                "promoting nothing.")
            journal["outcome"] = "dry_run_promote" if decision.promote else "dry_run_reject"
        elif not decision.promote:
            log("REJECTED — incumbent keeps serving. Candidate discarded.")
            journal["outcome"] = "rejected"
        else:
            # post-deploy is judged against the incumbent's own LIVE score — the
            # model this one replaced, measured on the same (live) rig.
            require_before_end_by(clock, "deploy")   # never START a deploy past the cap (a started one is never interrupted)
            rc = deploy(candidate_gguf, stamp, incumbent, journal)
            journal["outcome"] = "promoted" if rc == 0 else "rolled_back"

        scoreboard_append({
            "stamp": stamp, "outcome": journal["outcome"],
            "examples": len(rows), "candidate_dataset": candidate_path.name,
            "incumbent_live_overall": incumbent.overall_pct,
            "incumbent_scratch_overall": incumbent_scratch.overall_pct,
            "candidate_overall": candidate.overall_pct,
            "delta_overall": round(candidate.overall_pct - incumbent_scratch.overall_pct, 1),
            "candidate_chat_fp": candidate.chat_fp_pct,
            "candidate_p50_ms": candidate.p50_ms,
            "replay_ran": replay.ran, "replay_passed": replay.passed,
            "checks": decision.checks,
        })
    except SystemExit as e:
        journal["outcome"] = "aborted"
        journal["error"] = str(e)
        write_journal(journal)
        raise
    finally:
        journal["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        p = write_journal(journal)
        log(f"journal: {p}")

    return rc


if __name__ == "__main__":
    sys.exit(main())
