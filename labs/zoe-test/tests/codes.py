"""The reason codes a run printed, read back from its output (not a test file). Every refusal prints
`REFUSED [<code>]: ...`, every cleanup failure `NOT CLEANED UP [<code>] ...` and every halt `HALT ... [<code>]`, so a
test asserts WHICH cause refused, not just the exit code (several causes share one)."""
import re

_RX = re.compile(r"(?:REFUSED|NOT CLEANED UP|HALT[a-z -]*) \[([a-z_]+)\]")


def printed(text: str) -> list[str]:
    return _RX.findall(text or "")
