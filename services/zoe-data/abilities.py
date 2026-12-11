"""abilities - every ability Zoe has, DISCOVERED from her own code (the judge, build step 2 of 9).

Why. The judge (docs/knowledge/judge-cells.md) must keep working as Zoe gains abilities nobody has thought of yet, so the
list of abilities is never hand-kept: it is read from the registries that define them, and a CI check
(``tests/unit/test_judge_coverage.py``) refuses an ability that has no test cells of its own.

What counts as an ability (``KINDS``), and where each one is read from:

    tool:<name>     the brain's tool registry (``self_model.registry()``, parsed from the sidecar's TypeScript)
    domain:<name>   the two-stage router's domains that unlock a tool (``self_model.router_domains()``)
    intent:<name>   every Tier-0 intent: a static scan of the service for ``Intent("<name>", ...)`` and
                    ``intent.name == / in`` literals (``intent_scan``); there is no single declared intent list, and the
                    scan is what keeps a new intent from arriving unseen. Sites that build an intent from a VARIABLE name
                    are reported as ``dynamic`` SITES (file, enclosing function, ordinal) and pinned one by one by a test
    job:<name>      the night window's model jobs (``MODEL_JOBS`` in ``scripts/night/night_window.py``, read as text:
                    scripts are not importable from the service)
    flag:<ZOE_X>    mode flags in ``flag_registry`` (an ``allowed`` list with ``off`` and at least one other mode); kind
                    ``mode``: REPORTED, not enforced (a flag gates an ability that carries its own cells)

``protected`` is True when the ability touches memory, forgetting, permissions, children or safety, which routes its
adoption to a human (design C1). It is DERIVED from metadata the code already declares, never guessed:

    * the Zoe OS kernel door (``os_shadow.AREAS``): an area whose closed verbs include ``memory.*`` (memory, forgetting),
      an adults-only verb (``*.adults``: permissions, safety), a given-routine verb (``*_given``: the child rule) or
      ``send.external`` (privacy: it leaves the house) is protected; an area with none of these is not. A tool
      takes its registry group's area, a mode flag its area's flag, a domain the union of its tools;
    * intents: ``zoe_pi_promotion.PRIVILEGED_INTENTS`` and ``guest_policy.USER_SCOPED_INTENTS`` (needs the member's
      identity) are protected; an intent that is BOTH household-safe (``guest_policy.PUBLIC_HOUSEHOLD_INTENTS``) and a
      side-effect-free read (``voice_speculation.SPECULATION_SAFE_INTENTS``) is not;
    * everything else has no such metadata and is marked protected (``protected_from`` starts with ``UNKNOWN``), the safe
      side: a human looks rather than the judge adopting alone.

Pure and offline: reads source files and stdlib-only registries; nothing at import time; no runtime caller changes
behaviour (nothing in the serving path calls this module).
"""
from __future__ import annotations

import ast
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
NIGHT_WINDOW = REPO / "scripts" / "night" / "night_window.py"
KINDS = ("tool", "domain", "intent", "job", "mode")
#: the kinds the coverage rule ENFORCES; a mode flag gates an ability that has its own cells, so it is reported only
ENFORCED = ("tool", "domain", "intent", "job")
UNKNOWN = "no protection metadata"
#: where an intent may be declared: the service's top-level modules and its routers (never its tests)
INTENT_GLOBS = ("*.py", "routers/*.py")
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def _rel(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(REPO))
    except ValueError:
        return str(path)


# ── protection metadata ──────────────────────────────────────────────────────────────────────────────────────────────

def _verb_classes(verbs: Iterable[str]) -> "set[str]":
    out: set[str] = set()
    for v in verbs:
        if v.startswith("memory."):
            out.add("forgetting" if v == "memory.forget" else "memory")
        if v.endswith(".adults"):
            out.add("adults-only")
        if v.endswith("_given"):
            out.add("children")
        if v == "send.external":
            out.add("privacy")
    return out


@lru_cache(maxsize=1)
def door_areas() -> "dict[str, tuple[str, frozenset]]":
    """area -> (its flag, the protected classes its closed verbs carry), from the kernel door's ``AREAS``."""
    import os_shadow

    return {name: (a.flag, frozenset(_verb_classes(a.verbs))) for name, a in os_shadow.AREAS.items()}


def _literal_strings(path: Path, name: str) -> "frozenset[str]":
    """The string constants assigned to module-level ``name`` in ``path`` (read as source: no import)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return frozenset()
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == name for t in targets) and node.value is not None:
            return frozenset(n.value for n in ast.walk(node.value) if isinstance(n, ast.Constant) and isinstance(n.value, str))
    return frozenset()


@lru_cache(maxsize=1)
def intent_policy() -> "dict[str, frozenset]":
    return {"privileged": _literal_strings(HERE / "zoe_pi_promotion.py", "PRIVILEGED_INTENTS"),
            "user_scoped": _literal_strings(HERE / "guest_policy.py", "USER_SCOPED_INTENTS"),
            "public": _literal_strings(HERE / "guest_policy.py", "PUBLIC_HOUSEHOLD_INTENTS"),
            "read_only": _literal_strings(HERE / "voice_speculation.py", "SPECULATION_SAFE_INTENTS")}


def _area_verdict(area: str, doors: Mapping[str, Any]) -> "tuple[bool, str]":
    if area not in doors:
        return True, f"{UNKNOWN} (no kernel door area {area!r})"
    classes = sorted(doors[area][1])
    if classes:
        return True, f"kernel door area {area!r}: {', '.join(classes)} verbs"
    return False, f"kernel door area {area!r}: no memory, forget, adults-only, child or outside-send verb"


def _intent_verdict(name: str, pol: Mapping[str, frozenset]) -> "tuple[bool, str]":
    if name in pol["privileged"]:
        return True, "privileged (zoe_pi_promotion.PRIVILEGED_INTENTS)"
    if name in pol["user_scoped"]:
        return True, "needs the member's identity (guest_policy.USER_SCOPED_INTENTS)"
    if name in pol["public"] and name in pol["read_only"]:
        return False, "household-safe read with no side effect (PUBLIC_HOUSEHOLD_INTENTS and SPECULATION_SAFE_INTENTS)"
    return True, UNKNOWN


# ── discovery ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _name_parts(node: Any) -> "tuple[list[str], bool]":
    """``(names, dynamic)`` for an intent-name expression: its literal names (a literal, or the branches of ``a if c else
    b`` / ``a or b``; the condition is not a name) and whether ANY branch is not a literal (a variable, an index, a call),
    which makes the whole construction dynamic even when a literal branch is present."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value], False
    parts = ([node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values if isinstance(node, ast.BoolOp)
             else node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else None)
    if parts is None:
        return [], True
    names, dyn = [], False
    for p in parts:
        n, d = _name_parts(p)
        names += n
        dyn = dyn or d
    return names, dyn


def _is_intent_call(node: Any) -> bool:
    fn = node.func
    return (isinstance(fn, ast.Name) and fn.id == "Intent") or (isinstance(fn, ast.Attribute) and fn.attr == "Intent")


class _Scan(ast.NodeVisitor):
    """One file, in source order, keeping the qualified name of the enclosing function or class."""

    def __init__(self, rel: str, add, dynamic: set) -> None:
        self.rel, self.add, self.dynamic, self.stack, self.ordinal = rel, add, dynamic, [], {}

    def _scope(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_Call(self, node) -> None:
        if _is_intent_call(node):
            arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
            names, dyn = _name_parts(arg) if arg is not None else ([], True)
            self.add(names, f"{self.rel}:{node.lineno}")
            if dyn:
                qual = ".".join(self.stack) or "<module>"
                n = self.ordinal[qual] = self.ordinal.get(qual, 0) + 1
                self.dynamic.add(f"{self.rel}::{qual}#{n}")
        self.generic_visit(node)

    def visit_Compare(self, node) -> None:
        left = node.left
        if (isinstance(left, ast.Attribute) and left.attr == "name" and isinstance(left.value, ast.Name)
                and left.value.id == "intent" and all(isinstance(o, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for o in node.ops)):
            self.add([n for c in node.comparators for n in _name_parts(c)[0]], f"{self.rel}:{node.lineno}")
        self.generic_visit(node)


def intent_scan(files: "Optional[Iterable[Path]]" = None) -> "dict[str, Any]":
    """``{"intents": {name: "file:line"}, "dynamic": ["file::Qual.name#n", ...]}`` from ``Intent("<name>")``
    constructions and ``intent.name == / != / in`` comparisons. A construction whose name argument has ANY non-literal
    branch is a dynamic SITE, named by file, enclosing qualified name and its ordinal there (stable when lines move)."""
    paths = sorted(files) if files is not None else sorted(p for g in INTENT_GLOBS for p in HERE.glob(g))
    found: dict[str, str] = {}
    dynamic: set[str] = set()

    def add(names: Iterable[str], where: str) -> None:
        for n in names:
            if _NAME.match(n):
                found.setdefault(n, where)

    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError:
            continue
        if "Intent(" not in text and "intent.name" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        _Scan(_rel(Path(path)), add, dynamic).visit(tree)
    return {"intents": dict(sorted(found.items())), "dynamic": sorted(dynamic)}


@lru_cache(maxsize=1)
def _service_intents() -> "dict[str, Any]":
    return intent_scan()


def night_jobs(src: Optional[str] = None) -> "list[str]":
    """``MODEL_JOBS`` parsed from the night window's source text (``[]`` when it cannot be read)."""
    if src is None:
        try:
            src = NIGHT_WINDOW.read_text(encoding="utf-8")
        except OSError:
            return []
    m = re.search(r"^MODEL_JOBS\s*=\s*(\([^)]*\))", src, re.M)
    try:
        jobs = ast.literal_eval(m.group(1)) if m else ()
    except (ValueError, SyntaxError):
        return []
    return [j for j in jobs if isinstance(j, str)]


def mode_flags(flags: "Optional[Mapping[str, Any]]" = None) -> "list[str]":
    """Registered flags that switch a behaviour between modes: ``allowed`` holds ``off`` and at least one other value."""
    if flags is None:
        import flag_registry

        flags = flag_registry.FLAGS
    return sorted(n for n, s in flags.items() if s.allowed and "off" in s.allowed and len(s.allowed) >= 2)


def abilities(*, reg: "Optional[dict]" = None, domain_map: "Optional[dict]" = None, night_src: Optional[str] = None,
              flags: "Optional[Mapping[str, Any]]" = None, intent_files: "Optional[Iterable[Path]]" = None,
              doors: "Optional[Mapping[str, Any]]" = None) -> "list[dict]":
    """Every ability, sorted by key: ``{key, kind, source, protected, protected_from}``. Each argument overrides one source
    (tests feed a copy of the registry with a tool added); ``None`` reads the real one."""
    import self_model

    reg = self_model.registry() if reg is None else reg
    domain_map = self_model.router_domains() if domain_map is None else domain_map
    doors = door_areas() if doors is None else doors
    group_of = {t: g for g, ts in reg.get("groups") or [] for t in ts}
    flag_area: dict[str, list[str]] = {}
    for area, (flag, _) in sorted(doors.items()):
        flag_area.setdefault(flag, []).append(area)
    out: list[dict] = []

    def rec(key: str, kind: str, source: str, verdict: "tuple[bool, str]") -> None:
        out.append({"key": key, "kind": kind, "source": source, "protected": verdict[0], "protected_from": verdict[1]})

    tool_verdict: dict[str, tuple[bool, str]] = {}
    for t in dict.fromkeys(reg.get("tools") or []):
        g = group_of.get(t)
        tool_verdict[t] = _area_verdict(g, doors) if g else (True, f"{UNKNOWN} (core or ungrouped tool)")
        rec(f"tool:{t}", "tool", "self_model.registry() <- labs/flue-zoe-brain-2x/src/tools/zoe-tools.ts", tool_verdict[t])
    for d, ts in domain_map.items():
        vs = [tool_verdict.get(t, (True, f"{UNKNOWN} (tool {t!r} not in the registry)")) for t in ts]
        prot = [f"{t}: {v[1]}" for t, v in zip(ts, vs) if v[0]]
        rec(f"domain:{d}", "domain", "self_model.router_domains() <- router_two_stage.DOMAIN_TOOLS",
            (bool(prot), "; ".join(prot) if prot else "none of its tools is protected"))
    pol = intent_policy()
    for name, where in (_service_intents() if intent_files is None else intent_scan(intent_files))["intents"].items():
        rec(f"intent:{name}", "intent", where, _intent_verdict(name, pol))
    for j in night_jobs(night_src):
        rec(f"job:{j}", "job", "scripts/night/night_window.py:MODEL_JOBS", (True, UNKNOWN))
    for f in mode_flags(flags):
        areas = flag_area.get(f)
        if areas:
            vs = [_area_verdict(a, doors) for a in areas]
            verdict = (any(v[0] for v in vs), "; ".join(v[1] for v in vs))
        else:
            verdict = (True, UNKNOWN)
        rec(f"flag:{f}", "mode", "flag_registry.FLAGS", verdict)
    seen: dict[str, dict] = {}
    for r in out:
        seen.setdefault(r["key"], r)
    return sorted(seen.values(), key=lambda r: r["key"])


if __name__ == "__main__":  # python3 services/zoe-data/abilities.py  -> one ability per line
    for r in abilities():
        print(f"{r['key']:<48} protected={str(r['protected']):<5} {r['protected_from']}")
