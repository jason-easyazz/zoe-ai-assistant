#!/usr/bin/env python3
"""Measure the SERVED two-stage router: the real `router_two_stage.decide()` against a real llama-server.

Not a simulation: every case goes through services/zoe-data/router_two_stage.decide() (head, gate, grammar,
HTTP to the sidecar, parsing, agreement check, hand-backs) under ZOE_ROUTER_POLICY=<policy>, with
ZOE_ROUTER_SIDECAR_URL=<url>. Stage-1 input is the cached bge-small embedding the lab already holds
(router-90-campaign/scratch/emb_cache.npz, keyed by sha1(text) — the same fastembed model + L2
normalisation semantic_router.embed uses); a case with no cached embedding is skipped and counted.

Scoring = the lab rule (labs/functiongemma-finetune/e2e_two_stage.py): an acted turn is RIGHT iff the row is
not chat and the acted area (tool -> area, data/tool_areas_gen2.json) is in the row's accept_areas; acting on a
chat row is a chat false positive. tool_exact = acted tool == the row's tool. Two views are reported:
  served        what the house gets: a `no_executor` hand-back is a hand-back
  lab_view      the same decisions, counting a `no_executor` hand-back as acting with its candidate tool —
                the view the lab simulation scores (it has no notion of executors)
With --sim-dump (the stage-2 score dump of the same checkpoint) it also re-simulates the chosen rule per case
from the dump + the committed agree head and reports where the served decision differs from the simulation.

Sequential requests only (the sidecar runs --parallel 1); --gap-ms leaves room for live traffic when --url is
the production sidecar. Eval TEXT is never printed or written: the output holds aggregates (and, with
--per-case, ids + the decision's STRUCTURAL fields: tool argument VALUES can quote the eval wording, so only
their keys and count are written - per_case_record).

  python3 labs/router-90-campaign/measure_served.py --policy agree --url http://127.0.0.1:11446 \\
      --data-root <dir holding router-90-campaign/ and functiongemma-finetune/data/> \\
      --sim-dump v3=<r5 dump_v3.jsonl>,exam=<r5 dump_v2.jsonl> --out result.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
SVC = REPO / "services" / "zoe-data"
WATCH_TOOLS = ("recall_memory", "alarm", "memory_retire", "web_search", "send_message", "routine")


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def load_cases(root: Path, sets: list[str]) -> list[dict]:
    camp = root / "router-90-campaign"
    out = []
    if "v3" in sets:
        for r in jl(camp / "eval_v3.jsonl"):
            out.append(dict(r, set="v3"))
    if "exam" in sets or "select" in sets:
        split = json.loads((camp / "eval_v2.split.json").read_text())
        want = {i: s for s in ("select", "exam") if s in sets for i in split[s]}
        for r in jl(camp / "eval_v2.jsonl"):
            if r["id"] in want:
                out.append(dict(r, set=want[r["id"]]))
    if "dev" in sets:
        ta = json.loads((root / "functiongemma-finetune" / "data" / "tool_areas_gen2.json").read_text())["tool_area"]
        for i, r in enumerate(jl(root / "functiongemma-finetune" / "data" / "dev_v2.jsonl")):
            out.append(dict(id=f"dev-{i}", set="dev", text=r["text"], tool=r["tool"],
                            accept_areas=[ta[r["tool"]] if r["tool"] else "chat"], is_chat=not r["tool"]))
    return out


def pct(a: int, b: int):
    return round(100.0 * a / b, 2) if b else None


# Decision fields a per-case record may carry: names, numbers and flags only - never a tool argument VALUE.
PER_CASE_FIELDS = ("tool", "domain", "path", "reason", "policy", "head_top", "head_conf", "head_margin", "gated", "ms",
                   "candidate_tool", "retire_gap", "retire_problem", "shortlist")


def per_case_record(case: dict) -> dict:
    """One --per-case line: id, set, expected tool and the decision's structural fields; ``args`` becomes its KEYS
    and their count (an argument value can quote the eval wording: a note's content, a memory query)."""
    d = case.get("decision")
    rec = {"id": case["id"], "set": case["set"], "tool": case["tool"], "decision": None}
    if isinstance(d, dict):
        dec = {k: d[k] for k in PER_CASE_FIELDS if k in d}
        args = d.get("args") if isinstance(d.get("args"), dict) else {}
        dec["arg_keys"], dec["n_args"] = sorted(str(k) for k in args), len(args)
        rec["decision"] = dec
    return rec


def score(rows: list[dict], tool_area: dict, view: str) -> dict:
    """Aggregate one set. view = served | lab_view."""
    n = len(rows)
    acted = right = exact = chat_fp = failed = 0
    n_chat = sum(1 for r in rows if r["is_chat"])
    n_cmd = n - n_chat
    cmd_right = 0
    per_tool: dict[str, dict] = {}
    reasons: dict[str, int] = {}
    for r in rows:
        d = r["decision"]
        tool = None
        if d is None:
            failed += 1
        else:
            tool = d.get("tool")
            if tool is None and view == "lab_view" and d.get("reason") == "no_executor":
                tool = d.get("candidate_tool")
            if tool is None:
                reasons[str(d.get("reason") or ("chat_escape" if not d.get("gated") else "gated"))] = \
                    reasons.get(str(d.get("reason") or ("chat_escape" if not d.get("gated") else "gated")), 0) + 1
        exp = r["tool"] or "chat"
        t = per_tool.setdefault(exp, {"right": 0, "wrong": 0, "handed_back": 0, "no_executor": 0})
        if d is not None and d.get("reason") == "no_executor":
            t["no_executor"] += 1
        if not tool:
            t["handed_back"] += 1
            continue
        acted += 1
        ok = (not r["is_chat"]) and tool_area.get(tool) in r["accept_areas"]
        right += ok
        cmd_right += ok
        exact += tool == r["tool"]
        chat_fp += bool(r["is_chat"])
        t["right" if ok else "wrong"] += 1
    store = ("recall_memory", "remember_fact", "remember_emotional_moment")   # memory-area acts (guarded)
    dec = [(r, r["decision"] or {}) for r in rows]
    near = [(r, d) for r, d in dec if d.get("reason") == "retire_near"]
    retire = {"retire_unknown": sum(1 for _, d in dec if d.get("reason") == "retire_unknown"),
              "retire_rows_acted_in_memory_area": sum(1 for r, d in dec if r["tool"] == "memory_retire"
                                                  and d.get("tool") in store),
              "retire_rows_caught_by_guard": sum(1 for r, _ in near if r["tool"] == "memory_retire"),
              "guard_fired": len(near),
              "guard_cost_correct_rows": {t: sum(1 for r, d in near if r["tool"] == t and d.get("candidate_tool") in store
                                                 and tool_area.get(d.get("candidate_tool")) in r["accept_areas"])
                                          for t in store}}
    return {"retire_guard": retire,
            "n": n, "acted": acted, "right": right, "wrong": acted - right, "handed_back": n - acted,
            "failed_none": failed, "right_when_acts": pct(right, acted), "handled_right": pct(cmd_right, n_cmd),
            "exact_tool": pct(exact, acted), "chat_acted_on": f"{chat_fp}/{n_chat}",
            "handback_reasons": dict(sorted(reasons.items())),
            "watch_tools": {k: per_tool.get(k) for k in WATCH_TOOLS}}


def simulate(rows: list[dict], dumps: dict[str, Path], rts) -> dict:
    """Re-simulate P6/top-1/shortcut/c>=0.4 from a stage-2 score dump (e2e_sweep2 World.evaluate) per case."""
    head, cal = rts._ensure_agree()
    sc = {}
    names = None
    for p in dumps.values():
        lines = p.read_text().splitlines()
        hdr = json.loads(lines[0])
        names = names or hdr["names"]
        assert names == hdr["names"]
        for x in lines[1:]:
            if x.strip():
                d = json.loads(x)
                sc[d["id"]] = np.asarray(d["scores"], dtype=np.float64)
    ix = {n: i for i, n in enumerate(names)}
    sim = {}
    for r in rows:
        s = sc.get(r["id"])
        if s is None or r.get("vec") is None:
            continue
        P = rts.agree_proba(head, cal, r["vec"])
        cls = cal["classes"]
        o = np.argsort(-P)
        top, conf, margin = cls[o[0]], float(P[o[0]]), float(P[o[0]] - P[o[1]])
        nc = next(cls[i] for i in o if cls[i] != "chat")
        tool = None
        if top != "chat" and conf >= cal["floors"].get(top, 1.0) and margin >= cal["margin"]:
            legal = rts.AGREE_AREA_TOOLS[top]
            tool = max(legal, key=lambda t: s[ix[t]])
        elif top != "chat" and conf >= rts.AGREE_MIN_CONF:
            am = names[int(np.argmax(s))]
            if am != "chat" and rts.AGREE_TOOL_AREA[am] == nc:
                tool = am
        sim[r["id"]] = tool
    return sim


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--policy", choices=("legacy", "agree"), required=True)
    ap.add_argument("--url", required=True, help="sidecar base URL (lab port, or the live :11436 read-only)")
    ap.add_argument("--data-root", type=Path, required=True,
                    help="labs/ dir holding router-90-campaign/{eval_v3,eval_v2}.jsonl + split + scratch/emb_cache.npz "
                         "and functiongemma-finetune/data/tool_areas_gen2.json")
    ap.add_argument("--sets", default="v3,exam")
    ap.add_argument("--sim-dump", default="", help="v3=PATH,exam=PATH stage-2 score dumps (agree only)")
    ap.add_argument("--gap-ms", type=float, default=0.0, help="sleep between requests")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--per-case", type=Path, default=None,
                    help="ids + the decisions' structural fields (argument keys only, never a value or text)")
    ap.add_argument("--no-retire-guard", action="store_true",
                    help="LAB comparison only: run agree with the retire guard switched off (no second call)")
    a = ap.parse_args()

    os.environ["ZOE_ROUTER_POLICY"] = a.policy
    os.environ["ZOE_ROUTER_SIDECAR_URL"] = a.url
    sys.path.insert(0, str(SVC))
    import router_two_stage as rts
    if a.no_retire_guard:
        rts.AGREE_RETIRE_GUARDED = frozenset()

    root = a.data_root
    tool_area = json.loads((root / "functiongemma-finetune" / "data" / "tool_areas_gen2.json").read_text())["tool_area"]
    z = np.load(root / "router-90-campaign" / "scratch" / "emb_cache.npz", allow_pickle=False)
    cache = dict(zip(z["k"].tolist(), z["v"]))
    cases = load_cases(root, a.sets.split(","))
    if a.limit:
        cases = cases[: a.limit]
    skipped = 0
    lat = []
    t_all = time.time()
    for c in cases:
        v = cache.get(hashlib.sha1(c["text"].encode()).hexdigest())
        if v is None:
            skipped += 1
            c["decision"], c["vec"] = None, None
            continue
        c["vec"] = np.asarray(v, dtype=np.float32)
        t0 = time.perf_counter()
        c["decision"] = rts.decide(c["text"], c["vec"])
        lat.append((time.perf_counter() - t0) * 1000.0)
        del c["text"]
        if a.gap_ms:
            time.sleep(a.gap_ms / 1000.0)
    for c in cases:
        c.pop("text", None)
    kept = [c for c in cases if c["vec"] is not None]
    res = {"policy": a.policy, "url": a.url, "n_cases": len(cases), "skipped_no_embedding": skipped,
           "wall_s": round(time.time() - t_all, 1),
           "latency_ms": {"p50": round(float(np.percentile(lat, 50)), 1), "p95": round(float(np.percentile(lat, 95)), 1),
                          "max": round(float(np.max(lat)), 1)} if lat else None,
           "sets": {}}
    for s in a.sets.split(","):
        rows = [c for c in kept if c["set"] == s]
        if rows:
            res["sets"][s] = {"served": score(rows, tool_area, "served"),
                              "lab_view": score(rows, tool_area, "lab_view")}
    if a.policy == "agree" and a.sim_dump:
        dumps = {k: Path(p) for k, p in (x.split("=", 1) for x in a.sim_dump.split(","))}
        sim = simulate(kept, dumps, rts)
        for s in a.sets.split(","):
            rows = [c for c in kept if c["set"] == s and c["id"] in sim]
            if not rows:
                continue
            simrows = [dict(c, decision={"tool": sim[c["id"]]}) for c in rows]
            served_tool = lambda c: (c["decision"] or {}).get("tool") or (
                (c["decision"] or {}).get("candidate_tool") if (c["decision"] or {}).get("reason") == "no_executor" else None)
            diff_act = sum(1 for c in rows if bool(served_tool(c)) != bool(sim[c["id"]]))
            diff_tool = sum(1 for c in rows if served_tool(c) and sim[c["id"]] and served_tool(c) != sim[c["id"]])
            res["sets"][s]["simulation"] = score(simrows, tool_area, "served")
            res["sets"][s]["served_vs_simulation"] = {"n": len(rows), "act_differs": diff_act,
                                                      "tool_differs_when_both_act": diff_tool}
    a.out.write_text(json.dumps(res, indent=1, sort_keys=True) + "\n")
    if a.per_case:
        a.per_case.write_text("\n".join(json.dumps(per_case_record(c)) for c in kept) + "\n")
    print(json.dumps({k: v for k, v in res.items() if k != "sets"}))
    for s, d in res["sets"].items():
        for view, m in d.items():
            print(s, view, json.dumps({k: m[k] for k in m if k not in ("watch_tools", "handback_reasons", "retire_guard")}
                                      if isinstance(m, dict) and "watch_tools" in m else m))
    return 0


if __name__ == "__main__":
    sys.exit(main())
