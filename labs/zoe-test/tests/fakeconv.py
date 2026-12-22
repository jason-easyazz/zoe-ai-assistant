"""A fake of zoe-data's owner-scoped conversation routes (as #3126 has them), wrapped around a test's own fake
transport. A chat turn the inner fake answers with 200 files its conversation under the acting user, as the service
does; list / read / delete / create / append act only on the caller's own conversations (`scoped=False` re-creates
the old, unscoped service). Not a test file.

Every request is classified by the CLIENT'S OWN route matcher (`live.match_route`), so a route here is exactly a
`live.ROUTES` entry, (method, template), never a path prefix. Every knob that makes something fail names its route that
way and COUNTS each time it fired (`fired`), so a test can assert it was reached:
  * inject={(method, template): k}  - HTTP `error_status` (default 500) with `error_body` on the k-th request to
                                       that route (k = "all": every one);
  * new_sid / title / error_body     - what the fake puts in its own answers (tests plant canaries there);
  * delete_refused                   - every DELETE answers "Session not found" (the row stays);
  * delete_lies                      - every DELETE answers ok but the row stays;
  * hide={conversation id, ...}      - the list route never shows those ids."""
import json
import secrets
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live  # noqa: E402

T = {(m, p) for m, p, _w in live.ROUTES}
CHAT = ("POST", "/api/chat/")
LIST = ("GET", "/api/chat/sessions/")
CREATE = ("POST", "/api/chat/sessions/")
DELETE = next(r for r in T if r[0] == "DELETE")
APPEND = next(r for r in T if r[0] == "POST" and r[1].endswith("/messages/"))
READ = next(r for r in T if r[0] == "GET" and r[1].endswith("/messages/"))
FORGET = next(r for r in T if r[1].endswith("/forget-synthetic"))
assert {CHAT, LIST, CREATE} <= T and len({CHAT, LIST, CREATE, DELETE, APPEND, READ, FORGET}) == 7


def route(method, url):
    """(method, template) of a request, by the client's own matcher; None when it is on no route."""
    found = live.match_route(method, url)
    return (method, found[0]) if found else None


class Conversations:
    def __init__(self, inner, *, scoped=True, inject=None, delete_refused=False, delete_lies=False, hide=(),
                 new_sid=None, title="t", error_body=None, error_status=500):
        self.inner, self.scoped = inner, scoped
        #: what the fake puts in its own answers (tests plant canaries here): new conversation ids, titles, error bodies
        self.new_sid = new_sid or (lambda: "web_" + secrets.token_hex(4))
        self.title, self.error_body = title, error_body if error_body is not None else {"detail": "injected"}
        self.error_status = error_status
        self.inject = dict(inject or {})
        for r in self.inject:
            assert r in T, ("not a live.ROUTES entry", r)
        self.delete_refused, self.delete_lies, self.hide = delete_refused, delete_lies, set(hide)
        self.rows: dict[str, dict] = {}
        self.ever: set = set()                                   # every id that ever owned a conversation here
        self.calls: list[tuple[str, str, str | None]] = []       # (method, path, acting)
        self.log: list[tuple] = []                                # ((method, template), acting) per request, in order
        self.seen: dict[tuple, int] = {}
        self.fired: dict = {}

    def _fire(self, knob):
        self.fired[knob] = self.fired.get(knob, 0) + 1

    def _mine(self, sid, who):
        r = self.rows.get(sid)
        return r is not None and (r["owner"] == who or not self.scoped)

    def __call__(self, method, url, headers, data, timeout):
        who = headers.get("X-Zoe-User-Id")
        self.calls.append((method, urllib.parse.urlsplit(url).path, who))
        found = live.match_route(method, url)
        r = (method, found[0]) if found else None
        self.log.append((r, who))
        if r is not None:
            self.seen[r] = self.seen.get(r, 0) + 1
            k = self.inject.get(r)
            if k == "all" or k == self.seen[r]:
                self._fire(r)
                return self.error_status, self.error_body
        sid = found[1].groupdict().get("sid") if found else None
        if r == CHAT:
            code, body = self.inner(method, url, headers, data, timeout)
            if code == 200:
                msg = json.loads(data)
                row = self.rows.setdefault(msg["session_id"], {"owner": who, "messages": []})
                self.ever.add(who)
                row["messages"] += [{"role": "user", "content": msg["message"]}]
            return code, body
        if r == LIST:
            ids = [s for s, row in self.rows.items() if row["owner"] == who or not self.scoped]
            shown = [s for s in ids if s not in self.hide]
            if len(shown) < len(ids):
                self._fire("hide")
            return 200, {"sessions": [{"id": s, "title": self.title} for s in shown], "count": len(shown)}
        if r == CREATE:
            sid = self.new_sid()
            self.rows[sid] = {"owner": who, "messages": []}
            self.ever.add(who)
            return 200, {"session_id": sid, "title": self.title, "created_at": "now"}
        if r == READ:
            msgs = self.rows[sid]["messages"] if self._mine(sid, who) else []
            return 200, {"messages": msgs, "count": len(msgs)}
        if r == APPEND:
            if not self._mine(sid, who):
                return 200, {"status": "error", "message": "Session not found"}
            self.rows[sid]["messages"].append(json.loads(data))
            return 200, {"status": "ok", "id": "m"}
        if r == DELETE:
            if self.delete_refused:
                self._fire("delete_refused")
                return 200, {"status": "error", "message": "Session not found"}
            if not self._mine(sid, who):
                return 200, {"status": "error", "message": "Session not found"}
            if self.delete_lies:
                self._fire("delete_lies")
            else:
                del self.rows[sid]
            return 200, {"status": "ok"}
        return self.inner(method, url, headers, data, timeout)
