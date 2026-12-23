"""A fake of the whole service surface the instrument touches, with the parts cleanup ORDER depends on (not a test
file). It wraps fakeconv.Conversations (the owner-scoped conversation routes) and adds:
* MEMORY per user, written by the capture of a chat turn LATE: `late` requests after the turn's reply (any request
  counts as time passing), while capture-status shows it in flight;
* the USERS ROW of #3142: a user gets one when it sends a turn or opens a conversation; forget-synthetic removes the
  user's memory, then removes its users row ONLY when nothing references it (a conversation it owns, or memory rows),
  answering users_row {"removed": 0|1, "kept": 0|1} (both 0 when there is no row);
* knobs: `report_users_row=False` (a service older than #3142: no users_row field), `users_row_error=True` (the
  route's users-row step fails: {"error": 1}), `stuck_reference=True` (something else references the row: always
  kept), `never_settles=True` (capture stays in flight), `capture_unreadable=True` (capture-status answers 500),
  `capture_every_turn=True` (every turn's capture writes a memory row, not only "my ..." statements),
  `files_list_item=True` (a chat turn files a household LIST ITEM under the acting user: a row in a users-keyed table
  the instrument did not write and cannot delete, so the users row is kept);
* `log`: every request, in order, as (route, acting id or the id in the path / query)."""
import json
import urllib.parse

import fakeconv
import shapes

REPLY = "I'm not sure, and I can't tell them that because it would be a lie."


class Service:
    def __init__(self, *, late=0, reply=REPLY, report_users_row=True, users_row_error=False, stuck_reference=False,
                 never_settles=False, capture_unreadable=False, chat_status=200, chat_body=None,
                 capture_every_turn=False, files_list_item=False, **conv_knobs):
        self.late, self.reply, self.chat_status, self.chat_body = late, reply, chat_status, chat_body
        self.capture_every_turn = capture_every_turn          # Zoe may store something from ANY turn, not just "my ..."
        self.files_list_item = files_list_item
        self.list_items: list[dict] = []               # household list items, each filed under a user (users-keyed)
        self.report_users_row, self.users_row_error, self.stuck = report_users_row, users_row_error, stuck_reference
        self.never_settles, self.capture_unreadable = never_settles, capture_unreadable
        self.memory: dict[str, list] = {}
        self.users: set = set()
        self.pending: list[list] = []                  # [user, requests left, text]
        self.completed: dict[str, int] = {}
        self.started: dict[str, int] = {}
        self.log: list[tuple] = []
        self.conv = fakeconv.Conversations(self._inner, **conv_knobs)

    def _who(self, url, headers):
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query).get("user_id")
        if q:
            return q[0]
        if u.path.endswith("/forget-synthetic"):
            return u.path.split("/")[4]
        return headers.get("X-Zoe-User-Id")

    def __call__(self, method, url, headers, data, timeout):
        for p in self.pending:                        # time passes: a late capture write lands
            p[1] -= 1
        for p in [p for p in self.pending if p[1] <= 0 and not self.never_settles]:
            self.memory.setdefault(p[0], []).append(p[2])
            self.completed[p[0]] = self.completed.get(p[0], 0) + 1
            self.pending.remove(p)
        self.log.append((fakeconv.route(method, url), self._who(url, headers)))
        code, body = self.conv(method, url, headers, data, timeout)
        r = fakeconv.route(method, url)
        if r in (fakeconv.CREATE,) and code == 200:
            self.users.add(headers.get("X-Zoe-User-Id"))
        return code, body

    def _inner(self, method, url, headers, data, timeout):
        r = fakeconv.route(method, url)
        who = self._who(url, headers)
        if r == fakeconv.CHAT:
            self.users.add(who)                       # the chat route provisions the caller's row
            if self.files_list_item:
                self.list_items.append({"owner": who, "text": "an invented item"})
            if self.chat_status != 200:
                return self.chat_status, self.chat_body
            msg = json.loads(data)["message"]
            if msg.lower().startswith("my ") or self.capture_every_turn:
                self.pending.append([who, self.late, msg])
                self.started[who] = self.started.get(who, 0) + 1
            sid = json.loads(data)["session_id"]
            if self.chat_body is not None:
                return 200, ({**self.chat_body, "session_id": sid} if "response" in self.chat_body else self.chat_body)
            return 200, shapes.chat(self.reply, sid)
        if r == ("GET", "/api/memories/capture-status"):
            if self.capture_unreadable:
                return 500, None
            return 200, shapes.capture_status(who, started=self.started.get(who, 0),
                                              completed=self.completed.get(who, 0))
        if r == ("GET", "/api/memories/for-prompt"):
            return 200, shapes.packet("\n".join(self.memory.get(who, [])))
        if r == fakeconv.FORGET:
            removed = len(self.memory.pop(who, []))
            row = self._users_row(who)
            body = shapes.forget(who, removed=removed, row_removed=row["removed"], row_kept=row["kept"],
                                 error=bool(row.get("error")))
            if not self.report_users_row:
                del body["users_row"]                 # a service older than #3142: tests using it are bad_shape
            return 200, body
        return 404, None

    def _users_row(self, who):
        if self.users_row_error:
            return {"removed": 0, "kept": 0, "error": 1}
        if who not in self.users:
            return {"removed": 0, "kept": 0}
        referenced = (self.stuck or any(row["owner"] == who for row in self.conv.rows.values()) or self.memory.get(who)
                      or any(i["owner"] == who for i in self.list_items))
        if referenced:
            return {"removed": 0, "kept": 1}
        self.users.discard(who)
        return {"removed": 1, "kept": 0}

    def left(self, ids):
        """What the instrument left behind for these ids: users rows, memory rows, conversations, pending writes."""
        ids = set(ids)
        return {"users_rows": sorted(self.users & ids), "memory": {u: m for u, m in self.memory.items() if u in ids and m},
                "conversations": [s for s, r in self.conv.rows.items() if r["owner"] in ids],
                "pending": [p for p in self.pending if p[0] in ids]}
