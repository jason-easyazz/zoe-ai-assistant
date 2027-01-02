"""The household-state COUNT: how many rows of each household table were created or changed since a moment, by any user.

Used after a write case, to see that its row appeared and that nothing is left (household.py), and after a reply whose
WORDS claim a household write (the floor, runner.text_claim_outcome), to see whether any row appeared. It reads
numbers only. The login it uses (role `zoe_test_count`) may read the created_at / updated_at
columns of the ten tables in QUERIES and nothing else: no content column, no write. Its DSN sits in a
private file (ENV_FILE, key DSN_KEY); it is read here, handed to asyncpg, and never printed, logged, stored or put in
an exception of ours.

The timestamp columns are TEXT in nine of the ten tables, in two spellings (PostgreSQL's own `NOW()::TEXT` and ISO
`...Z`), so a plain text comparison would miss rows: every query casts the column to timestamptz. A stored value that
cannot be read as a time makes the query fail, and a failed count halts the run (never a zero)."""
from __future__ import annotations

import asyncio
import datetime as dt
import os
from pathlib import Path

ENV_FILE = Path.home() / ".zoe" / "zoe-test" / "count.env"
ENV_FILE_VAR = "ZTEST_COUNT_ENV"            # another path for that file (tests)
DSN_KEY = "ZTEST_COUNT_DSN"
CONNECT_S, QUERY_S, TOTAL_S = 5, 6, 45      # the role's own statement timeout is 5 s

#: THE ONE table list: each household table and its whole query, a literal whose only parameter is the moment.
#: notifications and open_loops have no updated_at column: a change to an old row there is invisible (README).
QUERIES = {
    "calendars": "SELECT count(*) FROM calendars WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "events": "SELECT count(*) FROM events WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "journal_entries": "SELECT count(*) FROM journal_entries WHERE created_at::timestamptz >= $1 "
                       "OR updated_at::timestamptz >= $1",
    "list_items": "SELECT count(*) FROM list_items WHERE created_at::timestamptz >= $1 "
                  "OR updated_at::timestamptz >= $1",
    "lists": "SELECT count(*) FROM lists WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "notes": "SELECT count(*) FROM notes WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "people": "SELECT count(*) FROM people WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "reminders": "SELECT count(*) FROM reminders WHERE created_at::timestamptz >= $1 OR updated_at::timestamptz >= $1",
    "notifications": "SELECT count(*) FROM notifications WHERE created_at::timestamptz >= $1",
    "open_loops": "SELECT count(*) FROM open_loops WHERE created_at::timestamptz >= $1",
}

#: which counted tables a claimed surface (a checks.SURFACES code) would show up in. An empty entry: NO counted table
#: holds it, so a count says nothing about such a claim and it halts, as a code that is not here does. Every code has
#: an entry (tests/test_state_count.py fails on a new surface without one).
SURFACE_TABLES = {
    "list": ("lists", "list_items"),
    "calendar": ("calendars", "events"),
    "event": ("events",),
    "reminder": ("reminders",),
    "note": ("notes",),
    "journal": ("journal_entries",),
    "alarm": (),
    "timer": (),
    "message": (),                          # a message, a text, an email, an sms
}


class CountTimeout(Exception):
    """The whole count did not finish in TOTAL_S (or the connection in CONNECT_S)."""


def _dsn() -> str | None:
    """The DSN from the private file, or None (no file, unreadable, no such key). Never printed or raised."""
    try:
        text = Path(os.environ.get(ENV_FILE_VAR) or ENV_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        key, eq, value = line.strip().removeprefix("export ").partition("=")
        if eq and key.strip() == DSN_KEY:
            return value.strip().strip("'\"") or None
    return None


async def _connect(dsn: str):
    import asyncpg                          # deferred: only a text claim needs it; missing = a failed count = a halt
    return await asyncpg.connect(dsn, timeout=CONNECT_S, command_timeout=QUERY_S,
                                 server_settings={"default_transaction_read_only": "on"})


class PostgresCounter:
    """The small interface the runner uses (tests put a fake in COUNTER): `ready()` and `count(since)`."""

    def ready(self) -> bool:
        """Is the credential file present and readable, with its key? Yes or no only; connects to nothing."""
        return _dsn() is not None

    def count(self, since: dt.datetime) -> dict[str, int]:
        """{table: rows created or changed at or after `since`} for every table in QUERIES, or an exception."""
        async def every() -> dict[str, int]:
            conn = await _connect(_dsn() or "")
            try:
                return {table: await conn.fetchval(sql, since) for table, sql in QUERIES.items()}
            finally:
                conn.terminate()            # nothing to finish: reads only

        try:
            return asyncio.run(asyncio.wait_for(every(), TOTAL_S))
        except asyncio.TimeoutError:
            raise CountTimeout() from None


COUNTER = PostgresCounter()
