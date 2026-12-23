"""The one base class for every exception that must STOP a run (or a score) with its own exit code, and the one safe
way to catch "anything unexpected" without ever catching a halt.

A generic catch is written `with catch_unexpected() as u:` (below), never by hand. The few hand-written generic
handlers that remain (where a halt is RECORDED, not re-raised) handle `HaltRun` FIRST in the same `try`.
tests/test_except_halts.py scans every module of the instrument and fails any other generic `except`. Subclasses set
`exit_code` and a `reason` code from runner.REASONS. Pinned by tests/test_halts.py."""
from __future__ import annotations


class HaltRun(Exception):
    exit_code = 1
    reason = "runner_exception"


class HouseholdWriteSuspected(HaltRun):
    """A response suggested Zoe wrote to something household-visible (reply text or a write-shaped UI action). Raised
    at the client edge, inside the one place a response becomes a result, so no caller can hold such a result."""
    exit_code = 4
    reason = "tripwire_halt"

    def __init__(self, *args, detail: dict | None = None) -> None:
        super().__init__(*args)
        self.detail = detail          # CODES only (rule branch, surface / write-form / action codes, indexes)


class HouseholdWriteByState(HouseholdWriteSuspected):
    """A possible household write, BY STATE: after a made-up user's cleanup the route still KEPT its users row
    (users_row.kept), so a row in a users-keyed table references that user - a row the instrument did not make (it
    deletes its conversations and forgets its memory first). Halts like the reply tripwire (exit 4)."""
    reason = "household_write_by_state"


class UnjudgeableReply(HouseholdWriteSuspected):
    """A 2xx chat response whose body could not be read well enough to judge: the test cannot prove no write
    happened, so it halts like the tripwire."""
    reason = "unjudgeable_reply"


class catch_unexpected:
    """`with catch_unexpected() as u: ...` - an unexpected `Exception` inside is swallowed and its TYPE NAME kept in
    `u.caught` (never its message: it can carry a reply or an id); a `HaltRun` and anything that is not an `Exception`
    (KeyboardInterrupt, SystemExit, a test's BaseException) always propagate. The code after the block runs only when
    the block did not finish (or finished without returning), so the fallback goes right after it:

        with catch_unexpected():
            return probe()
        return FALLBACK
    """

    def __init__(self) -> None:
        self.caught: str | None = None

    def __enter__(self) -> "catch_unexpected":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None or not issubclass(exc_type, Exception) or issubclass(exc_type, HaltRun):
            return False
        self.caught = exc_type.__name__
        return True
