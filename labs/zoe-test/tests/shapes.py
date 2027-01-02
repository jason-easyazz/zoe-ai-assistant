"""The RECORDED shapes of every service reply the instrument parses (not a test file), read from the service's own
code on main, and the builders every fake uses to answer. Nothing here is from memory: each entry names where it was
read. `services/zoe-data/tests/test_zoe_test_reply_contract.py` builds the REAL replies with the service's own code
and asserts they match these shapes; `tests/conftest.py` fails any lab test whose fake answers a 2xx reply that does
not match (a test that sends a deliberately bad shape is marked `bad_shape`).

A shape: `required` {key: type or tuple of types} that every reply of that kind carries, `optional` keys it may carry.
`variants` lists alternative shapes of one route (an "ok" and an "error" answer)."""
from __future__ import annotations

NONE = type(None)
CAPTURE = ("GET", "/api/memories/capture-status")
PACKET = ("GET", "/api/memories/for-prompt")
FORGET = ("POST", "/api/memories/users/(?P<uid>[^/]+)/forget-synthetic")
CHAT = ("POST", "/api/chat/")
LIST = ("GET", "/api/chat/sessions/")
CREATE = ("POST", "/api/chat/sessions/")
APPEND = ("POST", "/api/chat/sessions/(?P<sid>[A-Za-z0-9_-]{1,96})/messages/")
READ = ("GET", "/api/chat/sessions/(?P<sid>[A-Za-z0-9_-]{1,96})/messages/")
DELETE = ("DELETE", "/api/chat/sessions/(?P<sid>[A-Za-z0-9_-]{1,96})")

SHAPES: dict[tuple, list[dict]] = {
    # routers/memories.py memory_capture_status: {"user_id", **memory_capture_stats.snapshot()}; snapshot() returns
    # started / completed / failed / last_completed_at, plus in_flight = max(0, started - completed). NO "queued".
    CAPTURE: [{"required": {"user_id": str, "started": int, "completed": int, "failed": int,
                            "last_completed_at": (float, int, NONE), "in_flight": int}, "optional": {}}],
    # routers/memories.py memory_for_prompt: the guest early return {"packet", "refs", "count", "user_scoped"}; the
    # normal path returns _build_memory_prompt_packet's {"packet", "refs", "count"} with user_scoped, and on some turns
    # exact_words / night_notes / hop / continuity_focus added by the route (the parser reads only "packet").
    PACKET: [{"required": {"packet": str, "refs": list, "count": int},
              "optional": {"user_scoped": bool, "exact_words": int, "night_notes": object, "hop": object,
                           "continuity_focus": object}}],
    # routers/memories.py forget_synthetic_user: {"user_id", "removed", "mode": "synthetic", "users_row",
    # **_physical_note()}; users_row from user_rows.remove_unreferenced_user_row {"removed", "kept"}, or
    # {"removed": 0, "kept": 0, "error": 1} when that step raised; _physical_note adds "physical_erase" when set.
    # household_rows {"removed", "left"} is NOT on main yet: it is the shape HOUSEHOLD.md follow-up 1 asks the service for,
    # and that PR must add it to test_zoe_test_reply_contract.py.
    FORGET: [{"required": {"user_id": str, "removed": int, "mode": str, "users_row": dict},
              "optional": {"physical_erase": dict, "household_rows": dict}}],
    # routers/chat.py chat(), stream=false: an answer {"response", "session_id"} (+ ui_commands / ui_components /
    # processing_cue / pi_hybrid on some paths), or a refusal at 200 {"error"} / {"error", "session_id"} /
    # {"error", "code": "session_busy", "session_id"}.
    CHAT: [{"required": {"response": str, "session_id": str},
            "optional": {"ui_commands": list, "ui_components": list, "processing_cue": dict, "pi_hybrid": dict}},
           {"required": {"error": str}, "optional": {"code": str, "session_id": str}}],
    # routers/chat.py list_sessions: {"sessions": [{id, title, created_at, updated_at, message_count}], "count"}
    LIST: [{"required": {"sessions": list, "count": int}, "optional": {}}],
    # routers/chat.py create_session: {"session_id", "title", "created_at": "now"}
    CREATE: [{"required": {"session_id": str, "title": str, "created_at": str}, "optional": {}}],
    # routers/chat.py save_message: {"status": "ok", "id"} or {"status": "error", "message": "Session not found"}
    APPEND: [{"required": {"status": str, "id": str}, "optional": {}},
             {"required": {"status": str, "message": str}, "optional": {}}],
    # routers/chat.py get_session_messages: {"messages": [{id, role, content, metadata, created_at}], "count"}
    READ: [{"required": {"messages": list, "count": int}, "optional": {}}],
    # routers/chat.py delete_session: {"status": "ok"} or {"status": "error", "message": "Session not found"}
    DELETE: [{"required": {"status": str}, "optional": {}},
             {"required": {"status": str, "message": str}, "optional": {}}],
}
#: a list row (routers/chat.py list_sessions' SELECT) and a message row (get_session_messages' SELECT)
SESSION_ROW = {"id": str, "title": str, "created_at": (str, NONE), "updated_at": (str, NONE), "message_count": int}
MESSAGE_ROW = {"id": str, "role": str, "content": str, "metadata": (str, NONE), "created_at": (str, NONE)}
USERS_ROW = {"required": {"removed": int, "kept": int}, "optional": {"error": int}}


def _fits(body: dict, shape: dict) -> list[str]:
    out = []
    for k, t in shape["required"].items():
        if k not in body:
            out.append(f"missing {k}")
        elif not isinstance(body[k], t) or (t is int and isinstance(body[k], bool)):
            out.append(f"{k} is {type(body[k]).__name__}")
    for k in set(body) - set(shape["required"]) - set(shape["optional"]):
        out.append(f"unknown key {k}")
    for k, t in shape["optional"].items():
        if k in body and not isinstance(body[k], t):
            out.append(f"{k} is {type(body[k]).__name__}")
    return out


def problems(route, body) -> list[str]:
    """Why `body` is not a recorded real reply of `route` ([] when it is one). Rows are checked too."""
    shapes = SHAPES.get(route)
    if shapes is None or not isinstance(body, dict):
        return [] if shapes is None else ["not an object"]
    best = min((_fits(body, s) for s in shapes), key=len)
    if best:
        return best
    rows = {LIST: ("sessions", SESSION_ROW), READ: ("messages", MESSAGE_ROW)}.get(route)
    if rows:
        for r in body[rows[0]]:
            best += _fits(r, {"required": rows[1], "optional": {}}) if isinstance(r, dict) else ["a row is not an object"]
    if route == FORGET:
        best += _fits(body["users_row"], USERS_ROW)
    return best


# ── builders: every fake answers through these ──────────────────────────────────────────────────────────────────

def user_in(url: str, headers: dict | None = None) -> str:
    """The made-up user a request acts for: the user_id query, the id in a forget path, or the acting header."""
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(u.query).get("user_id")
    if q:
        return q[0]
    if u.path.endswith("/forget-synthetic"):
        return u.path.split("/")[4]
    return (headers or {}).get("X-Zoe-User-Id") or ""


def session_in(data) -> str:
    import json
    try:
        return json.loads(data).get("session_id") or ""
    except (TypeError, ValueError, AttributeError):
        return ""


def capture_status(user_id: str, started: int = 0, completed: int = 0, failed: int = 0, last=None) -> dict:
    return {"user_id": user_id, "started": started, "completed": completed, "failed": failed,
            "last_completed_at": last, "in_flight": max(0, started - completed)}


def packet(text: str = "", count: int | None = None) -> dict:
    return {"packet": text, "refs": [], "count": count if count is not None else (1 if text else 0)}


def forget(user_id: str, removed: int = 0, row_removed: int = 0, row_kept: int = 0, error: bool = False) -> dict:
    row = {"removed": 0, "kept": 0, "error": 1} if error else {"removed": row_removed, "kept": row_kept}
    return {"user_id": user_id, "removed": removed, "mode": "synthetic", "users_row": row}


def chat(reply: str, session_id: str, **extra) -> dict:
    return {"response": reply, "session_id": session_id, **extra}


def chat_refused(error: str, session_id: str | None = None, code: str | None = None) -> dict:
    out = {"error": error}
    if code:
        out["code"] = code
    if session_id:
        out["session_id"] = session_id
    return out


def sessions(ids: list[str], title: str = "New Chat") -> dict:
    rows = [{"id": s, "title": title, "created_at": "2026-12-22 12:00:00", "updated_at": "2026-12-22 12:00:00",
             "message_count": 0} for s in ids]
    return {"sessions": rows, "count": len(rows)}


def created(session_id: str, title: str = "New Chat") -> dict:
    return {"session_id": session_id, "title": title, "created_at": "now"}


def appended(msg_id: str = "m") -> dict:
    return {"status": "ok", "id": msg_id}


def not_found() -> dict:
    return {"status": "error", "message": "Session not found"}


def messages(rows: list[dict]) -> dict:
    out = [{"id": r.get("id", f"m{i}"), "role": r.get("role", "user"), "content": r.get("content", ""),
            "metadata": r.get("metadata"), "created_at": r.get("created_at", "2026-12-22 12:00:00")}
           for i, r in enumerate(rows)]
    return {"messages": out, "count": len(out)}


def deleted() -> dict:
    return {"status": "ok"}


#: users the client sent a chat turn as, in this test (tests/conftest.py records them at Client.chat and resets it)
CHATTED: dict = {}


def capture_seen(url: str) -> dict:
    """A capture-status reply as the service gives it: started == completed == the chat turns this user sent (a user
    that never chatted reads 0 / 0, because only a chat turn schedules a capture)."""
    u = user_in(url)
    n = CHATTED.get(u, 0)
    return capture_status(u, started=n, completed=n)


#: users whose users row a fake's forget already removed, in this test (reset with CHATTED)
ROWS_REMOVED: set = set()


def forget_seen(url: str, removed: int = 0) -> dict:
    """A forget-synthetic reply as the service gives it: the users row of a user that chatted (the chat route provisions
    it) is removed by the first forget (removed 1), then there is none (0 / 0)."""
    u = user_in(url)
    gone = CHATTED.get(u, 0) > 0 and u not in ROWS_REMOVED
    if gone:
        ROWS_REMOVED.add(u)
    return forget(u, removed=removed, row_removed=1 if gone else 0)
