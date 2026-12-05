#!/usr/bin/env python3
"""Voice replay-gate heartbeat check — the deploy-path assertion.

"A gate that can silently not-run is not a gate." The voice replay gate
(scripts/maintenance/voice_regression_probe.py) writes a durable result artifact
on EVERY run (pass/fail/skip/error). This checker is the cheap counterpart the
deploy path invokes: before a change that touches the VOICE RUNTIME PATH is
allowed to go live, it asserts that a FRESH, PASSING gate artifact exists — the
same shape as the router self-train ratchet's `replay_gate_passed` check (a skip
is NOT a pass; an absent artifact is NOT a pass).

This checker NEVER runs the heavy Kokoro/replay harness itself (two ~2.3 GB
loads would OOM the box). It only reads the artifact the gate produced. If that
artifact is missing, stale, from a different baseline, or status != "pass", it
fails LOUDLY (non-zero exit + a clear message) so a voice-path deploy cannot
proceed on an unproven voice path.

PR-TIME wiring (.github/workflows/voice-gate.yml — the INFORMATIONAL
`voice-gate` check, fail-closed but NOT branch-protected): the same assertion
runs BEFORE merge, not only at deploy, so a voice-path PR that would be refused
by the deploy gate is visible up front rather than after the merge. The PR lane
splits into two calls: `--scope-only` classifies the PR diff on a hosted runner
(exits 0 once its verdict is published to $GITHUB_OUTPUT — see Exit codes
below), and only a VOICE verdict escalates to `--require` on the self-hosted
Jetson, where the artifact actually lives. Enforcement remains the deploy-side
check below — the PR-time one informs, it does not block.

Deploy wiring: BOTH deploy paths call this with the incoming git range, between
the fetch and the tree-advance — the manual scripts/maintenance/deploy_live.sh
AND the continuous-deploy runner (.github/workflows/deploy.yml), which is how
changes actually reach the box. If that range changes no voice-path files the
check is a no-op pass (so ordinary non-voice deploys are frictionless). When it
does, both pass `--expect-tree-of <target>`: the artifact must be evidence for
the TREE about to go live, not merely fresh and passing (incident 2026-09-28 —
see tree_matches()). A block
on the CD path is fail-closed and keeps blocking until the probe is re-run; the
unwedge procedure is in docs/knowledge/merge-and-deploy.md. See
docs/knowledge/voice-pipeline.md for the artifact contract.

EVIDENCE REUSE (`--allow-reuse`, 2026-11-11): all three consumers — the PR gate, the
deploy gate and the voice lander's re-arm — may accept a passing artifact for commit P at
a later commit H when the TREE diff P -> H touches nothing voice-relevant (a WIDER set than
VOICE_PATH_PATTERNS: see reusable_evidence / reuse_relevance). The strict binding is
always tried first; reuse runs offline over local git objects only, and anything it
cannot establish refuses (re-probe).

Exit codes: 0 = allowed (fresh pass, or no voice-path change); 1 = blocked.
`--scope-only` is mostly the exception: it classifies and exits 0 regardless of
the verdict (VOICE or CLEAR) — EXCEPT when it cannot publish that verdict to
$GITHUB_OUTPUT, which fails the job (exit 1) rather than let the classification
vanish and be read downstream as 'non-voice'.

Examples:
    # deploy path: gate only if the incoming diff touches the voice runtime, and
    # then only on an artifact for the tree being deployed
    voice_gate_check.py --repo /home/zoe/assistant --diff "$prev..$target" \
        --expect-tree-of "$target"
    # PR path, step 1: classify only (never blocks, never reads the artifact)
    voice_gate_check.py --scope-only --diff origin/main...HEAD
    # force the assertion regardless of any diff
    voice_gate_check.py --require
    # PR gate / lander: evidence for this head, or reused from an ancestor probe
    voice_gate_check.py --require --expect-revision "$head" --allow-reuse
"""
from __future__ import annotations

import argparse
import calendar
import fnmatch
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_RESULTS = Path.home() / ".cache" / "zoe" / "voice_regression_last.json"
DEFAULT_BASELINE = Path.home() / ".cache" / "zoe" / "voice_regression_baseline.json"
# The voice RUNTIME path (STT / brain / TTS) whose changes MUST be replay-gated
# before deploy — mirrors the mandate in the root AGENTS.md / CLAUDE.md. Matched
# with fnmatch against repo-relative paths; override via ZOE_VOICE_GATE_PATHS
# (a ':'-separated glob list).
#
# TWO LISTS, ONE UNION (2026-11-11, owner decision: every services/zoe-data change minus its
# tests gets a voice replay before merge). VOICE_PATH_NARROW_PATTERNS is the curated set the
# gate used to be, each entry with its own reasoning below; VOICE_PATH_WIDE_PATTERNS adds the
# rest of the replay probe's measured import closure. VOICE_PATH_PATTERNS is their union and is
# what the PR gate, deploy gate and lander classify with. Greptile eligibility
# (.github/workflows/greptile-gate.yml) mirrors ONLY the NARROW list: it is billed per review
# and the owner wants it for big or load-bearing work, so widening the replay gate must not
# widen it. Drift-pinned by tests/unit/test_greptile_gate_workflow.py.
VOICE_PATH_NARROW_PATTERNS = (
    "services/zoe-data/routers/voice_tts.py",
    "services/zoe-data/zoe_core_client.py",
    "services/zoe-data/fast_tiers.py",
    # W11 expressive delivery: the mapper decides per-reply TTS speed and the
    # waterfall applies it — both change what Zoe SOUNDS like. Codex P1 on
    # #1579: a deploy touching only these bypassed the gate entirely, and that
    # PR was itself such a deploy.
    "services/zoe-data/voice_delivery.py",
    "services/zoe-data/tts_waterfall.py",
    # zoe-data's dependency manifest pins the STT/TTS/router stack (moonshine-voice,
    # edge-tts, fastembed, numpy) the voice path loads. A dep bump — even a pin change
    # with no code diff — can change what the voice path RUNS, so gate the manifest too.
    # (Retiring the in-process ONNX TTS dep from it should have been replay-gated by
    # the manifest itself, not only by the *kokoro* code globs.)
    "services/zoe-data/requirements.txt",
    # ...and its Python 3.12 sibling (B0.7), which is the INSTALLER of the venv
    # rather than a description of it, plus the script that decides what else goes
    # in (Resemblyzer's --no-deps phase). Both are the base-ref classifier's to
    # know BEFORE the venv becomes the service interpreter (Codex P1, #1706).
    "services/zoe-data/requirements-py312.txt",
    "scripts/setup/build_py312_venv.sh",
    # The interpreter ladder decides WHICH Python/chromadb stack produces replay
    # evidence (B0.8: a 0.6.3 client on the 1.x palace had recall silently off
    # inside every replay), and the nightly unit is where that ladder is applied
    # on a timer. A change to either can switch the evidence back to a recall-off
    # stack with no code diff elsewhere, so both are voice path (Codex P2, #1811).
    "scripts/lib/service_python.py",
    "scripts/setup/systemd/zoe-voice-regression.service",
    # ...and the AUTHORITY the ladder executes to learn what zoe-data runs on
    # (systemd ExecStart parsing). A change to its parsing or output alone can
    # move the evidence to another interpreter (Codex P2 round 3, #1811).
    "scripts/deploy/zoe_data_python.sh",
    "*kokoro*",
    "*moonshine*",
    # THE LIVE ROUTER'S MODEL ARTIFACTS — the stage-1 checkpoint of the two-stage
    # router (docs/CANONICAL.md `stage1_artifact`, live behind ZOE_ROUTER_HEAD=
    # active). `router_head_mlp.joblib` produces the top-3 domain shortlist and
    # the chat gate that decide which tool a voice turn fires; swapping the file
    # silently re-routes every turn with no code diff at all, which is quieter
    # than any logic edit — nothing raises, nothing logs, every health check
    # stays green.
    #
    # RESOLVES the gap this comment used to record as open. That note claimed
    # the checkpoint was already covered by router_selftrain.py's
    # `replay_gate_passed` ratchet. It is NOT, and the claim was never true:
    # router_selftrain.py contains no reference to a head, an MLP, or a .joblib
    # anywhere in its 1099 lines. It retrains and promotes the STAGE-2
    # FunctionGemma GGUF only, writing it to SERVED_GGUF under
    # ~/models/functiongemma-router/ with its provenance.json beside it — both
    # OUTSIDE the repo (its docstring: "The loop's ONLY production mutation is
    # swapping the sidecar's model file and restarting that one unit"). No
    # automated path exists by which a stage-1 head reaches git, so EVERY commit
    # to this directory is a hand-commit, and the ratchet was covering none of
    # them. `git log -- services/zoe-data/models/` = 2 commits ever (#1318,
    # #1322), both hand-committed feature PRs.
    #
    # That also disposes of the cost objection. There are no ratchet promotion
    # commits here to double-gate; the marginal cost is one replay per
    # hand-commit at a historical rate of two in the repo's lifetime — cheaper
    # than any other entry in this tuple. And if stage-1 promotion is ever
    # automated, it stays cheap: the ratchet's own replay_gate() already runs
    # voice_regression_probe.py and reads the SAME
    # ~/.cache/zoe/voice_regression_last.json this checker reads, so one run
    # satisfies both gates.
    #
    # A provenance-manifest CI check was the alternative and was rejected on the
    # evidence: there is no repo-visible promotion provenance to key on, and any
    # manifest a hand-commit writes beside the model is written by the same hand
    # — a claim that can be forged without running anything. This gates on the
    # revision-bound probe artifact instead, which cannot be produced without
    # actually replaying Jason's corpus on the Jetson.
    #
    # A DIRECTORY glob, not two literal paths, and deliberately so: the failure
    # being fixed is "a tracked artifact on the live router path was never in
    # this list", which two literals would simply repeat for the next head added
    # here. This is the live service's model directory — it holds runtime heads
    # and nothing else (the offline TRAINING copies live in
    # labs/setfit-router/artifacts/ and stay ungated). Anything dropped in here
    # is model material and gates by default. router_head_logreg.joblib is
    # covered by the same glob on purpose: it is loaded into the live
    # zoe-data process on every non-`off` mode (semantic_router.py
    # _ensure_head_loaded; since 2026-09-27 as its numpy export
    # router_head_logreg.npz/.json, same directory, same glob) and
    # is one flag value (ZOE_ROUTER_HEAD=shadow) from being the head whose
    # predictions are logged and then mined into the ratchet's training
    # candidates — preventive for the same reason services/zoe-core/package.json
    # below is, at one commit's worth of historical cost.
    "services/zoe-data/models/*",
    # The replay harness's sample SELECTION decides which corpus recordings
    # every gate verdict is scored on — a change here changes what a green
    # `status: pass` MEANS while every downstream check stays green, the same
    # quieter-than-any-logic-edit argument as models/* above. Concrete incident
    # (#1648): `_select` sorted by filename (HHMMSS, time-of-day, no date), so
    # "--last 20" replayed a fixed mostly-2026-06-20 slice with ZERO overlap
    # with the true newest 20, undetected for weeks. Honest counter-argument,
    # recorded: gating the harness on its own artifact is circular — a broken
    # _select cannot be caught by a probe that uses _select. What the gate buys
    # is forced RE-MEASUREMENT whenever selection semantics change; correctness
    # itself is guarded by tests/unit/test_replay_sample_selection.py.
    "services/zoe-data/tests/replay_samples.py",
    # The brain's serving config IS the voice path: flash-attn, KV format and
    # slot layout all change generation behaviour. Greptile P1 on #1494 — a
    # deploy touching this unit previously bypassed the gate entirely.
    "scripts/setup/systemd/llama-server.service",
    # zoe-core's dependency manifest pins the Pi build that zoe_core_client.py (already
    # gated above) spawns as the brain, loading the four zoe-core extensions. The CLIENT
    # was gated while the manifest that decides what it RUNS was not — so a deploy
    # carrying only a Pi bump took the no-op pass. Codex P1 on #1593. The lane is dormant
    # today (ZOE_BRAIN_BACKEND=flue, zoe-core has no node_modules), so this is preventive:
    # it matters the moment the backend is flipped back, and by then the bump would
    # already be merged and never replayed. The lockfile is the OTHER half of that
    # manifest and is what `npm ci` actually installs: a Pi or transitive-dep bump can
    # be regenerated into package-lock.json WITHOUT touching package.json, so gating
    # only the manifest left that path open. Both must be gated. Codex P1 on #1602 (the
    # PR that committed the lockfile for exactly this determinism).
    "services/zoe-core/package.json",
    "services/zoe-core/package-lock.json",
    # THE LIVE BRAIN LANE. zoe-core above is the DORMANT fallback; the brain that
    # actually answers voice turns is the Flue sidecar (ZOE_BRAIN_BACKEND=flue),
    # supervised by flue-zoe-brain-2x.service and reached from zoe-data through
    # zoe_flue_client.py. The gate matched the fallback and not the live lane, so
    # a change to the brain that is ACTUALLY SPEAKING took the no-op pass at PR
    # time AND at deploy — the deploy gate calls this same module, so it inherited
    # the identical blind spot.
    #
    # Repointed 1.x → 2.x on the brain retirement (the 1.x `labs/flue-zoe-brain/`
    # sidecar on :3578 was stopped+disabled and its source removed; the Flue 2.x
    # port `labs/flue-zoe-brain-2x/` on :3579 is the sole live brain, matching the
    # deploy.yml BRAIN job retargeted in #1675). The 2.x port was DELIBERATELY
    # ABSENT here while it was an unmerged parallel port — it is the served lane
    # now, so it is gated here, exactly as the "gate it THEN" note intended.
    #
    # Only the DEPLOYED inputs are listed: src/ (compiled into dist/server.mjs by
    # the Vite build), the manifest + lockfile `npm ci` installs, and the two
    # build configs that decide what gets emitted. test/ and parity/ are NOT gated
    # on purpose — they never reach the running sidecar, and gating them would
    # force a 20-sample Kokoro replay for a test-only or docs-only diff. Same for
    # README/LANDING/.env.example.
    "labs/flue-zoe-brain-2x/src/*",
    "labs/flue-zoe-brain-2x/package.json",
    "labs/flue-zoe-brain-2x/package-lock.json",
    "labs/flue-zoe-brain-2x/flue.config.ts",
    "labs/flue-zoe-brain-2x/tsconfig.json",
    "labs/flue-zoe-brain-2x/vite.config.ts",
    #
    # The unit is the sidecar's serving config (ExecStart, EnvironmentFile, port)
    # exactly as llama-server.service is for the model server, gated above for
    # the same reason.
    "scripts/setup/systemd/flue-zoe-brain-2x.service",
    # The prod client for that lane (streaming, seam recall, timeouts) and the
    # dispatcher that CHOOSES the lane — a change to either alters what a voice
    # turn gets answered by, and neither matched any glob above.
    "services/zoe-data/zoe_flue_client.py",
    "services/zoe-data/brain_dispatch.py",
    # What that client and the sidecar put IN FRONT of the brain: the for-prompt
    # packet composer + the user-model endpoint (routers/memories.py), the portrait
    # and user-model block (user_portrait.py), and the recall/continuity trigger
    # predicates (memory_gate.py). They shape every voice recall block.
    "services/zoe-data/routers/memories.py",
    "services/zoe-data/user_portrait.py",
    "services/zoe-data/memory_gate.py",
    # THE TWO-STAGE ROUTER — its serving UNIT *and* the code that makes the
    # routing decision. docs/CANONICAL.md lists the two-stage router as a LIVE
    # tool-router FRONT on the voice path (ZOE_ROUTER_HEAD=active), and
    # semantic_router.route() is Tier-1 for every voice turn — called straight
    # from routers/voice_tts.py and fast_tiers.py, both gated above. Three files,
    # two distinct reasons, and BOTH are needed: the unit is the serving config
    # (which GGUF is loaded, --ctx-size, --parallel, and its memory caps),
    # exactly the llama-server.service / flue-zoe-brain-2x.service case; the two
    # modules are the logic that decides WHICH TOOL a voice turn fires. Gating
    # either alone leaves the other able to change routing behaviour and take the
    # no-op pass. (The stage-1 CHECKPOINT those modules load is the third leg,
    # gated by the services/zoe-data/models/* glob above.)
    #
    # Gated because the regression is SILENT BY CONSTRUCTION at both ends,
    # verified in code rather than assumed:
    #   - router_two_stage.decide() wraps its whole body in `except Exception`
    #     and returns None (router_two_stage.py:291-294) — a logger.warning is
    #     the only trace.
    #   - the caller keeps the WEAKER similarity route on None:
    #     semantic_router._two_stage_active() swallows to None (:465-472) and
    #     route() applies the decision only `if decision is not None` (:546-566,
    #     whose own comment reads "decision None -> similarity behavior
    #     unchanged (brain-safe)").
    # That covers the ERROR path, which is what a swapped-out or slow sidecar
    # produces: the 1.5s timeout elapses, decide() returns None, and the turn is
    # routed by the weaker path having burned the whole budget. A non-error logic
    # edit is quieter still: remap DOMAIN_TOOLS, move the chat gate, or reword a
    # ROUTES example and the router simply returns a DIFFERENT tool. Nothing
    # raises, nothing logs a regression, every health check stays green. Only a
    # said-vs-did replay against the real-voice corpus sees any of it.
    #
    # The cost objection does not survive the log: these are the LOWEST-churn
    # files in the gated set (measured on main 2026-08-03 — router_two_stage.py
    # 2 commits ever, semantic_router.py 5, against 110 for the already-gated
    # routers/voice_tts.py), so this buys the coverage for a handful of replay
    # runs a year.
    #
    # Their ci_safe suites do NOT substitute. test_router_two_stage.py (24) and
    # test_router_head_shadow.py (19) are MECHANISM tests against monkeypatched
    # heads and sidecars — parse, gate arithmetic, fallback plumbing, log shape.
    # They pin that the wiring works and are blind to routing QUALITY, which is
    # exactly what a DOMAIN_TOOLS / ROUTES / threshold edit changes.
    # Nor does the corpus eval, and least of all for semantic_router:
    # labs/router-90-campaign/prod_path_eval.py drives the frozen 81-case corpus
    # through route_two_stage(), which embeds and calls router_two_stage.decide()
    # DIRECTLY — it never executes route()'s similarity matrix, its threshold, or
    # the two-stage/similarity merge. Its pytest wrapper
    # (tests/integration/test_router_prod_path.py) is opt-in behind
    # ZOE_ROUTER_PROD_PATH_EVAL=1 and integration-marked, so it runs in no default
    # lane. Neither module has a cheaper check that would catch this class.
    #
    # NOT gated, and kept out by using literal module paths rather than a
    # `*router*` wildcard (and one literal unit path rather than
    # `scripts/setup/systemd/*`): the co-located tests, the labs/ eval + training
    # harnesses, and the offline scoring/self-train scripts under
    # scripts/maintenance/. None runs inside a voice turn, so gating them would
    # charge a 20-sample Kokoro replay for a diff that cannot change what Zoe
    # says.
    #
    # RESIDUAL on the UNIT entry, stated so nobody reads more into a green gate
    # than it says — and identical for every serving unit already gated here.
    # The probe measures the LIVE stack (voice_regression_probe.py ->
    # scripts/perf/measure_voice.py against the running services); it never runs
    # `systemctl`, so a unit-only diff yields an artifact whose turns were served
    # by the OLD ExecStart, and router_two_stage.sidecar_url() still reaches the
    # already-running sidecar on 127.0.0.1:11436. This tuple is a FORCING
    # FUNCTION, not an isolation harness: it makes a unit change carry a fresh,
    # head-bound said-vs-did run instead of taking the no-op pass, exactly the
    # bargain already accepted for llama-server.service (Greptile P1 on #1494)
    # and flue-zoe-brain-2x.service. Dropping the entry because that evidence is
    # indirect would restore the blind spot those two closed, which is strictly
    # worse; the unit's own ExecStart/caps are verified at DEPLOY, when it is
    # actually installed and the sidecar restarted. Codex P1 on #1621.
    #
    # A PATTERN CANNOT GATE THE PR THAT ADDS IT — do not claim otherwise when
    # extending this tuple. voice-gate.yml triggers on `pull_request_target` and
    # every checkout pins `base.sha` (deliberately: the PR is untrusted data and
    # must not author its own verdict), so the classifier running against a PR is
    # ALWAYS the BASE ref's copy of this file. New entries here do not exist for
    # that run and the PR is classified without them. Measured on PR #1620, whose
    # own head added the three patterns below: run 30804036970 reported
    # scope=non-voice, replay-evidence=SKIPPED. The coverage starts working for
    # the NEXT PR, once these are on main — so a change to a newly-gated file must
    # land in a SEPARATE, later PR to actually be gated.
    #
    # AND THE SAME IS TRUE AT DEPLOY, which is the half that actually blocks —
    # merged-first is NOT sufficient, DEPLOYED-first is. deploy.yml runs
    # `scripts/maintenance/voice_gate_check.py --diff prev..target` from the LIVE
    # checkout at $prev, i.e. the currently DEPLOYED copy of this file, before the
    # `git reset --hard $target` (deploy.yml:121-138; deliberate — same trust model
    # as pull_request_target, and blocking before the reset is what lets a retry
    # re-evaluate the same change). So new entries are not in force for the deploy
    # that CARRIES them. If a change to a newly-gated file merges while this commit
    # is still un-deployed — the deploy queue is serialized but each run fetches
    # main at ITS start, and the memory-headroom gate can hold a run for ~9min —
    # one run's prev..target spans BOTH commits and the OLD checker classifies it,
    # taking the no-op pass. Codex P1 on #1621. The operational rule: land a tuple
    # extension, WAIT FOR ITS DEPLOY TO GO GREEN (the live tree must be reset past
    # it), and only then merge the change it is meant to gate.
    "scripts/setup/systemd/functiongemma-router.service",
    "services/zoe-data/router_two_stage.py",
    "services/zoe-data/semantic_router.py",
    # The stage-1 heads' INFERENCE (numpy replay of sklearn predict_proba). An
    # edit here re-scores every turn exactly like swapping a models/* artifact.
    # Per the base-ref rule above it gates the NEXT PR that touches it; the PR
    # adding it is gated anyway by semantic_router.py + models/*.
    "services/zoe-data/router_heads_numpy.py",
    # THE LIVEKIT / WebRTC INGEST LANE — and the ONLY entries in this tuple the
    # replay corpus cannot exercise AT ALL. Read the evidence statement below
    # before you read a green gate on one of these as verification.
    #
    # Why they are voice-path, verified live rather than assumed:
    #   - ZOE_LK_USE_AIORTC=1 is set in the live zoe-data process env (and in
    #     services/zoe-data/.env). The code default is 0, so this is a deliberate
    #     override: livekit_aiortc.py is the SELECTED production WebRTC backend on
    #     this box, not a fallback.
    #   - routers/voice_livekit.py is registered UNCONDITIONALLY (main.py:2213-2219,
    #     guarded only against import failure) and owns the whole WebRTC turn: the
    #     energy VAD, Silero barge-in, Smart Turn endpointing, PCM->WAV assembly and
    #     the STT/brain/TTS pipeline call.
    #   - The lane is on-demand (ZOE_LIVEKIT_ONDEMAND=true): the container starts on
    #     /api/voice/livekit-token — the panel's "Talk" button, touch/home.html:4152 —
    #     and is reaped after 300s idle. Real session 2026-07-30 (docker inspect).
    #   - services/livekit/config.yaml is that container's serving config (port 7880,
    #     the 50000-50200 RTC range, rtc/logging), mounted read-only by
    #     docker-compose.yml. It carries NO credential since #1644 — the key pair
    #     arrives as LIVEKIT_KEYS, interpolated by compose from the untracked
    #     repo-root .env, and tests/unit/test_livekit_config_no_secrets.py keeps it
    #     that way. Still voice-path: it is what the serving container reads.
    #     Same class as llama-server.service / flue-zoe-brain-2x.service / the
    #     functiongemma-router unit, all gated above for the same reason.
    # PR #1636 (MERGED) is the demonstration: ~25-33% of EVERY frame on this path
    # was FFmpeg plane padding carrying stale PCM from earlier frames (silent input
    # emitted near-full-scale audio), feeding garbage to the VAD and to Moonshine.
    # It tripped no gate whatsoever, at PR time or at deploy.
    #
    # ===================== WHAT THE ARTIFACT DOES *NOT* PROVE ==================
    # THE REPLAY CORPUS DOES NOT TRAVERSE THIS CODE. ~/.zoe-voice-samples is
    # replayed through POST /api/voice/transcribe (the HTTP lane); the probe chain
    # voice_regression_probe.py -> scripts/perf/measure_voice.py ->
    # services/zoe-data/tests/replay_samples.py contains ZERO references to
    # livekit/webrtc/aiortc, and the always-on Pi daemon never touches this lane
    # either. So for a diff touching ONLY the files in this block, a fresh passing
    # artifact certifies HTTP-corpus-path non-regression and the live service's
    # import health — and says NOTHING about the code that changed.
    #
    # That is a WEAKER residual than the serving-unit entries above (where the
    # probe at least drives the same brain the unit configures), and it is stated
    # in full rather than papered over: a check nobody can trust is worse than no
    # check, because a green one gets believed.
    #
    # WHAT ACTUALLY VERIFIES THESE FILES: their deterministic ci_safe suites, which
    # run in `validate` — the REQUIRED, locally-runnable, blocking gate — not this
    # advisory/deploy one. As of #1636/#1652 that is, all `ci_safe` and all in the
    # required lane: test_livekit_audio_frame_bytes.py (ingest FIDELITY — a whole
    # utterance through _AudioStream; its negative control is what caught the
    # padding bug), test_livekit_vad_segmentation.py (what the agent DOES with the
    # stream), test_livekit_media_authz.py + test_voice_livekit_session_harness.py
    # (the HTTP media endpoints, both sides), test_livekit_failure_paths.py,
    # test_livekit_stream_tts.py, test_voice_livekit_{fast_tier,health,lifecycle,
    # ondemand}.py.
    #   ACCURACY NOTE, because this list is exactly the kind that rots into a lie:
    #   test_livekit_aiortc_tasks.py is NOT in that set. It carries no `ci_safe`
    #   marker, so it runs only in the Jetson full-directory lane, never in
    #   `validate`. Verified by grep on this commit, not assumed.
    #   Related trap, fixed in #1636 and worth knowing here: the fidelity suite
    #   `importorskip`s av/aiortc at module scope, so before that PR installed those
    #   wheels it SKIPPED in the required lane and read green while proving nothing.
    #   test_livekit_ci_dep_guard.py now fails the lane if they go missing again.
    # When you change a file in this block, the test you add there is the
    # verification; the replay run is the forcing function that makes you look.
    #
    # Why gate them anyway, rather than leave the hole: this tuple is a FORCING
    # FUNCTION, not an isolation harness — the bargain already accepted for every
    # serving unit here. Ungated, a change to the selected WebRTC backend reaches
    # the box with nobody looking at all, which is how #1636's bug lived from
    # 2026-05-18 to 2026-08-04. Gated, it cannot deploy without a human producing
    # fresh head-bound evidence and reading this paragraph about what that evidence
    # covers. The cost is measured, not guessed: livekit_aiortc.py has 3 commits
    # EVER (last 2026-06-28) and routers/voice_livekit.py 15 (last 2026-07-21),
    # against 111 for the already-gated routers/voice_tts.py — a handful of replay
    # runs a year, on the same order as the router modules added in #1621 (2 and 5).
    #
    # THE REAL FIX IS A LIVEKIT-LANE PROBE, and it is DEFERRED because it is a
    # project, not an omission. End-to-end it needs the LiveKit server container up
    # (7880 + the UDP range), a synthetic WebRTC PUBLISHER pushing corpus WAVs as an
    # Opus track, token minting, the agent loop attached, and the whole
    # Moonshine+brain+Kokoro stack — a second ~2.3 GB load under
    # flock /tmp/zoe-voice-harness.lock on a box where two Kokoro loads OOM.
    #   UPDATE: the SMALL piece of it has SHIPPED, and not as a probe stage. #1636's
    #   test_livekit_audio_frame_bytes.py feeds corpus WAVs (plus a deterministic
    #   speech-shaped synthetic, so CI runs it too) straight into _AudioStream and
    #   asserts the emitted PCM — envelope correlation, duration, and a silent tail
    #   — with `_drain_padded` reproducing the pre-fix read as a permanent negative
    #   control. It needs no server, no GPU and no flock, so it lives in `validate`
    #   where it BLOCKS, which is stronger than any advisory artifact. What remains
    #   deferred is only the end-to-end WebRTC leg (publisher + container + live
    #   stack); the ingest arithmetic is now covered deterministically.
    #
    # DELIBERATELY ABSENT — the browser side, all of it. The vendored publisher
    # services/zoe-ui/dist/lib/livekit/livekit-client.umd.min.js, and equally the
    # pages that drive it: services/zoe-ui/dist/voice.html,
    # services/zoe-ui/dist/touch/voice.html, services/zoe-ui/dist/js/auth.js
    # (#1652 changed all three). They run in the PANEL'S BROWSER, not on the Jetson,
    # so a deploy gate on the box governs nothing about them and no probe on the box
    # could exercise them. Their verification is the node harness
    # services/zoe-ui/dist/test_voice_livekit_session.js, run in `validate` by
    # test_voice_livekit_session_harness.py — which since #1652 composes the REAL
    # js/auth.js fetch interceptor under the real page helper, because a harness
    # that stubs the innermost layer is blind to every wrapper above it. Also
    # absent, same rule as everywhere else in this tuple: the co-located tests.
    "services/zoe-data/livekit_aiortc.py",
    "services/zoe-data/routers/voice_livekit.py",
    "services/livekit/config.yaml",
    # THE VAD + END-OF-TURN MODULES that routers/voice_livekit.py (gated above)
    # imports on every frame: voice_vad.py (Silero speech probability — drives
    # IDLE->LISTENING and barge-in) and voice_turn.py (Smart Turn end-of-turn
    # scorer, consulted at the silence window). Both degrade SILENTLY by design
    # (a load failure returns None and the caller falls back to RMS / fixed
    # silence), so a regression here raises nothing and logs one warning.
    #
    # EVIDENCE, stated per file because they differ:
    #   - voice_vad.py IS exercised by the artifact: the probe's VAD stage imports
    #     the service's own voice_vad.py from --service-dir and runs the real model
    #     over the newest corpus clips, failing below a 60% speech-detection floor
    #     (`vad` block, checked in vad_block_ok() below). A green artifact certifies
    #     it — the first entry from the frame-loop family that it does certify.
    #   - voice_turn.py is NOT exercised by any probe stage. For it the gate is a
    #     forcing function only, the same bargain as the ingest entries above.
    #     Its verification is services/zoe-data/tests/test_voice_turn.py, which is
    #     NOT ci_safe (it importorskips numpy, absent on hosted runners) and so
    #     runs only in the Jetson full-directory lane — verified by grep, not
    #     assumed. Same for test_voice_barge_in.py's real-model VAD tests.
    #
    # THE MODEL FILE ITSELF CANNOT BE GATED HERE, and this is the incident class
    # that motivated the entries: on 2026-09-26 /home/zoe/models/silero_vad.onnx
    # was replaced with a Silero v6.2.1 export that loaded cleanly and scored
    # ~0.001 on real speech (0/12 clips vs 12/12), so barge-in / idle listening
    # were off for a day with every gate green. The model lives OUTSIDE git — no
    # diff can ever show a swap, so no pattern here can see one. What catches it
    # is the probe's VAD stage on its NIGHTLY run (a failed stage turns the run —
    # even a memory-skip run — to status "fail", and records the model md5 in the
    # artifact), plus the host-only real-model test in test_voice_barge_in.py.
    # The model PATH handling lives in voice_vad.py (_model_path /
    # ZOE_SILERO_VAD_MODEL), covered by its literal; `*silero*` catches any
    # tracked file that fetches, pins or points at the model (none today — a
    # preventive glob, same shape as *kokoro* / *moonshine*).
    #
    # STAGED ROLLOUT (see "A PATTERN CANNOT GATE THE PR THAT ADDS IT" above):
    # these entries do not gate the PR that adds them, nor the deploy that carries
    # them. Land this, wait for its deploy to go green, and only then merge a
    # change to voice_vad.py / voice_turn.py expecting it to be gated.
    "services/zoe-data/voice_vad.py",
    "services/zoe-data/voice_turn.py",
    "*silero*",
    # THE REPLAY'S OWN DECISION PATH THAT WAS NOT HERE (deep dive 2, T-3, 2026-10-19).
    # By static import closure, 202 of the 214 zoe-data modules the replay reaches were
    # out of scope; these five are the ones a voice turn runs on EVERY utterance:
    #   - intent_router.py: Tier-0 keyword intents (detect_intent), imported by the
    #     replay itself and by fast_tiers; a pattern edit re-routes turns silently.
    #   - stt_snap.py: snaps the transcript to known names/items before routing.
    #   - memory_service.py: the recall the brain turn is built on (load_for_prompt).
    #   - auth.py + panel_principal.py: WHO a voice turn is (server-decided identity,
    #     #2097) and therefore whose lists / memory / calendar it touches.
    # Evidence, stated: the replay exercises intent_router / stt_snap / memory_service
    # directly; it replays as a fixed member id, so for auth.py / panel_principal.py a
    # green artifact certifies the turn path still runs, not identity decisions (those
    # are verified by test_voice_path_identity.py in `validate`). The same
    # forcing-function bargain as the serving units above.
    "services/zoe-data/intent_router.py",
    "services/zoe-data/stt_snap.py",
    "services/zoe-data/memory_service.py",
    "services/zoe-data/auth.py",
    "services/zoe-data/panel_principal.py",
    # THE INSTRUMENT ITSELF: what `status: pass` MEANS is decided by the probe's
    # comparison, the per-clip checks and measure_voice's aggregation (the argument
    # made for replay_samples.py above). Gating them forces a fresh measurement when
    # the judge changes; their correctness is pinned by the ci_safe suites
    # (test_voice_probe_*.py, test_voice_regression_probe_scoring.py) and by the
    # probe's --self-test, which must go red on injected faults.
    "scripts/maintenance/voice_regression_probe.py",
    "scripts/maintenance/voice_clip_checks.py",
    "scripts/perf/measure_voice.py",
)
# THE REST OF THE REPLAY'S IMPORT CLOSURE. Measured 2026-11-11 (static AST closure of the
# probe chain, 449 files incl. path-loads) the narrow list matched 28 of them; this
# covers the remaining ones, pinned at ZERO ungated by
# tests/unit/test_voice_evidence_reuse_closure.py (a new import out of the probe's roots turns
# the required `validate` lane red until it is gated here).
VOICE_PATH_WIDE_PATTERNS = (
    # the whole voice service: 438 of its 551 non-test modules are in the closure and the
    # runtime data it reads (lexicons_data/, voice_phrases.json, models/, ...) is invisible to
    # an AST walk, so the only defensible boundary is the service tree. Its tests/ and its
    # *.md docs are carved out in touched_voice_files (WIDE_NOT_FOR below).
    "services/zoe-data/*",
    # loaded by FILE PATH from the closure, or sys.path'd helpers of the probe chain
    "scripts/lib/service_dir.py",
    "scripts/maintenance/harness_quiet.py",
    "scripts/maintenance/zoe_crash_loop_watch.py",
    "scripts/night/jobs/glinerel_worker.py",
    "scripts/perf/measure_cold_first_turn.py",
    "scripts/setup/zoe_speaker_resnet34.py",
    # self_model.py (every voice turn) reads the flag inventory this generator rebuilds, and
    # zoe_core_client.py reads the persona file on every brain turn
    "tools/audit/flag_inventory.py",
    "services/zoe-core/SOUL.md",
    # THE PANEL PROGRAMS (owner, 2026-11-15: "panel programs should be tested"). Before this, a
    # change to the panel's own voice daemon was not voice scope, so the docs chain could merge it
    # on CI alone (#2495 nearly shipped a barge-in NameError that way). They now land through the
    # voice lander like the server side, and the panel deploy itself is DRY_RUN first
    # (docs/knowledge/merge-and-deploy.md "Landing a panel-program PR"). The set is what
    # scripts/setup/panel_care.py ships (SHIPPED_FILES) plus the reflex module and the panel unit/installers.
    "scripts/setup/zoe_voice_*.py",
    "scripts/setup/zoe_enroll_flow.py",
    "scripts/setup/zoe-voice.service",
    "scripts/setup/panel_care.py",
    "scripts/setup/pi_voice_daemon_install.sh",
    "scripts/setup/pi-requirements.txt",
    "scripts/setup/fetch_speaker_models.sh",
    "scripts/setup/zoe_speaker_resnet34_artifacts.json",
)
VOICE_PATH_PATTERNS = VOICE_PATH_NARROW_PATTERNS + VOICE_PATH_WIDE_PATTERNS
# What the WIDE `services/zoe-data/*` glob does NOT cover (fnmatch's `*` crosses `/`): the
# co-located tests (the replay imports none of them except tests/replay_samples.py, which the
# narrow list names) and markdown docs (no zoe-data module reads one of its own *.md). A file
# here is voice scope only if a NARROW pattern matches it. The tests/ carve-out is the whole
# DIRECTORY on purpose (support modules and fixtures are test area; owner: "minus its
# tests"): the closure oracle fails if the replay ever loads another file from it.
# (e.g. replay_samples.py, or a
# *kokoro*-named test, as before). Not mirrored in greptile-gate.yml: Greptile uses the narrow
# list alone, where these carve-outs do not exist.
WIDE_NOT_FOR = ("services/zoe-data/tests/*", "services/zoe-data/*.md")
# Paths that are NEVER voice scope, whatever the globs above say. `*kokoro*`,
# `*moonshine*` and `*silero*` are substring globs and fnmatch's `*` crosses `/`, so
# they also match DOCUMENTATION about those components. Incident 2026-10-11: a docs-only
# note (docs/knowledge/kokoro-onnx-migration.md) classified as a voice-RUNTIME change
# and the deploy gate REFUSED the deploys after it, until a voice-probed landing carried
# the range. A markdown note cannot change what the voice path RUNS.
#
# Deliberately `docs/` and not every `*.md`: markdown can be RUNTIME on this path (the
# persona services/zoe-core/SOUL.md is read by zoe_core_client.py on every brain turn,
# and the Flue brain embeds a copy). None of those lives under docs/. ONE docs/ file IS
# read at runtime (2026-11-11 evidence-reuse deep dive): self_model.py (the fast_tiers
# self-model tier, on every voice turn) reads docs/knowledge/flag-inventory.json for flag
# defaults. It is gitignored since 2026-11-10 - a build product the DEPLOY regenerates from
# the tree with tools/audit/flag_inventory.py - so no diff carries it; the evidence-REUSE
# rule below counts both it and its generator as voice-relevant (REUSE_EXTRA_FILES).
# Mirrored in .github/workflows/greptile-gate.yml
# (VOICE_PATH_EXCLUDE) and drift-pinned by tests/unit/test_greptile_gate_workflow.py.
# Like every edit to this file it is in force for the deploy that FOLLOWS the one that
# carries it (the deploy gate runs the currently deployed copy).
VOICE_PATH_EXCLUDES = (
    "docs/*",
)
# The VAD stage's floor — the same bar as voice_regression_probe.VAD_MIN_PASS_FRAC
# and test_voice_barge_in.py's real-model test. The checker RE-DERIVES the
# verdict from the recorded counts against THIS floor rather than trusting the
# artifact's own `status` label or `min_pass_frac`: the producer does not get to
# lower the bar it is judged against.
VAD_MIN_PASS_FRAC = 0.60
DEFAULT_MAX_AGE_H = float(os.environ.get("ZOE_VOICE_GATE_MAX_AGE_H", "24"))


def voice_path_patterns() -> tuple[str, ...]:
    override = os.environ.get("ZOE_VOICE_GATE_PATHS", "").strip()
    if override:
        return tuple(p for p in override.split(":") if p)
    return VOICE_PATH_PATTERNS


# ===================== EVIDENCE REUSE (2026-11-11) =====================================
# A passing probe for commit P may stand as evidence for a later commit H when the change
# from P's TREE to H's TREE touches nothing voice-relevant. The case it exists for: a probed
# voice PR goes BEHIND when an unrelated PR merges, branch protection's `strict` forces an
# update, and the new head no longer matches the evidence, so a 20-30 min re-probe ran for a
# merge of (say) two zoe-auth files. Used by the PR gate, the deploy gate and the voice
# lander, always opt-in (`--allow-reuse`); the strict exact-commit / exact-tree bindings
# are unchanged and are tried first.
#
# "Voice-relevant" for REUSE is deliberately WIDER than VOICE_PATH_PATTERNS (the patterns
# now cover the whole import closure, but reuse also vetoes manifests, brain lanes and
# whole script dirs the patterns do not name, and refuses on doubt). The patterns
# decide which diffs need evidence at all; reuse asks a different question - "would a fresh probe of H measure anything different
# from the probe of P?" - and must be at least as strict as everything the probe's
# measurement can depend on from the tree. Measured 2026-11-11 (static AST import closure
# of the probe's exercised path: replay_samples.py, the probe, measure_voice.py,
# measure_cold_first_turn.py, voice_clip_checks.py, voice_vad.py; method in
# docs/knowledge/merge-and-deploy.md "Reusing replay evidence"): 448 files, of which the
# the narrow patterns matched only 28 (the wide set now closes that). 438 of the 551 non-test zoe-data modules are in it (plus runtime
# data files the AST cannot see: lexicons_data/, voice_phrases.json, models/, ...), so the
# only defensible boundary is the WHOLE service tree, not a module list. Pinned by
# tests/unit/test_voice_evidence_reuse_closure.py: every file in the recomputed closure
# must classify as voice-relevant here, so a new import out of these roots turns the
# required `validate` lane red.
#
# Any doubt counts as voice: symlinks, submodules (gitlinks), type changes, an unknown diff
# status or an undecodable path all refuse reuse, independent of the path.
REUSE_EXTRA_PREFIXES = (
    # the voice service: import-closure superset + its runtime data files and manifests.
    # Its tests/ are carved out below - none is loaded by the probe except
    # tests/replay_samples.py, which VOICE_PATH_PATTERNS already names.
    "services/zoe-data/",
    # the brain lanes (LIVE Flue sidecar + the dormant zoe-core fallback whose SOUL.md
    # zoe_core_client.py reads) - WHOLE trees, not just the deployed-input globs above
    "labs/flue-zoe-brain-2x/",
    "services/zoe-core/",
    # the WebRTC lane's serving config
    "services/livekit/",
    # the probe's own helper modules and interpreter ladder (sys.path'd by the probe and
    # measure_voice.py), the perf harnesses the probe shells out to, the deploy/venv/unit
    # scripts that decide what interpreter + deps + units the voice service runs
    # (incl. scripts/setup/zoe_speaker_resnet34.py, loaded by path from omi_diarize.py)
    "scripts/lib/",
    "scripts/perf/",
    "scripts/deploy/",
    "scripts/setup/",
    # deployment configuration (key-material locations, service config)
    "config/",
)
REUSE_EXTRA_FILES = (
    # read at runtime by self_model.py (fast_tiers tier, every voice turn), and the
    # generator the deploy rebuilds it with - see the VOICE_PATH_EXCLUDES note
    "docs/knowledge/flag-inventory.json",
    "tools/audit/flag_inventory.py",
    # loaded BY FILE PATH from the closure (spec_from_file_location / subprocess), so the
    # AST import graph cannot see them: the probe's + replay's quiet-hours guard,
    # kv_miss_alert.py's ops sender, night_extract.py's worker
    "scripts/maintenance/harness_quiet.py",
    "scripts/maintenance/zoe_crash_loop_watch.py",
    "scripts/night/jobs/glinerel_worker.py",
    # the deploy paths themselves: they decide what is installed and restarted
    ".github/workflows/deploy.yml",
    "scripts/maintenance/deploy_live.sh",
    # the probe's other sibling, loaded by path (voice_clip_checks.py is in the patterns)
    "scripts/maintenance/voice_regression_probe.py",
)
# Carved out of the services/zoe-data/ prefix: the co-located tests are never imported by
# the service or the replay (the closure pin proves it for the replay), EXCEPT the files
# VOICE_PATH_PATTERNS already names (replay_samples.py), which stay relevant through them.
REUSE_TEST_CARVEOUT = "services/zoe-data/tests/"
# THE ALLOWLIST (Codex cross-review round 2: a denylist of file kinds can never be complete -
# Package.swift, *.weights, MODULE.bazel ...). A changed path that no rule above vetoes may
# still be reused over ONLY if it lies in one of these areas, each outside the probe's tree
# dependence (the closure pin proves no file the probe loads is here unless a veto names
# it): documentation, tests, separately-built or browser-side services, CI definitions,
# operator/landing/night tooling, audit tools, isolated labs, skill docs, agent configs.
# Anything else - a new top-level dir, scripts/voice/, modules/, homeassistant/, root config,
# an unknown file kind at the root - is DOUBT, and doubt counts as voice. The vetoes above
# still apply inside these areas (a Dockerfile under services/zoe-ui/, the flag-inventory
# generator under tools/, the brain lane under labs/, *kokoro* anywhere ...).
REUSE_SAFE_PREFIXES = (
    "docs/", "tests/", REUSE_TEST_CARVEOUT, "services/zoe-auth/", "services/zoe-ui/",
    ".github/", "scripts/maintenance/", "scripts/landing/", "scripts/night/", "tools/",
    "labs/", "skills/", ".cursor/", ".codex/", ".greptile/", ".serena/", ".zoe/",
)
REUSE_SAFE_ROOT_FILES = frozenset({
    ".gitignore", "pytest.ini", ".pre-commit-config.yaml", "LICENSE", "VERSION",
    ".cursorrules", ".mcp.json", "scripts/AGENTS.md", "services/AGENTS.md",
})
# Separately-built services whose dependency/build files install ONLY into their own
# image, never into the voice service's interpreter, and which the probe never runs from
# the tree. Evidence for zoe-auth (2026-11-11): docker-compose.yml builds it from
# ./services/zoe-auth; its requirements.txt is read only by its own Dockerfile and its
# own CI job (validate.yml `zoe-auth`); zoe-data reaches it only over HTTP
# (auth.py -> ZOE_AUTH_URL), and the replay runs in-process as a fixed member id, so a
# probe of H and of P would hit the same LIVE container. Add a directory here only with
# the same evidence; everything else gets the manifest rule.
REUSE_ISOLATED_SERVICE_DIRS = ("services/zoe-auth/",)
# Dependency / build / deploy / env / model files: voice-relevant ANYWHERE outside the
# isolated service dirs above (owner rule: manifests, lockfiles, Dockerfiles, compose,
# env defaults and model config always count).
_MANIFEST_NAMES = frozenset({
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "pyproject.toml", "setup.py", "setup.cfg", "pipfile", "pipfile.lock", "poetry.lock",
    "uv.lock", "constraints.txt", ".npmrc", ".nvmrc", ".python-version", ".tool-versions",
    "tsconfig.json", ".dockerignore", "makefile",
    # other ecosystems' manifests (Codex cross-review: the list must not be Python/npm-only)
    "go.mod", "go.sum", "go.work", "cargo.toml", "gemfile", "composer.json", "pom.xml",
    "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "gradle.properties", "environment.yml", "environment.yaml", "conda.yml", "conda.yaml",
    "pixi.toml", "deno.json", "deno.jsonc", "bun.lockb", "cmakelists.txt", "meson.build",
    "build.rs", "flake.nix", "default.nix", "shell.nix", ".yarnrc", ".yarnrc.yml", "pip.conf",
    # checkout control: attributes/filters/EOL/working-tree-encoding can change the bytes a
    # fresh checkout of H holds for a blob that is IDENTICAL in P - a diff-tree cannot see that
    ".gitattributes", ".gitmodules", ".lfsconfig",
})
_UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".mount", ".target")
_MODEL_SUFFIXES = (".onnx", ".gguf", ".npy", ".npz", ".joblib", ".pt", ".pth", ".bin",
                   ".safetensors", ".tflite", ".ort", ".ckpt", ".h5", ".pkl", ".pickle")
_SPECIAL_MODES = {"120000": "symlink", "160000": "submodule (gitlink)"}


def _manifest_rule(path: str) -> str:
    """Why `path` is a dependency/build/deploy/env/model file, or "" when it is not."""
    parts = path.split("/")
    base = parts[-1].lower()
    if base.startswith("requirements") and base.endswith((".txt", ".in")):
        return "dependency manifest"
    if base in _MANIFEST_NAMES or base.endswith(".lock"):
        return "dependency/build manifest or lockfile"
    if base.startswith("dockerfile") or base.endswith(".dockerfile"):
        return "Dockerfile"
    if "compose" in base and base.endswith((".yml", ".yaml")):
        return "compose file"
    if base == ".env" or base.startswith(".env.") or base.endswith(".env"):
        return "env file"
    if base.endswith(_UNIT_SUFFIXES) or any(p.endswith(".service.d") for p in parts[:-1]):
        return "systemd unit or drop-in"
    if base.endswith(_MODEL_SUFFIXES):
        return "model / weights file"
    return ""


def reuse_relevance(path: str, patterns: tuple[str, ...] | None = None) -> str:
    """Why a changed `path` makes replay evidence NON-reusable across it, or "" when the
    path is provably outside everything the probe measures. Pure; see the block above."""
    if patterns is None:
        patterns = voice_path_patterns()
    if not path or path.startswith("/") or "\\" in path or any(
            seg in ("", ".", "..") for seg in path.split("/")):
        return "unnormalised path (doubt counts as voice)"
    if touched_voice_files([path], patterns):
        return "VOICE_PATH_PATTERNS"
    if path in REUSE_EXTRA_FILES:
        return "runtime file loaded outside the import graph"
    if path.startswith(REUSE_EXTRA_PREFIXES) and not path.startswith(REUSE_TEST_CARVEOUT):
        return "voice runtime tree (import-closure superset)"
    if not path.startswith(REUSE_ISOLATED_SERVICE_DIRS):
        rule = _manifest_rule(path)
        if rule:
            return rule
    if path.startswith(REUSE_SAFE_PREFIXES) or path in REUSE_SAFE_ROOT_FILES or (
            "/" not in path and path.endswith(".md")):
        return ""
    return "outside the known voice-irrelevant areas (REUSE_SAFE_PREFIXES; doubt counts as voice)"


def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """git with no pager, no external diff/textconv, no optional locks, bounded. The
    objects it reads may come from a pull request: it must never execute anything."""
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "--no-pager", *args],
        capture_output=True, timeout=60,
        env={**{k: v for k, v in os.environ.items()
                if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")},
             "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
             "GIT_NO_REPLACE_OBJECTS": "1"})


def _is_sha(value: Any) -> bool:
    return (isinstance(value, str) and len(value) == 40
            and all(c in "0123456789abcdef" for c in value))


def _resolve(repo: Path, rev: str) -> str | None:
    try:
        proc = _git_run(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", rev)
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.decode("ascii", "replace").strip()
    return out if proc.returncode == 0 and _is_sha(out) else None


def tree_changes(repo: Path, old: str, new: str) -> list[tuple[str, str, str, str]]:
    """Every path whose tree entry differs between two commits, as
    (status, old_mode, new_mode, path). Raises RuntimeError when the diff cannot be read.

    `diff-tree --raw` compares tree entries only (no blob content is read, so a partial or
    shallow object set is enough and nothing like a textconv driver can run); `--no-renames`
    so a rename is reported as a delete of the old path AND an add of the new one, and both
    are classified; `-z` so no path is quoted or split."""
    try:
        proc = _git_run(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames",
                        "--no-ext-diff", "--no-textconv", "--no-commit-id", old, new)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git diff-tree failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "git diff-tree failed")
    fields = proc.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    out: list[tuple[str, str, str, str]] = []
    if len(fields) % 2:
        raise RuntimeError("unparseable git diff-tree output (odd field count)")
    for i in range(0, len(fields), 2):
        meta = fields[i].decode("ascii", "strict") if fields[i].isascii() else ""
        bits = meta.split(" ")
        if len(bits) != 5 or not bits[0].startswith(":"):
            raise RuntimeError(f"unparseable git diff-tree record {fields[i][:80]!r}")
        try:
            path = fields[i + 1].decode("utf-8", "strict")
        except UnicodeDecodeError:
            path = "\0undecodable:" + fields[i + 1].decode("utf-8", "replace")
        out.append((bits[4], bits[0][1:], bits[1], path))
    return out


def reusable_evidence(repo: Path, probed_sha: str, target_sha: str, *,
                      require_ancestor: bool, recorded_tree: str | None = None,
                      patterns: tuple[str, ...] | None = None) -> tuple[bool, str, list[str]]:
    """May passing evidence for commit `probed_sha` stand as evidence for `target_sha`?
    Returns (ok, reason, voice_relevant_changes). Deterministic, offline: reads git objects
    in `repo` only, never the network. Anything uncertain refuses.

      - both shas must be full 40-hex and resolve to commits in `repo` (an unfetched or
        pruned probe commit is refused, not guessed at)
      - `recorded_tree` (the artifact's revision.tree) must be present and equal
        probed^{tree}: evidence whose own record disagrees with git is not evidence
      - `require_ancestor` (PR gate + lander): the probed commit must be the target or an
        ancestor of it - evidence from THIS PR's history, never a sibling branch. The
        deploy gate passes False: a squash merge is never a descendant of the PR head, and
        the deploy binding was already tree-based (tree_matches)
      - then the TREE diff probed^{tree} -> target^{tree} (whatever commits, merges or
        authors produced it) must contain no voice-relevant path (reuse_relevance), no
        symlink, no submodule, no type change and no unknown status."""
    probed = (probed_sha or "").strip().lower()
    target = (target_sha or "").strip().lower()
    if not _is_sha(probed) or not _is_sha(target):
        return False, (f"not a pair of full 40-hex commit shas ({probed_sha!r}, {target_sha!r}) "
                       "- reuse refused"), []
    p_commit = _resolve(repo, f"{probed}^{{commit}}")
    if p_commit != probed:
        return False, (f"the probed commit {probed[:8]} cannot be resolved in {repo} (not "
                       "fetched, or pruned) - reuse refused, re-probe"), []
    t_commit = _resolve(repo, f"{target}^{{commit}}")
    if t_commit != target:
        return False, (f"the target commit {target[:8]} cannot be resolved in {repo} - reuse "
                       "refused"), []
    p_tree = _resolve(repo, f"{probed}^{{tree}}")
    if not p_tree or not _is_sha(recorded_tree) or recorded_tree != p_tree:
        return False, (f"the artifact's recorded tree ({str(recorded_tree)[:8] or 'none'}) does "
                       f"not match {probed[:8]}^{{tree}} ({str(p_tree)[:8]}) - the evidence's own "
                       "record disagrees with git; reuse refused"), []
    if require_ancestor and probed != target:
        try:
            anc = _git_run(repo, "merge-base", "--is-ancestor", probed, target).returncode
        except (OSError, subprocess.SubprocessError):
            anc = -1
        if anc == 1:
            return False, (f"the probed commit {probed[:8]} is not an ancestor of {target[:8]} - "
                           "that evidence is not from this PR's history (a rebase, or another "
                           "branch); reuse refused, re-probe"), []
        if anc != 0:
            return False, (f"could not establish whether {probed[:8]} is an ancestor of "
                           f"{target[:8]} (shallow or missing history?) - reuse refused"), []
    try:
        changes = tree_changes(repo, probed, target)
    except RuntimeError as exc:
        return False, f"could not diff {probed[:8]}..{target[:8]} ({exc}) - reuse refused", []
    if patterns is None:
        patterns = voice_path_patterns()
    blocking: list[str] = []
    for status, old_mode, new_mode, path in changes:
        if path.startswith("\0undecodable:"):
            blocking.append(f"{path[13:]} (undecodable path)")
            continue
        special = _SPECIAL_MODES.get(old_mode) or _SPECIAL_MODES.get(new_mode)
        if special:
            blocking.append(f"{path} ({special})")
        elif status not in ("A", "D", "M"):
            blocking.append(f"{path} (diff status {status}: type change or unknown)")
        else:
            why = reuse_relevance(path, patterns)
            if why:
                blocking.append(f"{path} ({why})")
    if blocking:
        shown = "; ".join(blocking[:12]) + (f"; +{len(blocking) - 12} more" if len(blocking) > 12 else "")
        return False, (f"{len(blocking)} voice-relevant change(s) between {probed[:8]} and "
                       f"{target[:8]}: {shown} - reuse refused, re-probe"), blocking
    sample = ", ".join(c[3] for c in changes[:8]) + (f", +{len(changes) - 8} more" if len(changes) > 8 else "")
    return True, (f"REUSED evidence for {probed[:8]} at {target[:8]}"
                  f"{' (ancestor)' if require_ancestor and probed != target else ''}: "
                  f"{len(changes)} path(s) differ between their trees, none voice-relevant"
                  f"{(' [' + sample + ']') if changes else ''}"), []


def touched_voice_files(changed: list[str], patterns: tuple[str, ...]) -> list[str]:
    """Subset of `changed` that matches any voice-path glob and is not excluded
    (`VOICE_PATH_EXCLUDES`: documentation is never voice scope, even when a
    substring glob such as `*kokoro*` matches its name). The exclusion applies
    to every caller — the deploy gate, the PR scope job — and to a
    ZOE_VOICE_GATE_PATHS override too."""
    hits = []
    for f in changed:
        if any(fnmatch.fnmatch(f, ex) for ex in VOICE_PATH_EXCLUDES):
            continue
        carved = any(fnmatch.fnmatch(f, c) for c in WIDE_NOT_FOR)
        if any(fnmatch.fnmatch(f, pat) for pat in patterns
               if not (carved and pat in VOICE_PATH_WIDE_PATTERNS)):
            hits.append(f)
    return hits


def parse_iso_z(ts: str | None) -> float | None:
    """Parse 'YYYY-MM-DDTHH:MM:SSZ' → UTC epoch seconds. None if unparseable.

    Uses calendar.timegm (the struct_time is UTC) so the age is correct
    regardless of the host's local timezone or DST — the probe writes the
    timestamp with time.gmtime()."""
    if not ts or not isinstance(ts, str):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            return float(calendar.timegm(time.strptime(ts, fmt)))
        except (ValueError, OverflowError):
            continue
    return None


def _attribution_problem(rev: Any, target: str) -> str:
    """Why an artifact's recorded revision cannot be attributed to ANY commit, or ""
    when it can. Shared by the commit binding (PR gate) and the tree binding
    (deploy gate): both need a recorded, CLEAN revision before comparing it."""
    if not isinstance(rev, dict) or not rev.get("commit"):
        return ("voice replay-gate artifact records NO revision, so it cannot be "
                f"attributed to {target[:8]} — re-run the probe against a checkout of "
                f"{target[:8]}")
    # Two ways attribution fails, and BOTH block. `dirty` is "we looked and found
    # uncommitted changes". `clean_verified is False` is "we could not look at
    # all" — a failed `git status` (unreadable index, bad GIT_INDEX_FILE). Unknown
    # is not clean, so the second case is checked explicitly rather than left to
    # `bool(None)`, which reads as clean and is exactly the fail-open the binding
    # exists to prevent. An older artifact with no `clean_verified` key still
    # works, because it only reaches here with `dirty` explicitly false.
    if rev.get("dirty"):
        return (f"voice replay-gate ran against a DIRTY worktree at "
                f"{str(rev.get('commit'))[:8]} — an uncommitted tree cannot be "
                "attributed to a commit; commit or stash, then re-run the probe")
    if rev.get("clean_verified") is False:
        return (f"voice replay-gate could NOT verify the worktree was clean at "
                f"{str(rev.get('commit'))[:8]} (git status failed) — cleanliness was "
                "never established, so the run cannot be attributed to that commit. "
                "Fix the checkout and re-run the probe.")
    return ""


# A reuse callback: (probed_commit, recorded_tree) -> (ok, reason, voice_relevant_changes).
# main() builds it from reusable_evidence() for the target commit; evaluate() and the two
# binding checks below call it ONLY after the strict binding failed on an otherwise
# attributable (recorded, clean) revision.
ReuseCheck = Any


def _try_reuse(rev: dict[str, Any], reuse: ReuseCheck, strict_refusal: str) -> tuple[bool, str]:
    ok, why, _ = reuse(str(rev.get("commit")), rev.get("tree"))
    if ok:
        return True, why
    return False, f"{strict_refusal} Evidence reuse was tried and REFUSED: {why}"


def revision_matches(artifact: dict[str, Any], expect_revision: str | None,
                     reuse: ReuseCheck = None) -> tuple[bool, str]:
    """The gate result must come from exercising THIS revision.

    Freshness + status do not bind an artifact to the code under review. A passing
    run against `main`, or against an unrelated earlier commit, is fresh and
    passing — and would clear every voice PR for the whole freshness window. That
    is evidence for some OTHER code presented as evidence for this one.

    When `expect_revision` is supplied (the PR gate always supplies it) the
    artifact must carry `revision.commit` equal to it, and must not have come from
    a DIRTY tree: an uncommitted worktree cannot be attributed to a commit, so the
    recorded sha would be a claim about code that was not the code that ran."""
    if not expect_revision:
        return True, ""
    rev = artifact.get("revision")
    problem = _attribution_problem(rev, expect_revision)
    if problem:
        return False, problem
    got = str(rev.get("commit"))
    if got != expect_revision:
        refusal = (f"voice replay-gate ran against commit {got[:8]}, but this PR's head "
                   f"is {expect_revision[:8]} — that artifact is evidence for DIFFERENT "
                   "code. Re-run the probe against a checkout of this PR's head.")
        if reuse is not None:
            return _try_reuse(rev, reuse, refusal)
        return False, refusal
    return True, ""


def tree_matches(artifact: dict[str, Any],
                 expect_tree_of: tuple[str, str | None] | None,
                 reuse: ReuseCheck = None) -> tuple[bool, str]:
    """The DEPLOY gate's binding: the artifact must be evidence for the TREE about
    to go live. Returns (ok, note).

    Incident 2026-09-28: the deploy gate checked freshness + status only, so a
    replay produced hours earlier for an UNRELATED landing satisfied it and #1745
    (a voice-path dependency pin) deployed with no evidence for its own code. The
    fix binds the artifact to what is deployed — but by TREE, not by commit, and
    that choice is load-bearing:

    A squash merge mints a NEW commit sha, so an artifact bound to the PR head can
    never equal the merge commit, and a commit binding alone would refuse EVERY
    voice landing until someone re-ran the probe after merge. The merge commit's
    TREE, though, is byte-identical to the PR head's tree whenever the branch was
    up to date with `main` at merge (branch protection's `strict` guarantees it),
    and the tree is exactly "the code". So:

      - artifact commit == target commit            -> accept (exact)
      - artifact tree == target tree (clean run)    -> accept (same code, other sha)
      - anything else                               -> REFUSE

    The second case is what keeps the existing PR-head-bound landing working. It
    is refused, correctly, when another merge landed AFTER it before its deploy ran
    (the target is then a newer tree) or when the branch was not up to date. `expect_tree_of` is (target_commit, target_tree); a tree that
    could not be resolved (None) refuses unless the commit matches exactly —
    unknown is not a match."""
    if not expect_tree_of:
        return True, ""
    target, target_tree = expect_tree_of
    rev = artifact.get("revision")
    problem = _attribution_problem(rev, target)
    if problem:
        return False, problem
    got = str(rev.get("commit"))
    if got == target:
        return True, f"bound to {target[:8]}"
    got_tree = rev.get("tree")
    if not target_tree:
        return False, (f"could not resolve the tree of the deploy target {target[:8]}, and "
                       f"the artifact is for a different commit ({got[:8]}) — cannot prove "
                       "it is evidence for the code being deployed (unknown is not a match)")
    if isinstance(got_tree, str) and got_tree and got_tree == target_tree:
        return True, (f"tree-identical to {target[:8]} (tree {target_tree[:8]}; artifact "
                      f"from {got[:8]})")
    refusal = (f"voice replay-gate ran against commit {got[:8]} (tree "
               f"{str(got_tree)[:8] if got_tree else 'unrecorded'}), but the deploy "
               f"target is {target[:8]} (tree {target_tree[:8]}) — that artifact is "
               "evidence for DIFFERENT code. Re-run the probe against a checkout of "
               f"{target[:8]}.")
    if reuse is not None:
        return _try_reuse(rev, reuse, refusal)
    return False, refusal


def resolve_tree(repo: Path, commit: str) -> str | None:
    """`<commit>^{tree}` in `repo`, or None if it cannot be resolved (object not
    fetched, not a repo, git missing). None is never treated as a match."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else None


def baseline_matches(artifact: dict[str, Any], baseline: dict[str, Any] | None) -> tuple[bool, str]:
    """The gate result must have been produced against the CURRENT baseline.

    If the baseline was refreshed after the last gate run, the result is stale
    relative to the bar and must not clear a deploy. Lenient when the baseline
    (or its identity) is unavailable — this check can only tighten, never invent
    a mismatch out of missing data."""
    if not isinstance(baseline, dict):
        return True, ""
    base_created = baseline.get("created_at")
    if not base_created:
        return True, ""
    ref = artifact.get("baseline_ref") or {}
    ran_against = ref.get("created_at") if isinstance(ref, dict) else None
    if ran_against and ran_against != base_created:
        return False, (f"gate ran against baseline created_at={ran_against!r} but the "
                       f"current baseline is {base_created!r} — the bar moved; re-run "
                       "the voice replay gate against the current baseline")
    return True, ""


def vad_block_ok(artifact: dict[str, Any]) -> tuple[bool, str]:
    """The VAD stage verdict. Returns (ok, note).

    BACKWARD COMPATIBILITY: an artifact without `vad_stage: true` was written by a
    probe that predates the VAD stage — that is NO OPINION on VAD, not a failure,
    so older artifacts still clear (returns ok with an empty note).

    An artifact that CLAIMS the stage (`vad_stage: true`) must carry a well-formed
    `vad` block:
      - missing / not a dict / unknown status        -> block (claimed, not shown)
      - status "fail" or "error"                     -> block
      - status "pass" whose counts do not clear VAD_MIN_PASS_FRAC -> block
        (the label is re-derived, never trusted)
      - status "skip" (model absent / corpus thin / disabled) -> no opinion; the
        reason is surfaced in the note so a green gate does not hide it
    """
    if artifact.get("vad_stage") is not True:
        return True, ""
    vad = artifact.get("vad")
    if not isinstance(vad, dict):
        return False, ("artifact claims the VAD stage (vad_stage: true) but carries no "
                       "`vad` block — the stage's result is missing, which is NOT a pass")
    vs = vad.get("status")
    if vs == "skip":
        return True, f"VAD stage skipped: {vad.get('reason') or 'no reason recorded'}"
    if vs in ("fail", "error"):
        return False, (f"VAD stage {vs}: {vad.get('reason') or 'no reason recorded'} — a "
                       "Silero model that does not detect real speech silently disables "
                       "barge-in / idle listening")
    if vs != "pass":
        return False, f"VAD stage has unrecognised status {vs!r} — not a pass"
    clips, detected = vad.get("clips"), vad.get("speech_detected")
    if (not isinstance(clips, int) or isinstance(clips, bool) or clips <= 0
            or not isinstance(detected, int) or isinstance(detected, bool)
            or not 0 <= detected <= clips):
        return False, (f"VAD stage says pass but its counts are malformed "
                       f"(clips={clips!r}, speech_detected={detected!r}) — not a pass")
    if detected / clips < VAD_MIN_PASS_FRAC:
        return False, (f"VAD stage says pass but only {detected}/{clips} clips reached the "
                       f"threshold (< {VAD_MIN_PASS_FRAC:.0%} floor) — not a pass")
    return True, f"VAD {detected}/{clips}"


def clip_block_ok(artifact: dict[str, Any]) -> tuple[bool, str]:
    """The per-clip outcome checks (T-3). Returns (ok, note).

    BACKWARD COMPATIBILITY, as with the VAD stage: an artifact without
    `clip_checks: true` predates the checks and is NO OPINION. An artifact that CLAIMS
    them must show its work, and the verdict is RE-DERIVED from the per-clip rows, never
    taken from the producer's status label or its summary counts alone:
      - `clip_summary` missing / malformed, or `clip_results` not a list of rows with
        a unique `clip_id` and a result in pass | fail | unchecked -> block
      - the summary disagrees with the rows (checked / passed / failed / unchecked
        counted from the rows) -> block: a truncated or padded block is not evidence
      - checked == 0 -> block: nothing was judged (a re-pin / first baseline run, or
        a baseline with no per-clip profile, is not evidence)
      - any failed clip -> block
    """
    if artifact.get("clip_checks") is not True:
        return True, ""
    cs = artifact.get("clip_summary")
    keys = ("checked", "passed", "failed", "unchecked")
    ints = isinstance(cs, dict) and all(isinstance(cs.get(k), int) and not isinstance(cs.get(k), bool)
                                        and cs.get(k) >= 0 for k in keys)
    if not ints:
        return False, ("artifact claims per-clip checks (clip_checks: true) but carries no well-formed "
                       "`clip_summary` - the checks' result is missing, which is NOT a pass")
    rows = artifact.get("clip_results")
    good_rows = (isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("clip_id"), str)
                                                 and r.get("result") in ("pass", "fail", "unchecked")
                                                 for r in rows))
    if not good_rows or len({r["clip_id"] for r in rows}) != len(rows):
        return False, ("per-clip checks: `clip_results` is missing, malformed or has duplicate clip ids - "
                       "the per-clip evidence is not shown, which is NOT a pass")
    counted = {k: sum(1 for r in rows if r["result"] == v)
               for k, v in (("passed", "pass"), ("failed", "fail"), ("unchecked", "unchecked"))}
    counted["checked"] = counted["passed"] + counted["failed"]
    if any(counted[k] != cs[k] for k in keys):
        return False, (f"per-clip checks: the summary {dict((k, cs[k]) for k in keys)} disagrees with the "
                       f"{len(rows)} per-clip rows {counted} - not evidence")
    pinned = (artifact.get("baseline_ref") or {}).get("clip_set_size")
    if isinstance(pinned, int) and not isinstance(pinned, bool) and len(rows) < pinned:
        return False, (f"per-clip checks: {len(rows)} per-clip rows for a {pinned}-clip pinned set - every "
                       "pinned clip must be accounted for")
    if counted["checked"] == 0:
        return False, ("per-clip checks judged 0 clips (a re-pin / first baseline run, or a baseline "
                       "with no clip profile) - not evidence; run the probe against the current baseline")
    if counted["failed"]:
        return False, (f"per-clip checks: {counted['failed']} of {counted['checked']} pinned clip(s) did not "
                       "hold their expected outcome")
    return True, f"{counted['passed']}/{counted['checked']} clips held their expected outcome"


def evaluate(artifact: dict[str, Any] | None, *, now_epoch: float, max_age_s: float,
             baseline: dict[str, Any] | None = None,
             expect_revision: str | None = None,
             expect_tree_of: tuple[str, str | None] | None = None,
             reuse: ReuseCheck = None) -> tuple[bool, str]:
    """The heartbeat check, pure and unit-testable. Returns (allowed, reason).

    Blocks unless the artifact exists, has status == "pass", is fresh (within
    max_age_s), was produced against the current baseline, was produced by
    exercising `expect_revision` when one is given (PR gate: exact commit), was
    produced against the tree of `expect_tree_of` when one is given (deploy gate:
    same commit or byte-identical tree — tree_matches), and — when it claims the
    VAD stage — carries a passing (or skipped) VAD block (vad_block_ok).

    `reuse` (opt-in, `--allow-reuse`): when the strict revision/tree binding fails on a
    recorded, CLEAN revision, the evidence may still stand if `reuse(commit, tree)` says
    the tree diff to the target is voice-free (reusable_evidence). Every other check —
    status, freshness, baseline, attribution, VAD, per-clip — applies unchanged."""
    if artifact is None:
        return False, ("no voice replay-gate result artifact — the gate never ran "
                       "(a missing artifact is NOT a pass)")
    if artifact.get("self_test") is True:
        return False, ("the artifact is a probe SELF-TEST (injected faults, red by design) — never "
                       "evidence; the self-test writes its own file, so this path is misconfigured")
    status = artifact.get("status")
    if status != "pass":
        return False, (f"voice replay-gate status={status!r} "
                       f"(reason: {artifact.get('reason', '') or 'n/a'}) — "
                       "skip/fail/error is NOT a pass")
    ts = artifact.get("timestamp") or artifact.get("created_at")
    produced = parse_iso_z(ts)
    if produced is None:
        return False, f"voice replay-gate artifact has no parseable timestamp ({ts!r})"
    age_s = now_epoch - produced
    if age_s > max_age_s:
        return False, (f"voice replay-gate result is STALE: {age_s / 3600:.1f}h old > "
                       f"{max_age_s / 3600:.1f}h freshness window — re-run the gate "
                       "before deploying a voice-path change")
    ok, why = baseline_matches(artifact, baseline)
    if not ok:
        return False, why
    ok, rev_note = revision_matches(artifact, expect_revision, reuse)
    if not ok:
        return False, rev_note
    ok, tree_note = tree_matches(artifact, expect_tree_of, reuse)
    if not ok:
        return False, tree_note
    ok, vad_note = vad_block_ok(artifact)
    if not ok:
        return False, vad_note
    ok, clip_note = clip_block_ok(artifact)
    if not ok:
        return False, clip_note
    bound = ""
    if expect_revision:
        bound = f", {rev_note}" if rev_note else f", bound to {expect_revision[:8]}"
    elif tree_note:
        bound = f", {tree_note}"
    vad_part = f", {vad_note}" if vad_note else ""
    vad_part += f", {clip_note}" if clip_note else ""
    # Additive + informational: a pass that tolerated a flaky brain-wording clip
    # says so (the probe's flaky_clips), so the tolerance is never invisible.
    flaky = [c for c in (artifact.get("flaky_clips") or []) if isinstance(c, dict) and not c.get("regressed")]
    flaky_part = f", {len(flaky)} flaky brain-wording clip(s) tolerated" if flaky else ""
    return True, (f"voice replay-gate PASS ({age_s / 3600:.1f}h old, "
                  f"n={((artifact.get('summary') or {}).get('n_samples'))}{bound}{vad_part}{flaky_part})")


def load_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def git_changed_files(repo: Path, diff_range: str) -> list[str]:
    """Changed file paths in `diff_range`, including BOTH sides of a rename.

    `--name-only` (the obvious choice) reports only a rename's DESTINATION
    path — the source never appears, with or without `-M`. A voice-gated file
    renamed to a non-matching path would therefore vanish from classification
    entirely: the deploy path (deploy.yml / deploy_live.sh, both of which call
    this via `--diff`) would wave the change through unproven. `--name-status
    -M` instead, parsed by hand: a rename line is `R<score>\\told\\tnew`, so
    both names go into the list; ordinary add/modify/delete lines are
    `<status>\\tpath` as before. `-M` is explicit so rename detection does not
    depend on the runner's `diff.renames` config."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-status", "-M", diff_range],
        capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git diff {diff_range} failed")
    files: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0].strip():
            continue
        status = parts[0]
        if status.startswith(("R", "C")) and len(parts) >= 3:
            # Rename/copy: both the old and new path matter for classification.
            files.append(parts[1].strip())
            files.append(parts[2].strip())
        elif len(parts) >= 2:
            files.append(parts[1].strip())
    return [f for f in files if f]


def scope_verdict(changed: list[str] | None, patterns: tuple[str, ...]) -> tuple[bool, list[str], str]:
    """Classify a diff. Returns (needs_gate, hits, reason). Pure + unit-testable.

    `changed is None` means the diff could not be computed. That is NOT "no voice
    files changed" — it is "unknown", and unknown must demand the strongest
    evidence available rather than wave a possible voice-path change through.
    Same fail-closed rule as the deploy path."""
    if changed is None:
        return True, [], ("could not compute the diff — requiring the replay gate "
                          "(unknown is not a pass)")
    hits = touched_voice_files(changed, patterns)
    if hits:
        return True, hits, (f"voice-path change detected ({', '.join(hits)}) — a fresh "
                            "passing replay-gate result is REQUIRED")
    return False, [], (f"no voice-path files in the diff ({len(changed)} file(s) "
                       "changed) — replay gate not required")


def _emit_github_output(**pairs: str) -> bool:
    """Append key=value lines to $GITHUB_OUTPUT when running under Actions.

    Returns False only when Actions expects output (GITHUB_OUTPUT is set) and
    the write failed. That failure matters: the scope job's own exit code is
    not evidence its verdict actually reached the workflow — an OSError here
    means `needs.scope.outputs.voice` stays empty downstream, and an empty
    value must never be read as 'non-voice'. Returns True when there is
    nothing to write (not running under Actions) or the write succeeded."""
    out = os.environ.get("GITHUB_OUTPUT")
    if not out:
        return True
    try:
        with open(out, "a", encoding="utf-8") as fh:
            for key, value in pairs.items():
                fh.write(f"{key}={value}\n")
        return True
    except OSError as exc:
        print(f"voice-gate: could not write GITHUB_OUTPUT ({exc})", file=sys.stderr)
        return False


def read_changed_files(path: Path) -> list[str] | None:
    """Read a newline-separated changed-file list. None if unreadable.

    This is how the PR gate learns what a pull request touched WITHOUT checking
    out or executing any of its code: the file list comes from the GitHub API as
    inert data, and this trusted (base-branch) checker classifies it. Reading a
    filename can do nothing; running the PR's own checker could do anything."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"voice-gate: could not read changed-file list {path} ({exc})", file=sys.stderr)
        return None
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _scope_only(args: argparse.Namespace) -> int:
    """The scope job's whole body: classify the diff and publish the verdict.

    Exits 0 once the verdict is actually published to $GITHUB_OUTPUT. If it
    cannot be published, this FAILS the job (exit 1) instead: a scope job that
    reports success with no `voice` output leaves `needs.scope.outputs.voice`
    empty downstream, and an empty value must never be read as 'non-voice'
    (the verdict job would otherwise wave the PR through). Failing the job
    routes it into the verdict's existing `scopeResult != 'success'` fail-closed
    branch instead."""
    changed: list[str] | None
    if args.changed_files_from:
        # PR path: the file list is DATA supplied by the workflow (GitHub API).
        changed = read_changed_files(args.changed_files_from)
    elif not args.diff:
        # No range to narrow with: treat as "unknown", i.e. gate required.
        changed = None
    else:
        try:
            changed = git_changed_files(args.repo, args.diff)
        except RuntimeError as exc:
            print(f"voice-gate: could not compute diff {args.diff!r} ({exc})", file=sys.stderr)
            changed = None

    needs_gate, hits, reason = scope_verdict(changed, voice_path_patterns())
    print(f"voice-gate scope: {'VOICE' if needs_gate else 'CLEAR'} — {reason}")
    published = _emit_github_output(voice="true" if needs_gate else "false",
                                    files=",".join(hits))
    if not published:
        print("voice-gate: could not publish the scope verdict to $GITHUB_OUTPUT — "
              "failing the scope job so the missing output cannot be read downstream "
              "as 'non-voice'", file=sys.stderr)
        return 1
    return 0


LIVE_SERVICE_ENV = "/home/zoe/assistant/services/zoe-data/.env"


def env_copy_step(worktree: str) -> str:
    """The recipe step that makes a worktree replay RUN at all.

    A fresh worktree has no services/zoe-data/.env (gitignored), and the explicit
    --service-dir every recipe passes bypasses the probe's fallback to the live
    env — so without this the probe prints "no .env in <dir> … skipping" and
    records status=error, never a pass. The file is gitignored, so the worktree
    still records clean (dirty=false); mode 600, never committed, removed with
    the worktree. `cp -n` never overwrites an existing one."""
    dst = f"{worktree}/services/zoe-data/.env"
    return f"cp -n {LIVE_SERVICE_ENV} {dst} && chmod 600 {dst}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--artifact", type=Path,
                    default=Path(os.environ.get("ZOE_VOICE_RESULTS", DEFAULT_RESULTS)),
                    help="voice replay-gate result artifact (default: %(default)s)")
    ap.add_argument("--baseline", type=Path,
                    default=Path(os.environ.get("ZOE_VOICE_BASELINE", DEFAULT_BASELINE)),
                    help="current baseline to match the gate result against")
    ap.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_H,
                    help="a gate result older than this is stale (default: %(default)s)")
    ap.add_argument("--repo", type=Path, default=Path.cwd(),
                    help="repo dir for --diff (default: cwd)")
    ap.add_argument("--diff", metavar="RANGE",
                    help="git range (e.g. HEAD..FETCH_HEAD); gate only if it touches "
                         "the voice path. Omit (or use --require) to always gate.")
    ap.add_argument("--require", action="store_true",
                    help="assert a fresh pass regardless of any diff")
    ap.add_argument("--no-baseline-check", action="store_true",
                    help="skip the baseline-identity match (freshness + status only)")
    ap.add_argument("--scope-only", action="store_true",
                    help="report whether the change touches the voice path and exit 0 "
                         "without asserting any artifact (PR-time scope job)")
    ap.add_argument("--changed-files-from", type=Path, metavar="PATH",
                    help="read the changed-file list from PATH (one per line) instead "
                         "of running git diff. The PR gate uses this so a pull request "
                         "is consumed as DATA, never executed.")
    bind = ap.add_mutually_exclusive_group()
    bind.add_argument("--expect-revision", metavar="SHA",
                      help="require the artifact to record having exercised this exact "
                           "commit. The PR gate always passes the PR head sha; without it "
                           "any fresh passing artifact (e.g. from main) would clear the PR.")
    bind.add_argument("--expect-tree-of", metavar="SHA",
                      help="require the artifact to be evidence for the code at this "
                           "commit: the same commit, or a clean run whose recorded tree "
                           "equals this commit's tree (a squash merge of an up-to-date "
                           "branch). The deploy gates pass the sha being deployed.")
    ap.add_argument("--allow-reuse", action="store_true",
                    help="when the strict --expect-revision / --expect-tree-of binding fails, "
                         "accept the artifact if the tree diff from its probed commit to the "
                         "target touches nothing voice-relevant (reusable_evidence; with "
                         "--expect-revision the probed commit must also be an ancestor of "
                         "the target). Offline: reads git objects in --repo only.")
    ap.add_argument("--print-artifact-commit", action="store_true",
                    help="print the artifact's recorded revision.commit (validated 40-hex) "
                         "and exit 0, or exit 1 with nothing printed. The PR gate uses it to "
                         "know which commit's objects to make available before --allow-reuse.")
    args = ap.parse_args(argv)

    if args.print_artifact_commit:
        rec = load_json(args.artifact)
        commit = ((rec or {}).get("revision") or {}).get("commit") if isinstance(rec, dict) else None
        if isinstance(commit, str) and _is_sha(commit.strip().lower()):
            print(commit.strip().lower())
            return 0
        return 1
    if args.allow_reuse and not (args.expect_revision or args.expect_tree_of):
        print("voice-gate: --allow-reuse needs --expect-revision or --expect-tree-of (the "
              "commit the evidence is to be reused AT)", file=sys.stderr)
        return 1

    # A revision is an opaque identifier that only ever gets COMPARED, but pin the
    # shape anyway: a malformed value should fail loudly here rather than silently
    # mismatch and read as an ordinary evidence failure.
    for flag, attr in (("--expect-revision", "expect_revision"),
                       ("--expect-tree-of", "expect_tree_of")):
        raw = getattr(args, attr)
        if raw:
            rev = raw.strip().lower()
            if len(rev) != 40 or any(c not in "0123456789abcdef" for c in rev):
                print(f"voice-gate: {flag} must be a 40-char hex sha, got {raw!r}",
                      file=sys.stderr)
                return 1
            setattr(args, attr, rev)

    # 0. SCOPE-ONLY: answer "does this diff touch voice?" and stop. Used by the
    #    PR-time gate's scope job, which runs on a GitHub-hosted runner where the
    #    replay artifact cannot exist. Splitting scope from assertion is what lets
    #    the required check report a conclusion on EVERY PR: no-voice PRs are
    #    decided here and never touch the Jetson. ALWAYS exits 0 — this step
    #    classifies, it does not enforce; the summary job turns the classification
    #    into the verdict.
    if args.scope_only:
        return _scope_only(args)

    # 1. Decide whether this deploy needs the gate at all. Default is to require
    #    it; --diff narrows that to "only when the incoming change touches voice".
    if not args.require and args.diff:
        try:
            changed = git_changed_files(args.repo, args.diff)
        except RuntimeError as exc:
            # Fail CLOSED: if we cannot tell what changed, require the gate rather
            # than wave a possible voice-path change through unproven.
            print(f"voice-gate: could not compute diff {args.diff!r} ({exc}); "
                  "requiring the gate to be safe.", file=sys.stderr)
        else:
            hits = touched_voice_files(changed, voice_path_patterns())
            if not hits:
                print(f"voice-gate: OK — no voice-path files in {args.diff} "
                      f"({len(changed)} file(s) changed); replay gate not required.")
                return 0
            print(f"voice-gate: voice-path change detected ({', '.join(hits)}) — "
                  "a fresh passing replay-gate result is REQUIRED.")

    # 2. Assert the artifact proves a fresh pass.
    artifact = load_json(args.artifact)
    baseline = None if args.no_baseline_check else load_json(args.baseline)
    expect_tree_of = None
    if args.expect_tree_of:
        # Resolved only here, once the gate is actually required: a non-voice
        # deploy never needs the target's tree.
        expect_tree_of = (args.expect_tree_of, resolve_tree(args.repo, args.expect_tree_of))
    reuse = None
    if args.allow_reuse:
        target = args.expect_revision or args.expect_tree_of
        # PR gate (--expect-revision): the evidence must come from THIS PR's history, so
        # the probed commit must be an ancestor of the head. Deploy gate (--expect-tree-of):
        # a squash merge never descends from the PR head; the binding is tree-based.
        require_ancestor = bool(args.expect_revision)

        def reuse(probed: str, recorded_tree: Any) -> tuple[bool, str, list[str]]:
            ok, why, hits = reusable_evidence(args.repo, probed, target,
                                              require_ancestor=require_ancestor,
                                              recorded_tree=recorded_tree)
            print(f"voice-gate: evidence reuse {'ACCEPTED' if ok else 'REFUSED'} — {why}")
            return ok, why, hits

    allowed, reason = evaluate(
        artifact, now_epoch=time.time(),
        max_age_s=args.max_age_hours * 3600.0, baseline=baseline,
        expect_revision=args.expect_revision, expect_tree_of=expect_tree_of, reuse=reuse)

    if allowed:
        print(f"voice-gate: OK — {reason}  (artifact: {args.artifact})")
        return 0
    msg = [f"voice-gate: BLOCKED — {reason}", f"  artifact: {args.artifact}"]
    if args.expect_revision:
        # PR gate: the evidence must come from exercising THIS commit, so the
        # probe has to run against a checkout of it — not against the live tree.
        msg += [
            f"  Run the replay gate against THIS PR's head ({args.expect_revision[:8]}) "
            "on the Jetson as user zoe:",
            f"    git -C /home/zoe/assistant fetch origin {args.expect_revision}",
            f"    git worktree add ~/.worktrees/voice-gate {args.expect_revision}",
            f"    {env_copy_step('~/.worktrees/voice-gate')}",
            "    flock /tmp/zoe-voice-harness.lock \\",
            "      python3 scripts/maintenance/voice_regression_probe.py \\",
            "        --samples 20 --service-dir ~/.worktrees/voice-gate/services/zoe-data",
            "  The probe records the commit it exercised; an artifact for any other",
            "  commit is evidence for different code and will not clear this PR.",
        ]
    elif args.expect_tree_of:
        # DEPLOY gate: the evidence must be for the code being deployed. The live
        # tree is still at the PREVIOUS deploy (the gate blocks before the reset),
        # so a probe against the live checkout is evidence for the wrong code —
        # run it against a checkout of the deploy target instead.
        sha = args.expect_tree_of
        msg += [
            f"  The artifact must be evidence for the code being DEPLOYED ({sha[:8]}): the "
            "same commit, or a clean run on a byte-identical tree (the PR head of an "
            "up-to-date squash merge).",
            "  Produce it on the Jetson as user zoe, against a checkout of the target:",
            f"    git -C /home/zoe/assistant worktree add --detach ~/.worktrees/voice-gate-deploy {sha}",
            f"    {env_copy_step('~/.worktrees/voice-gate-deploy')}",
            "    flock /tmp/zoe-voice-harness.lock \\",
            "      python3 ~/.worktrees/voice-gate-deploy/scripts/maintenance/voice_regression_probe.py \\",
            "        --samples 20 --service-dir ~/.worktrees/voice-gate-deploy/services/zoe-data",
            "  (run it with the zoe-data SERVICE interpreter — `bash "
            "scripts/deploy/zoe_data_python.sh` prints it — rather than bare python3), then "
            "re-run the deploy and `git worktree remove ~/.worktrees/voice-gate-deploy`.",
        ]
    else:
        msg += [
            "  Run the replay gate against the current baseline before deploying a "
            "voice-path change:",
            "    flock /tmp/zoe-voice-harness.lock \\",
            "      python3 scripts/maintenance/voice_regression_probe.py",
            "  (--service-dir auto-resolves to the live services/zoe-data, incl. "
            "from a git worktree)",
        ]
    print("\n".join(msg), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
