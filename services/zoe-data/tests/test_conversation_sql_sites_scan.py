"""Every place zoe-data touches a conversation's rows is a guarded accessor or a listed, reasoned exception (structural scan).

``conversation_handle.ACCESSORS`` only knows the functions that register themselves, so a reader that forgets the decorator
would pass unnoticed. This scan finds the sites from the source itself: an ``ast`` walk of every ``services/zoe-data/**/*.py``
(tests and migrations excluded) for every STRING LITERAL holding SQL that reads or writes ``chat_messages`` / ``chat_sessions``
(``FROM`` / ``JOIN`` / ``INTO`` / ``UPDATE`` / ``DELETE FROM``; docstrings excluded). SQL built in pieces is a site too: any string
literal naming either table (a fragment, an f-string part, a ``.format`` / ``%`` argument, a constant), the joined text of an
``f"..."`` or a ``+`` concatenation that reads as such SQL, and any use of a NAME bound to a string naming a table (a module or class
constant, wherever it is imported). Each site, identified by file + enclosing function, must be EITHER

* inside a guarded accessor - a function decorated with ``conversation_handle.accessor`` whose body checks its conversation
  argument (``require(...)`` or ``isinstance(..., ConversationHandle)``), so a bare id cannot reach the SQL; or
* on ``ALLOWED`` below with a written reason (owner-scoped night / forget loaders that select by owner, the verify function
  itself, owner-checked routes, server-minted ids).

``ALLOWED`` is exact (file + qualified function name); an entry that no longer matches a site fails (stale), and a new site that
is neither fails with how to fix it. Static (``ast``): imports nothing from the service.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]
SQL = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN|DELETE\s+FROM)\s+chat_(?:messages|sessions)\b", re.I)
TABLE = re.compile(r"\bchat_(?:messages|sessions)\b")
DECORATOR = "accessor"

# (file relative to services/zoe-data, qualified function) -> why it may touch conversation rows without a verified handle.
ALLOWED = {
    # the verify function and the owner-checked conversation routes
    ("routers/chat.py", "_ensure_user_and_chat_session"): "THE get-or-create-then-verify: it mints the handle",
    ("routers/chat.py", "create_session"): ("server-minted id, plain INSERT after provisioning the caller's users row (a duplicate "
                                            "errors, never joins); accountless refused"),
    ("routers/chat.py", "delete_session"): "owner-checked SELECT/DELETE (id AND user_id); accountless refused",
    ("routers/chat.py", "get_session_messages"): "owner-checked route read for display (id AND user_id); accountless refused",
    ("routers/chat.py", "list_sessions"): "lists the caller's own sessions by user_id; accountless gets none",
    ("routers/chat.py", "save_message"): "append route: the row is inserted with conversation_handle.require(<verified handle>)",
    ("session_continuity.py", "recent_session_id"): "the caller's own ask_ sessions by user_id (never a shared identity)",
    ("proactive/session_utils.py", "claim_pending"): "server-minted uuid4 session, plain INSERT in one transaction",
    # owner-scoped readers (user_filters.message_owner_expr / the forget match), never by a client's id
    ("forget_reach.py", "<module>"): "the forget inventory's description text and table names (a record, never built into SQL)",
    ("household_text.py", "<module>"): "the household-text inventory's table names (a record, never built into SQL)",
    ("correction_marker.py", "_sql"): "owner expression",
    ("exact_words.py", "_backfill_page"): "owner expression (night catch-up)",
    ("exact_words.py", "backfill_recent"): "owner expression (night catch-up)",
    ("exact_words.py", "_transcript_candidates"): "forget match (erase)",
    ("exact_words.py", "_transcript_rows"): "forget match (erase)",
    ("exact_words.py", "_set_transcript_metadata"): "UPDATE by message id after an owner-scoped erase selection",
    ("forget_redact.py", "_candidates"): "forget match (redaction)",
    ("forget_redact.py", "_titles"): "session titles of the forgetting owner (user_id)",
    ("forget_redact.py", "redact_transcripts"): "UPDATE by row id after an owner-scoped selection",
    ("forget_redact.py", "sweep_transcripts"): "forget match (redaction sweep)",
    ("intent_router.py", "_previous_assistant_message"): "the asker's own sessions by user_id; nothing for an unidentified asker",
    ("memory_digest.py", "_extract_open_loops"): "owner expression (night)",
    ("memory_digest.py", "_load_todays_messages"): "owner expression (night)",
    ("memory_digest.py", "_message_owner_users_sql"): "owner expression (who to digest)",
    ("memory_digest.py", "latest_user_turn"): "owner expression",
    ("memory_digest.py", "load_day_messages"): "owner expression (night)",
    ("memory_digest.py", "newest_owned_user_turn_age_hours"): "owner expression IS NOT NULL (an age, no words)",
    ("memory_episodes.py", "load_turn_pointers"): "owner expression (ids and times, never content)",
    ("memory_extractor.py", "_load_recent_user_messages"): "owner expression",
    ("memory_idle_consolidation.py", "find_idle_sessions"): "night job: idle sessions whose server-recorded owner is a real member",
    ("memory_idle_consolidation.py", "_fetch_transcript_rows"): "night job: a session find_idle_sessions resolved to its owner",
    ("proactive/arrival.py", "_first_user_turn"): "owner expression",
    ("proactive/ledger.py", "_user_turns"): "owner expression",
    ("proactive/ledger.py", "_replies_after"): "a session id from the ledger's own delivery record (server-written)",
    ("proactive/recipients.py", "_active_users_sql"): "owner expression (who to notify)",
    ("proactive/triggers/evening_windown.py", "EveningWindDownTrigger.check"): "COUNT of a user's own sessions (no rows read)",
    ("self_review.py", "load_chat_rows"): "owner expression (night review)",
    ("user_portrait.py", "run_portrait_synthesis_for_all"): "DISTINCT session owners (ids only)",
    ("conversation_notes.py", "_source_text"): "by message ids taken from the owner's own note record",
}


def _docstrings(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def _is_accessor(fn: ast.AST) -> bool:
    """Decorated ``...accessor`` AND its body checks the conversation (``require(...)`` / ``is_verified(...)`` /
    ``isinstance(.., ConversationHandle)``)."""
    decorated = any((isinstance(d, ast.Attribute) and d.attr == DECORATOR) or (isinstance(d, ast.Name) and d.id == DECORATOR)
                    for d in getattr(fn, "decorator_list", []))
    if not decorated:
        return False
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            if (isinstance(f, ast.Attribute) and f.attr in ("require", "is_verified")) or (
                    isinstance(f, ast.Name) and f.id in ("require", "is_verified")):
                return True
            if isinstance(f, ast.Name) and f.id == "isinstance" and len(n.args) == 2:
                t = n.args[1]
                if (isinstance(t, ast.Attribute) and t.attr == "ConversationHandle") or (
                        isinstance(t, ast.Name) and t.id == "ConversationHandle"):
                    return True
    return False


def _joined(node: ast.AST) -> str:
    """The constant text of an ``f"..."`` or a ``+`` chain (formatted holes count as a space)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_joined(v) if isinstance(v, ast.Constant) else " " for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _joined(node.left) + _joined(node.right)
    return " "


def _files(root: Path):
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "/tests/" in rel:
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"))


def _table_names(trees) -> set[str]:
    """Names bound at module or class level to a string that names either table (a function's own local SQL is a site already)."""
    names: set[str] = set()
    for _rel, tree in trees:
        scopes = [tree] + [c for c in ast.walk(tree) if isinstance(c, ast.ClassDef)]     # module and class level, not locals
        for node in (stmt for scope in scopes for stmt in scope.body):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                if value is not None and TABLE.search(_joined(value)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for t in targets:
                        if isinstance(t, ast.Name):
                            names.add(t.id)
                        elif isinstance(t, ast.Attribute):
                            names.add(t.attr)
    return names


def scan(root: Path) -> tuple[dict[tuple[str, str], int], set[tuple[str, str]]]:
    """``({(file, qualname): sql sites}, {(file, qualname) of guarded accessors}``) under ``root``."""
    trees = list(_files(root))
    bound = _table_names(trees)
    sites: dict[tuple[str, str], int] = {}
    guarded: set[tuple[str, str]] = set()
    for rel, tree in trees:
        docs = _docstrings(tree)

        def is_site(node: ast.AST) -> bool:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return id(node) not in docs and bool(TABLE.search(node.value))
            if isinstance(node, (ast.JoinedStr, ast.BinOp)):
                return bool(SQL.search(_joined(node)) or TABLE.search(_joined(node)))
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                return node.id in bound
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                return node.attr in bound
            return False

        def walk(node: ast.AST, stack: list[str], under_accessor: bool) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if _is_accessor(child):
                        guarded.add((rel, ".".join(stack + [child.name])))
                    walk(child, stack + [child.name], under_accessor or _is_accessor(child))
                    continue
                if is_site(child) and not under_accessor:
                    key = (rel, ".".join(stack) or "<module>")
                    sites[key] = sites.get(key, 0) + 1
                walk(child, stack, under_accessor)

        walk(tree, [], False)
    return sites, guarded


def test_the_scan_sees_the_real_conversation_code():
    sites, guarded = scan(SVC)
    assert len(guarded) >= 12, sorted(guarded)                    # a scan that silently matches nothing must not pass
    assert ("routers/chat.py", "_save_chat_message") in guarded and ("struggle_detector.py", "_message_id_for") in guarded
    assert ("routers/chat.py", "_ensure_user_and_chat_session") in sites


def test_every_conversation_sql_site_is_a_guarded_accessor_or_listed():
    sites, _guarded = scan(SVC)
    unlisted = sorted(k for k in sites if k not in ALLOWED)
    assert not unlisted, (
        "SQL on chat_messages / chat_sessions outside a guarded accessor: take a verified conversation handle "
        "(decorate with conversation_handle.accessor and call conversation_handle.require on the conversation id first), or - "
        "for an owner-scoped / server job that never takes a client's id - add an exact ALLOWED entry with the reason:\n  "
        + "\n  ".join(f"{f}::{q}" for f, q in unlisted))


def test_the_allow_list_does_not_rot():
    sites, guarded = scan(SVC)
    stale = sorted(k for k in ALLOWED if k not in sites)
    assert not stale, f"ALLOWED entries that no longer touch conversation rows here (drop them): {stale}"
    both = sorted(k for k in ALLOWED if k in guarded)
    assert not both, f"ALLOWED entries that are now guarded accessors (drop them): {both}"


# Negative controls: the scanner goes red on an unregistered reader, and accepts only a guarded one.
@pytest.mark.parametrize("source, flagged", [
    ('def read(sid, db):\n    return db.execute("SELECT content FROM chat_messages WHERE session_id = ?", (sid,))\n', True),
    ('@conversation_handle.accessor\ndef read(sid, db):\n    return db.execute("SELECT content FROM chat_messages WHERE x", ())\n',
     True),                                                                         # decorated but never checks: not guarded
    ('@conversation_handle.accessor\ndef read(sid, db):\n    sid = conversation_handle.require(sid)\n'
     '    return db.execute("SELECT content FROM chat_messages WHERE session_id = ?", (sid,))\n', False),
    ('def doc():\n    """Reads FROM chat_messages, in words only."""\n    return 1\n', False),     # a docstring is not SQL
    ('def write(db):\n    return db.execute("UPDATE chat_sessions SET title = ? WHERE id = ?", ("t", "i"))\n', True),
    # SQL built in pieces
    ('def read(db, sid):\n    cols = "content"\n    return db.execute(f"SELECT {cols} FROM chat_messages WHERE session_id = ?", (sid,))\n', True),
    ('def read(db, sid):\n    return db.execute("SELECT content FROM chat_" + "messages WHERE session_id = ?", (sid,))\n', True),
    ('def read(db, sid):\n    return db.execute("SELECT content FROM {} WHERE session_id = ?".format("chat_messages"), (sid,))\n', True),
    ('def read(db, sid):\n    return db.execute("SELECT content FROM %s WHERE session_id = ?" % "chat_sessions", (sid,))\n', True),
    ('T = "chat_messages"\n', True),                                                           # the constant itself
    ('def read(db, sid):\n    return db.execute("SELECT content FROM chat_x WHERE session_id = ?", (sid,))\n', False),
])
def test_control_the_scanner(tmp_path, source, flagged):
    (tmp_path / "tempmod.py").write_text(source)
    sites, _ = scan(tmp_path)
    assert bool(sites) is flagged, sites


def test_control_a_constant_table_name_is_a_site_where_it_is_used(tmp_path):
    (tmp_path / "names.py").write_text('MESSAGES = "chat_messages"\n')
    (tmp_path / "user.py").write_text(
        "from names import MESSAGES\n\ndef read(db, sid):\n"
        '    return db.execute(f"SELECT content FROM {MESSAGES} WHERE session_id = ?", (sid,))\n')
    sites, _ = scan(tmp_path)
    assert ("user.py", "read") in sites and ("names.py", "<module>") in sites, sites
