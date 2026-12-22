"""Every place zoe-data touches a conversation's rows is a guarded accessor or a listed, reasoned exception (structural scan).

``conversation_handle.ACCESSORS`` only knows the functions that register themselves, so a reader that forgets the decorator
would pass unnoticed. This scan finds the sites from the source itself: an ``ast`` walk of every ``services/zoe-data/**/*.py``
(tests and migrations excluded) for every STRING LITERAL holding SQL that reads or writes ``chat_messages`` / ``chat_sessions``
(``FROM`` / ``JOIN`` / ``INTO`` / ``UPDATE`` / ``DELETE FROM``; docstrings excluded). Each site, identified by file + enclosing
function, must be EITHER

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
DECORATOR = "accessor"

# (file relative to services/zoe-data, qualified function) -> why it may touch conversation rows without a verified handle.
ALLOWED = {
    # the verify function and the owner-checked conversation routes
    ("routers/chat.py", "_ensure_user_and_chat_session"): "THE get-or-create-then-verify: it mints the handle",
    ("routers/chat.py", "create_session"): "server-minted id, plain INSERT (a duplicate errors, never joins); accountless refused",
    ("routers/chat.py", "delete_session"): "owner-checked SELECT/DELETE (id AND user_id); accountless refused",
    ("routers/chat.py", "get_session_messages"): "owner-checked route read for display (id AND user_id); accountless refused",
    ("routers/chat.py", "list_sessions"): "lists the caller's own sessions by user_id; accountless gets none",
    ("routers/chat.py", "save_message"): "append route: the row is inserted with conversation_handle.require(<verified handle>)",
    ("session_continuity.py", "recent_session_id"): "the caller's own ask_ sessions by user_id (never a shared identity)",
    ("proactive/session_utils.py", "claim_pending"): "server-minted uuid4 session, plain INSERT in one transaction",
    # owner-scoped readers (user_filters.message_owner_expr / the forget match), never by a client's id
    ("forget_reach.py", "<module>"): "the forget inventory's description text",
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
    """Decorated ``...accessor`` AND its body checks the conversation (``require(...)`` / ``isinstance(.., ConversationHandle)``)."""
    decorated = any((isinstance(d, ast.Attribute) and d.attr == DECORATOR) or (isinstance(d, ast.Name) and d.id == DECORATOR)
                    for d in getattr(fn, "decorator_list", []))
    if not decorated:
        return False
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            if (isinstance(f, ast.Attribute) and f.attr == "require") or (isinstance(f, ast.Name) and f.id == "require"):
                return True
            if isinstance(f, ast.Name) and f.id == "isinstance" and len(n.args) == 2:
                t = n.args[1]
                if (isinstance(t, ast.Attribute) and t.attr == "ConversationHandle") or (
                        isinstance(t, ast.Name) and t.id == "ConversationHandle"):
                    return True
    return False


def scan(root: Path) -> tuple[dict[tuple[str, str], int], set[tuple[str, str]]]:
    """``({(file, qualname): sql sites}, {(file, qualname) of guarded accessors}``) under ``root``."""
    sites: dict[tuple[str, str], int] = {}
    guarded: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "/tests/" in rel:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = _docstrings(tree)

        def walk(node: ast.AST, stack: list[str], under_accessor: bool) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    acc = under_accessor or _is_accessor(child)
                    if _is_accessor(child):
                        guarded.add((rel, ".".join(stack + [child.name])))
                    walk(child, stack + [child.name], acc)
                    continue
                if (isinstance(child, ast.Constant) and isinstance(child.value, str) and id(child) not in docs
                        and SQL.search(child.value)):
                    key = (rel, ".".join(stack) or "<module>")
                    if not under_accessor:
                        sites[key] = sites.get(key, 0) + 1
                    else:
                        sites.setdefault(("<guarded>", key[0] + "::" + key[1]), 0)
                walk(child, stack, under_accessor)

        walk(tree, [], False)
    return {k: v for k, v in sites.items() if k[0] != "<guarded>"}, guarded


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
])
def test_control_the_scanner(tmp_path, source, flagged):
    (tmp_path / "tempmod.py").write_text(source)
    sites, _ = scan(tmp_path)
    assert bool(sites) is flagged, sites
