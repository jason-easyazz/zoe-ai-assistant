#!/usr/bin/env python3
"""Verify the router promotion artefacts against services/zoe-data/models/router_manifest.json.

The manifest pins (file name, byte size, sha256) for:
  * the committed stage-1 head files of ZOE_ROUTER_POLICY=agree (router_head_agree.*)
  * the stage-2 GGUF the sidecar must serve for `agree` (never committed: it lives in
    /home/zoe/models/lab/ until the switch-on copies it), and the r2 GGUF it replaces
    (the rollback target)
  * the stage-2 routing-token map (tool -> K of <unusedK>)

  # committed head files + tool map vs router_two_stage (CI-safe, no GGUF needed):
  python3 scripts/maintenance/verify_router_manifest.py
  # switch-on / rollback: also verify a GGUF on disk (name, size, sha256):
  python3 scripts/maintenance/verify_router_manifest.py --gguf /path/to/file.gguf
  python3 scripts/maintenance/verify_router_manifest.py --gguf /path/to/r2.gguf --role rollback

Exit 0 = every check passed; 1 = a mismatch (each printed as FAIL); 2 = usage/IO error.
Read-only: it never writes, copies or moves anything.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SVC = REPO / "services" / "zoe-data"
MANIFEST = SVC / "models" / "router_manifest.json"
FORMAT = "zoe-router-manifest/1"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_file(path: Path, want: dict, label: str) -> list[str]:
    """Problems with `path` against a {file, bytes, sha256} entry (empty = ok)."""
    if path.name != want["file"]:
        return [f"{label}: name {path.name} != {want['file']}"]
    if not path.is_file():
        return [f"{label}: {path} missing"]
    size = path.stat().st_size
    if size != int(want["bytes"]):
        return [f"{label}: {path.name} is {size} bytes, manifest says {want['bytes']}"]
    digest = sha256(path)
    if digest != want["sha256"]:
        return [f"{label}: {path.name} sha256 {digest[:16]}… != manifest {want['sha256'][:16]}…"]
    return []


def check(manifest_path: Path = MANIFEST, gguf: str | None = None, role: str = "agree",
          models_dir: Path | None = None) -> list[str]:
    man = json.loads(manifest_path.read_text(encoding="utf-8"))
    if man.get("format") != FORMAT:
        return [f"manifest format {man.get('format')!r} != {FORMAT!r}"]
    models_dir = models_dir or manifest_path.parent
    problems: list[str] = []
    for entry in man["head_files"]:
        problems += check_file(models_dir / entry["file"], entry, "head")
    sys.path.insert(0, str(SVC))
    import router_two_stage as rts  # noqa: E402 — the service's own constants

    tm = man["tool_map"]
    if tm["tools"] != rts.AGREE_TOOL_INDEX or tm["chat"] != rts.AGREE_CHAT_INDEX:
        problems.append("tool_map: manifest != router_two_stage.AGREE_TOOL_INDEX/AGREE_CHAT_INDEX")
    if tm.get("token_id_base") != rts.AGREE_TOKEN_ID_BASE:
        problems.append("tool_map: token_id_base != router_two_stage.AGREE_TOKEN_ID_BASE")
    if tm["tool_area"] != rts.AGREE_TOOL_AREA:
        problems.append("tool_map: tool_area != router_two_stage.AGREE_TOOL_AREA")
    if gguf:
        key = "gguf" if role == "agree" else "rollback_gguf"
        problems += check_file(Path(gguf), man[key], key)
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", type=Path, default=MANIFEST)
    ap.add_argument("--gguf", help="also verify this GGUF file (name, size, sha256)")
    ap.add_argument("--role", choices=("agree", "rollback"), default="agree",
                    help="which manifest GGUF entry --gguf must match (default agree)")
    a = ap.parse_args(argv)
    try:
        problems = check(a.manifest, a.gguf, a.role)
    except (OSError, KeyError, ValueError) as exc:
        print(f"ERROR {exc}")
        return 2
    for p in problems:
        print(f"FAIL {p}")
    if not problems:
        print("ok   router manifest: head files, tool map" + (f", {a.role} GGUF" if a.gguf else ""))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
