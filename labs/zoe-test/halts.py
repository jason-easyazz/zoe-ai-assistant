"""The one base class for every exception that must STOP a run (or a score) with its own exit code.

Every generic `except Exception` in the runner and the live client handles `HaltRun` FIRST (re-raises it, or records
it as a halt), so a halting exception can never fall into the generic error bucket. Subclasses set `exit_code` and a
`reason` code from runner.REASONS. Pinned by tests/test_halts.py."""


class HaltRun(Exception):
    exit_code = 1
    reason = "runner_exception"


class HouseholdWriteSuspected(HaltRun):
    """A response suggested Zoe wrote to something household-visible (reply text or a write-shaped UI action). Raised
    at the client edge, inside the one place a response becomes a result, so no caller can hold such a result."""
    exit_code = 4
    reason = "tripwire_halt"


class UnjudgeableReply(HouseholdWriteSuspected):
    """A 2xx chat response whose body could not be read well enough to judge: the test cannot prove no write
    happened, so it halts like the tripwire."""
    reason = "unjudgeable_reply"
