#!/usr/bin/env python3
"""Lab for the b13004 swa-full state patch: does a restored prompt resume at depth?

Starts a scratch llama-server (CPU, loopback only) on a small iswa model, then:

  1. sends prompt A (long shared prefix + tail A),
  2. pushes A out of the slot with unrelated short prompts (forces a save of A
     into the host prompt cache),
  3. sends prompt B = A's text cut DEEP bytes before its end + a different tail
     (and a SHALLOW control cut within the 512-token window),
  4. reports prompt_n / cache_n per request, the per-entry state size the server
     logs, and a cold-server completion of B for a byte-identical correctness check.

Run it once per binary / env setting; compare the printed tables.
Stdlib only.  Nothing here touches the live brain: pick a scratch port.

  python3 scripts/perf/swa_full_state_lab.py --server ~/llama.cpp-b13004-swafix/build-cpu/bin/llama-server \
      --model ~/models/functiongemma-router/functiongemma-270m-zoe-functok-gen3r5-Q8_0.gguf \
      --label patched --json out-patched.json
  LLAMA_SWA_FULL_STATE=0 python3 ... --label stock-behaviour --json out-stock.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

WORDS = ("amber basil cedar dune ember fjord grove harbor iris juniper kelp lumen maple nectar "
         "onyx pebble quartz river sable tundra umber velvet willow xenon yarrow zephyr").split()


def filler(n_words: int, seed: int) -> str:
    out = []
    x = seed
    for i in range(n_words):
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        out.append(WORDS[x % len(WORDS)] + (" %d" % (x % 97) if i % 7 == 0 else ""))
    return " ".join(out)


def post(port: int, path: str, body: dict, timeout: int = 600) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def tokens(port: int, text: str) -> list[int]:
    return post(port, "/tokenize", {"content": text, "add_special": False})["tokens"]


def detok(port: int, toks: list[int]) -> str:
    return post(port, "/detokenize", {"tokens": toks})["content"]


def complete(port: int, prompt, n_predict: int = 12, cache_prompt: bool = True) -> dict:
    r = post(port, "/completion", {"prompt": prompt, "n_predict": n_predict, "temperature": 0,
                                   "seed": 1, "cache_prompt": cache_prompt, "samplers": ["temperature"]})
    t = r.get("timings", {})
    return {"text": r["content"], "prompt_n": t.get("prompt_n"), "cache_n": t.get("cache_n"),
            "prompt_ms": round(t.get("prompt_ms", 0), 1), "tokens_cached": r.get("tokens_cached")}


UP_WAIT_S = 240


def port_free(port: int) -> bool:
    """True when nothing is listening on (or has bound) 127.0.0.1:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        try:
            sk.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def serves_nonce(port: int, nonce: str) -> bool:
    """True when the server answering on the port reports THIS run's alias (so it is the process we spawned, not another
    server that already held the port)."""
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/props", timeout=2).read().decode("utf-8", "replace")
    except Exception:
        return False
    return nonce in body


class Server:
    def __init__(self, a, cache_ram: int, log: str):
        self.port = a.port
        if not port_free(self.port):
            raise SystemExit(f"refusing: port {self.port} is already in use (another server, maybe the live brain); pick a free scratch port")
        nonce = "swa-lab-" + uuid.uuid4().hex
        cmd = ["nice", "-n", "19", a.server, "-m", a.model, "--host", "127.0.0.1", "--port", str(a.port),
               "--alias", nonce,
               "--swa-full", "--parallel", "1", "--cache-ram", str(cache_ram), "--ctx-size", str(a.ctx),
               "-t", str(a.threads), "-lv", "4", "--no-warmup"]
        self.logf = open(log, "w")
        self.p = subprocess.Popen(cmd, stdout=self.logf, stderr=subprocess.STDOUT)
        for _ in range(UP_WAIT_S):
            time.sleep(1)
            if self.p.poll() is not None:
                raise SystemExit("server died; see " + log)
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2).read()
            except Exception:
                continue
            if serves_nonce(self.port, nonce):     # up AND ours: the child is alive and the server on the port carries our alias
                return
        self.stop()
        raise SystemExit("server did not come up")

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(30)
        except Exception:
            self.p.kill()
        self.logf.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--port", type=int, default=18093)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--cache-ram", type=int, default=256)
    ap.add_argument("--prefix-words", type=int, default=2600)
    ap.add_argument("--deep", type=int, default=1000, help="tokens cut off A's end for the deep case")
    ap.add_argument("--shallow", type=int, default=200, help="tokens cut off A's end for the shallow case")
    ap.add_argument("--label", default="run")
    ap.add_argument("--log-dir", default="/tmp", help="where the server logs go (default /tmp)")
    ap.add_argument("--json")
    a = ap.parse_args()
    if a.port < 1024 or a.port == 11434:
        raise SystemExit("refusing: pick a scratch port, never the live brain")

    log = os.path.join(a.log_dir, f"swa_full_state_lab_{a.label}.log")
    base = filler(a.prefix_words, 7)
    tail_a = " Question: what is the colour of the sea? Answer:"
    results: dict = {"label": a.label, "env_LLAMA_SWA_FULL_STATE": os.environ.get("LLAMA_SWA_FULL_STATE")}

    srv = Server(a, a.cache_ram, log)
    try:
        ta = tokens(srv.port, base + tail_a)
        results["len_A_tokens"] = len(ta)
        prompt_a = base + tail_a
        results["A"] = complete(srv.port, prompt_a)

        def evict():
            for i in range(4):  # unrelated prompts: the single slot swaps, A goes to the host cache
                complete(srv.port, filler(40, 100 + i) + " Say hi.", 4)

        cases = {}
        for name, cut in (("deep", a.deep), ("shallow", a.shallow)):
            # A must be the entry sitting in the host cache for each case (a restore consumes the entry)
            results[f"A_before_{name}"] = complete(srv.port, prompt_a)
            evict()
            b_prefix = detok(srv.port, ta[:len(ta) - cut])
            prompt_b = b_prefix + " Question: name a river in Europe. Answer: The"
            cases[name] = {"cut_tokens": cut, "prompt": prompt_b, **complete(srv.port, prompt_b)}
            results[name] = {k: v for k, v in cases[name].items() if k != "prompt"}
        results["b_len_tokens"] = {k: len(tokens(srv.port, v["prompt"])) for k, v in cases.items()}
    finally:
        srv.stop()

    # server-side facts
    txt = open(log, errors="replace").read()
    results["saving_prompt_lines"] = re.findall(r".*saving prompt with length.*", txt)[:6]
    results["restore_lines"] = re.findall(r".*(?:selected slot by LRU|restoring|restored|get_reuse|similarity).*", txt)[:12]

    # cold reference: a FRESH server per control (a shared one would carry the deep run's KV state into the shallow one, so the
    # second "cold" answer would not be cold) and cache_prompt=false, so no prompt cache of any kind is involved
    for name in ("deep", "shallow"):
        cold = Server(a, a.cache_ram, f"{log}.cold-{name}")
        try:
            c = complete(cold.port, cases[name]["prompt"], cache_prompt=False)
        finally:
            cold.stop()
        results[name]["cold_text"] = c["text"]
        results[name]["cold_prompt_n"] = c["prompt_n"]
        results[name]["byte_identical_to_cold"] = c["text"] == cases[name]["text"]

    print(json.dumps(results, indent=2))
    if a.json:
        json.dump(results, open(a.json, "w"), indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
