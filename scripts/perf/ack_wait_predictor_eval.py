#!/usr/bin/env python3
"""How well does the early-acknowledgement wait predictor (voice_spacer.predict_wait_s) match real brain turns?

Reads zoe-data logs (``~/.zoe-logs/zoe-data.app.log*`` by default) and joins, per brain turn, the ``VOICE TIMING ... path=stream``
row (brain_ttft_ms, session) with the ``ROUTER_SHADOW`` row before it (routed domain, utterance LENGTH - the log carries a
hash and a length, never words), the previous brain turn on the same session and the last ``brain prewarm``. The real wait is
``brain_ttft_ms`` + the predictor's own synthesis allowance; the predicted wait is ``predict_wait_s`` fed the same signals.
Prints agreement at each threshold. Counts and timings only.

2026-12-05, 72 live brain turns (11-15..12-05):
    threshold 1.2 s (tool ack)  agree 100 %  (72 of 72 brain turns had content later than 1.2 s after the slot)
    threshold 2.0 s (chat ack)  agree 88 %   (63 slow predicted slow, 9 acks on turns whose content came 1.5-2 s, 0 slow missed)
Brain turns are almost always slow (TTFT p10 1.3 s): the predictor's job is to keep the ack off the fast lanes.

    python3 scripts/perf/ack_wait_predictor_eval.py [LOG ...]
"""
from __future__ import annotations

import datetime as dt
import glob
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "zoe-data"))

_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\+\d{4}")


def _events(paths: list[str]) -> list[tuple]:
    ev = []
    for f in paths:
        for line in open(f, errors="replace"):
            m = _TS.match(line)
            if not m or "routers.voice_tts" not in line:
                continue
            t = dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
            if "VOICE TIMING" in line and "path=stream" in line:
                ttft = re.search(r"brain_ttft_ms=(\d+)", line)
                ev.append((t, "vt", {"ttft": int(ttft.group(1)) if ttft else None,
                                     "session": re.search(r"session=(\S+)", line).group(1)}))
            elif "ROUTER_SHADOW" in line:
                mm = re.search(r"len=(\d+) .*routed=(\w+)", line)
                if mm:
                    ev.append((t, "rt", {"len": int(mm.group(1)), "dom": mm.group(2)}))
            elif "brain prewarm" in line:
                ev.append((t, "warm", {}))
    ev.sort(key=lambda e: e[0])
    return ev


def rows(paths: list[str]) -> list[dict]:
    ev = _events(paths)
    out, last_vt, last_warm = [], {}, None
    for i, (t, kind, v) in enumerate(ev):
        if kind == "warm":
            last_warm = t
            continue
        if kind != "vt" or not v["ttft"]:
            continue
        rt = None
        for j in range(i - 1, max(-1, i - 30), -1):
            if ev[j][1] == "vt":
                break
            if ev[j][1] == "rt" and (t - ev[j][0]).total_seconds() < 40:
                rt = ev[j][2]
                break
        prev = last_vt.get(v["session"])
        last_vt[v["session"]] = t
        out.append({"ttft_s": v["ttft"] / 1000.0, "dom": (rt or {}).get("dom", ""), "len": (rt or {}).get("len", 0),
                    "gap_s": (t - prev).total_seconds() if prev else None,
                    "warm_s": (t - last_warm).total_seconds() if last_warm else None})
    return out


def evaluate(data: list[dict], threshold_s: float) -> dict:
    import voice_spacer as vs

    tp = fp = tn = fn = 0
    for r in data:
        vs.reset()
        now = 10_000.0
        if r["gap_s"] is not None:
            vs.note_brain_dispatch("p", now - r["gap_s"])
        if r["warm_s"] is not None:
            vs.note_prewarm("p", now - r["warm_s"])
        predicted = vs.predict_wait_s(r["dom"], "x" * int(r["len"] or 0), "p", now=now)
        actual = r["ttft_s"] + vs.PRED_SYNTH_S
        a, b = actual > threshold_s, predicted > threshold_s
        tp += a and b
        fp += b and not a
        tn += (not a) and (not b)
        fn += a and not b
    n = max(1, len(data))
    return {"n": len(data), "agree": (tp + tn) / n, "tp": tp, "fp": fp, "tn": tn, "fn": fn}


def main(argv: list[str]) -> int:
    paths = argv or sorted(glob.glob(os.path.expanduser("~/.zoe-logs/zoe-data.app.log*")))
    data = rows(paths)
    for th in (1.2, 2.0, 2.5):
        r = evaluate(data, th)
        print(f"threshold {th:.1f}s n={r['n']} agree={r['agree']:.0%} slow->ack={r['tp']} fast->ack={r['fp']} "
              f"fast->silent={r['tn']} slow->silent={r['fn']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
