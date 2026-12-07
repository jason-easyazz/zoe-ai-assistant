#!/usr/bin/env python3
"""Evidence plumbing for the batched voice probe (landing_batch.sh / land_voice_pr.sh; ZOE_LANDING_BATCH_PROBE).

ONE replay probe ran on a combined tree (origin/main + several PR heads merged in queue order). Each member PR then needs
evidence in the format the lander and the gates already read: the probe artifact (`~/.cache/zoe/voice_regression_last.json`
shape) whose `revision.commit` / `revision.tree` name the commit about to be merged. This helper does exactly three things:

  write   record, per member PR, what was probed: the artifact, the PR head that was merged into the combined tree, and the
          PREFIX commit (main + every member up to and including this one) with its tree. <out>.json
  bind    install the evidence for a PR head <head> into the artifact slot - ONLY if <head> is that PR's own history (the
          probed PR head is an ancestor of it) AND the tree diff prefix-tree -> <head>-tree touches nothing voice-relevant
          AND no voice-relevant file of the prefix tree was modified / deleted in the PROBED final tree (prefix -> combined: NO voice-relevant add, edit, delete or retype),
          decided by voice_gate_check.reusable_evidence (the same checker the gates and `rebind` use; the LIVE checkout's copy).
          The common case is exact: after the earlier members squash-merged, `gh pr update-branch` gives a head whose tree IS
          the probed prefix tree. The written artifact is the probe's, with revision.commit/tree rewritten to <head> (the replay's ORIGINAL commit / tree stay in
          `probed_revision` and `batch.replay_commit` / `replay_tree`) and a `batch` provenance block - never a pass for code that was not in the probed tree.
  retag   the same rewrite WITHOUT the reuse check, used only to file a FAILED single-PR probe under the PR's own head (so the
          voice loop's retry / park decision reads it like any per-PR failure).

Exit codes: 0 ok, 1 refused (reason on stdout), 2 usage / unreadable.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path


def _git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, "-c", "core.fsmonitor=false", "--no-pager", *args],
                       capture_output=True, text=True, timeout=60)
    return r.stdout.strip() if r.returncode == 0 else ""


def _checker(path: str):
    spec = importlib.util.spec_from_file_location("voice_gate_check_for_batch", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _rewrite(artifact: dict, commit: str, tree: str, batch: dict) -> dict:
    out = json.loads(json.dumps(artifact))
    rev = dict(out.get("revision") or {})
    # the replay's OWN commit / tree ids are never lost: kept whole under ``probed_revision`` and named in the batch block, so a reader can always see
    # which tree the replay really ran on (``revision`` is only what the gates match a head against)
    out["probed_revision"] = json.loads(json.dumps(rev))
    batch = {**batch, "replay_commit": rev.get("commit", ""), "replay_tree": rev.get("tree", "")}
    rev["commit"], rev["tree"] = commit, tree
    out["revision"] = rev
    out["batch"] = batch
    return out


def cmd_write(a: argparse.Namespace) -> int:
    art = json.load(open(a.artifact))
    rec = {"pr": a.pr, "probed_head": a.probed_head, "prefix_commit": a.prefix_commit,
           "prefix_tree": _git(a.repo, "rev-parse", f"{a.prefix_commit}^{{tree}}"),
           "combined_commit": a.combined_commit, "members": a.members.split(","), "artifact": art}
    if not rec["prefix_tree"]:
        print("cannot resolve the prefix tree")
        return 2
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    tmp = a.out + ".tmp"
    json.dump(rec, open(tmp, "w"))
    Path(tmp).replace(a.out)
    return 0


def _batch_block(rec: dict, head: str, why: str) -> dict:
    return {"probed_in_combination": True, "combined_commit": rec["combined_commit"], "members": rec["members"],
            "pr": rec["pr"], "pr_head_in_combined_tree": rec["probed_head"], "prefix_commit": rec["prefix_commit"],
            "bound_head": head, "why": why}


def cmd_bind(a: argparse.Namespace) -> int:
    try:
        rec = json.load(open(a.evidence))
    except (OSError, ValueError) as exc:
        print(f"batch evidence unreadable ({type(exc).__name__})")
        return 2
    head = a.head.strip().lower()
    probed_head = rec["probed_head"]
    anc = subprocess.run(["git", "-C", a.repo, "merge-base", "--is-ancestor", probed_head, head], capture_output=True).returncode
    if anc != 0:
        print(f"PR head {head[:8]} does not contain the probed PR head {probed_head[:8]} (rebased / force-pushed): not this probe's evidence")
        return 1
    mod = _checker(a.checker)
    ok, why, _blocking = mod.reusable_evidence(Path(a.repo), rec["prefix_commit"], head, require_ancestor=False,
                                               recorded_tree=rec["prefix_tree"])
    if not ok:
        print(why)
        return 1
    # The probe ran on the FINAL combined tree, not on this member's prefix. The prefix-vs-head check above says nothing about code a LATER member
    # changed: if the combined tree differs from the prefix tree in ANY voice-relevant file (added, modified, deleted, retyped), what was probed is not
    # what this member ships - refuse, and the member lands alone through the serial gate.
    combined = str(rec.get("combined_commit") or "")
    try:
        later = mod.tree_changes(Path(a.repo), rec["prefix_commit"], combined)
        patterns = mod.voice_path_patterns()
    except Exception as exc:  # noqa: BLE001 - uncertain refuses
        print(f"cannot compare the probed combined tree with the prefix tree ({type(exc).__name__}) - not bound, re-probe alone")
        return 1
    unprobed = []
    for status, old_mode, new_mode, path in later:
        # ANY voice-relevant difference refuses - an ADDED file too: a later member can repair this one by adding a module this member imports,
        # so this member alone was never probed. The voice-relevant part of the probed tree must equal this member's prefix tree.
        if path.startswith("\0undecodable:") or status not in ("A", "M", "D") or mod.reuse_relevance(path, patterns):
            unprobed.append(path.replace("\0undecodable:", ""))
    if unprobed:
        print(f"the probed combined tree changed voice-relevant file(s) this member's prefix already had ({', '.join(unprobed[:8])}): "
              "that version was never probed - not bound; this PR lands alone")
        return 1
    tree = _git(a.repo, "rev-parse", f"{head}^{{tree}}")
    if not tree:
        print("cannot resolve the head's tree")
        return 1
    out = _rewrite(rec["artifact"], head, tree, _batch_block(rec, head, why))
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    tmp = a.out + ".tmp"
    json.dump(out, open(tmp, "w"))
    Path(tmp).replace(a.out)
    print(f"batch evidence bound to {head[:8]}: {why}")
    return 0


def cmd_retag(a: argparse.Namespace) -> int:
    art = json.load(open(a.artifact))
    tree = _git(a.repo, "rev-parse", f"{a.head}^{{tree}}")
    out = _rewrite(art, a.head, tree or (art.get("revision") or {}).get("tree", ""),
                   {"probed_in_combination": True, "pr": a.pr, "failed": True, "members": a.members.split(",")})
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    json.dump(out, open(a.out, "w"))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write")
    for n in ("repo", "artifact", "pr", "probed-head", "prefix-commit", "combined-commit", "members", "out"):
        w.add_argument("--" + n, required=True)
    b = sub.add_parser("bind")
    for n in ("repo", "evidence", "head", "checker", "out"):
        b.add_argument("--" + n, required=True)
    r = sub.add_parser("retag")
    for n in ("repo", "artifact", "head", "pr", "members", "out"):
        r.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    return {"write": cmd_write, "bind": cmd_bind, "retag": cmd_retag}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())
