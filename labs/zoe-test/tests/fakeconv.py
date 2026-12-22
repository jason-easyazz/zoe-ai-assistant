"""A fake of zoe-data's owner-scoped conversation routes (as #3126 has them), wrapped around a test's own fake
transport. A chat turn the inner fake answers with 200 files its conversation under the acting user, as the service
does; list / read / delete / create / append act only on the caller's own conversations (`scoped=False` re-creates
the old, unscoped service). Knobs re-create each failure the cleanup and the preflight must catch. Not a test file."""
import json
import re
import secrets
import urllib.parse

_MSGS = re.compile(r"^/api/chat/sessions/([^/]+)/messages/$")
_ONE = re.compile(r"^/api/chat/sessions/([^/]+)$")


class Conversations:
    def __init__(self, inner, *, scoped=True, list_fails=False, delete_fails=False, delete_lies=False,
                 hide=(), fail_on=None):
        self.inner = inner
        self.scoped, self.list_fails, self.delete_fails, self.delete_lies = scoped, list_fails, delete_fails, delete_lies
        self.hide = set(hide)            # conversation ids the list never shows
        self.fail_on = fail_on           # (method, path prefix) answered with HTTP 500
        self.rows: dict[str, dict] = {}
        self.calls: list[tuple[str, str, str | None]] = []

    def owned(self, who):
        return [s for s, r in self.rows.items() if r["owner"] == who]

    def _mine(self, sid, who):
        r = self.rows.get(sid)
        return r is not None and (r["owner"] == who or not self.scoped)

    def __call__(self, method, url, headers, data, timeout):
        path = urllib.parse.urlsplit(url).path
        who = headers.get("X-Zoe-User-Id")
        self.calls.append((method, path, who))
        if self.fail_on and method == self.fail_on[0] and path.startswith(self.fail_on[1]):
            return 500, {"detail": "injected"}
        if path == "/api/chat/" and method == "POST":
            code, body = self.inner(method, url, headers, data, timeout)
            if code == 200:
                msg = json.loads(data)
                row = self.rows.setdefault(msg["session_id"], {"owner": who, "messages": []})
                row["messages"] += [{"role": "user", "content": msg["message"]}]
            return code, body
        if path == "/api/chat/sessions/":
            if method == "GET":
                if self.list_fails:
                    return 500, None
                ids = [s for s, r in self.rows.items() if (r["owner"] == who or not self.scoped) and s not in self.hide]
                return 200, {"sessions": [{"id": s, "title": "t"} for s in ids], "count": len(ids)}
            if method == "POST":
                sid = "web_" + secrets.token_hex(4)
                self.rows[sid] = {"owner": who, "messages": []}
                return 200, {"session_id": sid, "title": "t", "created_at": "now"}
        m = _MSGS.match(path)
        if m:
            sid = m.group(1)
            if method == "GET":
                msgs = self.rows[sid]["messages"] if self._mine(sid, who) else []
                return 200, {"messages": msgs, "count": len(msgs)}
            if method == "POST":
                if not self._mine(sid, who):
                    return 200, {"status": "error", "message": "Session not found"}
                self.rows[sid]["messages"].append(json.loads(data))
                return 200, {"status": "ok", "id": "m"}
        m = _ONE.match(path)
        if m and method == "DELETE":
            sid = m.group(1)
            if self.delete_fails or not self._mine(sid, who):
                return 200, {"status": "error", "message": "Session not found"}
            if not self.delete_lies:
                del self.rows[sid]
            return 200, {"status": "ok"}
        return self.inner(method, url, headers, data, timeout)
