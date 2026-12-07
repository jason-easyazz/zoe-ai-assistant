"""``schedule_reminder`` is called with an ``item_id`` (a row of ``reminders``) ONLY from the locked paths.

A direct call from the title read before a lock is the forget-race class: the reminder is forgotten or deleted in the gap and its text
is written back into ``proactive_scheduled``, and two such calls double-book. A reminder-backed schedule goes through
``reminder_scan`` (``schedule_due_reminder`` / ``schedule_reminder_at`` / ``schedule_snoozed_reminder``), which re-reads the reminder
inside a per-reminder advisory lock. Calls WITHOUT an ``item_id`` are one-shots not backed by a reminder row (the brain's and the
proactive route's nudges) and stay direct.

The allowlist names (file, enclosing function) pairs; node ids are never used. Control (run, then restored): a direct
``schedule_reminder(..., item_id=...)`` planted in a new function of ``reminder_service.py`` fails ``test_no_direct_reminder_schedule``
naming it; ``test_planted_call_is_caught`` pins the scan itself."""
import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe
ROOT = Path(__file__).resolve().parents[1]

#: the locked paths themselves
ALLOWED = {
    ("proactive/triggers/reminder_scan.py", "_schedule_recurring"),
    ("proactive/triggers/reminder_scan.py", "_schedule_due_reminder_locked"),
    ("proactive/triggers/reminder_scan.py", "_recover_past_due"),     # runs inside _schedule_due_reminder_locked, under the same per-reminder lock
    ("proactive/triggers/reminder_scan.py", "schedule_reminder_at"),
    # The quiet-hours deferral of every NON-reminder notification (item ids that are not rows of ``reminders``: an issue id, "board",
    # a digest id), byte-for-byte what main did. The reminder notification takes ``schedule_reminder_at`` in the same function
    # (``test_the_quiet_hours_branch_...`` pins the split).
    ("proactive/engine.py", "fire_notification"),
}


def calls_with_item_id(source: str) -> list:
    """(enclosing function, line) of every ``schedule_reminder(...)`` call that passes ``item_id`` (keyword) or a 4th argument."""
    tree = ast.parse(source)
    found = []

    def visit(node, fn):
        for child in ast.iter_child_nodes(node):
            name = fn
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
            if isinstance(child, ast.Call):
                f = child.func
                called = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                if called == "schedule_reminder" and (any(k.arg == "item_id" for k in child.keywords) or len(child.args) >= 4):
                    found.append((fn or "<module>", child.lineno))
            visit(child, name)

    visit(tree, None)
    return found


def test_no_direct_reminder_schedule():
    modules = [p for p in ROOT.rglob("*.py") if not {"tests", "alembic", "node_modules", "__pycache__"} & set(p.relative_to(ROOT).parts)]
    assert len(modules) > 100 and ROOT / "proactive" / "triggers" / "reminder_scan.py" in modules
    seen, offenders = set(), {}
    for p in modules:
        rel = p.relative_to(ROOT).as_posix()
        for fn, line in calls_with_item_id(p.read_text("utf-8")):
            seen.add((rel, fn))
            if (rel, fn) not in ALLOWED:
                offenders.setdefault(rel, []).append((fn, line))
    assert not offenders, offenders
    assert seen == ALLOWED, (sorted(ALLOWED - seen), sorted(seen - ALLOWED))      # the allowlist holds no stale entry


def test_planted_call_is_caught():
    assert calls_with_item_id("async def f():\n    await schedule_reminder(user_id=u, message=m, send_at=t, item_id=r)\n") == [("f", 2)]
    assert calls_with_item_id("async def f():\n    await rem.schedule_reminder(u, m, t, r)\n") == [("f", 2)]
    assert calls_with_item_id("async def f():\n    await schedule_reminder(user_id=u, message=m, send_at=t)\n") == []
