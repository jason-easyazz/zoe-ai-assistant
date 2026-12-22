"""Structural guard: who-is-signed-in-at-a-panel (``ui_panel_sessions``) is read in known places only, and a voice turn never
looks it up to address a delivery or to decide who is speaking.

Three times on the voice path a site looked up the panel's signed-in member instead of using the turn's own speaker (the scope
chain, the PIN-session read order, the panel deliveries). This scan closes the class the way the conversation SQL scan does:

1. every SQL literal touching ``ui_panel_sessions`` under ``services/zoe-data`` (not tests / migrations) sits inside the accessor
   (``panel_sessions.py``) or on ``SQL_SITES`` below - exact (file, function) with a written reason;
2. the accessor's UNKEYED entry point (``panel_sessions.unplaced_fallback_row``) and every unkeyed call of the resolvers built on
   it (``_resolve_recent_panel_session_user``, ``_resolve_fresh_panel_member``, ``biometric_scope._fresh_panel_member`` - a call
   without ``only_user``) are made from exactly the ``UNKEYED_CALLS`` sites, counted.

A stale entry fails (the site moved or went: delete the entry). A new site fails with what to do. Negative controls below: a
planted unkeyed read in a delivery helper is flagged, and so is an unkeyed resolver call added to a delivery.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[1]
_SQL = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+ui_panel_sessions\b|\bui_panel_sessions\.\w+", re.I)

# (file, function) -> why this site may touch ui_panel_sessions itself. None of them is reached to ADDRESS a voice delivery.
SQL_SITES = {
    ("panel_sessions.py", "<module>"): "THE accessor: the keyed own-row read and the unplaced-voice fallback",
    ("routers/voice_tts.py", "_touch_panel_session"): "the heartbeat write, for the turn's own identity only (voice_command)",
    ("routers/panel_auth.py", "submit_pin"): "the PIN sign-in writes the row (it is the sign-in)",
    ("routers/ui_actions.py", "<module>"): "the stale-owner SQL fragment of the bind upsert",
    ("routers/ui_actions.py", "_guest_conflict_guard"): "the bind upsert's guest-conflict fragment",
    ("routers/ui_actions.py", "_authorize_panel"): "may this caller bind/poll this panel (a guest vs an active member)",
    ("routers/ui_actions.py", "bind_panel"): "the panel page binds its own session (write)",
    ("routers/ui_actions.py", "sync_ui_state"): "the panel page syncs its own state (write)",
    ("routers/ui_actions.py", "_poll_mailbox"): "the panel's POLL (and the ack, which may touch exactly what the poll is served): "
                                                "whose mailbox the polling screen drains; voice deliveries are served by their "
                                                "panel mark within the reload window, not by this owner",
    ("routers/ui_actions.py", "get_session_context"): "keyed by the caller's own user and chat session",
    ("ui_orchestrator.py", "enqueue_ui_action"): "non-voice queueing only: the requester's own foreground panel (keyed) and the "
                                                 "panel-owner mailbox; a voice delivery passes voice_panel_delivery and skips both",
    ("mcp_server.py", "_resolve_panel_owner"): "MCP panel tools (their own request, the tool caller's identity): the panel-owner "
                                               "mailbox, as for any non-voice agent",
    ("mcp_server.py", "_enqueue_panel_tool"): "MCP 'all panels' fan-out: every panel's owner mailbox",
    ("main.py", "_resolve_bound_panel"): "which panel a push/bind connection belongs to",
    ("proactive/presence.py", "panel_presence_tier"): "keyed by the member: is THEIR session in front of a panel",
    ("speaker_adaptation.py", "_verify_corroboration"): "keyed by the member: is the fresh sign-in THEIRS",
    ("routers/system.py", "get_system_status"): "a count for the status page, no identity",
}

# (file, function, callee) -> exact number of UNKEYED calls allowed there.
UNKEYED_CALLS = {
    # the accessor's unkeyed entry point: the resolver's unkeyed branch only
    ("routers/voice_tts.py", "_resolve_recent_panel_session_user", "unplaced_fallback_row"): 1,
    ("routers/voice_tts.py", "_recent_panel_session_user", "_resolve_recent_panel_session_user"): 1,
    # THE one place in a voice turn that decides an unplaced voice (its principal is None)
    ("routers/voice_tts.py", "voice_command", "_resolve_fresh_panel_member"): 1,
    # the wake prewarm: no verdict exists yet; a warm guess only - no side effect, nothing delivered (its docstring)
    ("routers/voice_tts.py", "_prewarm_brain_for_panel", "_resolve_fresh_panel_member"): 2,
    # the LiveKit device-token lane: uploads with no speaker identification at all (an unplaced voice by construction)
    ("routers/voice_livekit.py", "_require_livekit_media_auth", "_resolve_fresh_panel_member"): 1,
    # a device-token ENROLMENT may target the panel's fresh PIN member (biometric_scope.resolve_enroll_target)
    ("biometric_scope.py", "_fresh_panel_member", "_resolve_fresh_panel_member"): 1,
    ("biometric_scope.py", "resolve_enroll_target", "_fresh_panel_member"): 1,
}
_RESOLVERS = {"unplaced_fallback_row", "_resolve_recent_panel_session_user", "_resolve_fresh_panel_member", "_fresh_panel_member"}
_FIX = ("Do not look up who is signed in at a panel. A voice turn's delivery takes the turn's settled identity "
        "(routers/voice_tts._voice_mailbox via deliver_to); 'is the sign-in X's?' is panel_sessions.own_row / only_user=X. "
        "A genuinely new non-voice reader goes on the allow-list with its reason.")


def _py_files(root: Path):
    for f in sorted(root.rglob("*.py")):
        rel = f.relative_to(root).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "/tests/" in rel or "/." in rel:
            continue
        yield rel, f.read_text(encoding="utf-8")


def _docstrings(tree) -> set:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body \
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant):
            out.add(id(n.body[0].value))
    return out


def _walk(tree):
    """(node, enclosing function name) for every node; nested functions report their own name."""
    def rec(node, fn):
        for ch in ast.iter_child_nodes(node):
            yield ch, fn
            yield from rec(ch, ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)
    yield from rec(tree, "<module>")


def scan_sql(sources) -> set:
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
            if text and _SQL.search(text):
                sites.add((rel, fn))
    return sites


def scan_unkeyed(sources) -> Counter:
    calls: Counter = Counter()
    for rel, src in sources:
        for node, fn in _walk(ast.parse(src)):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
            if name not in _RESOLVERS:
                continue
            if name != "unplaced_fallback_row" and any(k.arg == "only_user" for k in node.keywords):
                continue                                  # keyed by a member: only that member's row
            calls[(rel, fn, name)] += 1
    return calls


def test_every_ui_panel_sessions_sql_site_is_the_accessor_or_allow_listed():
    found = scan_sql(_py_files(ROOT))
    new = sorted(found - set(SQL_SITES))
    stale = sorted(set(SQL_SITES) - found)
    assert not new, f"new ui_panel_sessions SQL site(s) {new}. {_FIX}"
    assert not stale, f"stale allow-list entr(y/ies) {stale}: the site moved or is gone - delete the entry"


def test_the_unkeyed_reads_are_made_from_exactly_the_listed_sites():
    found = scan_unkeyed(_py_files(ROOT))
    extra = {k: v for k, v in found.items() if UNKEYED_CALLS.get(k) != v}
    missing = {k: v for k, v in UNKEYED_CALLS.items() if found.get(k) != v}
    assert not extra, f"unkeyed panel-sign-in read(s) not on the list (or a changed count): {extra}. {_FIX}"
    assert not missing, f"listed unkeyed read(s) gone or recounted: {missing} - update the list"


def test_no_voice_delivery_helper_reads_the_panel_sign_in():
    """The delivery helpers are addressed by the turn (deliver_to) - none of them is a SQL or unkeyed site."""
    src = (ROOT / "routers/voice_tts.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    helpers = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))   # module-level helpers
               and (n.name.startswith(("_broadcast_", "_queue_", "_request_auth_ui", "_open_contacts_screen")))}
    assert {"_broadcast_skybridge_ui", "_broadcast_weather_ui", "_queue_scoped_write_ui", "_request_auth_ui"} <= helpers
    sql = {fn for f, fn in scan_sql([("routers/voice_tts.py", src)])}
    unkeyed = {fn for (_f, fn, _c) in scan_unkeyed([("routers/voice_tts.py", src)])}
    assert not (helpers & (sql | unkeyed)), helpers & (sql | unkeyed)
    calls = [n for n in ast.walk(tree)                # and every call of one passes the turn's identity
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in helpers | {"_request_voice_identity_challenge"}]
    assert len(calls) >= 20, len(calls)               # the calls exist (voice_command's and the helpers' own pass-throughs)
    missing = [(n.func.id, n.lineno) for n in calls if not any(k.arg == "deliver_to" for k in n.keywords)]
    assert missing == [], missing


# -- negative controls: the scan sees what it guards ------------------------------------------------------------------------

_PLANTED_SQL = '''
async def _broadcast_new_thing_ui(panel_id, deliver_to=None):
    cur = await db.execute(
        "SELECT user_id FROM ui_panel_sessions WHERE panel_id = ? ORDER BY last_seen_at DESC LIMIT 1", (panel_id,))
'''
_PLANTED_CALL = '''
async def _broadcast_new_thing_ui(panel_id):
    who = await _resolve_fresh_panel_member(panel_id)
    keyed = await _resolve_fresh_panel_member(panel_id, only_user="x")
'''
_PLANTED_FSTRING = '''
async def _queue_other_ui(panel_id, table="ui_panel_sessions"):
    cur = await db.execute(f"SELECT user_id FROM {table} WHERE panel_id = ?" + " AND 1=1", (panel_id,))
    cur = await db.execute(f"SELECT user_id FROM ui_panel_sessions WHERE panel_id = {panel_id!r}")
'''


def test_negative_control_a_planted_unkeyed_read_in_a_delivery_helper_is_flagged():
    assert scan_sql([("routers/voice_tts.py", _PLANTED_SQL)]) == {("routers/voice_tts.py", "_broadcast_new_thing_ui")}
    assert scan_unkeyed([("routers/voice_tts.py", _PLANTED_CALL)]) == Counter(
        {("routers/voice_tts.py", "_broadcast_new_thing_ui", "_resolve_fresh_panel_member"): 1})   # the keyed one is not
    assert scan_sql([("x.py", _PLANTED_FSTRING)]) == {("x.py", "_queue_other_ui")}
