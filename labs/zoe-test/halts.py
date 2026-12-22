"""The one base class for every exception that must STOP a run (or a score) with its own exit code.

Every generic `except Exception` in the runner and the live client handles `HaltRun` FIRST (re-raises it, or records
it as a halt), so a halting exception can never fall into the generic error bucket. Subclasses set `exit_code` and a
`reason` code from runner.REASONS. Pinned by tests/test_halts.py."""


class HaltRun(Exception):
    exit_code = 1
    reason = "runner_exception"
