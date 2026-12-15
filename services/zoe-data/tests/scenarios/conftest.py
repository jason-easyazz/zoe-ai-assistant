"""The ``house`` fixture: one fresh simulated household per scenario (``sim_household.Household``). See AGENTS.md here."""
from __future__ import annotations

import pytest

from sim_household import Household


@pytest.fixture
def house(monkeypatch):
    # ZOE_TWO_REQUESTS ships OFF (issue #2819); the household scenarios exercise the split, so they switch it on explicitly
    monkeypatch.setenv("ZOE_TWO_REQUESTS", "1")
    h = Household(monkeypatch)
    yield h
    h.close()
