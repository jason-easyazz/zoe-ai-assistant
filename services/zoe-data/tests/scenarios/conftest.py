"""The ``house`` fixture: one fresh simulated household per scenario (``sim_household.Household``). See AGENTS.md here."""
from __future__ import annotations

import pytest

from sim_household import Household


@pytest.fixture
def house(monkeypatch):
    h = Household(monkeypatch)
    yield h
    h.close()
