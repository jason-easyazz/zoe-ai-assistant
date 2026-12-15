"""The instrument's own control: EVERY scenario in this folder fails when the system does nothing.

Each scenario is run against a household whose turn is replaced by one that returns an empty reply and touches nothing (no
record, no home call, no row). A scenario that still passes would pass on a dead Zoe, so it proves nothing: this test names it.
The scenario list is read from the folder, so a new scenario file is covered with no edit here.

Negative controls (run by hand when written): (1) a scratch scenario that only asserts "nothing changed" was added to the
folder: this test went red naming it (DID NOT RAISE), and passed again once it was removed; (2) with the no-op answering
"Done." and writing the transcript row (so ``violations()`` is satisfied), every scenario still failed: each checks the world
and its own preconditions, not the reply alone.
"""
from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

import pytest

from sim_household import Household

pytestmark = pytest.mark.ci_safe

HERE = Path(__file__).resolve().parent


def _scenarios():
    out = []
    for path in sorted(HERE.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        spec = importlib.util.spec_from_file_location(f"noop_{path.stem}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for name, fn in vars(mod).items():
            if name.startswith("test_") and inspect.iscoroutinefunction(fn) and list(inspect.signature(fn).parameters)[:1] == ["house"]:
                params = [m for m in getattr(fn, "pytestmark", []) if m.name == "parametrize"]
                cases = [dict(zip([a.strip() for a in m.args[0].split(",")], v if isinstance(v, tuple) else (v,)))
                         for m in params for v in m.args[1]] or [{}]
                out += [(f"{path.stem}::{name}{('[' + ','.join(map(str, c.values())) + ']') if c else ''}", fn, c) for c in cases]
    return out


SCENARIOS = _scenarios()


async def noop(person, text, device):
    return {}


def test_the_folder_has_scenarios():
    assert len(SCENARIOS) >= 8, [s[0] for s in SCENARIOS]


@pytest.mark.parametrize("sid, fn, kwargs", SCENARIOS, ids=[s[0] for s in SCENARIOS])
async def test_a_scenario_fails_when_the_turn_does_nothing(sid, fn, kwargs):
    with pytest.MonkeyPatch.context() as mp:
        house = Household(mp)
        house.turn_fn = noop
        try:
            with pytest.raises(AssertionError):
                await fn(house, **kwargs)
        finally:
            house.close()
