"""Every BULK read of the ``users`` table applies the one real-member rule, or is a listed, reasoned exception (structural scan).

The test instrument and earlier QA runs leave ``users`` rows for made-up ids (``demo_<tag>_<hex>``; role ``member``): the chat
path provisions one for any caller. Such a row must never be SHOWN, OFFERED or HANDED to anything as a household member. The one
rule is ``user_filters.is_real_member_row`` (via ``real_member_rows``), applied after the fetch.

An ``ast`` walk of every ``services/zoe-data/**/*.py`` (tests and migrations excluded) finds each SQL text (a string literal, an
f-string, a ``+`` concatenation) that reads ``FROM users`` / ``JOIN users`` and can return more than one caller's own row (it does
not pin ``WHERE [x.]id = ?`` / ``$n``). A SQL text bound to a module- or class-level name counts where that name is USED. Each site
(file + enclosing function) must be EITHER inside a function that applies the rule - it calls ``real_member_rows`` /
``is_real_member_row`` / ``drop_synthetic_users``, or calls a function of the same module that does - OR on ``ALLOWED`` below
with a written reason. ``ALLOWED`` is exact; a stale entry fails, and a new unlisted site fails with how to fix it.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]
USERS = re.compile(r"\b(?:FROM|JOIN)\s+users\b(?!_)", re.I)
ONE_ROW = re.compile(r"\bWHERE\s+(?:\w+\.)?id\s*=\s*(?:\?|\$\d)", re.I)
RULE = frozenset({"real_member_rows", "is_real_member_row", "drop_synthetic_users"})

ALLOWED = {
    ("anticipation_facts.py", "load"): "filtered by anticipation.is_member (synthetic ids and non-accounts excluded)",
    ("change_notices.py", "load_recipients"): "admin roles only (synthetic rows are 'member'); the second read only counts roles",
    ("identity_facts.py", "_load_identity"): "starts from auth_users (accounts); users only supplies the account's own name",
    ("list_sharing.py", "household_recipients"): "filtered by is_synthetic_user / is_unidentified in the same function",
    ("named_guest_learning.py", "_household_owner"): "admin roles only",
    ("notifications_store.py", "sync_alerting_broken"): "admin roles only",
    ("notifications_store.py", "_any_private"): "the owner test is passed in by panel_card (_panel_owner_ok, the real-member rule)",
    ("panel_speaker_health.py", "_ring_admins"): "admin role only",
    ("os_shadow.py", "_roster_entries"): ("the kernel roster: INTERNAL (never shown or spoken). The kernel acts only for ids on it "
                                          "(member_not_in_roster otherwise), so a harness or instrument id must stay on it with least "
                                          "access; a hand-stated role still comes only from the demo-roles file"),
    ("proactive/recipients.py", "_active_users_sql"): "the SQL text only; proactive_recipients applies drop_synthetic_users",
    ("provenance_answers.py", "account_names"): "starts from auth_users (accounts)",
    ("routers/skybridge.py", "get_skybridge_status"): "names for the panel's own bound members (panel_user_bindings)",
    ("routines_store.py", "people_for"): "member_role needs an auth account (manner_block / auth_users): no account, no entry",
    ("routines_store.py", "carer_people"): "member_role needs an auth account: no account, no entry",
}


def _joined(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_joined(v) if isinstance(v, ast.Constant) else " " for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _joined(node.left) + _joined(node.right)
    return " "


def _bulk(text: str) -> bool:
    return bool(USERS.search(text)) and not ONE_ROW.search(text)


def _calls(fn: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "")
    return out


def scan(root: Path) -> dict[tuple[str, str], int]:
    """``{(file, qualified function): bulk users reads}`` that do NOT apply the rule, under ``root``."""
    sites: dict[tuple[str, str], int] = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "/tests/" in rel:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        scopes = [tree] + [c for c in ast.walk(tree) if isinstance(c, ast.ClassDef)]
        bound = {t.id for scope in scopes for st in scope.body if isinstance(st, ast.Assign) and _bulk(_joined(st.value))
                 for t in st.targets if isinstance(t, ast.Name)}
        bound_nodes = {id(st.value) for scope in scopes for st in scope.body if isinstance(st, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id in bound for t in st.targets)}
        funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        filtering = {name for name, fn in funcs.items() if _calls(fn) & RULE}
        for _ in range(3):                                   # one module-local hop or two (a helper that applies the rule)
            filtering |= {name for name, fn in funcs.items() if _calls(fn) & filtering}

        def walk(node: ast.AST, stack: list[str], fn) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    walk(child, stack + [child.name], child)
                    continue
                if isinstance(child, ast.ClassDef):
                    walk(child, stack + [child.name], fn)
                    continue
                hit = False
                if isinstance(child, (ast.Constant, ast.JoinedStr, ast.BinOp)) and id(child) not in docs \
                        and id(child) not in bound_nodes and _bulk(_joined(child)):
                    hit = True
                elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load) and child.id in bound:
                    hit = True
                if hit:
                    if not (fn is not None and (_calls(fn) & (RULE | filtering))):
                        key = (rel, ".".join(stack) or "<module>")
                        sites[key] = sites.get(key, 0) + 1
                    continue
                walk(child, stack, fn)

        walk(tree, [], None)
    return sites


def test_the_scan_sees_the_real_readers():
    sites = scan(SVC)
    assert ("routines_store.py", "people_for") in sites            # a known reader that is on ALLOWED: the scan is not blind
    assert len(sites) >= 10, sorted(sites)


def test_every_bulk_users_read_applies_the_real_member_rule_or_is_listed():
    unlisted = sorted(k for k in scan(SVC) if k not in ALLOWED)
    assert not unlisted, (
        "a read of users that can return other people's rows without the real-member rule: filter the rows with "
        "user_filters.real_member_rows / is_real_member_row after the fetch, or add an exact ALLOWED entry with the reason:\n  "
        + "\n  ".join(f"{f}::{q}" for f, q in unlisted))


def test_the_allow_list_does_not_rot():
    sites = scan(SVC)
    stale = sorted(k for k in ALLOWED if k not in sites)
    assert not stale, f"ALLOWED entries that no longer read users in bulk without the rule (drop them): {stale}"


@pytest.mark.parametrize("source, flagged", [
    ('def f(db):\n    return db.fetch("SELECT id, name FROM users")\n', True),                                 # bulk, no rule
    ('def f(db, uid):\n    return db.fetch("SELECT name FROM users WHERE id = ?", (uid,))\n', False),           # one own row
    ('def f(db):\n    return real_member_rows(db.fetch("SELECT id, name, role FROM users"))\n', False),         # the rule
    ('def f(db):\n    return db.fetch(f"SELECT {COLS} FROM users ORDER BY id")\n', True),                         # f-string
    ('def f(db):\n    return db.fetch("SELECT id " + "FROM users")\n', True),                                     # concatenation
    ('SQL = "SELECT id FROM users"\n\ndef f(db):\n    return db.fetch(SQL)\n', True),                             # a constant
    ('SQL = "SELECT id FROM users"\n\ndef _ok(rows):\n    return real_member_rows(rows)\n\n'
     'def f(db):\n    return _ok(db.fetch(SQL))\n', False),                                                       # via a helper
    ('def f(db):\n    return db.fetch("SELECT id FROM users_archive")\n', False),                                 # another table
    ('def f(db):\n    return db.fetch("SELECT a.user_id FROM auth_users a")\n', False),
])
def test_control_the_scanner(tmp_path, source, flagged):
    (tmp_path / "tempmod.py").write_text(source)
    assert bool(scan(tmp_path)) is flagged, scan(tmp_path)
