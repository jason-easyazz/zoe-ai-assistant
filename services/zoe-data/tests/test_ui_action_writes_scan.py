"""Structural guard: every change to a ``ui_actions`` row goes through ``ui_orchestrator.update_ui_actions``, which is
partitioned by OWNER - no statement may change a row's status, error fields or timestamps because of a row owned by someone else.

Twice on the voice-delivery work a "newest wins" cleanup keyed by PANEL changed another member's queued card. The helper always
adds ``user_id = <owner>`` (and refuses an empty owner); this scan holds every other UPDATE / DELETE on the table out of the
service: a new one fails with what to do. The SELECT side (what a poll may be served) is ``served_to_poll_sql``; the choice of
which card a screen shows among several people's is made at SERVE time, without a write (routers/ui_actions).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[1]
_WRITE = re.compile(r"\b(?:UPDATE|DELETE\s+FROM|INSERT\s+INTO)\s+ui_actions\b", re.I)

# (file, function) -> why it may hold an UPDATE / DELETE on ui_actions itself. Only the helper.
ALLOWED = {
    ("ui_orchestrator.py", "update_ui_actions"): "THE owner-partitioned UPDATE builder",
    ("ui_orchestrator.py", "enqueue_ui_action"): "THE one INSERT: every route funnels through it, so its reserved-marker strip "
                                                 "cannot be bypassed by a new entry point",
}
_FIX = ("Change ui_actions rows only through ui_orchestrator.update_ui_actions(db, set_sql, ..., owner=<the rows' owner>, "
        "row_id=<a row from an owner-checked read>): never a statement keyed by panel alone.")


def _walk(tree):
    def rec(node, fn):
        for ch in ast.iter_child_nodes(node):
            yield ch, fn
            yield from rec(ch, ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)
    yield from rec(tree, "<module>")


def _docstrings(tree) -> set:
    return {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}


def scan(sources) -> set:
    sites = set()
    for rel, src in sources:
        tree = ast.parse(src)
        docs = _docstrings(tree)
        for node, fn in _walk(tree):
            if id(node) in docs:
                continue
            text = None
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            elif isinstance(node, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values)
            if text and _WRITE.search(text):
                sites.add((rel, fn))
    return sites


def _sources():
    for f in sorted(ROOT.rglob("*.py")):
        rel = f.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "/tests/" in rel or "/." in rel:
            continue
        yield rel, f.read_text(encoding="utf-8")


def test_every_ui_actions_write_goes_through_the_owner_partitioned_helper():
    found = scan(_sources())
    new = sorted(found - set(ALLOWED))
    stale = sorted(set(ALLOWED) - found)
    assert not new, f"UPDATE/DELETE on ui_actions outside the helper: {new}. {_FIX}"
    assert not stale, f"stale allow-list entr(y/ies): {stale}"


def test_every_helper_call_names_an_owner():
    calls = []
    for rel, src in _sources():
        for node, fn in _walk(ast.parse(src)):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if name == "update_ui_actions":
                    calls.append((rel, fn, node))
    assert len(calls) >= 10, [(r, f) for r, f, _ in calls]              # the calls exist (poll, ack, retry, deliveries, ...)
    bad = [(r, f, c.lineno) for r, f, c in calls
           if not any(k.arg == "owner" for k in c.keywords)
           or any(k.arg == "owner" and isinstance(k.value, ast.Constant) and not k.value.value for k in c.keywords)]
    assert bad == [], bad


def test_the_helper_refuses_an_update_with_no_owner():
    import asyncio

    import ui_orchestrator

    class _Db:
        def __init__(self):
            self.sql = []

        async def execute(self, sql, params=()):
            self.sql.append((sql, params))

    db = _Db()
    with pytest.raises(ValueError):
        asyncio.run(ui_orchestrator.update_ui_actions(db, "status = 'skipped'", owner=""))
    with pytest.raises(ValueError):
        asyncio.run(ui_orchestrator.update_ui_actions(db, "status = 'skipped' WHERE panel_id = 'p'", owner="a"))
    assert db.sql == []
    asyncio.run(ui_orchestrator.update_ui_actions(db, "status = ?", ("skipped",), owner="a", row_id="r1",
                                                  where_sql="panel_id = ?", where_params=("p",)))
    assert db.sql == [("UPDATE ui_actions SET status = ? WHERE user_id = ? AND id = ? AND (panel_id = ?)",
                       ("skipped", "a", "r1", "p"))]


# -- negative controls ------------------------------------------------------------------------------------------------------

_PLANTED = '''
async def _supersede_newer(db, panel_id):
    await db.execute("UPDATE ui_actions SET status = 'skipped' WHERE panel_id = ? AND requested_by = 'voice'", (panel_id,))
'''
# the poll-time supersede as it was at 40e61ab8a: keyed by what the poll is SERVED, so it crossed owners
_RESTORED = '''
async def get_pending_ui_actions(db, panel_id, panel_user_id):
    await db.execute(
        """UPDATE ui_actions
           SET status = 'skipped', error_code = 'superseded'
           WHERE """ + served_to_poll_sql() + """ AND requested_by = 'voice'""",
        served_to_poll_params(panel_id, panel_user_id),
    )
'''


def test_negative_control_a_panel_keyed_update_is_flagged():
    assert scan([("routers/voice_tts.py", _PLANTED)]) == {("routers/voice_tts.py", "_supersede_newer")}
    assert scan([("routers/ui_actions.py", _RESTORED)]) == {("routers/ui_actions.py", "get_pending_ui_actions")}
    assert scan([("x.py", 'X = f"DELETE FROM ui_actions WHERE panel_id = {p}"')]) == {("x.py", "<module>")}



def test_only_the_voice_path_files_a_panel_delivery():
    """``voice_panel_delivery=True`` (the server-set panel mark) is passed from routers/voice_tts.py and nowhere else."""
    sites = []
    for rel, src in _sources():
        for node, fn in _walk(ast.parse(src)):
            if isinstance(node, ast.Call) and any(k.arg == "voice_panel_delivery" for k in node.keywords):
                sites.append((rel, fn))
    assert sites and {r for r, _f in sites} == {"routers/voice_tts.py"}, sites


def test_another_owners_rows_are_read_only_after_the_panel_proof():
    """Who may be served (and ack) another owner's voice row is decided in ONE place, ``routers/ui_actions._poll_scope``: the
    served-rows predicate is built only in functions that first ask it (the poll and the ack), always with its answer."""
    readers = {}
    for rel, src in _sources():
        tree = ast.parse(src)
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            names = [(c.func.id if isinstance(c.func, ast.Name) else getattr(c.func, "attr", None)) for c in calls]
            if "served_to_poll_sql" in names:
                readers[(rel, fn.name)] = ("_poll_scope" in names, [c for c in calls if (
                    c.func.id if isinstance(c.func, ast.Name) else getattr(c.func, "attr", None)) == "served_to_poll_sql"])
    assert set(readers) == {("routers/ui_actions.py", "get_pending_ui_actions"), ("routers/ui_actions.py", "ack_ui_action")}, readers
    for key, (asks, calls) in readers.items():
        assert asks, f"{key} builds the served-rows predicate without asking _poll_scope"
        assert all([a.id for a in c.args if isinstance(a, ast.Name)] == ["proven", "credential"] and len(c.args) == 2
                   for c in calls), key
