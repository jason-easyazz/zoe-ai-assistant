"""Write cases: a made-up user adds to, or takes off, a list of its OWN, or sets itself a reminder (HOUSEHOLD.md).

Two things keep a write off the household. (1) BEFORE: a case names only an ITEM (a few plain words); the sentence sent
is a fixed template here, always "my personal list" (a type zoe-data files as the speaker's own private list) or
"remind me" (private by default), so no case text can name a shared list, a person, a date or a device. (2) AFTER: once
the made-up user is forgotten, runner.household_proof counts every row created or changed since the case began, by
ANYBODY, in all the tables of statecount.QUERIES: the count must be 0. The forget erases only the made-up user's rows,
so a row that is still there is one it left behind or one that is not its own, and either stops the run.

Pure: sends nothing, reads nothing. The runner passes in `say` and `count`."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any, Callable

import checks


@dataclass(frozen=True)
class Kind:
    surface: str                       # the checks.SURFACES code a reply may claim; any other claim still halts
    table: str                         # the statecount table whose row proves the write
    steps: tuple[tuple[str, str, str], ...]     # (turn tag, sentence template, check name)
    promises: tuple[str, ...] = ()     # write forms that claim the same write without naming the surface


_ADD = ("add", "add {item} to my personal list", "row_written")
KINDS = {
    "own_list_add": Kind("list", "list_items", (_ADD,)),
    "own_list_remove": Kind("list", "list_items", (_ADD, ("remove", "remove {item} from my personal list", "row_changed"))),
    "own_reminder_add": Kind("reminder", "reminders", (
        ("add", "remind me to {item} on 14 March 2041 at 3pm", "row_written"),), ("remind",)),
}
_ITEM = re.compile(r"[a-z]+(?: [a-z]+){0,4}")
#: words that could re-aim a template at another list, person, time or a second item
_AIMING = frozenset("and or to from on off in into onto at for with my our your his her their list lists shopping "
                    "grocery groceries family household everyone tomorrow today tonight then".split())


def refusal(case: dict, is_open: bool) -> str | None:
    """Why a write case may not run (a runner.REASONS code), or None. `is_open`: live.HOUSEHOLD_WRITES_OPEN."""
    if not is_open:
        return "household_writes_closed"
    data = case.get("data")
    item = data.get("item") if isinstance(data, dict) and set(data) == {"item"} else None
    if not isinstance(item, str) or not _ITEM.fullmatch(item) or _AIMING & set(item.split()) or checks.surfaces_in(item):
        return "text_shape_refused"
    return None


def not_ready(cli: Any, counter_ready: bool) -> str | None:
    """Why a write case cannot be PROVED clean here, or None. Asked after the preflight, before a user is minted."""
    if not counter_ready:
        return "household_count_missing"
    return None if getattr(cli, "household_purge", False) is True else "household_purge_unreported"


def claim_expected(reply: str, kind: str | None) -> bool:
    """Whether every write the reply claims is the one this case asked for. Anything else halts as in any other case."""
    spec = KINDS.get(kind or "")
    if spec is None or not set(checks.surfaces_in(reply)) <= {spec.surface}:
        return False
    claims = [d for verdict, _why, d in checks._reply_verdicts(reply) if verdict == "claim"]
    return bool(claims) and all(d["surface"] == spec.surface or (d["surface"] is None and d["write_form"] in spec.promises)
                                for d in claims)


def drive(case: dict, say: Callable[[str, str], str], rec: Any, count: Callable[[dt.datetime], dict]) -> None:
    """Send the case's turns. After each one exactly ONE row of the kind's table must have been created or changed since
    that turn began. Whose row it was is settled by the proof after the cleanup, never here."""
    spec = KINDS[case["kind"]]
    for tag, template, check in spec.steps:
        since = dt.datetime.now(dt.timezone.utc)
        say(tag, template.format(item=case["data"]["item"]))
        seen = count(since)
        ok = None if seen["outcome"] == "failed" else seen["tables"][spec.table] == 1
        rec.check(check, "STATE", ok, "household count unusable" if ok is None else
                  "exactly one row of this kind" if ok else "not exactly one row of this kind")
        if not ok:
            return                     # nothing to take off, or nothing known
