"""Structural guard: no generic catch in the instrument can absorb a halt. Every `except Exception`, `except
BaseException` and bare `except` in every module of labs/zoe-test (not tests/) must sit in a `try` whose EARLIER
handlers include HaltRun (or a tuple containing it), or re-raise unconditionally as its first statement, or be on the
exact allow-list below with a written reason. The safe way is `with halts.catch_unexpected():`, which has no handler
at all. Stale allow-list entries fail. Negative controls: a planted module, and the runner with its top-level HaltRun
handler removed (flagged by the scan AND failing the behaviour).

Second rule, same scan: in runner.py and live.py every write to stdout / stderr goes through the one writer
(`live.say`, which never raises). Any `print` (called or passed as a value), any `sys.stdout` / `sys.stderr` `.write` /
`.flush` call, outside `live.say` / `live._silence`, is flagged. Offline; temp dirs only."""
import ast
import json
import sys
import types
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB))
import halts  # noqa: E402
import live  # noqa: E402
import runner  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakeservice  # noqa: E402
from guards import each  # noqa: E402

GENERIC = {"Exception", "BaseException"}

#: (file, function qualname, n-th generic handler in that function) -> why a halt cannot reach it. Line-independent.
ALLOWED: dict[tuple[str, str, int], str] = {}


def _names(t) -> set[str]:
    if t is None:
        return {"<bare>"}
    if isinstance(t, ast.Tuple):
        return set().union(*(_names(e) for e in t.elts))
    if isinstance(t, ast.Name):
        return {t.id}
    if isinstance(t, ast.Attribute):
        return {t.attr}
    return set()


def generic_sites(source: str, filename: str) -> list[dict]:
    """Every generic handler in `source`: its key, and whether the rule holds (HaltRun earlier / re-raise first)."""
    found: list[dict] = []
    counts: dict[str, int] = {}

    def visit(node, qual):
        for child in ast.iter_child_nodes(node):
            q = qual
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{qual}.{child.name}" if qual else child.name
            if isinstance(child, ast.Try) or type(child).__name__ == "TryStar":
                earlier: set[str] = set()
                for h in child.handlers:
                    names = _names(h.type)
                    if names & (GENERIC | {"<bare>"}):
                        n = counts[q] = counts.get(q, 0) + 1
                        reraise = bool(h.body) and isinstance(h.body[0], ast.Raise) and h.body[0].exc is None
                        found.append({"key": (filename, q or "<module>", n), "line": h.lineno,
                                      "ok": "HaltRun" in earlier or reraise,
                                      "why": "HaltRun earlier" if "HaltRun" in earlier else
                                      ("re-raises first" if reraise else "NO HaltRun handler before it")})
                    earlier |= names
            visit(child, q)
    visit(ast.parse(source), "")
    return found


def modules() -> list[Path]:
    return sorted(p for p in LAB.glob("*.py"))


def scan() -> list[dict]:
    return [s for p in modules() for s in generic_sites(p.read_text(), p.name)]


def test_the_scan_reads_every_module_of_the_instrument():
    each(modules(), lambda p: p.name in {"checks.py", "halts.py", "household.py", "live.py", "runner.py", "statecount.py",
                                         "stats.py"}, exactly=7,
         what="instrument modules")


def test_every_generic_catch_handles_a_halt_first_or_is_allowed_with_a_reason():
    sites = scan()
    each(sites, what="generic handlers")                               # the scan saw the hand-written ones
    bad = [s for s in sites if not s["ok"] and s["key"] not in ALLOWED]
    assert not bad, "a generic catch with no HaltRun handler before it (use halts.catch_unexpected): " + json.dumps(bad)
    assert all(isinstance(r, str) and len(r) > 20 for r in ALLOWED.values())  # every entry carries a written reason


def test_no_allow_list_entry_is_stale():
    keys = {s["key"] for s in scan()}
    stale = [k for k in ALLOWED if k not in keys or next(s for s in scan() if s["key"] == k)["ok"]]
    assert not stale, f"stale allow-list entries (no such site, or the site no longer needs it): {stale}"


def test_the_hand_written_generic_handlers_are_exactly_these():
    """Pinned so a new one is seen (and should be catch_unexpected instead)."""
    got = sorted(s["key"] for s in scan())
    assert got == sorted([
        ("runner.py", "run_case", 1), ("runner.py", "_run_cases", 1), ("runner.py", "cmd_run", 1),
        ("runner.py", "_finish_step", 1), ("runner.py", "_Steps.run", 1), ("runner.py", "_end_of_run_cleanup", 1),
        ("runner.py", "_write_record", 1)]), got


# ── negative controls ─────────────────────────────────────────────────────────────────────────────────────────────

PLANTED = '''
def probe():
    try:
        return risky()
    except ValueError:
        return None
    except Exception:
        return None
'''


def test_negative_control_a_planted_generic_catch_without_a_halt_handler_is_flagged(tmp_path):
    (tmp_path / "planted.py").write_text(PLANTED)
    sites = generic_sites((tmp_path / "planted.py").read_text(), "planted.py")
    assert [(s["key"], s["ok"]) for s in sites] == [(("planted.py", "probe", 1), False)]
    for body in ("    except:\n        pass\n", "    except (OSError, BaseException):\n        pass\n"):
        src = "def f():\n    try:\n        g()\n" + body
        assert [s["ok"] for s in generic_sites(src, "p.py")] == [False]
    ok = "def f():\n    try:\n        g()\n    except (OSError, HaltRun):\n        raise\n    except Exception:\n        pass\n"
    assert [s["ok"] for s in generic_sites(ok, "p.py")] == [True]
    rr = "def f():\n    try:\n        g()\n    except Exception:\n        raise\n"
    assert [s["ok"] for s in generic_sites(rr, "p.py")] == [True]


def test_negative_control_a_stale_allow_list_entry_is_caught(monkeypatch):
    monkeypatch.setitem(ALLOWED, ("runner.py", "no_such_function", 1), "a planted entry for a site that does not exist")
    with pytest.raises(AssertionError, match="stale"):
        test_no_allow_list_entry_is_stale()


# ── the one writer: no direct print or stream write in the runner or the live client ──────────────────────────────

WRITER = {("live.py", "say"), ("live.py", "_silence")}
STREAM_CALLS = {"write", "flush", "writelines"}


def direct_output(source: str, filename: str) -> list[tuple[str, str, int]]:
    """(file, function, line) of every `print` (call or value) and every sys.stdout / sys.stderr write, outside the
    writer."""
    hits = []

    def visit(node, qual):
        for child in ast.iter_child_nodes(node):
            q = f"{qual}.{child.name}" if qual and isinstance(child, (ast.FunctionDef, ast.ClassDef)) else (
                child.name if isinstance(child, (ast.FunctionDef, ast.ClassDef)) else qual)
            inside = (filename, q.split(".")[0] if q else "") in WRITER
            if not inside:
                if isinstance(child, ast.Name) and child.id == "print":
                    hits.append((filename, q or "<module>", child.lineno))
                if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                        and child.func.attr in STREAM_CALLS and isinstance(child.func.value, ast.Attribute)
                        and child.func.value.attr in ("stdout", "stderr", "__stdout__", "__stderr__")):
                    hits.append((filename, q or "<module>", child.lineno))
            visit(child, q)
    visit(ast.parse(source), "")
    return hits


def test_every_write_to_stdout_or_stderr_goes_through_the_one_writer():
    files = each([LAB / "runner.py", LAB / "live.py", LAB / "statecount.py"], lambda p: p.exists(), exactly=3,
                 what="scanned files")
    hits = [h for p in files for h in direct_output(p.read_text(), p.name)]
    assert hits == [], f"direct output outside live.say: {hits}"
    assert "def say(" in (LAB / "live.py").read_text() and "say(" in (LAB / "runner.py").read_text()


def test_negative_control_a_direct_print_or_stream_write_is_flagged():
    src = ("import sys\ndef f(log=print):\n    print('x')\n    sys.stderr.write('y')\n    sys.stdout.flush()\n"
           "def say(*a):\n    sys.stdout.write('z')\n")
    hits = direct_output(src, "runner.py")                 # in runner.py, even a function named say is not the writer
    assert [h[2] for h in hits] == [2, 3, 4, 5, 7]
    assert [h[2] for h in direct_output(src, "live.py")] == [2, 3, 4, 5]     # live.say IS the writer


class _DropHaltFirst(ast.NodeTransformer):
    """The runner with cmd_run's top-level `except HaltRun` removed."""

    def visit_FunctionDef(self, node):
        if node.name == "cmd_run":
            for t in ast.walk(node):
                if isinstance(t, ast.Try):
                    t.handlers = [h for h in t.handlers if _names(h.type) != {"HaltRun"}]
        return node


def _runner_without_halt_first() -> tuple[str, types.ModuleType]:
    tree = _DropHaltFirst().visit(ast.parse((LAB / "runner.py").read_text()))
    src = ast.unparse(ast.fix_missing_locations(tree))
    mod = types.ModuleType("runner_without_halt_first")
    mod.__file__ = str(LAB / "runner.py")
    exec(compile(src, str(LAB / "runner.py"), "exec"), mod.__dict__)
    return src, mod


def _halt_in_preflight(mod, tmp_path):
    def halt(cli):
        cli.new_user()
        raise halts.HouseholdWriteSuspected()
    mod.guarded_preflight = halt
    svc = fakeservice.Service()
    ns = mod.argparse.Namespace(preflight_only=True, sealed=str(tmp_path / "nosuch"), out=str(tmp_path / "out"))
    return mod.cmd_run(ns, client_factory=lambda: live.Client(token="t", transport=svc, sleep=lambda s: None,
                                                              preflight=True))


def test_the_runners_top_level_handler_keeps_a_halts_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "guarded_preflight", runner.guarded_preflight)
    assert _halt_in_preflight(runner, tmp_path) == 4


def test_negative_control_removing_the_top_level_halt_handler_is_flagged_and_breaks_the_behaviour(tmp_path, capsys):
    src, mod = _runner_without_halt_first()
    flagged = [s for s in generic_sites(src, "runner.py") if not s["ok"]]
    assert [s["key"] for s in flagged] == [("runner.py", "cmd_run", 1)]
    assert _halt_in_preflight(mod, tmp_path) == 1                       # the halt fell into "unexpected"


def test_the_safe_helper_never_catches_a_halt_or_a_stop():
    each([halts.HouseholdWriteSuspected, live.RequestRefused, KeyboardInterrupt, SystemExit], exactly=4,
         what="never-caught kinds")
    for kind in (halts.HouseholdWriteSuspected, live.RequestRefused, KeyboardInterrupt, SystemExit):
        with pytest.raises(kind):
            with halts.catch_unexpected():
                raise kind()
    with halts.catch_unexpected() as u:
        raise ValueError("a message that is never kept")
    assert u.caught == "ValueError"


# ── tests whose result is thrown away: a bare comparison or boolean expression asserts nothing ──────────────────

BOOL_CALLS = {"any", "all", "bool", "isinstance", "issubclass", "callable", "startswith", "endswith", "exists",
              "is_file", "is_dir", "match", "search", "fullmatch"}


def discarded(source: str) -> list[int]:
    """Lines of expression statements whose value is a comparison, a boolean expression, `not ...`, a conditional
    expression or a call that only returns a bool: their result is discarded, so the line checks nothing."""
    out = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Expr):
            v = n.value
            fn = (v.func.attr if isinstance(v.func, ast.Attribute) else getattr(v.func, "id", "")) \
                if isinstance(v, ast.Call) else None
            if (isinstance(v, (ast.Compare, ast.BoolOp, ast.IfExp)) or (isinstance(v, ast.UnaryOp)
                                                                       and isinstance(v.op, ast.Not))
                    or fn in BOOL_CALLS):
                out.append(n.lineno)
    return out


def test_no_test_throws_a_checks_result_away():
    files = each(sorted((LAB / "tests").glob("*.py")), what="test files")
    hits = {p.name: discarded(p.read_text()) for p in files}
    assert {k: v for k, v in hits.items() if v} == {}


def test_negative_control_a_discarded_comparison_and_a_discarded_and_are_flagged():
    src = "def t():\n    x == 1\n    each([1]) and done()\n    assert y\n    each([1])\n    any(z)\n"
    assert discarded(src) == [2, 3, 6]
