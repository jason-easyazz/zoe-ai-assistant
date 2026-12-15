"""One fixed script of OLDER-CALLER traffic (the ops that existed before the approval-and-outcome record), and everything the
kernel wrote and answered for it. ``tests/fixtures/record_dark.json`` is this script's output captured from the stack BEFORE
the record existed (``python3 tests/record_dark_scenario.py out.json`` in an export of that commit's ``labs/zoe-os``);
``tests/test_record_dark.py`` runs the same script against today's kernel and compares. It uses nothing the older kernel
lacks, a temporary directory only, and invented ids.
"""
from __future__ import annotations

import itertools
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent.parent)]

from zoe_os import home_door, lists, messages_door, remind_door, wire  # noqa: E402
from zoe_os.capability import ADULT, CHILD, Person  # noqa: E402
from zoe_os.kernel import Kernel  # noqa: E402
from zoe_os.server import KernelServer, _Conn  # noqa: E402

OWNER, KID = "member-ova", "member-kip"
OLD_OPS = ("act", "describe", "door_ask", "door_report", "explain", "forget", "grant", "list_ask", "list_report", "poll", "publish",
           "revoke", "subscribe", "undo")
LAMP, LOCK = "light.demo_lamp_0001", "lock.demo_0001"
#: (op, args). ``ASK:n`` in a report is replaced by the ask id the n-th allowed ask returned.
SCRIPT = (
    ("door_ask", {"area": "lists", "verb": "item.add", "person": KID, "target": "list-qov", "parts": ["item-1"], "owner": OWNER,
                  "visibility": "household", "turn": "turn-1"}),
    ("door_report", {"ask": "ASK:0", "outcome": "done"}),
    ("list_ask", {"verb": "item.tick", "person": OWNER, "list": "list-qov", "items": ["item-1"], "owner": OWNER, "visibility": "household"}),
    ("list_report", {"ask": "ASK:1", "outcome": "failed"}),
    ("door_ask", {"area": "home", "verb": "lock.open.adults", "person": KID, "target": LOCK}),                      # refused: a child
    ("door_ask", {"area": "home", "verb": "lock.open.adults", "person": OWNER, "target": LOCK, "turn": "turn-2"}),
    ("door_report", {"ask": "ASK:2", "outcome": "failed"}),
    ("door_ask", {"area": "home", "verb": "lock.open.adults", "person": OWNER, "target": LOCK}),                    # again: nothing fences it
    ("door_report", {"ask": "ASK:3", "outcome": "done"}),
    ("door_ask", {"area": "messages", "verb": "send.telegram", "person": OWNER, "owner": OWNER}),
    ("door_report", {"ask": "ASK:4", "outcome": "done"}),
    ("door_ask", {"area": "messages", "verb": "send.external", "person": KID}),                             # refused: adults only
    ("list_ask", {"verb": "item.add", "person": "kiosk-1", "via": "panel", "list": "list-hov", "items": ["item-2"], "visibility": "household"}),
    ("door_ask", {"area": "reminders", "verb": remind_door.VERBS[0], "person": OWNER, "owner": OWNER, "target": "rem-1"}),   # not reported
    ("door_report", {"ask": "ASK:5", "outcome": "uncertain"}),                                               # not an outcome: malformed
    ("door_report", {"ask": "ASK:5", "outcome": "done", "sent": 1}),                                         # not an argument
    ("door_ask", {"area": "home", "verb": "light.on.everyone", "person": KID, "target": LAMP, "started_by": "night_job"}),   # not an argument
    ("door_ask", {"area": "home", "verb": "light.on.everyone", "person": KID, "target": LAMP, "turn": "turn-3"}),    # left OPEN over the restart
    "restart",
    ("door_ask", {"area": "home", "verb": "light.on.everyone", "person": KID, "target": LAMP}),                      # after uncertain: still allowed
    ("door_report", {"ask": "ASK:8", "outcome": "done"}),
    ("door_report", {"ask": "ASK:7", "outcome": "done"}),                                                    # closed by the restart
    "forget",
    ("door_ask", {"area": "home", "verb": "light.on.everyone", "person": KID, "target": LAMP}),
)


def run() -> dict:
    base = Path(tempfile.mkdtemp(prefix="zr-"))
    tick = itertools.count(1000)
    people = [Person(OWNER, ADULT), Person(KID, CHILD, guardians=(OWNER,))]

    def start():
        k = Kernel(str(base / "k.db"), people, clock=lambda: float(next(tick)))
        k.grants.install({"skill": "door", "acts": [*lists.VERBS, *remind_door.VERBS, *home_door.VERBS, *messages_door.VERBS]})
        return k, KernelServer(k, str(base / "k.sock"))

    k, srv = start()
    replies, asks = [], []
    conn = _Conn(None)
    conn.name = "door"          # the verified identity a handshake would have given this connection
    try:
        for n, step in enumerate(SCRIPT):
            if step == "restart":
                srv.shutdown()
                k.close()
                k, srv = start()
                replies.append({"recovered": len(k.recovered)})
            elif step == "forget":
                replies.append({"forgot": k.spine.forget(KID, actor=OWNER).count})
            else:
                op, args = step
                args = {key: (asks + [0] * 9)[int(v[4:])] if isinstance(v, str) and v.startswith("ASK:") else v for key, v in args.items()}
                reply = srv._answer(conn, {"v": wire.VERSION, "id": n, "op": op, "args": args}) | {}
                if reply.get("ok") and "ask" in reply["result"]:
                    asks.append(reply["result"]["ask"])
                replies.append(reply)
        db = k.spine._db
        events = [list(r) for r in db.execute("SELECT seq, ts, kind, source, subject, visibility, payload, mentions, caused_by,"
                                              " tombstoned FROM events ORDER BY seq")]
        for row in events:          # a forget notice carries a hash keyed by this database's own random key
            if row[6] and "subject_hash" in row[6]:
                row[6] = json.dumps(json.loads(row[6]) | {"subject_hash": "<keyed>"}, sort_keys=True)
        return {"replies": replies, "events": events, "refusals": k.spine.refusals,
                "intents": [list(r) for r in db.execute("SELECT * FROM intents ORDER BY id")],
                "people": [list(r) for r in db.execute("SELECT * FROM people ORDER BY seq, person")],
                "ops": {op: {name: [[t.__name__ for t in types], required] for name, (types, required) in sorted(wire.OPS[op].items())}
                        for op in OLD_OPS}}
    finally:
        srv.shutdown()
        k.close()
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(run(), indent=1, sort_keys=True) + "\n")
