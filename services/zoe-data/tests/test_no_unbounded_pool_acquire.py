"""House rule: a borrow from Zoe's db pool is BOUNDED (``db_pool._acquire`` / ``get_db_ctx`` / ``bounded_conn``), so a drained pool
raises ``PoolExhaustedError`` instead of hanging the caller. This scans every production module for a bare ``<pool>.acquire()``.

A pool receiver is a name / attribute containing "pool" or a ``get_pool()`` call; a lock's ``acquire`` is not matched. Allowed sites
are keyed (file, enclosing function): each is Multica's own small dedicated pool (executors/executor_queue_backend.get_pool), never
Zoe's SoR pool, and its callers already treat a Multica failure as "unavailable"."""
import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"tests", "alembic", "__pycache__", ".venv", "venv", "node_modules"}
SKIP_FILES = {"db_pool.py"}   # owns the one bounded wait

ALLOWED = {
    ("executors/executor_queue_backend.py", "run_kanban_command"),
    ("multica_board_runner.py", "run_one"),
    ("proposal_board_bridge.py", "is_board_lane_issue"),
    ("routers/board.py", "board_summary"),
    ("routers/system.py", "evolution_proposal_action"),
}


def _is_pool_receiver(node) -> bool:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Name):
        return "pool" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "pool" in node.attr.lower()
    return False


def _unbounded_acquires(source: str):
    """[(lineno, enclosing function name)] of every ``<pool>.acquire(...)`` call. Node ids stay inside this one tree."""
    tree = ast.parse(source)
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[id(child)] = node
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "acquire" \
                and _is_pool_receiver(node.func.value):
            up, fn = parent.get(id(node)), "<module>"
            while up is not None:
                if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn = up.name
                    break
                up = parent.get(id(up))
            found.append((node.lineno, fn))
    return found


def _production_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or path.name in SKIP_FILES or path.name.startswith("test_"):
            continue
        yield rel.as_posix(), path


def test_no_production_module_borrows_from_a_pool_without_a_bound():
    bad = []
    for rel, path in _production_files():
        for lineno, fn in _unbounded_acquires(path.read_text(encoding="utf-8")):
            if (rel, fn) not in ALLOWED:
                bad.append(f"{rel}:{lineno} in {fn}()")
    assert not bad, "unbounded pool acquire (use db_pool.get_db_ctx / bounded_conn / _acquire): " + ", ".join(bad)


def test_scan_control_catches_each_unbounded_shape_and_ignores_locks():
    src = (
        "async def a():\n    async with get_pool().acquire() as c: pass\n"
        "async def b(pool):\n    c = await pool.acquire()\n"
        "async def c(self):\n    async with self._pool.acquire() as c: pass\n"
        "async def d(lock):\n    await lock.acquire()\n"
    )
    assert _unbounded_acquires(src) == [(2, "a"), (4, "b"), (6, "c")]
