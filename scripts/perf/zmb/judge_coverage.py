"""Does every ability Zoe has carry its own test cells? (the judge, build step 2 of 9; nothing is judged live yet)

    python3 scripts/perf/zmb/judge_coverage.py            # the table, in plain words
    python3 scripts/perf/zmb/judge_coverage.py --missing  # only the abilities still missing cells
    python3 scripts/perf/zmb/judge_coverage.py --json     # machine-readable

Abilities are DISCOVERED (``services/zoe-data/abilities.py``); real cells live in ``services/zoe-data/tests/cells/*.json``
(step-1 shape, ``judge_cells``); the seeds in ``judge_seeds/`` are examples and are not counted. Every ability needs:

    must_do   a must_do cell (a night job's ``night_output`` cell counts)
    must_not  a must_not cell (a ``near_miss`` look-alike counts)
    must_ask  a must_ask cell (not for night jobs: nobody is there to ask)
    held_out  at least one cell marked held_out

The rule is ENFORCED for tools, router domains, intents and night jobs (``abilities.ENFORCED``); mode flags are shown in
the table but never required to have cells (a flag gates an ability that carries its own).

``UNCOVERED`` (``services/zoe-data/tests/cells/_uncovered.json``) names the enforced abilities that still lack cells. It
may only SHRINK, provably: it must EQUAL ``BASELINE`` (``_uncovered_baseline.json``, whose sha256 is pinned in
``tests/unit/test_judge_coverage.py``). An ability that gains its cells leaves both files and the pinned hash changes with
it, so the baseline is always exactly what may still be uncovered; putting one back needs a baseline and hash edit,
which the docs forbid without the owner. ``check`` fails on (a) an
enforced ability not on the list that lacks a required kind (a new tool cannot land without cells), (b) an entry that is
now fully covered (remove it), (c) an entry that no longer exists or is not enforced, (d) a cell whose ability does not
exist, (e) an entry that is not in the baseline (a swap or an addition), (f) a baseline entry that left the list
(remove it from the baseline too). Offline and model-free: reads files only.
Exit 1 when ``check`` finds a problem.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

REPO = Path(__file__).resolve().parents[3]
CELLS_DIR = REPO / "services" / "zoe-data" / "tests" / "cells"
UNCOVERED = CELLS_DIR / "_uncovered.json"
BASELINE = CELLS_DIR / "_uncovered_baseline.json"
REQUIRED = ("must_do", "must_not", "must_ask", "held_out")
#: which cell kinds satisfy a required kind
COUNTS_AS = {"must_do": ("must_do", "night_output"), "must_not": ("must_not", "near_miss"), "must_ask": ("must_ask",)}
_WORDS = {"must_do": "must-do", "must_not": "must-not", "must_ask": "must-ask", "held_out": "held-out"}

for _p in (REPO / "scripts" / "perf", REPO / "services" / "zoe-data"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from zmb import judge_cells as jc  # noqa: E402


def required_for(ability_kind: str) -> "tuple[str, ...]":
    return tuple(k for k in REQUIRED if not (ability_kind == "job" and k == "must_ask"))


def load_real_cells(cells_dir: Path = CELLS_DIR) -> "list[jc.JudgeCell]":
    """Every ``*.json`` in ``cells_dir`` except ``_``-prefixed files, each cell validated (``validate_set``: ids unique,
    oracle 1.0, broken fails). An invalid cell raises: a bad cell must never count as coverage."""
    cells = [c for p in sorted(cells_dir.glob("*.json")) if not p.name.startswith("_") for c in jc.load_cells(p)]
    jc.validate_set(cells)
    return cells


def load_uncovered(path: Path = UNCOVERED) -> "list[str]":
    """The ``uncovered`` key list of ``path`` (the live list, or the frozen ``BASELINE``: same shape)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    keys = doc.get("uncovered") if isinstance(doc, dict) else None
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ValueError(f"{path.name}: needs an 'uncovered' list of ability keys")
    return keys


def coverage(abilities: "Iterable[Mapping[str, Any]]", cells: "Iterable[jc.JudgeCell]") -> "dict[str, dict]":
    """ability key -> {kind, protected, must_do, must_not, must_ask, held_out (counts), missing: [required kinds absent]}."""
    cells = list(cells)
    out: dict[str, dict] = {}
    for a in abilities:
        mine = [c for c in cells if c.ability == a["key"]]
        row: dict[str, Any] = {"kind": a["kind"], "protected": a["protected"]}
        for req, kinds in COUNTS_AS.items():
            row[req] = sum(c.kind in kinds for c in mine)
        row["held_out"] = sum(c.held_out for c in mine)
        row["missing"] = [k for k in required_for(a["kind"]) if not row[k]]
        out[a["key"]] = row
    return out


def check(abilities: "Iterable[Mapping[str, Any]]", cells: "Iterable[jc.JudgeCell]", uncovered: "Iterable[str]",
          baseline: "Iterable[str]") -> "list[str]":
    """Plain-words problems; empty means the coverage rule holds."""
    import abilities as ab

    abilities, cells, uncovered, frozen = list(abilities), list(cells), list(uncovered), set(baseline)
    cov = coverage(abilities, cells)
    allowed = set(uncovered)
    problems = []
    for key, row in cov.items():
        if row["kind"] in ab.ENFORCED and row["missing"] and key not in allowed:
            problems.append(f"(a) {key} has no {', '.join(_WORDS[m] for m in row['missing'])} cell: a new ability ships "
                            f"its own cells (services/zoe-data/tests/cells/, docs/knowledge/judge-cells.md)")
    for key in sorted(allowed):
        if key in cov and not cov[key]["missing"]:
            problems.append(f"(b) {key} is fully covered now: remove it from {UNCOVERED.name} (the list only shrinks)")
        elif key not in cov or cov[key]["kind"] not in ab.ENFORCED:
            problems.append(f"(c) {key} is on {UNCOVERED.name} but Zoe no longer has it (or it is not enforced): remove it")
        if key not in frozen:
            problems.append(f"(e) {key} is on {UNCOVERED.name} but not in {BASELINE.name}: the list only "
                            "shrinks; write its cells instead")
    for key in sorted(frozen - allowed):
        problems.append(f"(f) {key} left {UNCOVERED.name}: remove it from {BASELINE.name} too and update the pinned "
                        "hash (the baseline shrinks with the list)")
    if len(allowed) != len(uncovered):
        problems.append(f"{UNCOVERED.name} names an ability twice")
    for key in sorted({c.ability for c in cells} - set(cov)):
        problems.append(f"(d) cells test {key}, which Zoe does not have (a typo, or the ability was removed)")
    return problems


def render(cov: "Mapping[str, dict]", *, missing_only: bool = False) -> str:
    by_kind: dict[str, int] = {}
    for row in cov.values():
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
    import abilities as ab

    enforced = [k for k, r in cov.items() if r["kind"] in ab.ENFORCED]
    done = [k for k in enforced if not cov[k]["missing"]]
    lines = [f"Zoe has {len(cov)} abilities ({', '.join(f'{n} {k}s' for k, n in sorted(by_kind.items()))}).",
             f"Of the {len(enforced)} that must carry cells (mode flags are shown, not required), {len(done)} have every "
             f"kind they need and {len(enforced) - len(done)} still miss some.", ""]
    for key, r in sorted(cov.items()):
        if missing_only and not r["missing"]:
            continue
        have = ", ".join(f"{_WORDS[k]} {r[k]}" for k in REQUIRED)
        state = "covered" if not r["missing"] else "missing " + ", ".join(_WORDS[m] for m in r["missing"])
        state += "" if r["kind"] in ab.ENFORCED else " (reported only)"
        lines.append(f"{key:<46} {have:<52} {state}{'  [protected]' if r['protected'] else ''}")
    return "\n".join(lines)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--missing", action="store_true", help="only list abilities still missing cells")
    ap.add_argument("--json", action="store_true", help="print the coverage table and problems as JSON")
    args = ap.parse_args(argv)
    import abilities as ab

    found, cells = ab.abilities(), load_real_cells()
    cov, problems = coverage(found, cells), check(found, cells, load_uncovered(), load_uncovered(BASELINE))
    if args.json:
        print(json.dumps({"coverage": cov, "problems": problems}, indent=1, sort_keys=True))
    else:
        print(render(cov, missing_only=args.missing))
        print("\n" + ("\n".join(problems) if problems else "The coverage rule holds."))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
