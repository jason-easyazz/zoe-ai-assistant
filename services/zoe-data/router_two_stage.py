"""Two-stage active router: SetFit MLP shortlist → FunctionGemma sidecar.

The proven 90.1% config from labs/router-90-campaign (results/r2-gb-mlp-g0.5):

  Stage 1  MLP head (models/router_head_mlp.joblib, trained in
           labs/setfit-router, served from its numpy export
           router_head_mlp.npz via router_heads_numpy.py; trained
           on the SAME frozen bge-small embedding
           semantic_router already computes per turn) → top-3 non-chat
           domain shortlist + chat gate 0.5 (top==chat OR conf<gate → no
           tool call, fall to the brain).
  Stage 2  FunctionGemma-270M round-2 fine-tune served by a resident
           llama-server SIDECAR (:11436, CPU, ~600 MB — unit
           scripts/setup/systemd/functiongemma-router.service) decoding
           ONE complete tool call under a GBNF grammar restricted to the
           shortlist's tools (+ the <unused20> chat escape).

Measured on the frozen 81-case corpus: 90.1% overall / 100% canonical /
0% chat false-positives / 424 ms p50.

This module is the DECISION only. Execution stays in the existing intent
dispatch (fast_tiers → expert_dispatch → intent_router); the brain
(Gemma 4 E4B — the rock, see docs/CANONICAL.md) remains the fallback for
every gate-abstain, shortlist miss, sidecar failure, timeout, or
malformed output. `decide()` NEVER raises: any failure returns None and
the caller falls through exactly as before.

Env (defaults = the proven config):
  ZOE_ROUTER_SIDECAR_URL          http://127.0.0.1:11436
  ZOE_ROUTER_TWO_STAGE_GATE       0.5
  ZOE_ROUTER_HEAD_MIN_CONF        0.70  (low-confidence floor for a NON-chat
                                  head top: below it the turn falls through
                                  to the brain + recall packet, logged
                                  gated=true reason=low_conf; 0 = off, i.e.
                                  the pre-2026-09-28 behaviour; outside
                                  0.0-1.0 → WARNING + 0.70. Measured in
                                  docs/knowledge/two-stage-router-rollout.md
                                  → "Low-confidence floor".)
  ZOE_ROUTER_TWO_STAGE_TIMEOUT_S  1.5   (strict client timeout → brain)
  ZOE_ROUTER_HEAD_MLP_PATH        services/zoe-data/models/router_head_mlp.joblib
                                  (numpy backend reads the .npz/.json beside it)
  ZOE_ROUTER_HEADS_BACKEND        numpy (default) | joblib (one-release fallback)
  ZOE_ROUTER_POLICY               legacy (default) | agree. `legacy` is everything
                                  above, unchanged. `agree` = the 2026-12 promotion
                                  (docs/knowledge/router-promotion-2026-12.md):
                                  the 17-area calibrated head
                                  models/router_head_agree.{npz,json}, a 0.4
                                  confidence gate, a per-area floor SHORTCUT, and
                                  stage 2 over 25 tools + chat with a MANDATORY
                                  routing token; it acts only when stage 2's
                                  unrestricted choice agrees with stage 1's area.
                                  Needs the gen3-r5 GGUF on the sidecar (indices
                                  0-20 identical to r2, so `legacy` stays safe on
                                  it). Unknown value → WARNING + legacy. The
                                  legacy-only knobs (GATE, HEAD_MIN_CONF,
                                  HEAD_MLP_PATH) do not apply to `agree`.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Static router policy (mirrors labs/two-stage-router-eval) ───────────────
# Which of Zoe's 20 tools a stage-1 domain unlocks in the stage-2 grammar.
DOMAIN_TOOLS: dict[str, list[str]] = {
    "time": ["get_time"],
    "weather": ["get_weather"],
    "lists": ["shopping_list_add", "add_to_list", "show_list", "list_remove"],
    "calendar": ["show_calendar", "add_calendar_event"],
    "reminders": ["add_reminder", "list_reminders"],
    "timers": ["set_timer"],
    "notes": ["create_note", "note_search"],
    "journal": ["journal"],
    "people": ["people"],
    "music": ["media"],
    "smart_home": ["home"],
    "memory": ["recall_memory", "remember_fact", "remember_emotional_moment"],
    "chat": [],
}
TOOL_DOMAIN: dict[str, str] = {
    t: d for d, tools in DOMAIN_TOOLS.items() for t in tools
}
# Legal argument keys per tool (labs/functiongemma-finetune/zoe_tools.json).
# Unknown keys are dropped during validation; they never fail the route.
TOOL_ARGS: dict[str, set[str]] = {
    "get_time": {"query"},
    "recall_memory": {"query"},
    "shopping_list_add": {"item"},
    "get_weather": {"forecast", "location"},
    "list_reminders": {"qualifier"},
    "show_calendar": {"qualifier"},
    "show_list": {"list_type"},
    "set_timer": {"minutes", "label"},
    "add_reminder": {"title", "date", "time"},
    "add_calendar_event": {"title", "date", "time", "category"},
    "create_note": {"content", "title"},
    "add_to_list": {"item", "list_type"},
    "list_remove": {"item", "list_type"},
    "note_search": {"query"},
    "journal": {"action", "content", "mood"},
    "people": {"action", "name", "relationship", "query", "notes"},
    "media": {"action", "query", "command", "level", "direction"},
    "home": {"action", "room"},
    "remember_fact": {"fact"},
    "remember_emotional_moment": {"moment", "valence", "intensity"},
}

# The fine-tune's ~47-token routing prompt (labs/two-stage-router-eval).
SYSTEM_PROMPT = (
    "You are Zoe's router. Answer with the routing token for the user's "
    "utterance, then the function call arguments."
)

_HEAD = None
_HEAD_FAILED = False
_LOCK = threading.Lock()


def sidecar_url() -> str:
    return (os.environ.get("ZOE_ROUTER_SIDECAR_URL")
            or "http://127.0.0.1:11436").rstrip("/")


def gate() -> float:
    try:
        return float(os.environ.get("ZOE_ROUTER_TWO_STAGE_GATE", "0.5"))
    except Exception:
        return 0.5


# Measured 2026-09-28 (docs/knowledge/two-stage-router-rollout.md →
# "Low-confidence floor"): every 0.05-wide head_conf band below 0.70 is right
# only ~58-71% of the time as a final ACTIVE decision (pooled 62%, n=63 over
# the held-out needle corpus + 5-fold out-of-fold train set), and the Samantha
# bar S1 misroute sat at 0.537. Change the number only with a new table.
MIN_CONF_DEFAULT = 0.70


def min_conf() -> float:
    """Low-confidence floor for a non-chat head decision (0 disables).

    Separate from `gate()` on purpose: the 0.5 chat gate is the proven
    labs/router-90-campaign ship point and stays the documented baseline;
    this floor is the Samantha-bar S1 fix layered on top of it, so setting
    ZOE_ROUTER_HEAD_MIN_CONF=0 restores the old behaviour exactly.
    An unparseable, non-finite or out-of-range (not 0.0-1.0) value logs a
    WARNING and keeps the measured default.
    """
    # literal default so tools/audit/flag_inventory.py records it; pinned
    # equal to MIN_CONF_DEFAULT by tests/test_router_low_conf_floor.py
    raw = os.environ.get("ZOE_ROUTER_HEAD_MIN_CONF", "0.70")
    if not raw.strip():
        return MIN_CONF_DEFAULT
    try:
        val = float(raw)
    except ValueError:
        val = float("nan")
    # A probability floor: outside [0, 1] is a typo, not a policy ("1.70"
    # would silently abstain EVERY tool decision) — warn and keep the default.
    if not (math.isfinite(val) and 0.0 <= val <= 1.0):
        logger.warning("bad ZOE_ROUTER_HEAD_MIN_CONF=%r (need 0.0-1.0) — "
                       "using %.2f", raw, MIN_CONF_DEFAULT)
        return MIN_CONF_DEFAULT
    return val


def gate_reason(top: str, conf: float) -> Optional[str]:
    """Why stage 1 abstains (→ chat lane), or None when it may call a tool.

      chat_top    the head's top class is chat
      below_gate  conf < ZOE_ROUTER_TWO_STAGE_GATE (the 0.5 chat gate), or conf
                  not a finite number (NaN compares false both ways and would
                  otherwise slip through to a tool decode)
      low_conf    gate <= conf < ZOE_ROUTER_HEAD_MIN_CONF on a non-chat top —
                  too unsure to hand a deterministic tool the turn
    """
    if top == "chat":
        return "chat_top"
    if not math.isfinite(conf) or conf < gate():
        return "below_gate"
    if conf < min_conf():
        return "low_conf"
    return None


def timeout_s() -> float:
    try:
        return float(os.environ.get("ZOE_ROUTER_TWO_STAGE_TIMEOUT_S", "1.5"))
    except Exception:
        return 1.5


def _head_path() -> str:
    return os.environ.get(
        "ZOE_ROUTER_HEAD_MLP_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "models", "router_head_mlp.joblib"),
    )


def _ensure_head():
    """Lazy-load the MLP head; a load failure disables two-stage for good."""
    global _HEAD, _HEAD_FAILED
    if _HEAD is not None or _HEAD_FAILED:
        return _HEAD
    with _LOCK:
        if _HEAD is not None or _HEAD_FAILED:
            return _HEAD
        try:
            # numpy backend by default (no sklearn/scipy in this process);
            # ZOE_ROUTER_HEADS_BACKEND=joblib is the one-release fallback.
            import router_heads_numpy

            head = router_heads_numpy.load_head(_head_path())
            if not (hasattr(head, "predict_proba") and hasattr(head, "classes_")):
                raise TypeError(f"unexpected head artifact {type(head)!r}")
            _HEAD = head
            logger.info("two_stage head loaded %s (%d classes, backend=%s)",
                        _head_path(), len(head.classes_), router_heads_numpy.backend())
        except Exception as exc:
            _HEAD_FAILED = True
            logger.warning("two_stage head load failed (two-stage disabled, "
                           "non-fatal): %s", exc)
    return _HEAD


def build_grammar(names: list[str]) -> str:
    """GBNF constraining output to one legal call or the chat escape.

    Verified live against llama.cpp build b9733 on this box: special-token
    pieces (<start_function_call>, <unusedK>) match GBNF string literals;
    <unused20> is not rendered into content, so empty output == chat.
    """
    name_alt = " | ".join(f'"{n}"' for n in names)
    prefix_alt = " | ".join(f'"<unused{i}>"' for i in range(21))
    return "\n".join([
        "root ::= chat | call",
        'chat ::= "<unused20>"',
        f"prefix ::= {prefix_alt}",
        ('call ::= prefix? "<start_function_call>call:" name '
         '"{" inner "}" "<end_function_call>"'),
        f"name ::= {name_alt}",
        # INVARIANT: inner stays brace-free. _CALL_RE below extracts it with a
        # greedy `(.*)` that only survives because no nested `{}` can reach it.
        # Widening this rule means fixing that regex too — change together.
        "inner ::= [^{}]*",
    ])


# Greedy `(.*)` is safe ONLY under build_grammar's `inner ::= [^{}]*`: the
# grammar guarantees a brace-free payload, so the final `}` is the call's own.
# Nested braces would over-match (pinned in tests). Change the two together.
_CALL_RE = re.compile(r"call:([a-zA-Z0-9_]+)\{(.*)\}", re.DOTALL)
# Same coupling: `[^,{}]*` leans on that brace-free inner too, so its `{}`
# exclusion never fires in production. Change it with the grammar as well.
_ARG_RE = re.compile(
    r"([a-zA-Z0-9_]+):(<escape>.*?<escape>|[^,{}]*)", re.DOTALL)


def parse_call(raw: str) -> tuple[Optional[str], dict[str, Any]]:
    """Parse `call:name{k:<escape>v<escape>,k2:literal}` → (name, args).

    Empty/escape-only output (the <unused20> chat escape) → (None, {}).
    Args are best-effort: a junk inner never fails the route — the tool
    NAME is the routing decision; args are advisory (logged, validated).
    """
    m = _CALL_RE.search(raw or "")
    if not m:
        return None, {}
    name, inner = m.group(1), m.group(2)
    args: dict[str, Any] = {}
    for k, v in _ARG_RE.findall(inner):
        v = v.strip()
        if v.startswith("<escape>") and v.endswith("<escape>"):
            args[k] = v[len("<escape>"):-len("<escape>")]
        elif v.lower() in ("true", "false"):
            args[k] = v.lower() == "true"
        else:
            try:
                args[k] = int(v)
            except ValueError:
                try:
                    args[k] = float(v)
                except ValueError:
                    args[k] = v
    return name, args


def validate_call(name: Optional[str], args: dict[str, Any],
                  legal: list[str]) -> tuple[Optional[str], dict[str, Any]]:
    """Keep only a legal tool name + its schema'd arg keys."""
    if name is None or name not in legal or name not in TOOL_ARGS:
        return None, {}
    return name, {k: v for k, v in args.items() if k in TOOL_ARGS[name]}


def _sidecar_payload(text: str, grammar: str) -> dict:
    """The routing request body. Legacy sends exactly this (pinned in tests)."""
    return {
        "model": "functiongemma", "temperature": 0, "max_tokens": 64,
        "stop": ["<end_function_call>"], "grammar": grammar,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": text}],
    }


def _post_payload(payload: dict, timeout: Optional[float] = None) -> dict:
    req = urllib.request.Request(
        f"{sidecar_url()}/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s() if timeout is None else timeout) as r:
        return json.load(r)


def _post_sidecar(text: str, grammar: str, timeout: Optional[float] = None) -> str:
    # legacy calls it without `timeout` (the full client timeout); agree passes what is
    # left of its one budget. The request body is the same either way.
    resp = _post_payload(_sidecar_payload(text, grammar), timeout=timeout)
    return resp["choices"][0]["message"].get("content") or ""


def sidecar_healthy(timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"{sidecar_url()}/health",
                                    timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# ── ZOE_ROUTER_POLICY=agree (2026-12 promotion) ─────────────────────────────
POLICY_DEFAULT = "legacy"
POLICIES = ("legacy", "agree")


def policy() -> str:
    """ZOE_ROUTER_POLICY through the flag registry (typed_env.flag): call-time,
    case-insensitive; an unknown value logs one typed_env warning and runs
    `legacy`, so a typo can never switch the new rule on."""
    try:
        import typed_env

        val = typed_env.flag("ZOE_ROUTER_POLICY")
    except Exception as exc:  # registry/env trouble must never break routing
        logger.warning("ZOE_ROUTER_POLICY unreadable (%s) — using %r", exc, POLICY_DEFAULT)
        return POLICY_DEFAULT
    return val if val in POLICIES else POLICY_DEFAULT


# Stage-2 routing tokens of the gen3-r5 checkpoint
# (labs/functiongemma-finetune/data/tool_map_gen2.json): tool -> K of <unusedK>.
# 0-19 and chat=20 are IDENTICAL to r2 (the legacy grammar's range(21)); the
# five tools added in gen2 take 21-25.
AGREE_CHAT_INDEX = 20
AGREE_TOOL_INDEX: dict[str, int] = {
    "get_time": 0, "recall_memory": 1, "shopping_list_add": 2, "get_weather": 3,
    "list_reminders": 4, "show_calendar": 5, "show_list": 6, "set_timer": 7,
    "add_reminder": 8, "add_calendar_event": 9, "create_note": 10,
    "add_to_list": 11, "list_remove": 12, "note_search": 13, "journal": 14,
    "people": 15, "media": 16, "home": 17, "remember_fact": 18,
    "remember_emotional_moment": 19,
    "alarm": 21, "memory_retire": 22, "web_search": 23, "send_message": 24,
    "routine": 25,
}
# Tool -> stage-1 area (labs/functiongemma-finetune/data/tool_areas_gen2.json).
# For the 20 legacy tools this equals TOOL_DOMAIN (pinned in tests), so every
# area a decision can ACT in is a domain the callers already know.
AGREE_TOOL_AREA: dict[str, str] = {
    **TOOL_DOMAIN,
    "alarm": "alarms", "memory_retire": "memory", "web_search": "lookups",
    "send_message": "messages", "routine": "routines",
}
AGREE_AREA_TOOLS: dict[str, list[str]] = {}
for _t in sorted(AGREE_TOOL_INDEX, key=AGREE_TOOL_INDEX.get):
    AGREE_AREA_TOOLS.setdefault(AGREE_TOOL_AREA[_t], []).append(_t)
del _t
# Tools stage 2 can now NAME but the two-stage route cannot EXECUTE: the route
# dispatches by area through expert_dispatch, which has no plan for alarms /
# lookups / messages / routines, and its memory plan is recall/store, not a
# retire (a forget command there runs forget-LAST, the wrong row). Choosing one
# hands the turn back to the brain (reason no_executor) — never a silent no-op,
# never a confident "no tool". Wire one here only together with its executor.
AGREE_NO_EXECUTOR: dict[str, str] = {
    "alarm": "no alarms plan in expert_dispatch",
    "memory_retire": "memory plan stores/recalls; it never retires a named fact",
    "web_search": "no lookups plan in expert_dispatch (brain web tool is flag-gated)",
    "send_message": "no messages plan in expert_dispatch; no brain send tool yet",
    "routine": "no routines plan in expert_dispatch; no brain routine tool yet",
}
# Stage-1 confidence gate of the chosen rule ("P6, top-1, shortcut, c>=0.4",
# labs/functiongemma-finetune/e2e_sweep2.py World.evaluate). Calibrated
# probability, NOT comparable with the legacy 0.5/0.70 raw-probability gates.
AGREE_MIN_CONF = 0.4
# RETIRE GUARD. A "that has changed / forget X" utterance acted on as a STORING
# memory tool stores the very fact being retired. When the chosen tool is one of
# these and memory_retire's first-token logit is within AGREE_RETIRE_MARGIN of the
# chosen tool's, hand back (reason retire_near). Margin in logit units,
# chosen on eval_v2 SELECT + dev only, on the SERVED Q8 logprobs (the smallest
# margin that catches select's retire-as-storing row, gap 3.52; the bf16 dumps put
# it at 2.94) — docs/knowledge/router-promotion-2026-12.md → "Retire guard".
# The scores cost a SECOND, one-token call made ONLY for a storing winner
# (_first_token_logprobs): llama-server's `logprobs` (post_sampling_probs unset) are
# the raw softmax over the whole vocabulary before any grammar, so that call sends
# no grammar; the slot's prompt cache (cache_prompt, on by default) makes it a
# one-token evaluation. It gets what is left of the ZOE_ROUTER_TWO_STAGE_TIMEOUT_S
# budget; failure, timeout or an unusable answer hands back (retire_unknown).
# EVERY tool that acts in the memory area: the route dispatches by AREA
# (semantic_router.route → fast_tiers → expert_dispatch.dispatch("memory") →
# kind "expert" → store_fact, expert_dispatch.py:248-253), and store_fact
# re-reads the words itself — a statement is STORED, a forget command runs
# forget_last (expert_dispatch.py:717-753) — whichever memory tool was picked.
# So a recall_memory pick on a retire-ish statement is as dangerous as remember_*.
AGREE_RETIRE_GUARDED = frozenset(
    t for t in AGREE_AREA_TOOLS["memory"] if t not in AGREE_NO_EXECUTOR)
AGREE_RETIRE_MARGIN = 4.0
AGREE_TOP_LOGPROBS = 20
# Gemma's tokenizer places <unusedK> at token id K + 6 (pinned in the manifest).
AGREE_TOKEN_ID_BASE = 6
# A sidecar call with this little of the budget left is not made (the decode: None;
# the guard's call: hand back retire_unknown / no_time).
AGREE_MIN_CALL_S = 0.05

_AGREE = None
_AGREE_FAILED = False


def _agree_head_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "models", "router_head_agree.joblib")


def _ensure_agree():
    """Lazy-load (head, calibration) for `agree`; a failure disables it for
    good (decide() then returns None → the caller's fallback, as on main)."""
    global _AGREE, _AGREE_FAILED
    if _AGREE is not None or _AGREE_FAILED:
        return _AGREE
    with _LOCK:
        if _AGREE is not None or _AGREE_FAILED:
            return _AGREE
        try:
            import router_heads_numpy

            path = _agree_head_path()
            head = router_heads_numpy.load_head(path)
            with open(router_heads_numpy.sidecar_paths(path)[1], encoding="utf-8") as fh:
                cal = json.load(fh)["calibration"]
            classes = [str(c) for c in head.classes_]
            if [str(c) for c in cal["classes"]] != classes or "chat" not in classes:
                raise ValueError("calibration classes != head classes_")
            unknown = sorted(set(AGREE_AREA_TOOLS) - set(classes))
            if unknown:
                raise ValueError(f"tool areas missing from the head: {unknown}")
            cal = {"classes": classes, "temperature": float(cal["temperature"]),
                   "floors": {str(k): float(v) for k, v in cal["floors"].items()},
                   "margin": float(cal["margin"])}
            nums = [cal["temperature"], cal["margin"], *cal["floors"].values()]
            if not all(math.isfinite(x) for x in nums) or cal["temperature"] <= 0:
                raise ValueError("calibration holds a non-finite number or temperature <= 0")
            _AGREE = (head, cal)
            logger.info("two_stage agree head loaded %s (%d areas, T=%.3g, backend=%s)",
                        path, len(classes), cal["temperature"],
                        router_heads_numpy.backend())
        except Exception as exc:
            _AGREE_FAILED = True
            logger.warning("two_stage agree head load failed (agree disabled, "
                           "non-fatal): %s", exc)
    return _AGREE


def agree_proba(head, cal: dict, vec):
    """Calibrated stage-1 probabilities in cal["classes"] order — the exact
    computation of e2e_sweep2.stage1_probs: softmax(log(clip(p, 1e-12, 1)) / T)."""
    import numpy as np

    p = np.asarray(head.predict_proba(np.asarray(vec, dtype=np.float32).reshape(1, -1))[0],
                   dtype=np.float64)
    if not np.all(np.isfinite(p)):
        # the clip below would turn inf into a confident 1.0: report it as unusable
        return np.full(p.shape, np.nan)
    z = np.log(np.clip(np.asarray(p, dtype=np.float64), 1e-12, 1)) / cal["temperature"]
    z -= z.max()
    P = np.exp(z)
    return P / P.sum()


def build_agree_grammar(tools: list[str], chat: bool) -> str:
    """GBNF for `agree`: one alternative PER TOOL whose routing token is forced
    together with its own name, so token and `call:name` cannot disagree and the
    first sampled token is the routing token. Greedy decoding (temperature 0)
    under this grammar is the argmax over exactly these routing tokens — the lab
    rule's choice: `chat=True` + all 25 tools = the unrestricted choice;
    `chat=False` + one area's tools = the shortcut's restricted choice.
    """
    tools = sorted(tools, key=AGREE_TOOL_INDEX.__getitem__)
    alts = (["chat"] if chat else []) + [f"t{AGREE_TOOL_INDEX[t]}" for t in tools]
    lines = [f"root ::= {' | '.join(alts)}"]
    if chat:
        lines.append(f'chat ::= "<unused{AGREE_CHAT_INDEX}>"')
    for t in tools:
        k = AGREE_TOOL_INDEX[t]
        lines.append(f't{k} ::= "<unused{k}>" "<start_function_call>call:{t}" '
                     '"{" inner "}" "<end_function_call>"')
    # INVARIANT (same as build_grammar): inner stays brace-free — _CALL_RE's
    # greedy `(.*)` depends on it. Change the two together.
    lines.append("inner ::= [^{}]*")
    return "\n".join(lines)


_ROUTING_TOKEN_RE = re.compile(r"<unused(\d+)>")


def _first_token_logprobs(text: str, timeout: float) -> Optional[dict]:
    """The retire guard's second call: the same prompt, ONE token, no grammar,
    `logprobs` on. Returns the first generated token's logprob entry or None.
    llama.cpp b9733: `logprobs: true` sets n_probs = top_logprobs
    (tools/server/server-common.cpp); with post_sampling_probs unset the list is the
    raw-logit softmax over the full vocabulary (server-context.cpp
    populate_token_probs → get_token_probabilities), the same with or without a
    grammar, with token ids ("id") even for special tokens whose text is not rendered."""
    payload = {"model": "functiongemma", "temperature": 0, "max_tokens": 1,
               "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": text}],
               "logprobs": True, "top_logprobs": AGREE_TOP_LOGPROBS}
    choice = _post_payload(payload, timeout=timeout)["choices"][0]
    lp = (choice.get("logprobs") or {}).get("content") or []
    return lp[0] if lp and isinstance(lp[0], dict) else None


def _retire_gap(first, name: str) -> tuple[Optional[float], Optional[str]]:
    """(logit gap winner − memory_retire, problem) from a first-token logprob entry.
    Logprob differences equal logit differences (one softmax); memory_retire absent
    from the list is bounded by the lowest listed logprob (that bound is returned).
    Usable only when every listed entry is well formed (dict, int id, finite number)
    and the winner is listed; json accepts NaN/Infinity, and a NaN gap would pass
    any comparison — so anything non-finite is a problem, never a gap:
      no_logprobs   no entry / no list / empty list / the winner is not listed
      (bad_logprobs also covers a repeated token id)
      short_logprobs fewer entries than requested and memory_retire not among them
      bad_logprobs  a malformed entry, a non-int id, a non-finite score or gap"""
    if not isinstance(first, dict):
        return None, "no_logprobs"
    entries = first.get("top_logprobs")
    if not isinstance(entries, list) or not entries:
        return None, "no_logprobs"
    top: dict[int, float] = {}
    for e in entries:
        if not isinstance(e, dict):
            return None, "bad_logprobs"
        tid, lp = e.get("id"), e.get("logprob")
        if (not isinstance(tid, int) or isinstance(tid, bool)
                or not isinstance(lp, (int, float)) or isinstance(lp, bool)
                or not math.isfinite(lp)):
            return None, "bad_logprobs"
        if tid in top:
            return None, "bad_logprobs"      # a repeated id could pad the list to "complete"
        top[tid] = float(lp)
    cid = AGREE_TOOL_INDEX[name] + AGREE_TOKEN_ID_BASE
    rid = AGREE_TOOL_INDEX["memory_retire"] + AGREE_TOKEN_ID_BASE
    if cid not in top:
        return None, "no_logprobs"
    if rid not in top and len(entries) < AGREE_TOP_LOGPROBS:
        # a SHORT list says nothing about retire's real score: the lowest entry is no bound
        return None, "short_logprobs"
    gap = top[cid] - (top[rid] if rid in top else min(top.values()))
    if not math.isfinite(gap):
        return None, "bad_logprobs"
    return gap, None


def _decide_agree(text: str, vec) -> Optional[dict]:
    """`decide()` under ZOE_ROUTER_POLICY=agree. Same contract: never raises;
    None = infrastructure failure; tool None + domain chat = the brain answers.
    Every no-tool outcome carries path "handback" and a reason:
      chat_top / below_gate (gated: stage 1 said chat / under the 0.4 gate)
      s2_chat     stage 2's unrestricted choice was the chat token
      disagree    stage 2 chose a tool outside stage 1's top non-chat area
      no_executor the chosen tool has no executor on this route (AGREE_NO_EXECUTOR)
      retire_near a memory-area tool was chosen with memory_retire within
                  AGREE_RETIRE_MARGIN of it (gap <= margin)
      bad_scores  stage 1 produced a non-finite probability (gated)
      no_time     the decode answered after the one client budget ran out
      retire_unknown  the guard's second call failed, timed out or was unusable
      malformed / token_mismatch  output not one legal call / token != name
    `candidate_tool` names what stage 2 chose on a disagree / no_executor /
    retire_near / retire_unknown (+ `retire_gap`, `retire_problem`).
    """
    # ONE client budget for the whole decision, started at ENTRY: a first head load,
    # or a wait on the load lock, spends it too. The decode gets what is left (none
    # left = None, as a timed-out decode); the retire guard's call gets the rest.
    t0 = time.perf_counter()
    try:
        import numpy as np

        budget = timeout_s()
        if not (math.isfinite(budget) and budget > 0):
            raise ValueError("ZOE_ROUTER_TWO_STAGE_TIMEOUT_S is not a positive finite number")

        def left() -> float:
            return budget - (time.perf_counter() - t0)

        loaded = _ensure_agree()
        if loaded is None:
            return None
        head, cal = loaded
        classes = cal["classes"]
        P = agree_proba(head, cal, vec)
        order = np.argsort(-P)                       # == e2e_sweep2 World.stage1
        top, conf = classes[order[0]], float(P[order[0]])
        margin = conf - float(P[order[1]])
        nc_top = next(classes[i] for i in order if classes[i] != "chat")
        base = {"policy": "agree", "shortlist": [nc_top], "head_top": top,
                "head_conf": round(conf, 4), "head_margin": round(margin, 4)}

        def done(**kw) -> dict:
            return {**base, **kw, "ms": round((time.perf_counter() - t0) * 1000, 1)}

        def handback(reason: str, gated: bool = False, **kw) -> dict:
            return done(tool=None, domain="chat", args={}, gated=gated,
                        reason=reason, path="handback", **kw)

        if not (np.all(np.isfinite(P)) and math.isfinite(margin)):
            # a NaN/inf probability passes no comparison below: never decide on it
            return handback("bad_scores", gated=True)
        if top == "chat":
            return handback("chat_top", gated=True)
        shortcut = (conf >= cal["floors"].get(top, 1.0) and margin >= cal["margin"])
        if not shortcut and conf < AGREE_MIN_CONF:
            return handback("below_gate", gated=True)
        if shortcut:
            legal, path = AGREE_AREA_TOOLS.get(top, []), "shortcut"
            if not legal:
                return handback("malformed")
            if all(t in AGREE_NO_EXECUTOR for t in legal):
                # the restricted choice can only be a tool the route cannot run:
                # hand back without paying for the decode
                return handback("no_executor", candidate_tool=legal[0])
            grammar = build_agree_grammar(legal, chat=False)
        else:
            legal, path = list(AGREE_TOOL_INDEX), "agree"
            grammar = build_agree_grammar(legal, chat=True)
        remaining = left()
        if remaining <= AGREE_MIN_CALL_S:
            logger.warning("two_stage decide (agree): budget spent before the decode "
                           "(non-fatal, → fallback)")
            return None
        raw = _post_sidecar(text, grammar, timeout=remaining)
        # urlopen's timeout bounds each socket operation, not the whole call: re-check the deadline
        if left() <= 0:
            return handback("no_time")
        name, args = parse_call(raw)
        if name is None:
            bare = (raw or "").strip()
            if path == "agree" and bare in ("", f"<unused{AGREE_CHAT_INDEX}>"):
                return handback("s2_chat")
            return handback("malformed")
        if name not in legal:
            return handback("malformed")
        toks = _ROUTING_TOKEN_RE.findall(raw or "")
        if toks and int(toks[0]) != AGREE_TOOL_INDEX[name]:
            return handback("token_mismatch")
        # no_executor wins over disagree: the reason shows where an executor would help
        if name in AGREE_NO_EXECUTOR:
            return handback("no_executor", candidate_tool=name)
        if path == "agree" and AGREE_TOOL_AREA[name] != nc_top:
            return handback("disagree", candidate_tool=name)
        if name in AGREE_RETIRE_GUARDED:     # a memory-area act
            # the second call gets what is left of the one client budget; any failure
            # hands back: never store on a maybe-forget it could not rule out
            remaining = left()
            if remaining <= AGREE_MIN_CALL_S:
                return handback("retire_unknown", candidate_tool=name, retire_problem="no_time")
            try:
                gap, problem = _retire_gap(_first_token_logprobs(text, remaining), name)
            except Exception as exc:  # timeout / sidecar error / bad JSON
                return handback("retire_unknown", candidate_tool=name,
                                retire_problem=type(exc).__name__)
            if left() <= 0:                # answered, but past the deadline: never act late
                return handback("retire_unknown", candidate_tool=name, retire_problem="no_time")
            if gap is None:
                return handback("retire_unknown", candidate_tool=name, retire_problem=problem)
            if gap <= AGREE_RETIRE_MARGIN:     # AT the margin hands back too (the safe side)
                return handback("retire_near", candidate_tool=name, retire_gap=round(gap, 3))
            extra = {"retire_gap": round(gap, 3)}
        else:
            extra = {}
        return done(tool=name, domain=AGREE_TOOL_AREA[name],
                    args={k: v for k, v in args.items() if k in TOOL_ARGS[name]},
                    gated=False, path=path, **extra)
    except Exception as exc:  # sidecar down/timeout/anything → brain fallback
        logger.warning("two_stage decide (agree) failed (non-fatal, → fallback): %s",
                       exc)
        return None


def head_verdict(vec) -> Optional[dict]:
    """Stage 1 ONLY (no sidecar call): the head's verdict on `vec`.

    {"domain": head_top, or "chat" when gated, "head_top", "head_conf",
     "gated", "reason"} — the same gate as `decide()` (chat gate + the
    ZOE_ROUTER_HEAD_MIN_CONF floor), at numpy cost. Used by the deterministic
    keyword lanes (fast_tiers.intent_gate) so the head is the authority over a
    keyword claim without paying the ~400 ms decode. None when the head is
    unavailable. NEVER raises.

    Policy-independent on purpose: under ZOE_ROUTER_POLICY=agree this is still
    the legacy 13-class head with its 0.5 gate + 0.70 floor. Those gates were
    measured for keyword arbitration on THAT head; the agree head's calibrated
    probabilities have no such measurement, and its four new areas (alarms,
    lookups, messages, routines) are names no keyword lane knows. Keeping it
    fixed also leaves the promotion's replay attributable to decide() alone.
    """
    try:
        import numpy as np

        head = _ensure_head()
        if head is None:
            return None
        proba = head.predict_proba(np.asarray(vec, dtype=np.float32)
                                   .reshape(1, -1))[0]
        i = int(proba.argmax())
        top, conf = str(head.classes_[i]), float(proba[i])
        reason = gate_reason(top, conf)
        return {"domain": "chat" if reason else top, "head_top": top,
                "head_conf": round(conf, 4), "gated": reason is not None,
                "reason": reason}
    except Exception as exc:
        logger.warning("two_stage head_verdict failed (non-fatal): %s", exc)
        return None


def decide(text: str, vec) -> Optional[dict]:
    """Full two-stage decision for `text` given its (normalized) embedding.

    Returns a decision dict or None (= caller keeps its existing behavior):
      {"tool": str|None, "domain": str, "args": {...}, "shortlist": [...],
       "head_top": str, "head_conf": float, "gated": bool, "ms": float}
    plus "reason" (chat_top | below_gate | low_conf) on a gated decision.
    tool None + domain "chat" = confident no-tool (gate abstain or the
    decoder's chat escape). None = infrastructure failure → brain fallback.
    NEVER raises. ZOE_ROUTER_POLICY=agree → `_decide_agree` (same contract,
    additive fields); legacy (the default) is the body below, unchanged.
    """
    if policy() == "agree":
        return _decide_agree(text, vec)
    try:
        import numpy as np

        head = _ensure_head()
        if head is None:
            return None
        t0 = time.perf_counter()
        proba = head.predict_proba(np.asarray(vec, dtype=np.float32)
                                   .reshape(1, -1))[0]
        order = proba.argsort()[::-1]
        classes = head.classes_
        top = str(classes[order[0]])
        conf = float(proba[order[0]])
        shortlist = [str(c) for c in classes[order] if c != "chat"][:3]
        base = {"shortlist": shortlist, "head_top": top,
                "head_conf": round(conf, 4)}
        reason = gate_reason(top, conf)
        if reason is not None:
            return {**base, "tool": None, "domain": "chat", "args": {},
                    "gated": True, "reason": reason,
                    "ms": round((time.perf_counter() - t0) * 1000, 1)}
        legal = [n for d in shortlist for n in DOMAIN_TOOLS.get(d, [])]
        if not legal:
            return None
        raw = _post_sidecar(text, build_grammar(legal))
        name, args = parse_call(raw)
        name, args = validate_call(name, args, legal)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if name is None:
            # decoder chose the chat escape (or emitted junk): no tool call
            return {**base, "tool": None, "domain": "chat", "args": {},
                    "gated": False, "ms": ms}
        return {**base, "tool": name, "domain": TOOL_DOMAIN.get(name, "chat"),
                "args": args, "gated": False, "ms": ms}
    except Exception as exc:  # sidecar down/timeout/anything → brain fallback
        logger.warning("two_stage decide failed (non-fatal, → fallback): %s",
                       exc)
        return None
